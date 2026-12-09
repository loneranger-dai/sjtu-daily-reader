from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import requests

from campus_digest.collect import (
    _detect_image_mime,
    clean_wechat_html,
    collect_feed,
    find_next_page_url,
    is_poster_candidate,
    parse_website,
)
from campus_digest.delivery import MAX_CHUNK_BYTES, _post_wecom_text, deliver, split_utf8_chunks, valid_webhook
from campus_digest.report import (
    _extract_group_deadline_hint,
    _render_local_fallback,
    _render_structured_ai_digest,
    order_items,
    sanitize_plain_text,
)
from campus_digest.state import State, enqueue_slot, run_lock
from campus_digest.types import Item
from digest import _can_reuse_cached_detail, collect_websites, resolve_slot, run_with_slot_handoff


NOW = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)


class CollectionTests(unittest.TestCase):
    def test_innovation_rule_selects_notices_without_other_cards(self):
        config = json.loads(Path("sources.json").read_text(encoding="utf-8"))
        source = next(row for row in config["websites"] if row["id"] == "innovation")
        html = "".join(
            f'<article class="news-item"><div class="tags"><span class="el-tag--warning">{label}</span>'
            f'<span class="el-tag--primary">2026-12-05</span></div>'
            f'<a href="/content/news-detail?params={index}" class="title">{label}</a></article>'
            for index, label in enumerate(("竞赛资讯", "通知公告"))
        )
        items = parse_website(html.encode(), source, source["url"], NOW)
        self.assertEqual([item.title for item in items], ["通知公告"])

    def test_split_dates_and_keep_article_query(self):
        source = dict(id="test", url="https://example.org/list", row="li",
                      date=".when", title="h2", date_style="day_ym")
        data = b'<li><span class="when">05 2026.12</span><a href="/view?id=1#top"><h2>Notice</h2></a></li>'
        rows = parse_website(data, source, source["url"], NOW)
        self.assertEqual(rows[0].published_at, "2026-12-05")
        self.assertEqual(rows[0].url, "https://example.org/view?id=1")
        with self.assertRaises(ValueError):
            parse_website(b"<main>Login</main>", source, source["url"], NOW)

    def test_feed_keeps_edition_articles_and_separates_summary(self):
        source = dict(id="wx", feed_env="TEST_FEED")
        data = b"""<rss version="2.0"><channel><title>News</title>
        <item><guid>same-batch</guid><title>A</title><link>https://mp.weixin.qq.com/s?idx=1</link>
        <description>Abstract</description></item>
        <item><guid>same-batch</guid><title>B</title><link>https://mp.weixin.qq.com/s?idx=2</link></item>
        </channel></rss>"""
        with patch.dict("os.environ", {"TEST_FEED": "http://127.0.0.1/feed"}):
            with patch("campus_digest.collect.fetch_with_meta", return_value=(data, "http://127.0.0.1/feed", "application/xml")):
                rows, status, _ = collect_feed(source, NOW)
        self.assertEqual(len({item.url for item in rows}), 2)
        self.assertEqual(status, "ok")
        self.assertEqual(rows[0].excerpt, "Abstract")
        self.assertEqual(rows[0].body_text, "")
        self.assertIsNone(rows[0].published_at)

    def test_legal_empty_rss_feed_is_ok_not_failed(self):
        source = dict(id="wx-jwc", feed_env="TEST_EMPTY_FEED")
        empty_rss = b'<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel><title>JWC</title><link>http://127.0.0.1:8001/feed/1.rss</link><description>empty</description></channel></rss>'
        with patch.dict("os.environ", {"TEST_EMPTY_FEED": "http://127.0.0.1:8001/feed/1.rss"}):
            with patch("campus_digest.collect.fetch_with_meta", return_value=(empty_rss, "http://127.0.0.1:8001/feed/1.rss", "application/xml")):
                rows, status, _ = collect_feed(source, NOW)
        self.assertEqual(rows, [])
        self.assertEqual(status, "ok")

    def test_magic_bytes_rejects_html_error_page_as_image(self):
        self.assertIsNone(_detect_image_mime(b"<html><body>403 Forbidden</body></html>" * 500))
        self.assertEqual(_detect_image_mime(b"\xff\xd8\xff\xe0" + b"0" * 20), "image/jpeg")
        self.assertEqual(_detect_image_mime(b"\x89PNG\r\n\x1a\n" + b"0" * 20), "image/png")

    def test_clean_wechat_html_and_poster_detection(self):
        html = (
            '<section data-tools="135编辑器" style="color:red">'
            '<p>扫码报名讲座！</p>'
            '<img data-src="https://mmbiz.qpic.cn/mmbiz_png/poster1/640?wx_fmt=png" data-w="800"/>'
            '<img src="https://mmbiz.qpic.cn/mmbiz_svg/icon.svg" data-w="20"/>'
            '</section>'
        )
        text, imgs = clean_wechat_html(html)
        self.assertEqual(text, "扫码报名讲座！")
        self.assertEqual(imgs, ["https://mmbiz.qpic.cn/mmbiz_png/poster1/640?wx_fmt=png"])
        item = Item("wx-lecture", "https://mp.weixin.qq.com/s/abc", "励志讲坛预告", "2026-12-05", NOW.isoformat(),
                    body_text=text, images=imgs)
        self.assertTrue(is_poster_candidate(item, 150))

    def test_slot_resolution(self):
        self.assertEqual(resolve_slot("auto", datetime(2026, 12, 5, 12, 30)), "noon")
        self.assertEqual(resolve_slot("auto", datetime(2026, 12, 5, 20, 30)), "evening")
        self.assertEqual(resolve_slot("noon", datetime(2026, 12, 5, 20, 30)), "noon")


class DeliveryTests(unittest.TestCase):
    WEBHOOK = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test_key_123"

    def test_timeout_stays_uncertain_and_does_not_resend_on_retry(self):
        with tempfile.TemporaryDirectory() as folder:
            with State(Path(folder)) as state:
                item = Item("jwc", "https://example.org/a", "Notice", "2026-12-05", NOW.isoformat())
                state.save_digest("2026-12-05", "title", "preview", [item], queue=True)
                with patch("campus_digest.delivery.requests.Session.post", side_effect=requests.Timeout) as post:
                    self.assertEqual(deliver(state, "2026-12-05", self.WEBHOOK), "uncertain")
                    self.assertEqual(deliver(state, "2026-12-05", self.WEBHOOK), "uncertain")
                    post.assert_called_once()
                state.resolve("2026-12-05", "submitted")
                self.assertTrue(state.has_reported(item))

    def test_wecom_utf8_chunking_and_proxy_bypass_and_errcode(self):
        self.assertTrue(valid_webhook(self.WEBHOOK))
        self.assertFalse(valid_webhook("https://example.com/hook"))
        # 构造超过 2048 字节的中文长消息（含 URL）
        para = "1. 上海交通大学机动学院与人文学院重要教务选课通知\n   原文：https://jwc.sjtu.edu.cn/info/1222/130071.htm"
        long_text = "\n\n".join([para] * 30)
        chunks = split_utf8_chunks(long_text, MAX_CHUNK_BYTES)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk.encode("utf-8")), MAX_CHUNK_BYTES)
            self.assertNotIn("https://jwc.sjtu.edu.cn/info/1222/13007\n", chunk)

        class FakeResp:
            status_code = 200
            def raise_for_status(self): pass
            def json(self): return {"errcode": 0, "errmsg": "ok"}

        with tempfile.TemporaryDirectory() as folder:
            with State(Path(folder)) as state:
                state.save_digest("2026-12-06-noon", "title", long_text, [], queue=True)
                with patch("campus_digest.delivery.sleep"):
                    with patch("campus_digest.delivery.requests.Session.post", return_value=FakeResp()) as post:
                        self.assertEqual(deliver(state, "2026-12-06-noon", self.WEBHOOK), "submitted")
                        self.assertEqual(post.call_count, len(chunks))
                        _, kwargs = post.call_args
                        self.assertEqual(kwargs["json"]["msgtype"], "text")
                        self.assertEqual(kwargs["proxies"], {"http": None, "https": None})

    def test_sanitize_plain_text_strips_markdown_and_keeps_paren_urls(self):
        raw = "## 【🎓 教务】\n> 引用\n---\n![图](https://a.com/1.png)\n- **选课通知**：[点击查看](https://jwc.sjtu.edu.cn/a(1))"
        cleaned = sanitize_plain_text(raw)
        self.assertNotIn("**", cleaned)
        self.assertNotIn("##", cleaned)
        self.assertNotIn("---", cleaned)
        self.assertNotIn("> ", cleaned)
        self.assertIn("https://jwc.sjtu.edu.cn/a(1)", cleaned)

    def test_long_line_with_url_never_splits_url_and_fits_1900_bytes(self):
        url = "https://jwc.sjtu.edu.cn/content.jsp?urltype=news.NewsContentUrl&wbtreeid=1222&wbnewsid=130071"
        line = ("A" * 1880) + " " + url
        chunks = split_utf8_chunks(line, MAX_CHUNK_BYTES)
        self.assertGreaterEqual(len(chunks), 2)
        self.assertTrue(any(url in c for c in chunks))
        for c in chunks:
            self.assertLessEqual(len(c.encode("utf-8")), MAX_CHUNK_BYTES)

    def test_chunk2_429_retry_does_not_resend_chunk1(self):
        para = "1. 上海交通大学重要教务通知\n   原文：https://jwc.sjtu.edu.cn/info/1222/130071.htm"
        long_text = "\n\n".join([para] * 25)
        expected_chunks = split_utf8_chunks(long_text, MAX_CHUNK_BYTES)
        self.assertGreaterEqual(len(expected_chunks), 2)

        class Resp200:
            status_code = 200
            def json(self): return {"errcode": 0, "errmsg": "ok"}

        class Resp429:
            status_code = 429
            def json(self): return {"errcode": 45009, "errmsg": "rate limit"}

        sent_payloads = []
        responses = [Resp200(), Resp429()] + [Resp200()] * len(expected_chunks)

        def fake_post(session_self, url, **kwargs):
            self.assertFalse(session_self.trust_env)
            sent_payloads.append(kwargs["json"]["text"]["content"])
            return responses.pop(0)

        with tempfile.TemporaryDirectory() as folder:
            with State(Path(folder)) as state:
                state.save_digest("2026-12-06-retry", "title", long_text, [], queue=True)
                with patch("campus_digest.delivery.sleep"):
                    with patch("campus_digest.delivery.requests.Session.post", autospec=True, side_effect=fake_post):
                        # 第 1 次：第 1 段成功，第 2 段 429 失败 -> 状态 pending
                        self.assertEqual(deliver(state, "2026-12-06-retry", self.WEBHOOK), "pending")
                        self.assertEqual(len(sent_payloads), 2)
                        # 第 2 次重试：绝不重发第 1 段，直接从第 2 段继续
                        self.assertEqual(deliver(state, "2026-12-06-retry", self.WEBHOOK), "submitted")
                        self.assertEqual(sent_payloads.count(expected_chunks[0]), 1)
                        self.assertEqual(sent_payloads[-1], expected_chunks[-1])

    def test_errcode_rejects_bool_false_and_float_zero(self):
        class BadResp:
            status_code = 200
            def __init__(self, val): self.val = val
            def json(self): return {"errcode": self.val, "errmsg": "weird"}

        for bad_val in (False, 0.0, "0"):
            with patch("campus_digest.delivery.requests.Session.post", return_value=BadResp(bad_val)):
                ok, _ = _post_wecom_text(self.WEBHOOK, "hello")
                self.assertFalse(ok)

    def test_revert_change_10_to_11_to_10_is_re_reported(self):
        with tempfile.TemporaryDirectory() as folder:
            with State(Path(folder)) as state:
                v1 = Item("jwc", "https://jwc.sjtu.edu.cn/1", "选课通知", "2026-12-05", NOW.isoformat(), body_text="截止10日")
                v2 = Item("jwc", "https://jwc.sjtu.edu.cn/1", "选课通知", "2026-12-05", NOW.isoformat(), body_text="截止11日")
                state.save_digest("d1", "t1", "m1", [v1], queue=True)
                state.update_delivery("d1", "submitted", "ok")
                self.assertTrue(state.has_reported(v1))
                # 改成 11 日并已报
                state.save_digest("d2", "t2", "m2", [v2], queue=True)
                state.update_delivery("d2", "submitted", "ok")
                self.assertTrue(state.has_reported(v2))
                # 撤回为 10 日：应被识别为未报（变更），绝不静默消失
                self.assertFalse(state.has_reported(v1))
                self.assertTrue(state.has_reported(v1, any_version=True))

    def test_61_candidates_gemini_outputs_1_only_accounts_1(self):
        # 非受保护普通活动：模型静默遗漏 59 条时，只记账实际刊发的 1 条
        sources = {"act": {"id": "act", "name": "学联", "category": "机会与活动"}}
        group_map = {
            i: [Item("act", f"https://example.org/{i}", f"社团招新{i}", "2026-12-05", NOW.isoformat())]
            for i in range(1, 61)
        }
        parsed = {
            "highlights": [],
            "academic": [],
            "activities": [{"item_ids": [1], "title": "社团招新1", "summary": "要点1"}],
            "humanities": [],
            "dropped_ids": [],
        }
        text, included, _ = _render_structured_ai_digest(parsed, group_map, sources, [], [], False)
        self.assertEqual([item.url for item in included], ["https://example.org/1"])
        self.assertIn("https://example.org/1", text)

    def test_protected_items_cannot_be_dropped_by_model_and_empty_json_fails(self):
        sources = {
            "jwc": {"id": "jwc", "name": "教务处", "category": "教务和馆务"},
            "act": {"id": "act", "name": "学联", "category": "机会与活动"},
        }
        group_map = {
            1: [Item("jwc", "https://jwc.sjtu.edu.cn/1", "缓考通知1", "2026-12-05", NOW.isoformat())],
            # P0-2 反例：普通活动来源 + 泛标题“情况说明” + 正文含“补考”
            2: [Item("act", "https://example.org/makeup", "情况说明", "2026-12-05", NOW.isoformat(),
                     body_text="该课程统一安排补考，请于本周五前提交申请材料。")],
        }
        parsed = {
            "highlights": [], "academic": [], "activities": [], "humanities": [],
            "dropped_ids": [1, 2],
        }
        text, included, _ = _render_structured_ai_digest(parsed, group_map, sources, [], [], False)
        self.assertEqual(len(included), 2)
        self.assertIn("https://jwc.sjtu.edu.cn/1", text)
        self.assertIn("https://example.org/makeup", text)
        with self.assertRaises(ValueError):
            _render_structured_ai_digest({}, group_map, sources, [], [], False)

    def test_p03_three_distinct_items_chunk3_pending_not_excluded_from_next_slot(self):
        # P0-3 反例：A、B、C 三条不同通知分属第 1、2、3 段；A 成功、B 超时、C 未发 -> C 绝不被下一班排除
        item_a = Item("jwc", "https://jwc.sjtu.edu.cn/a", "通知A", "2026-12-05", NOW.isoformat())
        item_b = Item("jwc", "https://jwc.sjtu.edu.cn/b", "通知B", "2026-12-05", NOW.isoformat())
        item_c = Item("jwc", "https://jwc.sjtu.edu.cn/c", "通知C", "2026-12-05", NOW.isoformat())
        block_a = ("甲" * 520) + "\n原文：https://jwc.sjtu.edu.cn/a"
        block_b = ("乙" * 520) + "\n原文：https://jwc.sjtu.edu.cn/b"
        block_c = ("丙" * 520) + "\n原文：https://jwc.sjtu.edu.cn/c"
        full_text = f"{block_a}\n\n{block_b}\n\n{block_c}"
        chunks = split_utf8_chunks(full_text, MAX_CHUNK_BYTES)
        self.assertEqual(len(chunks), 3)

        class Resp200:
            status_code = 200
            def json(self): return {"errcode": 0, "errmsg": "ok"}

        call_no = {"n": 0}
        sent_idx = []

        def fake_post(session_self, url, **kwargs):
            call_no["n"] += 1
            sent_idx.append(chunks.index(kwargs["json"]["text"]["content"]))
            if call_no["n"] == 2:
                raise requests.Timeout("chunk 2 timeout")
            return Resp200()

        with tempfile.TemporaryDirectory() as folder:
            with State(Path(folder)) as state:
                state.save_digest("d-abc", "title", full_text, [item_a, item_b, item_c], queue=True)
                with patch("campus_digest.delivery.sleep"):
                    with patch("campus_digest.delivery.requests.Session.post", autospec=True, side_effect=fake_post):
                        self.assertEqual(deliver(state, "d-abc", self.WEBHOOK), "uncertain")
                        # A(submitted) / B(uncertain) 已防重，C(pending 从未发出) 必须为 False！
                        self.assertTrue(state.has_reported(item_a))
                        self.assertTrue(state.has_reported(item_b))
                        self.assertFalse(state.has_reported(item_c))
                        # 人工确认 B 后，仅 B 变 submitted，C 仍 pending，续发只发第 3 段
                        state.resolve("d-abc", "submitted")
                        self.assertEqual(deliver(state, "d-abc", self.WEBHOOK), "submitted")
                        self.assertEqual(sent_idx, [0, 1, 2])
                        self.assertTrue(state.has_reported(item_c))

    def test_p04_race_noon_releases_lock_after_evening_enqueues_evening_runs_once(self):
        # P0-4 反例：午班持锁且已查空队列，此时晚班入队并争锁；午班释放锁后晚班自动接手且恰好执行一次
        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            evening_runs = []
            evening_started = threading.Event()

            def evening_worker():
                evening_started.set()
                run_with_slot_handoff(
                    d, "2026-12-06-evening", "evening", NOW,
                    lambda: (evening_runs.append("evening"), 0)[1],
                    is_once=True, retry_interval=0.05, max_wait=3.0,
                )

            with run_lock(d) as acquired:
                self.assertTrue(acquired)
                t = threading.Thread(target=evening_worker)
                t.start()
                evening_started.wait(timeout=1.0)
                threading.Event().wait(0.15)  # 晚班此时正因锁忙重试等待
            # 午班释放锁，晚班应立即接手执行一次
            t.join(timeout=3.0)
            self.assertEqual(evening_runs, ["evening"])

    def test_p05_cache_invalidation_on_title_edit_and_pagination(self):
        # P0-5a：同 URL 列表标题更正时，不复用旧缓存
        old_item = Item("jwc", "https://jwc.sjtu.edu.cn/1", "缓考，截止10日", "2026-12-05", NOW.isoformat(), body_text="截止10日")
        new_row = Item("jwc", "https://jwc.sjtu.edu.cn/1", "缓考更正", "2026-12-05", NOW.isoformat())
        self.assertFalse(_can_reuse_cached_detail(new_row, old_item, NOW))

        # P0-5b：列表分页抓取第二页公告
        page1 = '<ul><li><span class="d">2026-12-05</span><a href="/a1"><h2>N1</h2></a></li></ul><a href="/list?p=2">下一页</a>'.encode("utf-8")
        page2 = '<ul><li><span class="d">2026-12-04</span><a href="/a2"><h2>N2</h2></a></li></ul>'.encode("utf-8")
        source = {"id": "jwc", "name": "教务处", "url": "https://jwc.sjtu.edu.cn/list", "category": "教务和馆务",
                  "row": "li", "title": "h2", "date": ".d", "detail": "body", "paginate": True}
        self.assertEqual(find_next_page_url(page1, source["url"], source), "https://jwc.sjtu.edu.cn/list?p=2")
        fake_pages = {
            "https://jwc.sjtu.edu.cn/list": (page1, "https://jwc.sjtu.edu.cn/list"),
            "https://jwc.sjtu.edu.cn/list?p=2": (page2, "https://jwc.sjtu.edu.cn/list?p=2"),
        }
        with tempfile.TemporaryDirectory() as folder:
            with State(Path(folder)) as state:
                cfg = {"initial_lookback_days": 30, "overlap_hours": 48, "websites": [source]}
                with patch("digest.fetch", side_effect=lambda u: fake_pages[u]):
                    with patch("digest.read_detail", side_effect=lambda item, src: Item(**{**item.__dict__, "body_text": "正文", "detail_status": "已取正文"})):
                        collect_websites(state, cfg, NOW)
                urls = {it.url for it in state.items()}
                self.assertIn("https://jwc.sjtu.edu.cn/a2", urls)

    def test_p06_deadline_beats_event_time_and_poster_pending_retries_on_gemini(self):
        # P0-6a：活动时间 14:00 不能盖过 PDF 附件中的申请截止 17:00
        item = Item(
            "jwc", "https://jwc.sjtu.edu.cn/ev", "学术活动", "2026-12-05", NOW.isoformat(),
            body_text="讲座时间：12月6日 14:00，欢迎参加。",
            attachments=[{"url": "https://jwc.sjtu.edu.cn/a.pdf", "name": "细则.pdf", "text": "申请截止 12月5日 17:00。"}],
        )
        hint = _extract_group_deadline_hint([item])
        self.assertTrue(hint.startswith("附件《细则.pdf》申请截止 12月5日 17:00"))

        # P0-6b：纯图降级记账后进入 poster_pending，Gemini 恢复时重新入选补识
        poster = Item("shss", "https://shss.sjtu.edu.cn/1", "人文讲座", "2026-12-05", NOW.isoformat(),
                      body_text="", images=["https://shss.sjtu.edu.cn/p.jpg"])
        cfg = {
            "initial_lookback_days": 30,
            "websites": [{"id": "shss", "name": "人文", "category": "人文学院专属"}],
            "wechat": [],
        }
        with tempfile.TemporaryDirectory() as folder:
            with State(Path(folder)) as state:
                state.record("shss", NOW, "ok", "ok", [poster])
                state.save_digest("d1", "t", "m", [poster], queue=True)
                state.update_delivery("d1", "submitted", "ok")
                state.mark_poster_pending([poster], NOW)
                # 本地降级不重复刷屏
                self.assertEqual(order_items(state, cfg, NOW, include_poster_retry=False), [])
                # Gemini 恢复后自动重新入选补识图
                retry_groups = order_items(state, cfg, NOW, include_poster_retry=True)
                self.assertEqual(len(retry_groups), 1)

    def test_p1_sogou_url_and_shuiyuan_exact_meta_and_ultralong_url_isolation(self):
        # P1-1：12 条水源降级仅展示 8 条 -> meta_seen 仅记 8 条；搜狗保留链接
        sy = [{"id": i, "title": f"热帖{i}", "url": f"https://shuiyuan.sjtu.edu.cn/t/topic/{i}", "like_count": 10, "posts_count": 5} for i in range(1, 13)]
        sg = [{"account": "交大某号", "title": "讲座报名", "url": "https://weixin.sogou.com/link?url=abc"}]
        lines, _, meta, _ = _render_local_fallback([], {}, sy, sg)
        self.assertEqual(len(meta["shuiyuan"]), 8)
        self.assertIn("https://weixin.sogou.com/link?url=abc", "\n".join(lines))

        # P1-4：单条超长 URL 被隔离省略，不阻断同单正常教务通知
        huge_url = "https://example.org/" + ("x" * 2100)
        text = f"1. 异常长链\n   原文：{huge_url}\n\n2. 正常选课通知\n   原文：https://jwc.sjtu.edu.cn/1"
        chunks = split_utf8_chunks(text, MAX_CHUNK_BYTES)
        joined = "\n".join(chunks)
        self.assertIn("链接超长已省略", joined)
        self.assertIn("https://jwc.sjtu.edu.cn/1", joined)
        for c in chunks:
            self.assertLessEqual(len(c.encode("utf-8")), MAX_CHUNK_BYTES)

    def test_p1_wechat_health_recent_days_only_and_ignores_manual_import(self):
        # P1-2：6天前跑过一次 + 今天空，不误报；连续2天自动0新增且混入手动导入，仍正确触发告警
        with tempfile.TemporaryDirectory() as folder:
            with State(Path(folder)) as state:
                state.record("wx-jwc", NOW - timedelta(days=6), "ok", "ok", [], auto_urls=set())
                state.record("wx-jwc", NOW, "ok", "ok", [], auto_urls=set())
                self.assertIsNone(state.wechat_health_issue(["wx-jwc"], NOW, alert_days=2))
                # 昨天也跑了自动采集且 0 新增，即使手动导入一条文章也不能掩盖告警
                manual_item = Item("wx-jwc", "https://mp.weixin.qq.com/s/m1", "手动", "2026-12-05", NOW.isoformat(), excerpt="仅摘要", detail_status="正文未核实")
                state.record("wx-jwc", NOW - timedelta(days=1), "ok", "ok", [manual_item], auto_urls=set())
                issue = state.wechat_health_issue(["wx-jwc"], NOW, alert_days=2)
                self.assertIsNotNone(issue)
                self.assertIn("自动新增均为 0", issue)

    def test_attachment_transient_failure_does_not_create_false_update(self):
        with tempfile.TemporaryDirectory() as folder:
            with State(Path(folder)) as state:
                att_ok = [{"url": "https://jwc.sjtu.edu.cn/a.pdf", "name": "指南.pdf", "status": "已提取部分文字", "text": "报名截止12月10日17:00"}]
                att_fail = [{"url": "https://jwc.sjtu.edu.cn/a.pdf", "name": "指南.pdf", "status": "附件待核实", "text": ""}]
                item1 = Item("jwc", "https://jwc.sjtu.edu.cn/p1", "奖学金", "2026-12-05", NOW.isoformat(), body_text="详见附件", attachments=att_ok)
                state.record("jwc", NOW, "ok", "ok", [item1])
                state.save_digest("d-att", "t", "m", [item1], queue=True)
                state.update_delivery("d-att", "submitted", "ok")
                # 本地简版应能抽出 PDF 附件里的 17:00 截止信息
                self.assertIn("17:00", _extract_group_deadline_hint([item1]))
                # 下一轮附件偶发失败：保留缓存附件文本，不制造虚假更新
                item2 = Item("jwc", "https://jwc.sjtu.edu.cn/p1", "奖学金", "2026-12-05", NOW.isoformat(), body_text="详见附件", attachments=att_fail)
                state.record("jwc", NOW, "ok", "ok", [item2])
                stored = state.get_cached_item("jwc", "https://jwc.sjtu.edu.cn/p1")
                self.assertTrue(state.has_reported(stored))

    def test_title_only_article_cannot_be_permanently_dropped_and_enclosure_kept(self):
        # P0 回归：无正文无图的标题级文章，模型丢进 dropped_ids 后不记账，留待 WeRSS 补齐正文后复评
        sources = {"wx-act": {"id": "wx-act", "name": "学联", "category": "机会与活动"}}
        group_map = {
            1: [Item("wx-act", "https://mp.weixin.qq.com/s/titleonly", "活动预告", "2026-12-07", NOW.isoformat(), body_text="", images=[])],
            2: [Item("wx-act", "https://mp.weixin.qq.com/s/fullnews", "常规回顾", "2026-12-07", NOW.isoformat(), body_text="这是一篇已经结束的完整回顾正文。" * 10, images=[])],
        }
        parsed = {
            "highlights": [], "academic": [], "activities": [], "humanities": [],
            "dropped_ids": [1, 2],
        }
        _, included, _ = _render_structured_ai_digest(parsed, group_map, sources, [], [], False)
        self.assertEqual([it.url for it in included], ["https://mp.weixin.qq.com/s/fullnews"])

        # RSS <enclosure> 封面图提取测试
        rss_with_enc = (
            b'<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel><title>T</title>'
            b'<item><title>Cover</title><link>https://mp.weixin.qq.com/s/c1</link>'
            b'<enclosure url="https://mmbiz.qpic.cn/cover.jpg" type="image/jpeg" length="12345"/></item></channel></rss>'
        )
        with patch.dict("os.environ", {"TEST_ENC_FEED": "http://127.0.0.1:8001/feed/1.rss"}):
            with patch("campus_digest.collect.fetch_with_meta", return_value=(rss_with_enc, "http://127.0.0.1:8001/feed/1.rss", "application/xml")):
                rows, status, _ = collect_feed({"id": "wx-act", "feed_env": "TEST_ENC_FEED"}, NOW)
        self.assertEqual(status, "ok")
        self.assertEqual(rows[0].images, ["https://mmbiz.qpic.cn/cover.jpg"])

    def test_wechat_health_alert_on_all_failed(self):
        with tempfile.TemporaryDirectory() as folder:
            with State(Path(folder)) as state:
                state.record("wx-jwc", NOW, "failed", "HTTP 502", [])
                issue = state.wechat_health_issue(["wx-jwc"], NOW, alert_days=2)
                self.assertIsNotNone(issue)
                self.assertIn("全部抓取失败", issue)


if __name__ == "__main__":
    unittest.main()
