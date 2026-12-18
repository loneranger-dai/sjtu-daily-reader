import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from campus_digest.report import render, _extract_group_deadline_hint, sanitize_plain_text, _render_local_fallback
from campus_digest.state import State
from campus_digest.types import Item


NOW = datetime(2026, 12, 6, tzinfo=timezone.utc)
SOURCE = {"id": "act", "name": "学联", "category": "机会与活动"}
CONFIG = {"websites": [SOURCE], "wechat": [], "initial_lookback_days": 2, "shuiyuan_url": "https://example.org"}


class ReportRecoveryTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.state = self.enterContext(State(Path(folder)))
        self.poster = Item("act", "https://example.org/a(1)?id=__raw__", "**讲座**",
                           "2026-12-06", NOW.isoformat(), images=["https://example.org/a.png"])
        self.state.record("act", NOW, "partial", "分页未尽", [self.poster])
        self.enterContext(patch.dict(os.environ, LLM_PROVIDER="gemini", GEMINI_API_KEY="offline"))
        client = self.enterContext(patch("google.genai.Client"))
        self.generate = client.return_value.__enter__.return_value.models.generate_content
        self.enterContext(patch("campus_digest.report._wait_local_proxy_ready"))
        self.download = self.enterContext(patch("campus_digest.report.download_poster_images",
                                                return_value=[("image/png", b"mock-image")]))

    def reported(self):
        self.state.save_digest("noon", "noon", self.poster.url, [self.poster], queue=True)
        self.state.update_delivery("noon", "submitted", "ok")
        self.state.mark_poster_pending([self.poster], NOW)

    def response(self, details=""):
        self.generate.return_value.text = json.dumps({
            "academic": [], "activities": [{"title": "讲座", "item_ids": [1], "summary": "见海报"}],
            "humanities": [], "highlights": [], "dropped_ids": [],
            "poster_reads": [{"poster_id": 1, "details": details}] if details else [],
        })

    def test_model_exception_does_not_republish_old_pending_poster(self):
        self.reported()
        self.generate.side_effect = TimeoutError
        _, body, included, _, pending, done = render(self.state, CONFIG, NOW, use_model=True)
        self.assertNotIn(self.poster.url, body)
        self.assertEqual((included, pending, done), ([], [], []))
        self.assertTrue(self.state.is_poster_pending(self.poster))

    def test_download_success_without_recognition_keeps_retry_silent(self):
        self.reported()
        self.response()
        _, body, included, _, _, done = render(self.state, CONFIG, NOW, use_model=True)
        self.assertNotIn(self.poster.url, body)
        self.assertEqual((included, done), ([], []))

    def test_recovery_after_lookback_publishes_model_extraction(self):
        self.reported()
        self.response("地点为图书馆三楼")
        _, body, included, _, pending, done = render(self.state, CONFIG, NOW + timedelta(days=4), use_model=True)
        self.assertIn("地点为图书馆三楼", body)
        self.assertIn(self.poster.url, body)
        self.assertEqual((included, pending, done), ([self.poster], [], [self.poster]))

    def test_long_ocr_suffix_and_duplicate_reads_survive_until_final_receipt(self):
        from campus_digest.delivery import split_utf8_chunks

        self.reported()
        full = "报名材料须齐全" * 110 + "，12月15日17:00截止"
        self.response()
        data = json.loads(self.generate.return_value.text)
        data["poster_reads"] = [{"poster_id": 1, "details": detail}
                                for detail in ("报名材料", full, "材料须齐全", "地点为图书馆", "地点为图书馆")]
        self.generate.return_value.text = json.dumps(data)
        title, body, items, meta, pending, done = render(self.state, CONFIG, NOW, use_model=True)
        self.assertIn("海报补识：" + full + "；地点为图书馆", body)
        self.assertEqual(body.count("地点为图书馆"), 1)
        self.assertEqual((done, pending), ([self.poster], []))
        chunks = split_utf8_chunks(body)
        self.assertTrue(all(len(chunk.encode()) <= 1900 for chunk in chunks))
        self.assertTrue(any("12月15日17:00截止" in chunk for chunk in chunks[1:]))
        self.state.save_digest("evening", title, body, items, True, meta, ocr_done=done)
        self.state.init_chunks("evening", chunks)
        for i in range(len(chunks)):
            self.assertTrue(self.state.is_poster_pending(self.poster))
            self.state.update_chunk("evening", i, "submitted", "")
        self.state.update_delivery("evening", "submitted", "")
        self.assertFalse(self.state.is_poster_pending(self.poster))

    def test_new_poster_without_recognition_marks_pending(self):
        self.response()
        _, body, included, _, pending, done = render(self.state, CONFIG, NOW, use_model=True)
        self.assertIn("海报细节待补识", body)
        self.assertEqual((included, pending, done), ([self.poster], [self.poster], []))

    def test_local_report_formats_source_title_and_status_preserving_raw_url(self):
        _, body, *_ = render(self.state, CONFIG, NOW, use_model=False)
        self.assertNotIn("**", body)
        self.assertIn(self.poster.url, body)
        self.assertIn("部分", body)
        self.assertIn("必看重点", body)

    def test_concrete_deadline_in_attachment_beats_body_reference(self):
        self.poster.body_text = "截止时间详见附件。讲座时间：12月11日。"
        self.poster.attachments = [{"name": "细则", "text": "请于12月8日17:00前提交。"}]
        hint = _extract_group_deadline_hint([self.poster])
        self.assertIn("12月8日17:00", hint)
        self.assertLess(hint.index("12月8日"), hint.index("12月11日"))

    def test_old_version_clear_does_not_remove_new_pending(self):
        from dataclasses import replace
        newer = replace(self.poster, images=["https://example.org/new.png"])
        self.state.mark_poster_pending([newer], NOW)
        self.assertFalse(self.state.is_poster_pending(self.poster))
        self.state.clear_poster_pending([self.poster])
        self.assertTrue(self.state.is_poster_pending(newer))

    def test_time_label_and_dates_split_across_html_nodes(self):
        self.poster.body_text = ("为方便同学提前熟悉选课流程及课程信息，将开放试选，\n试选时间：\n"
                                 "12\n月\n14\n日（第\n14\n周周一）\n13:00-12\n月\n16\n日"
                                 "（第\n14\n周周三）\n09:00\n。")
        hint = _extract_group_deadline_hint([self.poster])
        self.assertTrue(hint.startswith("试选时间：12月14日"), hint)
        self.assertIn("13:00-12月16日", hint)
        self.assertIn("09:00", hint)

    def test_url_with_nested_parentheses_and_underscores_survives_markdown(self):
        url = "https://example.org/info/(class(1))?id=__abc__"
        self.assertEqual(sanitize_plain_text(f"- **链接** [原文]({url})"), f"• 链接 原文 {url}")

    def test_generic_ocr_placeholder_is_not_a_success(self):
        self.reported()
        self.response("详见海报")
        _, body, items, _, _, done = render(self.state, CONFIG, NOW, use_model=True)
        self.assertNotIn(self.poster.url, body)
        self.assertEqual((items, done), ([], []))

    def test_pending_retry_backlog_cannot_hide_new_notice_from_model(self):
        from dataclasses import replace
        old = [replace(self.poster, title=f"海报{i}", url=f"https://example.org/old{i}") for i in range(60)]
        self.state.record("act", NOW, "ok", "", old)
        self.state.save_digest("earlier", "old", "\n".join(r.url for r in old), old, queue=True)
        self.state.update_delivery("earlier", "submitted", "ok")
        self.state.mark_poster_pending(old, NOW)
        self.response()
        _, body, items, *_ = render(self.state, CONFIG, NOW, use_model=True)
        self.assertIn(self.poster.url, body)
        self.assertEqual(items, [self.poster])

    def test_local_activity_cap_retains_protected_notice_ahead_of_regular_activities(self):
        from dataclasses import replace
        other = [replace(self.poster, title=f"一般活动{i}", url=f"https://example.org/{i}") for i in range(15)]
        urgent = replace(self.poster, title="资格审核", attachments=[{"text": "报名截止12月9日"}])
        groups = [([r], False) for r in [*other, urgent]]
        lines, included, *_ = _render_local_fallback(groups, {"act": SOURCE}, [], [])
        self.assertIn(urgent.url, "\n".join(lines))
        self.assertIn(urgent, included)

    def test_merged_new_notice_does_not_reopen_completed_poster_in_local_mode(self):
        from dataclasses import replace
        self.reported()
        self.state.clear_poster_pending([self.poster])
        new = replace(self.poster, url="https://example.org/new", images=[], body_text="新细则")
        self.state.record("act", NOW, "ok", "", [new])
        _, body, _, _, pending, _ = render(self.state, CONFIG, NOW, use_model=False)
        self.assertIn(new.url, body)
        self.assertNotIn("海报细节待补识", body)
        self.assertEqual(pending, [])

    def test_external_headline_plain_text_and_distinct_sogou_picks(self):
        self.generate.return_value.text = json.dumps({
            "academic": [], "activities": [], "humanities": [], "highlights": [], "dropped_ids": [1],
            "sogou_picks": [{"idx": 1}, {"idx": 1}],
        })
        leads = [{"account": "号", "title": "**通知**", "url": "https://example.org/__raw__?x=(12)"}]
        _, body, _, seen, *_ = render(self.state, CONFIG, NOW, use_model=True, sogou_leads=leads)
        self.assertNotIn("**通知**", body)
        self.assertEqual(body.count(leads[0]["url"]), 1)
        self.assertEqual(len(seen["sogou"]), 1)
        self.assertEqual(seen["sogou_refs"]["号::**通知**"], {"entry": "号 · 通知", "url": leads[0]["url"]})

    def test_pure_recap_filter_blocks_tuanri_and_summary_but_keeps_action(self):
        from dataclasses import replace
        from campus_digest.report import _is_pure_recap
        self.assertTrue(_is_pure_recap("团日风采 | 机动2612班“砺行计划”联合团日"))
        self.assertTrue(_is_pure_recap("2026年度“致远杯”赛后总结"))
        self.assertTrue(_is_pure_recap("交大新一届“三好学生标兵”名单揭晓！"))
        self.assertFalse(_is_pure_recap("一等奖等你拿！2026科创大赛报名通知"))
        self.assertFalse(_is_pure_recap("青年学者论坛邀请函"))
        # 本地简版也应过滤纯回顾（即使正文含旧截止日期）
        recap = replace(self.poster, title="团日风采 | 联合团日", url="https://example.org/recap", body_text="回顾：11月20日报名截止")
        lines, included, *_ = _render_local_fallback([([recap], False)], {"act": SOURCE}, [], [])
        self.assertNotIn(recap.url, "\n".join(lines))
        self.assertEqual(included, [])

    def test_vacuous_notes_suppressed_and_discourse_emoji_cleaned(self):
        from campus_digest.report import clean_discourse_emoji
        self.assertEqual(clean_discourse_emoji("怎么和商科女聊天呀:sob: :unknown_xyz:"), "怎么和商科女聊天呀😭")
        self.assertEqual(clean_discourse_emoji("开考时间 14:00:30 链接 https://example.org/:sob:/a"), "开考时间 14:00:30 链接 https://example.org/:sob:/a")
        self.generate.return_value.text = json.dumps({
            "highlights": [],
            "academic": [{
                "item_ids": [1],
                "title": "奖学金公示",
                "summary": "公示期三天",
                "me_note": "暂无机动专属细则，报名截止17:00",
                "shss_note": "本次公示名单中暂未涉及人文学院同学",
            }],
            "activities": [], "humanities": [], "dropped_ids": [], "poster_reads": [],
        })
        sy = [{"id": 999, "title": "好难过:sob: 14:00:30", "like_count": 10, "posts_count": 5, "url": "https://shuiyuan.sjtu.edu.cn/t/topic/999"}]
        _, body, *_ = render(self.state, CONFIG, NOW, use_model=True, shuiyuan_topics=sy)
        self.assertIn("机动：报名截止17:00", body)
        self.assertNotIn("暂无机动专属细则", body)
        self.assertNotIn("暂未涉及人文学院", body)
        self.assertIn("好难过😭 14:00:30", body)
        self.assertNotIn(":sob:", body)

    def test_deadlines_countdown_persistence_grounding_and_rfc5545_ics(self):
        import tempfile
        from dataclasses import replace
        from campus_digest.report import export_deadlines_ics

        self.state.upsert_deadlines([
            {"title": "已过期考试", "due_date": "2026-12-04", "due_display": "12/04", "url": "https://example.org/old", "source_name": "教务处"},
            {"title": "大学考试", "due_date": "2026-12-08", "due_display": "12/08 17:00", "url": "https://example.org/cet", "source_name": "教务处"},
            {"title": "选课报名", "due_date": "2026-12-08", "due_display": "12/08", "url": "https://example.org/course", "source_name": "机动教务办"},
        ], NOW)
        # 同一原文延期后应覆盖旧日期而非并存两条
        self.state.upsert_deadlines([
            {"title": "选课报名（延期）", "due_date": "2026-12-09", "due_display": "12/09", "url": "https://example.org/course", "source_name": "机动教务办"},
        ], NOW)
        upcoming = self.state.upcoming_deadlines(NOW, window_days=7)
        self.assertEqual([d["title"] for d in upcoming], ["大学考试", "选课报名（延期）"])
        self.assertEqual(upcoming[0]["days_left"], 2)

        # 带时刻的当天事项过期后不再展示
        later = NOW.replace(hour=18, minute=0)
        self.state.upsert_deadlines([
            {"title": "上午截止", "due_date": "2026-12-06", "due_display": "12/06 09:00", "url": "https://example.org/am", "source_name": "教务处"},
        ], NOW)
        self.assertNotIn("上午截止", [d["title"] for d in self.state.upcoming_deadlines(later, window_days=7)])

        # 模型在 DDL 标题偷带非原文链接应被剥离，无日期依据的幻觉 DDL 应被丢弃
        dated = replace(self.poster, url="https://example.org/real", body_text="报名截止 2026年12月6日 17:00")
        self.state.record("act", NOW, "ok", "", [dated])
        self.generate.return_value.text = json.dumps({
            "highlights": [], "academic": [], "humanities": [],
            "activities": [{"title": "讲座", "item_ids": [1], "summary": "报名通知"}],
            "dropped_ids": [], "poster_reads": [],
            "deadlines": [
                {"item_id": 1, "title": "今日截止 https://evil.example/x", "due_date": "2026-12-06", "due_display": "12/06 17:00"},
                {"item_id": 1, "title": "无依据日期", "due_date": "2026-12-11", "due_display": "12/11"},
            ],
        })
        _, body, _, seen, *_ = render(self.state, CONFIG, NOW, use_model=True)
        self.assertIn("【⏳ 近期 DDL 倒计时】", body)
        self.assertIn("今天 · 今日截止（12/06 17:00）", body)
        self.assertNotIn("evil.example", body)
        self.assertNotIn("无依据日期", body)
        self.assertEqual(len(seen["deadlines"]), 1)

        with tempfile.TemporaryDirectory() as td:
            ics_path = Path(td) / "deadlines.ics"
            # 同一天两个等长中文标题应生成不同 UID，且严格 CRLF、含 DTSTAMP、带时刻用 UTC、折行 <=75B
            sample_dls = [
                {"deadline_key": "a::1", "title": "大学考试", "due_date": "2026-12-08", "due_display": "12/08 17:00", "url": "https://example.org/1", "source_name": "教务处"},
                {"deadline_key": "b::2", "title": "选课报名", "due_date": "2026-12-08", "due_display": "12/08", "url": "https://example.org/2", "source_name": "机动教务办"},
            ]
            self.assertTrue(export_deadlines_ics(sample_dls, ics_path, now=NOW))
            raw = ics_path.read_bytes()
            self.assertNotIn(b"\r\r\n", raw)
            self.assertIn(b"\r\n", raw)
            for line_b in raw.split(b"\r\n"):
                self.assertLessEqual(len(line_b), 75)
            ics_text = raw.decode("utf-8").replace("\r\n ", "")
            uids = [l for l in ics_text.splitlines() if l.startswith("UID:")]
            self.assertEqual(len(set(uids)), 2)
            self.assertIn("DTSTAMP:", ics_text)
            self.assertIn("DTSTART:20261208T090000Z", ics_text)
            self.assertIn("DTSTART;VALUE=DATE:20261208", ics_text)
            self.assertIn("DTEND;VALUE=DATE:20261209", ics_text)
            # 空列表应刷新为空日历，不留旧事件
            self.assertTrue(export_deadlines_ics([], ics_path, now=NOW))
            self.assertNotIn("BEGIN:VEVENT", ics_path.read_text(encoding="utf-8"))

    def test_academic_exam_posters_prioritized_over_library_and_signup(self):
        from dataclasses import replace
        from campus_digest.report import build_gemini_digest
        acad_src = {"id": "jwc", "name": "图书馆", "category": "教务和馆务"}
        cfg = {**CONFIG, "websites": [SOURCE, acad_src], "max_total_poster_images": 1, "max_poster_images_per_item": 1}
        lib_item = replace(self.poster, source_id="jwc", title="图书馆开放海报", url="https://example.org/lib", images=["https://example.org/lib.png"])
        signup_item = replace(self.poster, source_id="act", title="摄影活动报名", url="https://example.org/signup", images=["https://example.org/signup.png"])
        exam_item = replace(self.poster, source_id="act", title="期末考试时间安排", url="https://example.org/exam", images=["https://example.org/exam.png"])
        downloaded_urls = []

        def fake_dl(imgs, **kw):
            downloaded_urls.extend(imgs)
            return [("image/png", b"\x89PNG\r\n\x1a\n" + b"0" * 16)]

        self.generate.return_value.text = json.dumps({
            "highlights": [], "academic": [], "activities": [], "humanities": [],
            "dropped_ids": [1, 2, 3], "poster_reads": [],
        })
        with patch("campus_digest.report.download_poster_images", side_effect=fake_dl):
            build_gemini_digest([([lib_item], False), ([signup_item], False), ([exam_item], False)], cfg, NOW, "noon", [], [])
        self.assertEqual(downloaded_urls, ["https://example.org/exam.png"])
