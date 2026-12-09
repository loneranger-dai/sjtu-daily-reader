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
        self.enterContext(patch.dict(os.environ, GEMINI_API_KEY="offline"))
        client = self.enterContext(patch("google.genai.Client"))
        self.generate = client.return_value.__enter__.return_value.models.generate_content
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
