import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from campus_digest.delivery import deliver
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
