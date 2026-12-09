from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import patch

import digest
import requests
from campus_digest import collect
from campus_digest.state import State
from campus_digest.types import Item


NOW = datetime(2026, 12, 6, 12, tzinfo=timezone(timedelta(hours=8)))
ROOT = "https://example.org/"
SOURCE = dict(id="s", name="s", url=ROOT, row="li", date="time", title="b",
              detail="main", paginate=True)
CONFIG = dict(websites=[SOURCE], initial_lookback_days=30, overlap_hours=48)


def page(index, date="2026-12-06", more=True):
    tail = f'<a rel="next" href="p{index+1}">下一页</a>' if more else ""
    html = f'<li><a href="a{index}"><b>N{index}</b></a><time>{date}</time></li>{tail}'
    return html.encode(), ROOT if index == 1 else ROOT + f"p{index}"


def detail(item, source):
    return replace(item, body_text="内容", detail_status="已取正文")


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = State(Path(tmp.name))
        self.addCleanup(self.state.db.close)

    def test_resume_failed_page_and_preserve_prefix(self):
        def failing(url):
            if url.endswith("p2"):
                raise ValueError("timeout")
            return page(1)

        with patch("digest.fetch", side_effect=failing), patch("digest.read_detail", side_effect=detail):
            digest.collect_websites(self.state, CONFIG, NOW)
        self.assertIsNotNone(self.state.get_cached_item("s", ROOT+"a1"))
        self.assertEqual(self.state.latest_run("s")["status"], "partial")

    def test_page_limit_resumes_beyond_five_and_visits_head(self):
        def pages(url):
            index = int(url.split("p")[-1]) if url != ROOT else 1
            return page(index, more=index < 7)

        with patch("digest.fetch", side_effect=pages) as fetch, patch("digest.read_detail", side_effect=detail):
            digest.collect_websites(self.state, CONFIG, NOW)
            self.assertEqual(self.state.latest_run("s")["status"], "partial")
            fetch.reset_mock()
            digest.collect_websites(self.state, CONFIG, NOW+timedelta(hours=8))
            self.assertEqual(fetch.call_args_list[0].args, (ROOT,))
            self.assertIsNotNone(self.state.get_cached_item("s", ROOT+"a7"))

    def test_content_recheck_has_own_clock(self):
        with patch("digest.fetch", return_value=page(1, more=False)), patch("digest.read_detail", side_effect=detail) as read:
            for hour in (0, 13, 14):
                digest.collect_websites(self.state, CONFIG, NOW + timedelta(hours=hour))
            self.assertEqual(read.call_count, 2)

    def test_retry_rotates_and_retries_attachment(self):
        for i in range(4):
            row = Item("s", ROOT+str(i), "n", None, NOW.isoformat())
            self.state.record("s", NOW, "partial", "", [row])
        with patch("digest.fetch", return_value=page(1, more=False)), patch("digest.read_detail", side_effect=lambda row, _: row):
            digest.collect_websites(self.state, CONFIG, NOW+timedelta(hours=1))
        pending = self.state.pending_detail_items("s", limit=1)
        self.assertEqual(pending[0].url, ROOT+"3")
        att = replace(row, url=ROOT+"att", body_text="附件", detail_status="已取正文",
                      attachments=[{"status": "附件待核实"}])
        self.state.record("s", NOW, "partial", "", [att])
        self.assertIn(att.url, [r.url for r in self.state.pending_detail_items("s", limit=10)])

    def test_slow_failing_front_row_does_not_starve_other_details(self):
        clock = [10.0]
        content = b"<li><a href='a'><b>one</b></a></li><li><a href='b'><b>two</b></a></li>"
        def read(row, _):
            clock[0] += 2
            return row
        with patch("digest.monotonic", side_effect=lambda: clock[0]), patch("digest.fetch", return_value=(content, ROOT)), patch("digest.read_detail", side_effect=read) as fetch:
            for hour in (0, 1):
                digest.collect_websites(self.state, CONFIG, NOW+timedelta(hours=hour), deadline=clock[0]+1)
        self.assertEqual([call.args[0].url for call in fetch.call_args_list], [ROOT+"a", ROOT+"b"])

    def test_health_requires_current_attempt_for_every_account(self):
        self.state.record("a", NOW-timedelta(days=4), "failed", "old", [])
        self.assertIsNone(self.state.wechat_health_issue(["a","b"], NOW))

    def test_list_timeout_retries_once(self):
        with patch("digest.fetch", side_effect=[requests.Timeout(), page(1, more=False)]) as fetch, patch("digest.read_detail", side_effect=detail):
            digest.collect_websites(self.state, CONFIG, NOW)
        self.assertEqual(fetch.call_count, 2)
        self.assertIsNotNone(self.state.get_cached_item("s", ROOT+"a1"))

    def test_deferred_revision_with_cached_body_still_needs_recheck(self):
        cached = Item("s", ROOT+"a1", "n", "2026-11-20", NOW.isoformat(),
                      body_text="旧正文", detail_status="正文未核实，使用缓存正文")
        self.assertFalse(digest._can_reuse_cached_detail(cached, cached, NOW))

    def test_partial_feed_keeps_previously_fetched_body(self):
        row = Item("s", ROOT+"a1", "n", None, NOW.isoformat(), body_text="正文", detail_status="Feed 提供正文")
        self.state.record("s", NOW, "ok", "", [row], auto_urls={row.url})
        self.state.record("s", NOW, "ok", "", [replace(row, body_text="", detail_status="仅摘要")], auto_urls={row.url})
        self.assertEqual(self.state.get_cached_item("s", row.url).body_text, "正文")

    def test_manual_then_automatic_article_counts_once_for_feed_health(self):
        row = Item("s", ROOT+"manual", "n", None, NOW.isoformat())
        for urls, count in [(set(), 0), ({row.url}, 1), ({row.url}, 0)]:
            self.state.record("s", NOW, "ok", "", [row], auto_urls=urls)
            self.assertEqual(self.state.latest_run("s")["auto_new_count"], count)

    def test_verified_live_pager_shapes(self):
        for label, path in [("下页","/Web/Notice/13?page=2"), ("下页","/Web/Notice/357?page=2"),
                            ("下页","mxxsdtz/98.htm"), ("下页","/index-tzgg/p2.html"),
                            ("下一页","/bkjx/tg_tzgg/p2.html")]:
            html = f'<a href="{path}">{label}</a>'.encode()
            self.assertEqual(collect.find_next_page_url(html, ROOT, {}), ROOT+path.lstrip("/"))

    def test_evening_optional_sources_return_partial_on_budget(self):
        topics = b'{"topic_list":{"topics":[{"id":1,"title":"a"},{"id":2,"title":"b"}]}}'
        with patch.dict(os.environ, SHUIYUAN_USER_API_KEY="fixture"), patch.object(collect, "monotonic", return_value=10), patch.object(collect, "_direct_session"), patch.object(collect, "fetch", side_effect=[(topics, ROOT), (b"{}", ROOT)]):
            rows, status, _ = collect.collect_shuiyuan(NOW, deadline=11)
        self.assertEqual((len(rows), status), (1, "partial"))
        with patch.object(collect, "monotonic", return_value=10), patch.object(collect, "_direct_session"), patch.object(collect, "fetch", return_value=(b"<html></html>", ROOT)):
            _, status, _ = collect.collect_sogou_discovery(["a", "b"], set(), deadline=11)
        self.assertEqual(status, "partial")

    def test_budget_skipped_feed_records_current_run_and_imports_manual(self):
        row = Item("s", ROOT+"manual", "manual", None, NOW.isoformat())
        with patch("digest.collect_manual", return_value=[row]), patch("digest.collect_feed") as feed:
            digest.collect_wechat(self.state, {"wechat":[dict(id="s", name="s", feed_env="WX_TEST")]}, NOW, deadline=-1)
        feed.assert_not_called()
        self.assertEqual(self.state.latest_run("s")["status"], "deferred")
        self.assertIsNotNone(self.state.get_cached_item("s", row.url))
