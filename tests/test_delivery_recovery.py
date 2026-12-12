import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from campus_digest.delivery import deliver
from campus_digest.report import _render_local_fallback
from campus_digest.state import State
from campus_digest.types import Item


WEBHOOK = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test"


def notice(path):
    return Item("source", "https://example.org/" + path, path[:20], None, "2026-12-06")


class DeliveryRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.state = self.enterContext(State(self.directory))

    def test_prefix_and_omitted_url_not_charged_to_first_chunk(self):
        first, second, huge = map(notice, ("ab", "a", "x" * 2200))
        body = "\n\n".join("甲" * 510 + "\n原文：" + it.url for it in (first, second, huge))
        self.state.save_digest("d", "", body, [first, second, huge], True)
        with patch("campus_digest.delivery._post_wecom_text", side_effect=[(True, ""), (False, "429")]), patch("campus_digest.delivery.sleep"):
            self.assertEqual(deliver(self.state, "d", WEBHOOK), "pending")
        self.assertTrue(self.state.has_reported(first))
        self.assertFalse(self.state.has_reported(second))
        self.assertFalse(self.state.has_reported(huge))
        for row in self.state.get_chunks("d"):
            if any(key[1] == huge.url for key in json.loads(row["item_keys"])):
                self.assertIn("链接超长已省略", row["content"])

    def test_pre_mapping_database_recovers_submitted_and_unsent_segments(self):
        one, two = map(notice, ("1", "10"))
        self.state.save_digest("old", "", one.url + "\n" + two.url, [one, two], True)
        self.state.init_chunks("old", [one.url, two.url])
        self.state.update_chunk("old", 1, "submitted", "")
        self.state.db.execute("ALTER TABLE outbox_chunks DROP COLUMN item_keys")
        with State(self.directory) as reopened:
            self.assertTrue(reopened.has_reported(two))
            self.assertFalse(reopened.has_reported(one))

    def test_old_whole_message_in_flight_blocks_duplicate(self):
        item = notice("a")
        self.state.save_digest("legacy", "", item.url, [item], True)
        self.state.update_delivery("legacy", "uncertain", "legacy")
        self.assertTrue(self.state.has_reported(item))

    def test_migration_binds_preexisting_omission_in_place_without_changing_payload(self):
        short, long = map(notice, ("a", "x" * 2200))
        body = short.url + "\n\n" + long.url
        old_place = "（链接超长已省略，请查看本地 out 报告文件获取完整原链）"
        self.state.save_digest("old", "", body, [short, long], True)
        self.state.init_chunks("old", [short.url, old_place])
        self.state.update_chunk("old", 1, "submitted", "")
        self.state.db.execute("PRAGMA user_version=0")
        with State(self.directory) as reopened:
            self.assertFalse(reopened.has_reported(short))
            self.assertTrue(reopened.has_reported(long))
            self.assertEqual(reopened.get_chunks("old")[1]["content"], old_place)

    def test_manual_confirmation_commits_seen_and_poster_only_on_final_chunk(self):
        item = notice("poster")
        self.state.save_digest("d", "", item.url, [item], True, {"shuiyuan": ["12"]}, poster_pending=[item])
        self.state.init_chunks("d", ["a", item.url])
        self.state.update_chunk("d", 0, "uncertain", "")
        self.state.update_delivery("d", "uncertain", "")
        self.state.resolve("d", "submitted")
        self.assertFalse(self.state.is_seen("shuiyuan", "12"))
        with patch("campus_digest.delivery._post_wecom_text", return_value=(True, "")):
            self.assertEqual(deliver(self.state, "d", WEBHOOK), "submitted")
        self.assertTrue(self.state.is_seen("shuiyuan", "12"))
        self.assertTrue(self.state.is_poster_pending(item))
        self.state.save_digest("e", "", item.url, [item], True, ocr_done=[item])
        self.state.update_delivery("e", "uncertain", "")
        self.state.resolve("e", "submitted")
        self.assertFalse(self.state.is_poster_pending(item))

    def test_explicit_retry_after_cap_requires_pending(self):
        self.state.save_digest("d", "", "hello", [], True)
        for _ in range(3):
            self.state.update_delivery("d", "pending", "429", increment=True)
        with patch("campus_digest.delivery._post_wecom_text", return_value=(True, "")) as post:
            self.assertEqual(deliver(self.state, "d", WEBHOOK), "pending")
            self.assertEqual(deliver(self.state, "d", WEBHOOK, manual_retry=True), "submitted")
            post.assert_called_once()

    def test_newer_receipt_prevents_old_pending_item_replay(self):
        item = notice("c")
        self.state.save_digest("old", "", item.url, [item], True)
        self.state.save_digest("new", "", item.url, [item], True)
        with patch("campus_digest.delivery._post_wecom_text", return_value=(True, "")) as post:
            self.assertEqual(deliver(self.state, "new", WEBHOOK), "submitted")
            self.assertEqual(deliver(self.state, "old", WEBHOOK), "submitted")
            self.assertEqual(post.call_count, 1)

    def test_mixed_old_chunk_requires_explicit_retry_after_newer_receipt(self):
        c, other = map(notice, ("c", "d"))
        self.state.save_digest("old", "", c.url + "\n" + other.url, [c, other], True)
        self.state.save_digest("new", "", c.url, [c], True)
        with patch("campus_digest.delivery._post_wecom_text", return_value=(True, "")) as post:
            deliver(self.state, "new", WEBHOOK)
            self.assertEqual(deliver(self.state, "old", WEBHOOK), "pending")
            self.assertFalse(self.state.has_reported(other))
            self.assertEqual(deliver(self.state, "old", WEBHOOK, manual_retry=True), "submitted")
            self.assertEqual(post.call_count, 2)

    def test_uncertain_later_receipt_blocks_old_retry_until_review(self):
        item = notice("c")
        self.state.save_digest("old", "", item.url, [item], True)
        self.state.save_digest("new", "", item.url, [item], True)
        with patch("campus_digest.delivery._post_wecom_text", side_effect=ValueError):
            self.assertEqual(deliver(self.state, "new", WEBHOOK), "uncertain")
        with patch("campus_digest.delivery._post_wecom_text", return_value=(True, "")) as post:
            self.assertEqual(deliver(self.state, "old", WEBHOOK, manual_retry=True), "pending")
            post.assert_not_called()
            self.state.resolve("new", "submitted")
            self.assertEqual(deliver(self.state, "old", WEBHOOK), "submitted")
            post.assert_not_called()

    def test_malformed_errcode_needs_review(self):
        self.state.save_digest("old", "", "text", [], True)
        with patch("campus_digest.delivery.requests.Session.post") as post:
            post.return_value.status_code = 200
            post.return_value.json.return_value = {"errcode": False}
            self.assertEqual(deliver(self.state, "old", WEBHOOK), "uncertain")
            self.assertEqual(deliver(self.state, "old", WEBHOOK, manual_retry=True), "uncertain")
            post.assert_called_once()

    def test_late_fallback_confirmation_preserves_newer_ocr_receipt(self):
        item = notice("poster")
        self.state.save_digest("old", "", item.url, [item], True, poster_pending=[item])
        self.state.save_digest("new", "", item.url, [item], True, ocr_done=[item])
        with patch("campus_digest.delivery._post_wecom_text", return_value=(True, "")):
            deliver(self.state, "new", WEBHOOK)
            deliver(self.state, "old", WEBHOOK)
        self.assertFalse(self.state.is_poster_pending(item))

    def test_p002_shuiyuan_submitted_chunk_dedupes_when_tail_times_out(self):
        tail = notice("tail")
        sy_block = ("甲" * 520) + "\n1. 水源热帖\n   原帖：https://shuiyuan.sjtu.edu.cn/t/topic/888"
        tail_block = ("乙" * 520) + "\n原文：" + tail.url
        body = f"{sy_block}\n\n{tail_block}"
        self.state.save_digest("d-sy", "T", body, [tail], True, {"shuiyuan": ["888"], "sogou": []})
        with patch("campus_digest.delivery._post_wecom_text", side_effect=[(True, "ok"), ValueError("timeout")]), \
                patch("campus_digest.delivery.sleep"):
            self.assertEqual(deliver(self.state, "d-sy", WEBHOOK), "uncertain")
        # 水源所在首段已受理 -> 下一班不会重复；整单未完成 -> applied 保持 0
        self.assertTrue(self.state.is_seen("shuiyuan", "888"))
        applied = self.state.db.execute("SELECT applied FROM digest_meta WHERE digest_id='d-sy'").fetchone()[0]
        self.assertEqual(applied, 0)

    def test_p002_sogou_submitted_chunk_dedupes_when_tail_gets_429(self):
        tail = notice("tail429")
        sg_block = ("甲" * 520) + "\n1. 交大某号 · 竞赛报名（推荐）\n   线索：https://weixin.sogou.com/link?url=abc"
        tail_block = ("乙" * 520) + "\n原文：" + tail.url
        body = f"{sg_block}\n\n{tail_block}"
        self.state.save_digest("d-sg", "T", body, [tail], True, {"shuiyuan": [], "sogou": ["交大某号::竞赛报名"]})
        with patch("campus_digest.delivery._post_wecom_text", side_effect=[(True, "ok"), (False, "HTTP 429")]), \
                patch("campus_digest.delivery.sleep"):
            self.assertEqual(deliver(self.state, "d-sg", WEBHOOK), "pending")
        self.assertTrue(self.state.is_seen("sogou", "交大某号::竞赛报名"))
        self.assertFalse(self.state.has_reported(tail))

    def test_p002_shuiyuan_uncertain_pauses_and_resolve_pending_recovers(self):
        body = "1. 热帖\n   原帖：https://shuiyuan.sjtu.edu.cn/t/topic/999"
        self.state.save_digest("d-unc", "T", body, [], True, {"shuiyuan": ["999"], "sogou": []})
        with patch("campus_digest.delivery._post_wecom_text", side_effect=ValueError("timeout")):
            self.assertEqual(deliver(self.state, "d-unc", WEBHOOK), "uncertain")
        self.assertTrue(self.state.is_seen("shuiyuan", "999"))
        self.state.resolve("d-unc", "pending")
        self.assertFalse(self.state.is_seen("shuiyuan", "999"))

    def test_sogou_no_url_matches_whole_entry_not_prefix(self):
        leads = [{"account": "某号", "title": title} for title in ("报名指南", "报名")]
        lines, _, meta, _ = _render_local_fallback([], {}, [], leads)
        chunks = [line for line in lines if "某号 · " in line]
        self.state.save_digest("sg", "", "\n".join(lines), [], True, meta)
        self.state.init_chunks("sg", chunks)
        with patch("campus_digest.delivery.sleep"), patch(
            "campus_digest.delivery._post_wecom_text", side_effect=[(True, ""), (False, "429")]
        ):
            self.assertEqual(deliver(self.state, "sg", WEBHOOK), "pending")
        self.assertTrue(self.state.is_seen("sogou", "某号::报名指南"))
        self.assertFalse(self.state.is_seen("sogou", "某号::报名"))

    def test_sogou_markdown_raw_key_tracks_source_chunk_including_omission(self):
        from campus_digest.delivery import split_utf8_chunks

        key = "某号::竞赛**报名**"
        for i, url in enumerate(("", "https://example.org/a", "https://example.org/" + "x" * 2200)):
            with self.subTest(i=i):
                lines, _, meta, _ = _render_local_fallback(
                    [], {}, [], [{"account": "某号", "title": "竞赛**报名**", "url": url}]
                )
                self.assertEqual(meta["sogou_refs"][key], {"entry": "某号 · 竞赛报名", "url": url})
                body = "\n".join(lines)
                chunks = ["1. 某号 · 竞赛报名"]
                if url:
                    chunks.extend(split_utf8_chunks(url))
                chunks.append("待重试")
                did = f"sg-{i}"
                self.state.save_digest(did, "", body, [], True, meta)
                self.state.init_chunks(did, chunks)
                if url:
                    self.assertEqual(json.loads(self.state.get_chunks(did)[0]["meta_keys"]), [])
                self.state.update_chunk(did, len(chunks) - 2, "submitted", "")
                self.assertEqual(json.loads(self.state.get_chunks(did)[-2]["meta_keys"]), [["sogou", key]])
                self.assertTrue(self.state.is_seen("sogou", key))

    def test_sogou_later_matching_link_supersedes_only_proven_coverage(self):
        url = "https://example.org/a"
        lines, _, meta, _ = _render_local_fallback([], {}, [], [{"account": "某号", "title": "报名", "url": url}])
        body = "\n".join(lines)
        for did, extra in (("old", ""), ("mixed", "\nhttps://example.org/other"), ("new", "")):
            self.state.save_digest(did, "", body + extra, [], True, meta)
            self.state.init_chunks(did, [body + extra])
        with patch("campus_digest.delivery._post_wecom_text", return_value=(True, "")) as post:
            self.assertEqual(deliver(self.state, "new", WEBHOOK), "submitted")
            self.assertEqual(self.state.later_chunk_coverage("old", self.state.get_chunks("old")[0]), "full")
            self.assertEqual(deliver(self.state, "old", WEBHOOK), "submitted")
            self.assertEqual(self.state.get_chunks("old")[0]["status"], "superseded")
            self.assertEqual(deliver(self.state, "old", WEBHOOK, manual_retry=True), "submitted")
            self.assertEqual(self.state.later_chunk_coverage("mixed", self.state.get_chunks("mixed")[0]), "partial")
            self.assertEqual(deliver(self.state, "mixed", WEBHOOK), "pending")
            post.assert_called_once()
        self.assertEqual([r[0] for r in self.state.db.execute("SELECT kind FROM seen_meta")], ["sogou"])

    def test_v2_refreshes_sogou_prefix_and_markdown_keys_in_place(self):
        keys = ["某号::报名指南", "某号::报名", "某号::竞赛**报名**"]
        chunks = ["1. 某号 · 报名指南", "2. 某号 · 报名", "3. 某号 · 竞赛报名（推荐）", "线索：https://example.org/a"]
        self.state.save_digest("v2", "", "\n".join(chunks), [], True, {"sogou": keys})
        stale = [[["sogou", keys[0]], ["sogou", keys[1]]], [], [], []]
        self.state.init_chunks("v2", chunks, chunk_meta_keys=stale)
        for i in (0, 3):
            self.state.update_chunk("v2", i, "submitted", "")
        self.state.db.execute("PRAGMA user_version=2")
        with State(self.directory) as reopened:
            self.assertEqual(reopened.db.execute("PRAGMA user_version").fetchone()[0], 3)
            rows = reopened.get_chunks("v2")
            self.assertEqual([r["content"] for r in rows], chunks)
            self.assertEqual([json.loads(r["meta_keys"]) for r in rows],
                             [[["sogou", keys[0]]], [["sogou", keys[1]]], [], [["sogou", keys[2]]]])
            self.assertEqual([reopened.is_seen("sogou", k) for k in keys], [True, False, True])

    def test_p002_legacy_db_without_meta_keys_migrates_cleanly(self):
        body = "1. 老热帖\n   原帖：https://shuiyuan.sjtu.edu.cn/t/topic/777\n\n" + ("丙" * 550)
        self.state.save_digest("d-leg", "T", body, [], True, {"shuiyuan": ["777"], "sogou": []})
        self.state.init_chunks("d-leg", ["1. 老热帖\n   原帖：https://shuiyuan.sjtu.edu.cn/t/topic/777", "丙" * 550])
        self.state.update_chunk("d-leg", 0, "submitted", "ok")
        self.state.update_delivery("d-leg", "pending", "tail pending")
        self.state.db.execute("ALTER TABLE outbox_chunks DROP COLUMN meta_keys")
        self.state.db.execute("PRAGMA user_version=1")
        with State(self.directory) as reopened:
            self.assertTrue(reopened.is_seen("shuiyuan", "777"))
