from dataclasses import replace
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from zoneinfo import ZoneInfo

import digest
from campus_digest import collect, delivery, report
from campus_digest.state import State, enqueue_slot
from campus_digest.types import Item


NOW = datetime(2026, 12, 10, 20, tzinfo=ZoneInfo("Asia/Shanghai"))
SOURCE = {"id": "x", "name": "教务", "category": "教务和馆务"}
SOURCES = {"x": SOURCE}
URL = "https://example.org/exam"
EMPTY = {"highlights": [], "academic": [], "activities": [], "humanities": [], "dropped_ids": [1]}


def item(title, body="", url=URL):
    return Item("x", url, title, "2026-12-10", NOW.isoformat(), body_text=body)


def extract(source, *entries):
    output = report._render_structured_ai_digest(
        {**EMPTY, "deadlines": entries}, {1: [source]}, SOURCES, [], [], False, now=NOW
    )
    return output[2]["deadlines"]


def proposed(title, due, display):
    return {"item_id": 1, "title": title, "due_date": due, "due_display": display}


class DeadlineRegressions(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.state = self.enterContext(State(self.root))

    def test_only_an_action_date_in_the_correct_year_and_day_is_accepted(self):
        for body, due in [
            ("仅供参考", "2026-12-10"),
            ("报名截止 2025-12-15 18:00", "2026-12-15"),
            ("报名截止 12月16日 18:00", "2026-12-01"),
            ("报名截止待另行通知，12月15日 18:00举行宣讲会", "2026-12-15"),
            ("讲座时间：12月15日 18:00。报名办法：见附件。", "2026-12-15"),
            ("更多详情 https://example.org/2026-12-15", "2026-12-15"),
        ]:
            with self.subTest(body=body):
                self.assertEqual(extract(item("通知", body), proposed("报名", due, due)), [])
        lecture = replace(item("英语考试辅导讲座"), event_at="2026-12-15")
        self.assertEqual(extract(lecture, proposed("英语考试", "2026-12-15", "")), [])

    def test_ddl_display_uses_source_time_and_multiple_actions_keep_distinct_keys(self):
        source = item("考试安排", "报名截止：12月15日 17:00。考试时间：12月16日 09:00。")
        rows = extract(source, proposed("报名 https://example.net/elsewhere", "2026-12-15", "12/20 09:00"),
                       proposed("笔试", "2026-12-16", "13:00"))
        self.assertEqual([(r["title"], r["due_display"], r["url"]) for r in rows],
                         [("报名", "12/15 17:00", URL), ("笔试", "12/16 09:00", URL)])
        self.state.upsert_deadlines(rows, NOW)
        self.assertEqual(len(self.state.future_deadlines(NOW)), 2)

    def test_attachment_range_and_date_before_action_keep_source_times(self):
        source = replace(item("通知", "请于12月15日（周二）17时30分前提交"), attachments=[
            {"name": "选课通知.pdf", "text": "选课时间：12月13日 08:00 至 12月15日 19:00"}
        ])
        rows = extract(source, proposed("提交截止", "2026-12-15", ""), proposed("选课开启", "2026-12-13", ""),
                       proposed("选课结束", "2026-12-15", ""))
        self.assertEqual([r["due_display"] for r in rows], ["12/15 17:30", "12/13 08:00", "12/15 19:00"])

    def test_legacy_deadline_is_replaced_on_grounded_revision(self):
        with self.state.db:
            self.state.db.execute(
                "INSERT INTO deadlines VALUES(?, ?, ?, ?, ?, ?, ?)",
                ("2026-12-15::通知", "通知", "2026-12-15", "12/15", URL, SOURCE["name"], NOW.isoformat()),
            )
        rows = extract(item("考试更正", "考试时间：12月16日 09:00"),
                       proposed("新考试时间", "2026-12-16", "09:00"))
        self.state.upsert_deadlines(rows, NOW)
        self.assertEqual([r["due_date"] for r in self.state.future_deadlines(NOW)], ["2026-12-16"])

    def test_late_receipt_cannot_revert_a_newer_revision_and_preview_does_not_commit(self):
        first = extract(item("考试安排", "考试时间：12月15日 09:00"), proposed("考试", "2026-12-15", ""))
        revised = extract(item("考试更正", "考试时间：12月16日 09:00"), proposed("考试更正", "2026-12-16", ""))
        self.assertEqual(first[0]["deadline_key"], revised[0]["deadline_key"])
        self.state.save_digest("preview", "T", "preview", [], queue=False, meta_seen={"deadlines": revised})
        self.state.save_digest("noon", "T", "old", [], queue=True, meta_seen={"deadlines": first})
        self.state.save_digest("evening", "T", "new", [], queue=True, meta_seen={"deadlines": revised})
        self.assertEqual(self.state.future_deadlines(NOW), [])
        self.state.update_delivery("evening", "submitted", "ok")
        self.state.update_delivery("noon", "submitted", "ok")
        self.assertEqual([r["due_date"] for r in self.state.future_deadlines(NOW)], ["2026-12-16"])
        self.assertFalse(self.state.db.execute("SELECT 1 FROM seen_meta WHERE kind='deadlines'").fetchone())

    def test_due_time_expires_within_the_same_minute(self):
        self.state.upsert_deadlines([
            {"title": "考试", "due_date": NOW.date().isoformat(), "due_display": "12/10 20:00", "url": URL}
        ], NOW)
        self.assertEqual(len(self.state.upcoming_deadlines(NOW)), 1)
        later = NOW.replace(second=1)
        self.assertEqual(self.state.upcoming_deadlines(later), [])
        self.assertEqual(self.state.future_deadlines(later), [])

    def test_timed_ics_is_valid_utc_without_equal_dtend(self):
        path = self.root / "deadlines.ics"
        report.export_deadlines_ics(
            [{"title": "考试", "due_date": "2026-12-16", "due_display": "12/16 09:00", "url": URL}], path, now=NOW
        )
        raw = path.read_bytes()
        self.assertIn(b"DTSTART:20261216T010000Z\r\n", raw)
        self.assertNotIn(b"DTEND", raw)
        self.assertIn(b"DTSTAMP:20261210T120000Z\r\n", raw)
        self.assertNotIn(b"\r\r\n", raw)

    def test_calendar_replace_failure_preserves_previous_bytes(self):
        path = self.root / "deadlines.ics"
        path.write_bytes(b"old")
        with patch.object(report.os, "replace", side_effect=PermissionError), self.assertRaises(PermissionError):
            report.export_deadlines_ics([], path, now=NOW)
        self.assertEqual(path.read_bytes(), b"old")
        self.assertEqual(list(self.root.glob("*.ics.*.tmp")), [])

    def test_mixed_model_output_cannot_restore_recap_links(self):
        recap = item("团日风采", "去年活动回顾", "https://example.org/recap")
        action = item("报名通知")
        output = report._render_structured_ai_digest(
            {**EMPTY, "highlights": [{"summary": "联报", "item_ids": [1, 2]}],
             "academic": [{"title": "联报", "item_ids": [1, 2]}]},
            {1: [recap], 2: [action]}, SOURCES, [], [], False, now=NOW
        )[0]
        self.assertNotIn(recap.url, output)
        self.assertIn(action.url, output)
        lines, included, *_ = report._render_local_fallback([([recap, action], False)], SOURCES, [], [])
        self.assertNotIn(recap.url, "\n".join(lines))
        self.assertEqual(included, [action])

    def test_note_punctuation_does_not_change_a_url(self):
        note = "暂无机动专属细则，报名 https://example.org/a;b,c"
        self.assertEqual(report._clean_role_note(note), "报名 https://example.org/a;b,c")

    def test_quiet_slot_replaces_stale_calendar_without_sending(self):
        path = self.root / "out" / "deadlines.ics"
        path.parent.mkdir()
        path.write_bytes(b"stale")
        args = SimpleNamespace(once=True, report_only=False, dry_run=False, force=False)
        config = {"publish_enabled": True, "initial_lookback_days": 2, "websites": [], "wechat": []}
        with patch.object(digest, "ROOT", self.root), patch.object(digest, "collect_websites"), \
                patch.object(digest, "collect_wechat", return_value=[]), patch.object(digest, "attempt") as send:
            self.assertEqual(digest.run_slot(args, config, NOW, self.state, "noon", "slot"), 0)
        send.assert_not_called()
        self.assertTrue(path.read_bytes().endswith(b"END:VCALENDAR\r\n"))
        self.assertNotIn(b"VEVENT", path.read_bytes())

    def test_expired_download_budget_does_not_start_a_request(self):
        with patch.object(collect, "_direct_session") as session, patch.object(collect, "monotonic", return_value=9):
            self.assertEqual(collect.download_poster_images([URL], deadline=8), [])
        session.return_value.__enter__.return_value.get.assert_not_called()

    def test_expired_delivery_budget_keeps_unsent_chunk_pending(self):
        self.state.save_digest("slot", "T", "first", [], queue=True)
        with patch.object(delivery, "monotonic", return_value=9), patch.object(delivery, "_post_wecom_text") as send:
            self.assertEqual(delivery.deliver(self.state, "slot", "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=offline",
                                              deadline=8), "pending")
        self.assertEqual(self.state.delivery("slot")["attempts"], 0)
        send.assert_not_called()

    def test_budget_pause_admits_no_second_send_after_first_ack(self):
        self.state.save_digest("slot", "T", "report", [], queue=True)
        self.state.init_chunks("slot", ["first", "second"])
        clock = [1.0]

        def acknowledge(*args, **kwargs):
            clock[0] = 10.0
            return True, "ok"

        with patch.object(delivery, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(delivery, "_post_wecom_text", side_effect=acknowledge) as send:
            result = delivery.deliver(self.state, "slot", "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=offline",
                                      deadline=9)
        self.assertEqual(result, "pending")
        self.assertEqual([c["status"] for c in self.state.get_chunks("slot")], ["submitted", "pending"])
        send.assert_called_once()

    def test_queue_shares_one_deadline_and_leaves_next_slot_pending(self):
        args = SimpleNamespace(
            slot="noon", date=None, delivery_status=False, resolve_delivery=None,
            send_test=False, retry_delivery=False, once=True,
        )
        enqueue_slot(self.root, "2026-12-10-noon", "noon", NOW)
        enqueue_slot(self.root, "2026-12-10-evening", "evening", NOW.replace(minute=1))
        with patch.object(digest, "monotonic", side_effect=[1.0, 850.0]), \
                patch.object(digest, "run_slot", return_value=0) as run_slot:
            rc = digest.run(args, {"publish_enabled": True}, NOW, self.state, deadline=900.0)
        self.assertEqual(rc, 2)
        self.assertEqual([row["slot"] for row in self.state.pending_slots()], ["evening"])
        run_slot.assert_called_once()
        self.assertEqual(run_slot.call_args.kwargs["deadline"], 900.0)
