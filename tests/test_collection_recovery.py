from dataclasses import replace
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
import os
import socket
import tempfile
import unittest
from unittest.mock import patch

import digest
import requests
from urllib3.connectionpool import HTTPConnectionPool
from urllib3.response import HTTPResponse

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


def dns_answer(address, port=443):
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    endpoint = (address, port, 0, 0) if family == socket.AF_INET6 else (address, port)
    return (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", endpoint)


def http_response(status=200, body=b"", **headers):
    return HTTPResponse(status=status, body=BytesIO(body), headers=headers, preload_content=False)


class PosterNetworkTests(unittest.TestCase):
    def test_poster_rejects_nonpublic_dns_answers_before_http(self):
        for address in ("127.0.0.1", "10.0.0.1", "169.254.1.1", "224.0.0.1", "::1", "::ffff:127.0.0.1"):
            with self.subTest(address=address), \
                    patch("socket.getaddrinfo", return_value=[dns_answer("8.8.8.8"), dns_answer(address)]), \
                    patch.object(HTTPConnectionPool, "urlopen", return_value=http_response()) as send:
                self.assertEqual(collect.download_poster_images([ROOT + "poster.png"]), [])
                send.assert_not_called()

    def test_poster_checks_redirect_destination_before_http(self):
        redirect = http_response(302, Location="https://cdn.example.net/poster.png")
        with patch("socket.getaddrinfo", side_effect=[[dns_answer("8.8.8.8")], [dns_answer("127.0.0.1")]]) as resolve, \
                patch.object(HTTPConnectionPool, "urlopen", side_effect=[redirect, http_response()]) as send:
            self.assertEqual(collect.download_poster_images([ROOT + "poster.png"]), [])
        self.assertEqual(resolve.call_count, 2)
        send.assert_called_once()

    def test_public_cdn_redirect_uses_vetted_ip_and_preserves_tls_hostname(self):
        public_image = b"\x89PNG\r\n\x1a\n" + bytes(12_000)
        redirect = http_response(302, Location="https://cdn.example.net/poster.png")
        with patch("socket.getaddrinfo", side_effect=[[dns_answer("8.8.8.8")], [dns_answer("1.1.1.1")]]) as resolve, \
                patch.object(HTTPConnectionPool, "urlopen", autospec=True,
                             side_effect=[redirect, http_response(body=public_image)]) as send:
            self.assertEqual(collect.download_poster_images([ROOT + "poster.png"]), [("image/png", public_image)])
        self.assertEqual(resolve.call_count, 2)
        for call, (host, address) in zip(send.call_args_list, [("example.org", "8.8.8.8"), ("cdn.example.net", "1.1.1.1")]):
            pool = call.args[0]
            self.assertEqual(pool.host, address)
            self.assertEqual(pool.assert_hostname, host)
            self.assertEqual(pool.conn_kw["server_hostname"], host)
            self.assertEqual(call.kwargs["headers"]["Host"], host)
            self.assertEqual(call.kwargs["headers"]["Referer"], "")

    def test_fake_ip_resolution_uses_only_a_verified_public_destination(self):
        public_image = b"\x89PNG\r\n\x1a\n" + bytes(12_000)
        for resolved_ip, accepted in [("8.8.8.8", True), ("127.0.0.1", False)]:
            with self.subTest(resolved_ip=resolved_ip):
                dns_json = ('{"Status":0,"Answer":[{"type":1,"data":"%s"}]}' % resolved_ip).encode()
                with patch("socket.getaddrinfo", return_value=[dns_answer("198.18.0.1")]), \
                        patch.object(HTTPConnectionPool, "urlopen", autospec=True,
                                     side_effect=[http_response(body=dns_json), http_response(body=public_image)]) as send:
                    images = collect.download_poster_images([ROOT + "poster.png?test=fixture"])
                self.assertEqual(bool(images), accepted)
                if accepted:
                    self.assertEqual(images, [("image/png", public_image)])
                self.assertEqual(send.call_count, 2 if accepted else 1)
                self.assertIn("name=example.org", send.call_args_list[0].kwargs["url"])
                self.assertNotIn("fixture", send.call_args_list[0].kwargs["url"])
                if accepted:
                    self.assertEqual(send.call_args.args[0].host, resolved_ip)

    def test_configured_loopback_rss_keeps_its_normal_connection_path(self):
        feed = b"<?xml version='1.0'?><rss version='2.0'><channel><title>Test</title></channel></rss>"
        response = http_response(body=feed, **{"Content-Type": "application/rss+xml"})
        with patch.dict(os.environ, WX_TEST="http://127.0.0.1:8001/feed/example.rss"), \
                patch("socket.getaddrinfo") as resolve, \
                patch.object(HTTPConnectionPool, "urlopen", autospec=True, return_value=response) as send:
            self.assertEqual(collect.collect_feed({"feed_env": "WX_TEST"}, NOW)[:2], ([], "ok"))
        resolve.assert_not_called()
        self.assertEqual(send.call_args.args[0].host, "127.0.0.1")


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

    def test_network_recovers_after_feeds_before_the_report_is_built(self):
        from types import SimpleNamespace

        config = dict(CONFIG, websites=[dict(SOURCE, category="教务和馆务")], wechat=[],
                      gemini_enabled=False, publish_enabled=False)
        args = SimpleNamespace(once=False, report_only=False, dry_run=True)
        latest, _ = page(1, more=False)
        older, _ = page(2, date="2026-11-01", more=False)
        with tempfile.TemporaryDirectory() as folder, patch.object(digest, "ROOT", Path(folder)), \
                patch("digest.fetch", side_effect=[requests.ConnectionError(), requests.ConnectionError(),
                                                 (latest + older, ROOT)]), patch("digest.read_detail", side_effect=detail):
            digest.run_slot(args, config, NOW, self.state, "noon", "slot")
            text = (Path(folder) / "out" / "slot.preview.txt").read_text(encoding="utf-8")
        self.assertIn(ROOT + "a1", text)
        self.assertIsNone(self.state.page_checkpoint("s"))
        self.assertEqual(self.state.latest_run("s")["status"], "ok")

    def test_total_outage_marks_cached_report_and_last_success(self):
        from campus_digest.report import render

        cfg = dict(CONFIG, websites=[dict(SOURCE, category="教务和馆务")], wechat=[])
        notice = Item("s", ROOT+"a1", "校内通知", None, NOW.isoformat(), body_text="内容")
        self.state.record("s", NOW - timedelta(days=1), "ok", "", [notice])
        self.state.record("s", NOW, "failed", "连接失败", [])
        text = render(self.state, cfg, NOW, use_model=False, slot="noon")[1]
        self.assertIn("12-05 12:00", text)
        self.assertIn("官网新增未核实", text)
        self.assertNotIn("正常 0/", text)
        self.assertIn(notice.url, text)

    def test_deferred_revision_with_cached_body_still_needs_recheck(self):
        cached = Item("s", ROOT+"a1", "n", "2026-11-20", NOW.isoformat(),
                      body_text="旧正文", detail_status="正文未核实，使用缓存正文")
        self.assertFalse(digest._can_reuse_cached_detail(cached, cached, NOW))

    def test_partial_feed_keeps_previously_fetched_body(self):
        row = Item("s", ROOT+"a1", "n", None, NOW.isoformat(), body_text="正文", detail_status="Feed 提供正文")
        self.state.record("s", NOW, "ok", "", [row], auto_urls={row.url})
        self.state.record("s", NOW, "ok", "", [replace(row, body_text="", detail_status="仅摘要")], auto_urls={row.url})
        self.assertEqual(self.state.get_cached_item("s", row.url).body_text, "正文")

    def test_werss_cover_alone_cannot_claim_signup_or_erase_a_complete_notice(self):
        from campus_digest.report import _render_structured_ai_digest

        feed = """<rss version="2.0"><channel><generator>Mp-We-Rss</generator>
            <item><title>志愿者招募</title><description>志愿者招募</description>
            <link>https://mp.weixin.qq.com/s/1</link>
            <enclosure url="https://example.org/cover.jpg" type="image/jpeg" length="0"/></item>
            <item><title>讲座报名</title><link>https://mp.weixin.qq.com/s/2</link>
            <description><![CDATA[<img src="https://example.org/poster.png">]]></description></item>
            </channel></rss>""".encode()
        source = dict(SOURCE, feed_env="WX_TEST", category="机会与活动")
        with patch.dict(os.environ, WX_TEST=ROOT), \
                patch.object(collect, "fetch_with_meta", return_value=(feed, ROOT, "application/rss+xml; charset=utf-8")):
            (cover, poster), status, detail_text = collect.collect_feed(source, NOW)
        self.assertEqual(status, "ok")
        self.assertFalse(collect.is_poster_candidate(cover))
        self.assertTrue(collect.is_poster_candidate(poster))
        self.assertIn("仅标题和封面 1 条", detail_text)
        entry = dict(item_ids=[1], title="今日开放报名", summary="现在可以报名。")
        model = dict(highlights=[entry], activities=[entry], academic=[], humanities=[], dropped_ids=[])
        body = _render_structured_ai_digest(model, {1: [cover]}, {"s": source}, [], [], False, now=NOW)[0]
        self.assertIn(cover.title, body)
        self.assertIn(cover.url, body)
        self.assertIn("正文待补抓", body)
        self.assertNotIn("报名", body)
        self.assertNotIn("必看重点", body)
        full = replace(cover, body_text="报名时间已过", excerpt="已截止", detail_status="Feed 提供正文")
        self.state.record("s", NOW, "ok", "", [full], auto_urls={full.url})
        self.state.record("s", NOW + timedelta(hours=1), "ok", "", [cover], auto_urls={full.url})
        self.assertEqual(self.state.get_cached_item("s", full.url).hash, full.hash)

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
