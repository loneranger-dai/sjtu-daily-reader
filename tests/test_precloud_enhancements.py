from dataclasses import replace
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import requests

import digest
from campus_digest import collect, delivery, report
from campus_digest.state import State
from campus_digest.types import Item


NOW = datetime(2026, 12, 13, 20, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
WEBHOOK = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=offline_test_key"
ROOT = Path(__file__).resolve().parents[1]


class PreCloudEnhancementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.enterContext(State(self.root))

    def test_poster_pending_caps_attempts_ttl_and_unified_300_body_threshold(self):
        poster = Item(
            "wx-inn", "https://mp.weixin.qq.com/s/cover1", "AI训练营报名",
            "2026-12-13", NOW.isoformat(), body_text="", images=["https://mmbiz.qpic.cn/c.jpg"],
        )
        cfg = {
            "initial_lookback_days": 2,
            "poster_pending_max_attempts": 3,
            "poster_pending_ttl_days": 5,
            "websites": [],
            "wechat": [{"id": "wx-inn", "name": "学创", "category": "机会与活动"}],
        }
        self.state.record("wx-inn", NOW, "ok", "ok", [poster])
        self.state.save_digest("d1", "t", poster.url, [poster], queue=True)
        self.state.update_delivery("d1", "submitted", "ok", submitted_at=NOW)
        self.state.mark_poster_pending([poster], NOW)

        # 4 天仍在 TTL 内，超过 5 天自动冷却退出重试池
        self.assertTrue(self.state.is_poster_pending(poster, now=NOW + timedelta(days=4), max_attempts=3, ttl_days=5))
        self.assertFalse(self.state.is_poster_pending(poster, now=NOW + timedelta(days=5, seconds=1), max_attempts=3, ttl_days=5))

        # 累计 3 次空识图后自动停止重选
        for _ in range(2):
            self.state.record_poster_attempts([poster], NOW)
            self.assertEqual(len(report.order_items(self.state, cfg, NOW, include_poster_retry=True)), 1)
        self.state.record_poster_attempts([poster], NOW)
        self.assertFalse(self.state.is_poster_pending(poster, now=NOW, max_attempts=3, ttl_days=5))
        self.assertEqual(report.order_items(self.state, cfg, NOW, include_poster_retry=True), [])

        # P2-01: 标题含“报名”且正文恰好 220 字仍属海报候选，不被 record() 误清；达到 300 字后才清除
        poster2 = replace(poster, url="https://mp.weixin.qq.com/s/cover2", body_text="报" * 220)
        self.state.record("wx-inn", NOW, "ok", "ok", [poster2])
        self.state.mark_poster_pending([poster2], NOW)
        self.state.record("wx-inn", NOW, "ok", "ok", [poster2])
        self.assertTrue(self.state.is_poster_pending(poster2, now=NOW))
        full_body = replace(poster2, body_text="正" * 300)
        self.state.record("wx-inn", NOW, "ok", "ok", [full_body])
        self.assertEqual(
            self.state.db.execute("SELECT COUNT(*) FROM poster_pending WHERE url=?", (poster2.url,)).fetchone()[0],
            0,
        )

    def test_pending_registration_cover_uses_same_rule_for_retry_and_image_upload(self):
        item = Item("act", "https://example.org/reg", "AI训练营报名", "2026-12-13",
                    NOW.isoformat(), body_text="正" * 220, images=["https://example.org/a.png"])
        cfg = {"websites": [{"id": "act", "name": "学联", "category": "机会与活动"}],
               "wechat": [], "initial_lookback_days": 2, "poster_text_threshold": 150}
        self.state.record("act", NOW, "ok", "", [item])
        self.state.save_digest("prev", "t", item.url, [item], True, poster_pending=[item])
        self.state.update_delivery("prev", "submitted", "ok", submitted_at=NOW)
        self.state.record("act", NOW, "ok", "", [item])
        self.assertTrue(collect.is_poster_candidate(item))
        self.assertTrue(collect.is_poster_candidate(replace(item, body_text="正 " * 299)))
        self.assertFalse(collect.is_poster_candidate(replace(item, body_text="正" * 300)))
        attempted = []
        image = ("image/png", b"mock")
        with patch.dict(os.environ, LLM_PROVIDER="openai_compat", OPENAI_API_KEY="offline"), \
                patch.object(report, "download_poster_images", return_value=[image]) as download, \
                patch.object(report, "_prepare_openai_image", return_value=image), \
                patch.object(report, "_call_openai_compat_digest", return_value={
                    "academic": [], "activities": [], "humanities": [], "highlights": [],
                    "dropped_ids": [1], "poster_reads": [],
                }) as model:
            report.render(self.state, cfg, NOW, use_model=True, slot="noon", ocr_attempted_out=attempted)
        download.assert_called_once()
        self.assertIn("image_url", [part["type"] for part in model.call_args.args[4]])
        self.assertEqual([x.url for x in attempted], [item.url])
        self.state.record_poster_attempts(attempted, NOW)
        self.assertEqual(self.state.db.execute("SELECT attempts FROM poster_pending").fetchone()[0], 1)
        self.state.record("act", NOW, "ok", "", [replace(item, body_text="正" * 300)])
        self.assertFalse(self.state.is_poster_pending(item))

    def test_poster_pending_migration_adds_attempts_and_status_cleanly(self):
        self.state.db.execute("DROP TABLE poster_pending")
        self.state.db.execute(
            "CREATE TABLE poster_pending (source_id TEXT NOT NULL, url TEXT NOT NULL, version TEXT NOT NULL, marked_at TEXT NOT NULL, PRIMARY KEY (source_id, url))"
        )
        self.state.db.commit()
        with State(self.root) as reopened:
            cols = {r["name"] for r in reopened.db.execute("PRAGMA table_info(poster_pending)")}
            self.assertTrue({"attempts", "last_tried_at", "status"}.issubset(cols))

    def test_p101_valid_ocr_dropped_by_model_does_not_burn_attempts_or_loop_empty_digest(self):
        self._run_ocr_retry(explicit_drop=True)

    def test_omitted_ocr_is_retryable_until_explicitly_dropped(self):
        self._run_ocr_retry(explicit_drop=False)

    def _run_ocr_retry(self, *, explicit_drop):
        poster = Item(
            "shss", "https://shss.sjtu.edu.cn/award-pub", "获奖公示",
            "2026-12-13", NOW.isoformat(), body_text="", images=["https://example.org/p.png"],
        )
        cfg = {
            "publish_enabled": True,
            "initial_lookback_days": 2,
            "poster_pending_max_attempts": 3,
            "poster_pending_ttl_days": 5,
            "websites": [{"id": "shss", "name": "人文学院", "category": "人文学院专属"}],
            "wechat": [],
            "shuiyuan_url": "https://shuiyuan.sjtu.edu.cn/top?period=daily",
            "sogou_enabled": False,
        }
        self.state.record("shss", NOW, "ok", "ok", [poster])
        self.state.save_digest("prev", "t", poster.url, [poster], queue=True)
        self.state.update_delivery("prev", "submitted", "ok", submitted_at=NOW)
        self.state.mark_poster_pending([poster], NOW)

        args = SimpleNamespace(once=True, report_only=False, dry_run=False, force=False)
        model_payload = {
            "highlights": [], "academic": [], "activities": [], "humanities": [],
            "dropped_ids": [1],
            "poster_reads": [{"poster_id": 1, "details": "12月15日17:00完成报名"}],
            "deadlines": [],
        }
        def response(dropped):
            body = {**model_payload, "dropped_ids": [1] if dropped else []}
            result = Mock(status_code=200, text="")
            result.json.return_value = {
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(body)}}],
            }
            return result

        with patch.dict(os.environ, {"LLM_PROVIDER": "openai_compat", "OPENAI_API_KEY": "offline", "WECOM_WEBHOOK": WEBHOOK}, clear=False), \
                patch.object(digest, "ROOT", self.root), \
                patch.object(digest, "collect_websites"), \
                patch.object(digest, "collect_wechat", return_value=[]), \
                patch.object(digest, "collect_shuiyuan", return_value=([], "ok", "")), \
                patch.object(digest, "_wait_for_werss_sync_if_running"), \
                patch.object(report, "download_poster_images", return_value=[("image/png", b"img")]), \
                patch.object(report, "_prepare_openai_image", return_value=("image/png", b"img")), \
                patch.object(report.requests, "Session") as sess_cls, \
                patch.object(digest, "attempt") as send_mock:
            post = sess_cls.return_value.__enter__.return_value.post
            post.side_effect = [response(explicit_drop), response(True)]
            rc1 = digest.run_slot(args, cfg, NOW, self.state, "noon", "2026-12-13-noon")
            first = self.state.db.execute("SELECT attempts, status FROM poster_pending").fetchone()
            self.assertEqual(tuple(first), (0, "dismissed" if explicit_drop else "pending"))
            rc2 = digest.run_slot(args, cfg, NOW + timedelta(hours=8), self.state, "evening", "2026-12-13-evening")

        self.assertEqual((rc1, rc2), (0, 0))
        send_mock.assert_not_called()
        row = self.state.db.execute(
            "SELECT attempts, status FROM poster_pending WHERE url=?", (poster.url,)
        ).fetchone()
        # 有效 OCR 事实被模型丢弃：不消耗失败 attempts，独立记为 dismissed，第二班不再重复调用模型
        self.assertEqual((row["attempts"], row["status"]), (0, "dismissed"))
        self.assertEqual(post.call_count, 1 if explicit_drop else 2)
        self.assertEqual(self.state.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 1)

    def test_shss_objection_and_review_notices_survive_explicit_model_drop(self):
        source = {"id": "shss", "name": "人文学院", "category": "人文学院专属"}
        cfg = {"websites": [source], "wechat": [], "initial_lookback_days": 2}
        first = Item("shss", "https://example.org/1", "获奖名单公示及异议受理通知",
                     "2026-12-13", NOW.isoformat(), body_text="请联系学院。")
        second = replace(first, url="https://example.org/2", title="获奖名单公示",
                         body_text="如需复核，请于12月18日前提交材料。")
        third = replace(first, url="https://example.org/3", title="优秀学生获奖名单公示",
                        attachments=[{"name": "申诉受理说明.pdf", "text": ""}])
        plain = replace(first, url="https://example.org/4", title="获奖公示", body_text="现公布评审结果。")
        items = [first, second, third, plain]
        self.state.record("shss", NOW, "ok", "", items)
        groups = report.order_items(self.state, cfg, NOW)
        group_map = {idx: rows for idx, (rows, _) in enumerate(groups, 1)}
        model = {"academic": [], "activities": [], "humanities": [], "highlights": [],
                 "dropped_ids": list(group_map), "poster_reads": []}
        published = []
        body, _, _ = report._render_structured_ai_digest(
            model, group_map, {"shss": source}, [], [], False, now=NOW, published_items_out=published
        )
        self.assertEqual({x.url for x in published}, {x.url for x in items[:3]})
        for item in items[:3]:
            self.assertIn(item.url, body)
        self.assertNotIn(plain.url, body)

    def test_p102_cover_party_not_resurrected_and_formal_objection_notice_kept(self):
        sources = {
            "act": {"id": "act", "name": "学联", "category": "机会与活动"},
            "jwc": {"id": "jwc", "name": "教务处", "category": "教务和馆务"},
        }
        bio = Item(
            "act", "https://example.org/bio", "三好学生标兵 | 庄钟淇：“做一枚有温度的催化剂”",
            "2026-12-12", NOW.isoformat(), body_text="曾获国家奖学金、学业成绩专业第一，现分享成长经历。",
        )
        congrats = Item(
            "act", "https://example.org/congrats", "祝贺！计算机学子赵皓东荣获上海交通大学“三好学生标兵”",
            "2026-12-12", NOW.isoformat(), body_text="经过百人评审团现场投票，荣获三好学生标兵称号。",
        )
        party_with_cover = Item(
            "act", "https://example.org/dumpling", "冬至有约，饺好运到｜致远学院邀你赴一场暖冬之约",
            "2026-12-12", NOW.isoformat(),
            body_text="活动时间：12月20日18:00，欢迎致远同学扫码报名包饺子。",
            images=["https://example.org/cover.jpg"],
        )
        objection_notice = Item(
            "jwc", "https://jwc.sjtu.edu.cn/objection", "2026年度优秀学生获奖名单异议受理通知",
            "2026-12-13", NOW.isoformat(),
            body_text="公示期间如有异议，请于12月18日17:00前向教务处提交书面异议材料。",
        )
        self.assertTrue(report._is_pure_recap(bio.title, bio, sources["act"]))
        self.assertTrue(report._is_pure_recap(congrats.title, congrats, sources["act"]))
        self.assertFalse(report._is_pure_recap(objection_notice.title, objection_notice, sources["jwc"]))
        self.assertTrue(report._is_protected_group([objection_notice], sources))

        # 教务处异议受理通知不得在 order_items 阶段被提前误杀
        cfg = {"initial_lookback_days": 5, "websites": [sources["jwc"], sources["act"]], "wechat": []}
        self.state.record("jwc", NOW, "ok", "ok", [objection_notice])
        ordered_urls = [it.url for rows, _ in report.order_items(self.state, cfg, NOW) for it in rows]
        self.assertIn(objection_notice.url, ordered_urls)

        # 带封面的他院冬至聚会即使图片下载失败、挂着“海报细节待补识”，被模型放进 dropped_ids 后也绝不强行复活
        model_payload = {
            "highlights": [], "academic": [], "activities": [], "humanities": [],
            "dropped_ids": [1, 2], "poster_reads": [], "deadlines": [],
        }
        fake_resp = Mock(status_code=200, text="")
        fake_resp.json.return_value = {
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(model_payload)}}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 20},
        }
        with patch.dict(os.environ, {"LLM_PROVIDER": "openai_compat", "OPENAI_API_KEY": "offline"}, clear=False), \
                patch.object(report, "monotonic", return_value=0.0), \
                patch.object(report, "download_poster_images", return_value=[]), \
                patch.object(report.requests, "Session") as sess_cls:
            sess_cls.return_value.__enter__.return_value.post.return_value = fake_resp
            text, included, _, _, pending, _ = report.build_gemini_digest(
                [([party_with_cover], False), ([objection_notice], False)], cfg, NOW, "evening", [], [], deadline=900.0,
            )
        self.assertNotIn(party_with_cover.url, text)
        self.assertIn(objection_notice.url, text)
        self.assertEqual(pending, [])

    def test_p103_and_p202_ics_retry_on_quiet_slot_blocks_test_and_recomputes_timeout(self):
        self.state.upsert_deadlines([
            {
                "deadline_key": "ddl:v2:test1",
                "title": "训练营报名截止",
                "due_date": "2026-12-15",
                "due_display": "12/15 12:00",
                "url": "https://mp.weixin.qq.com/s/test1",
                "source_name": "仁闻",
            }
        ], NOW)
        up_resp = Mock(status_code=200)
        up_resp.json.return_value = {"errcode": 0, "errmsg": "ok", "media_id": "MEDIA_123"}
        send_resp = Mock(status_code=200)
        send_resp.json.return_value = {"errcode": 0, "errmsg": "ok"}

        # 反例 B: 测试单 --retry-delivery / --resolve-delivery 绝不误发生产日历
        self.state.save_digest("test-2026-12-13", "测试", "hello", [], queue=True)
        self.state.update_delivery("test-2026-12-13", "uncertain", "timeout")
        cfg_off = {"publish_enabled": False, "push_ics_file": True, "websites": [], "wechat": [], "initial_lookback_days": 2}
        with patch.dict(os.environ, {"WECOM_WEBHOOK": WEBHOOK}, clear=False), \
                patch.object(digest, "ROOT", self.root), \
                patch.object(digest, "deliver_ics_file") as push_ics, \
                patch("campus_digest.delivery._post_wecom_text", return_value=(True, "ok")):
            with patch.object(sys, "argv", ["digest.py", "--resolve-delivery", "submitted", "--date", "test-2026-12-13"]):
                digest.run(digest.parse_args(), {**cfg_off, "publish_enabled": True}, NOW, self.state)
            self.state.save_digest("test-2026-12-14", "测试2", "hello", [], queue=True)
            with patch.object(sys, "argv", ["digest.py", "--retry-delivery", "--date", "test-2026-12-14"]):
                digest.run(digest.parse_args(), cfg_off, NOW, self.state)
            push_ics.assert_not_called()

        # 反例 A: 上一班日历上传失败后，下一班无新增正式班次自动重试推送
        args = SimpleNamespace(once=True, report_only=False, dry_run=False, force=False)
        cfg_on = {**cfg_off, "publish_enabled": True}
        with patch.dict(os.environ, {"WECOM_WEBHOOK": WEBHOOK}, clear=False), \
                patch.object(digest, "ROOT", self.root), \
                patch.object(digest, "collect_websites"), \
                patch.object(digest, "collect_wechat", return_value=[]), \
                patch("campus_digest.delivery.requests.Session.post", side_effect=[up_resp, send_resp]) as post:
            rc = digest.run_slot(args, cfg_on, NOW, self.state, "noon", "2026-12-13-noon")
            self.assertEqual(rc, 0)
            self.assertEqual(post.call_count, 2)

        # P2-02: 上传完成后仅剩 2.2 秒，第二次发送必须重算超时而非沿用 (5.0, 10.0)
        clock = [0.0]

        def slow_upload_then_send(url, **kwargs):
            if "upload_media" in url:
                clock[0] = 7.8  # deadline=10.0 -> 剩余 2.2s
                return up_resp
            return send_resp

        with patch.object(delivery, "monotonic", side_effect=lambda: clock[0]), \
                patch("campus_digest.delivery.requests.Session.post", side_effect=slow_upload_then_send) as post:
            ok, _ = delivery.deliver_ics_file(WEBHOOK, b"BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n", deadline=10.0)
        self.assertTrue(ok)
        c_t, r_t = post.call_args_list[1].kwargs["timeout"]
        self.assertLessEqual(c_t + r_t, 2.25)

    def test_p104_and_p106_snapshots_exact_48h_window_and_source_whitelist(self):
        v1 = Item("jwc", "https://jwc.sjtu.edu.cn/a", "选课通知V1", "2026-12-01", NOW.isoformat())
        v2 = Item("jwc", "https://jwc.sjtu.edu.cn/a", "选课通知V2未推送", "2026-12-13", NOW.isoformat())
        dropped = Item("jwc", "https://jwc.sjtu.edu.cn/drop", "模型丢弃条目", "2026-12-13", NOW.isoformat())
        old_submitted = Item("jwc", "https://jwc.sjtu.edu.cn/old60", "60小时前旧班次", "2026-12-12", NOW.isoformat())
        sy_hist = Item("shuiyuan", "https://shuiyuan.sjtu.edu.cn/t/topic/1", "水源隐私历史帖", "2026-12-13", NOW.isoformat())
        removed_src = Item("old-src", "https://example.org/rem", "已移除来源历史", "2026-12-13", NOW.isoformat())

        self.state.record("jwc", NOW, "ok", "ok", [v1, dropped, old_submitted])
        # 60 小时前受理的旧班次
        self.state.save_digest("d-60h", "t", "m", [old_submitted], queue=True, published_items=[old_submitted])
        self.state.update_delivery("d-60h", "submitted", "ok", submitted_at=NOW - timedelta(hours=60))
        # 今天受理：10天前发布的 v1 实际刊发，dropped 仅在 items 记账而不在 published_items，外加异常历史源
        self.state.save_digest(
            "d-now", "t", "m", [v1, dropped, sy_hist, removed_src], queue=True,
            published_items=[v1, sy_hist, removed_src],
        )
        self.state.update_delivery("d-now", "submitted", "ok", submitted_at=NOW - timedelta(hours=1))
        # 同 URL 更新为未推送的 V2 标题
        self.state.record("jwc", NOW, "ok", "ok", [v2])

        allowed = {"jwc"}
        self.assertEqual(self.state.recent_reported_titles(NOW), [])
        self.assertEqual(self.state.recent_reported_titles(NOW, allowed_sources=set()), [])
        titles = self.state.recent_reported_titles(NOW, allowed_sources=allowed, hours=48)
        self.assertEqual([t["title"] for t in titles], ["选课通知V1"])

        # 双引擎均二次过滤 recent_titles，绝不把 shuiyuan 或未配置来源送出
        cfg = {"websites": [{"id": "jwc", "name": "教务处", "category": "教务和馆务"}], "wechat": []}
        polluted = [
            {"source_id": "jwc", "title": "选课通知V1", "published_at": "2026-12-01"},
            {"source_id": "shuiyuan", "title": "水源机密标题", "published_at": "2026-12-13"},
            {"source_id": "removed", "title": "旧源标题", "published_at": "2026-12-13"},
        ]
        model_ok = {
            "highlights": [], "academic": [{"item_ids": [1], "title": "选课", "summary": "要点"}],
            "activities": [], "humanities": [], "dropped_ids": [], "poster_reads": [], "deadlines": [],
        }
        fake_resp = Mock(status_code=200, text="")
        fake_resp.json.return_value = {
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(model_ok)}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10},
        }
        with patch.dict(os.environ, {"LLM_PROVIDER": "openai_compat", "OPENAI_API_KEY": "offline"}, clear=False), \
                patch.object(report, "monotonic", return_value=0.0), \
                patch.object(report.requests, "Session") as sess_cls:
            sess_cls.return_value.__enter__.return_value.post.return_value = fake_resp
            report.build_gemini_digest([([v2], False)], cfg, NOW, "evening", [], [], recent_titles=polluted, deadline=900.0)
            sent_body = json.dumps(sess_cls.return_value.__enter__.return_value.post.call_args.kwargs["json"], ensure_ascii=False)
        self.assertIn("选课通知V1", sent_body)
        self.assertNotIn("水源机密标题", sent_body)
        self.assertNotIn("旧源标题", sent_body)

        # Gemini 路径同样隔离历史异常来源与水源来源
        with patch.dict(os.environ, {"LLM_PROVIDER": "gemini", "GEMINI_API_KEY": "offline"}, clear=False), \
                patch.object(report, "_wait_local_proxy_ready"), \
                patch("google.genai.Client") as client_cls:
            gen = client_cls.return_value.__enter__.return_value.models.generate_content
            gen.return_value.text = json.dumps(model_ok)
            report.build_gemini_digest([([v2], False)], cfg, NOW, "evening", [], [], recent_titles=polluted)
            gem_payload = str(gen.call_args.kwargs["contents"])
        self.assertIn("选课通知V1", gem_payload)
        self.assertNotIn("水源机密标题", gem_payload)
        self.assertNotIn("旧源标题", gem_payload)

    def test_superseded_chunks_never_refresh_old_titles_or_mask_real_receipts(self):
        old = Item("jwc", "https://example.org/old", "旧通知", "2026-12-10", NOW.isoformat())
        fresh = replace(old, url="https://example.org/new", title="新通知")
        for did, items in (("mixed", [old, fresh]), ("old", [old]), ("replacement", [old])):
            chunks = [it.url for it in items]
            self.state.save_digest(did, "t", "\n".join(chunks), items, True, {}, published_items=items)
            self.state.init_chunks(did, chunks)
        past = NOW - timedelta(hours=60)
        self.state.update_chunk("replacement", 0, "submitted", "ok", submitted_at=past)
        self.state.update_delivery("replacement", "submitted", "ok", submitted_at=past)
        with patch("campus_digest.delivery._post_wecom_text", return_value=(True, "ok")) as post:
            self.assertEqual(delivery.deliver(self.state, "old", WEBHOOK), "submitted")
            post.assert_not_called()
            self.assertEqual(self.state.get_chunks("old")[0]["status"], "superseded")
            self.assertEqual(self.state.recent_reported_titles(NOW, allowed_sources={"jwc"}), [])
            self.assertEqual(delivery.deliver(self.state, "mixed", WEBHOOK), "submitted")
            post.assert_called_once()
            self.assertEqual(post.call_args.args[1], fresh.url)
        snapshots = {(r["digest_id"], r["url"]): r["submitted_at"] for r in self.state.db.execute(
            "SELECT digest_id, url, submitted_at FROM reported_snapshots"
        )}
        self.assertIsNone(snapshots["old", old.url])
        self.assertIsNone(snapshots["mixed", old.url])
        self.assertIsNotNone(snapshots["mixed", fresh.url])
        self.assertEqual(snapshots["replacement", old.url], past.isoformat())

    def test_manual_confirmation_preserves_each_chunk_time(self):
        a = Item("jwc", "https://example.org/a", "已确认", "2026-12-10", NOW.isoformat())
        b = replace(a, url="https://example.org/b", title="后续受理")
        self.state.save_digest("d", "t", a.url + "\n" + b.url, [a, b], True, {}, published_items=[a, b])
        self.state.init_chunks("d", [a.url, b.url])
        self.state.update_delivery("d", "uncertain", "")
        self.state.update_chunk("d", 0, "uncertain", "")
        past = NOW - timedelta(hours=48, seconds=1)
        self.state.resolve("d", "submitted", submitted_at=past)
        self.assertEqual(self.state.delivery("d")["status"], "pending")
        self.state.update_chunk("d", 1, "submitted", "", submitted_at=NOW)
        self.state.update_delivery("d", "submitted", "", submitted_at=NOW)
        self.state.commit_digest_meta("d", NOW)
        self.assertEqual([x["title"] for x in self.state.recent_reported_titles(NOW, allowed_sources={"jwc"})],
                         [b.title])
        self.assertEqual(self.state.db.execute(
            "SELECT submitted_at FROM reported_snapshots WHERE url=?", (a.url,)
        ).fetchone()[0], past.isoformat())

    def test_interleaved_failures_are_idempotent_across_reopen_until_success(self):
        failure = {"attempted": True, "ok": False, "error": "TimeoutError"}
        with patch("campus_digest.delivery._post_wecom_text", return_value=(True, "ok")) as post:
            for did, expected in (("noon", "1"), ("evening", "2"), ("noon", "2"), ("evening", "2")):
                with State(self.root) as reopened:
                    digest._handle_ai_health(reopened, failure, NOW, "2026-12-13", WEBHOOK, True, digest_id=did)
                self.assertEqual(self.state.get_kv("ai_fail_streak"), expected)
            post.assert_called_once()
            digest._handle_ai_health(self.state, {"attempted": True, "ok": True},
                                     NOW, "2026-12-13", WEBHOOK, True, digest_id="next")
            self.assertEqual(self.state.get_kv("ai_fail_streak"), "0")
            digest._handle_ai_health(self.state, failure, NOW, "2026-12-13", WEBHOOK, True, digest_id="noon")
            self.assertEqual(self.state.get_kv("ai_fail_streak"), "1")
            post.assert_called_once()

    def test_free_tier_rate_limit_retries_but_exhausted_quota_does_not(self):
        limit = Mock(status_code=429, text=json.dumps({"error": {
            "code": "rate_limit_exceeded", "message": "FreeTier requests per minute exceeded"
        }}))
        success = Mock(status_code=200)
        body = {"academic": [], "activities": [], "humanities": [], "highlights": [],
                "dropped_ids": [1], "poster_reads": []}
        success.json.return_value = {"choices": [{"message": {"content": json.dumps(body)}}]}
        with patch.dict(os.environ, {"OPENAI_BASE_URL": "https://example.org/v1"}), \
                patch.object(report.requests.Session, "post", side_effect=[limit, success]) as post, \
                patch.object(report, "sleep") as sleep:
            result = report._call_openai_compat_digest("model", "offline", False, "prompt", [], None)
            self.assertEqual(result, body)
            self.assertEqual(post.call_count, 2)
            sleep.assert_called_once_with(4)
        self.assertTrue(report._quota_exhausted_429('{"error":{"code":"insufficient_quota"}}'))
        self.assertFalse(report._quota_exhausted_429('{"error":{"code":"rate_limit_exceeded","message":"FreeTierOnly"}}'))

    def test_p105_ai_health_idempotent_per_digest_budget_skip_trace_id_and_quota_429(self):
        # 1. 普通错误含追踪号 940321 不得误判为 403 鉴权错误
        is_auth, _ = report._is_auth_or_quota_error(requests.ConnectionError("trace_id=940321 reset"))
        self.assertFalse(is_auth)

        # 2. 同一 digest_id 重复失败只计 1 次，不误触连续 2 班告警
        with patch.object(digest, "send_alert") as alert:
            diag = {"attempted": True, "ok": False, "auth_or_quota_error": False, "error": "TimeoutError", "engine": "OpenAI 兼容引擎"}
            digest._handle_ai_health(self.state, diag, NOW, "2026-12-13", WEBHOOK, publish=True, digest_id="2026-12-13-noon")
            digest._handle_ai_health(self.state, diag, NOW, "2026-12-13", WEBHOOK, publish=True, digest_id="2026-12-13-noon")
            self.assertEqual(self.state.get_kv("ai_fail_streak"), "1")
            alert.assert_not_called()
            # 下一个不同班次继续失败才触发告警
            digest._handle_ai_health(self.state, diag, NOW, "2026-12-13", WEBHOOK, publish=True, digest_id="2026-12-13-evening")
            self.assertEqual(self.state.get_kv("ai_fail_streak"), "2")
            alert.assert_called_once()

        # 3. 剩余预算仅 60s（未真正发出 HTTP 请求）-> attempted=False，不触发告警
        cfg = {"websites": [{"id": "jwc", "name": "教务处", "category": "教务和馆务"}], "wechat": []}
        item = Item("jwc", "https://jwc.sjtu.edu.cn/1", "选课", "2026-12-13", NOW.isoformat(), body_text="正文")
        diag_budget: dict = {}
        with patch.dict(os.environ, {"LLM_PROVIDER": "openai_compat", "OPENAI_API_KEY": "offline"}, clear=False), \
                patch.object(report, "monotonic", return_value=0.0), \
                patch.object(report.requests, "Session") as sess_cls:
            report.build_gemini_digest([([item], False)], cfg, NOW, "evening", [], [], deadline=60.0, ai_diag_out=diag_budget)
        sess_cls.return_value.__enter__.return_value.post.assert_not_called()
        self.assertFalse(diag_budget["attempted"])

        # 4. HTTP 429 明确包含 insufficient_quota -> 立即中止重试并识别为 auth_or_quota_error=True
        quota_429 = Mock(status_code=429, text='{"error":{"code":"insufficient_quota","message":"FreeTierOnly"}}')
        diag_429: dict = {}
        with patch.dict(os.environ, {"LLM_PROVIDER": "openai_compat", "OPENAI_API_KEY": "offline"}, clear=False), \
                patch.object(report, "monotonic", return_value=0.0), \
                patch.object(report, "sleep") as sleep_mock, \
                patch.object(report.requests, "Session") as sess_cls:
            sess_cls.return_value.__enter__.return_value.post.return_value = quota_429
            report.build_gemini_digest([([item], False)], cfg, NOW, "evening", [], [], deadline=900.0, ai_diag_out=diag_429)
        self.assertEqual(sess_cls.return_value.__enter__.return_value.post.call_count, 1)
        sleep_mock.assert_not_called()
        self.assertTrue(diag_429["attempted"])
        self.assertTrue(diag_429["auth_or_quota_error"])

    def test_shuiyuan_local_filter_boost_and_sogou_default_off_and_gbk_decode(self):
        cfg = json.loads((ROOT / "sources.json").read_text(encoding="utf-8-sig"))
        self.assertFalse(cfg["sogou_enabled"])
        self.assertEqual(cfg["poster_pending_max_attempts"], 3)
        self.assertEqual(cfg["poster_pending_ttl_days"], 5)
        self.assertTrue(cfg["push_ics_file"])

        topics = [
            {"id": 1, "title": "大家怎么爱写公开日记", "like_count": 500, "posts_count": 100, "url": "https://shuiyuan.sjtu.edu.cn/t/topic/1"},
            {"id": 2, "title": "杯子用多了，实战发射不出来", "like_count": 400, "posts_count": 80, "url": "https://shuiyuan.sjtu.edu.cn/t/topic/2"},
            {"id": 3, "title": "期末选课和食堂停电通知汇总", "like_count": 120, "posts_count": 20, "url": "https://shuiyuan.sjtu.edu.cn/t/topic/3"},
        ]
        ranked = report.filter_and_rank_shuiyuan_topics(topics, cfg)
        self.assertEqual([t["id"] for t in ranked], [3, 1])

        gbk_html = (
            '<html><body><ul class="news-list"><li>'
            '<h3><a href="/link?url=1">交大科创竞赛报名</a></h3>'
            '<div class="s-p"><a class="all-time-y2">未知新号</a></div>'
            '<p class="txt-info">摘要内容</p></li></ul></body></html>'
        ).encode("gb18030")
        with patch.object(collect, "fetch", return_value=(gbk_html, "https://weixin.sogou.com/weixin")):
            leads, status, _ = collect.collect_sogou_discovery(["上海交大"], set())
        self.assertEqual(status, "ok")
        self.assertEqual(len(leads), 1)
        self.assertEqual(leads[0]["title"], "交大科创竞赛报名")


if __name__ == "__main__":
    unittest.main()
