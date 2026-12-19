import json
import os
import sys
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import digest
from campus_digest import report
from campus_digest.state import State, enqueue_slot
from campus_digest.types import Item


NOW = datetime.fromisoformat("2026-12-17T12:30:00+08:00")
SOURCE = {"id": "x", "category": "机会与活动", "name": "学生事务"}
CORE = dict(SOURCE, category="教务和馆务")
BASE = Item("x", "https://example.org/a", "普通活动", "2026-12-17", NOW.isoformat())
EMPTY = dict(highlights=[], academic=[], activities=[], humanities=[], dropped_ids=[1])


def render_one(row, *, model=EMPTY, source=SOURCE, **kwargs):
    return report._render_structured_ai_digest(
        model, {1: [row]}, {"x": source}, [], [], False, now=NOW, **kwargs
    )


class DigestQuality(TestCase):
    def test_actionable_awards_and_audience(self):
        for title, body, protect in [
            ("本科生优秀奖学金拟获奖名单公示", "公示期内接受异议", True),
            ("一等奖获奖名单公示", "请联系学院反馈", True),
            ("研究生优秀奖学金拟获奖学生名单公示", "公示期内接受异议", False),
            ("研究生招生考试考前提醒", "考试即将开始", False),
            ("计算机学院学生会推选通知", "具有计算机学院学籍，选课后参加", False),
            ("普通活动", "具有学院学籍", False),
            ("普通活动", "学籍异动或补考", True),
            ("本科生参加硕士研究生招生夏令营报名通知", "欢迎参加", False),
        ]:
            with self.subTest(title=title, body=body):
                row = replace(BASE, title=title, body_text=body)
                self.assertFalse(report._is_pure_recap(title, row, SOURCE))
                self.assertEqual(row.url in render_one(row)[0], protect)

    def test_stories_cannot_use_generic_body_words_to_bypass_recap(self):
        for title in ("活动回顾｜交流会", "成长实录", "强基学子说", "人物专访", "榜样说", "职业发展讲座顺利举办"):
            row = replace(BASE, title=title, body_text="选课 报名 截至目前 申请")
            self.assertTrue(report._is_pure_recap(title, row, CORE), title)
        row = replace(BASE, title="活动回顾与下期报名通知")
        self.assertFalse(report._is_pure_recap(row.title, row, CORE))
        self.assertFalse(report._is_pure_recap("首期讲座顺利举办，下期报名开启"))

    def test_mixed_highlight_cannot_claim_an_unconfirmed_signup(self):
        cover = replace(BASE, title="志愿服务招募", detail_status="仅标题和封面，正文待补抓")
        complete = replace(BASE, title="读书会", url=BASE.url + "/2", body_text="地点为主馆")
        model = dict(EMPTY, dropped_ids=[], highlights=[dict(item_ids=[1, 2], summary="志愿服务报名已开放，读书会在主馆")],
                     activities=[dict(item_ids=[1], title="志愿服务"), dict(item_ids=[2], title="读书会", summary="主馆")])
        body = report._render_structured_ai_digest(model, {1: [cover], 2: [complete]}, {"x": SOURCE}, [], [], False)[0]
        self.assertNotIn("报名已开放", body)
        self.assertIn("主馆", body)
        self.assertIn(cover.url, body)

    def test_statistics_never_supply_deadline_or_action(self):
        for text in ("截至目前", "截至2025—2026学年", "截至本学期", "截至12月20日，学校共举办10场活动"):
            with self.subTest(text=text):
                row = replace(BASE, body_text=text)
                self.assertFalse(report._has_core_action(row))
                self.assertFalse(report._extract_group_deadline_hint([row]))
                self.assertFalse(report._source_deadlines(row, NOW))
        self.assertTrue(report._source_deadlines(replace(BASE, body_text="报名截至12月19日"), NOW))
        self.assertTrue(report._source_deadlines(replace(BASE, body_text="报名截至今日17:00"), NOW))

    def test_grounded_deadlines_when_model_omits_them(self):
        for text, due, kind in [
            ("公示期自\n2026\n年\n12\n月\n16\n日起至\n2026\n年\n12\n月\n19\n日", "19", "publicity"),
            ("请于12月18日前向学院党委反映", "18", "feedback"),
            ("异议截止时间：12月19日", "19", "feedback"),
            ("选课明日开启", "18", "course-start"),
            ("选课将于12月21日开启", "21", "course-start"),
            ("报名截止12月22日", "22", "registration"),
            ("截止日期：12月23日", "23", "deadline"),
            ("公示期至12月20日", "20", "publicity"),
        ]:
            with self.subTest(text=text):
                row = replace(BASE, title="教务通知", body_text=text)
                result = render_one(row, source=CORE)[2]["deadlines"]
                self.assertEqual([d["due_date"] for d in result], ["2026-12-" + due])
                self.assertEqual(report._source_deadlines(row, NOW)[0][0], kind)
                self.assertEqual(result[0]["url"], BASE.url)
                model = dict(EMPTY, deadlines=[dict(item_id=1, title="提醒", due_date="2026-12-" + due)])
                self.assertEqual(render_one(row, model=model, source=CORE)[2]["deadlines"][0]["deadline_key"],
                                 result[0]["deadline_key"])

    def test_never_infer_ambiguous_past_or_unanchored_dates(self):
        for text in ("公示期自12月19日起", "报名截止12月10日", "报名截止12月20日或12月21日",
                     "报名截止12月20日。报名截止12月21日", "截至12月20日，学校已举办讲座"):
            with self.subTest(text=text):
                self.assertFalse(render_one(replace(BASE, body_text=text), source=CORE)[2]["deadlines"])
        self.assertFalse(report._source_deadlines(replace(BASE, published_at=None, title="选课明日开启"), NOW))

    def test_named_course_rounds_fill_missing_calendar_times_across_new_year(self):
        row = replace(BASE, title="春季学期选课通知", published_at="2026-12-15", body_text=(
            "海选\n：12月16日（第14周周三）13:00—12月21日（第15周周一）09:00；\n"
            "抢选：\n12\n月\n28\n日（第16周周一）20:45-1月4日（第17周周一）17:00。"))
        for proposed in ([], [dict(item_id=1, title="海选截止", due_date="2026-12-21", due_display="15:30")]):
            result = render_one(row, model=dict(EMPTY, deadlines=proposed), source=CORE)[2]["deadlines"]
            self.assertEqual(sorted((d["due_date"], d["due_display"]) for d in result), [
                ("2026-12-21", "12/21 09:00"), ("2026-12-28", "12/28 20:45"), ("2027-01-04", "01/04 17:00")])
            self.assertEqual(len({d["deadline_key"] for d in result}), 3)
            self.assertTrue(all("海选" in d["title"] or "抢选" in d["title"] for d in result))

    def test_evaluation_range_ends_at_its_own_time(self):
        row = replace(BASE, title="本科课程评教通知", body_text="二、评教时间\n2026年12月9日10:00-2026年12月31日11:00")
        result = render_one(row, source=CORE)[2]["deadlines"]
        self.assertEqual([d["due_display"] for d in result], ["12/31 11:00"])
        self.assertNotIn("选课结束", result[0]["title"])

    def test_course_recommendation_does_not_duplicate_schoolwide_calendar(self):
        row = replace(BASE, title="公选课《课程体验》", body_text=(
            "选课时间\n海选阶段\n：12月16日13:00 — 12月21日09:00\n"
            "抢选阶段\n：12月28日20:45 — 1月4日17:00"))
        school = replace(row, source_id="jwc", url=BASE.url + "/school", title="春季选课通知",
                         body_text=row.body_text.replace("阶段", ""))
        sources = {"x": SOURCE, "jwc": dict(CORE, id="jwc", name="教务处")}
        extract = report._extract_validated_deadlines
        self.assertEqual(len(extract([], {1: [row]}, sources, NOW)), 3)
        model = [dict(item_id=1, title="公选课海选结束", due_date="2026-12-21")]
        result = extract(model, {1: [row], 2: [school]}, sources, NOW)
        self.assertEqual([r["url"] for r in result], [school.url] * 3)

    def test_no_course_reminders_for_talent_show_or_ambiguous_windows(self):
        for title, text in [
            ("歌手大赛", "海选：12月18日10:00-12月19日13:00"),
            ("选课提醒", "海选：12月18日10:00-12月19日13:00。海选：12月20日10:00-12月21日13:00"),
            ("选课提醒", "抢选：12月25日10:00-12月19日13:00"),
            ("选课提醒", "抢选：12月25日10:00-待定"),
            ("选课提醒", "海选：12月18日13:00-12月21日25:00"),
        ]:
            with self.subTest(text=text):
                self.assertFalse(render_one(replace(BASE, title=title, body_text=text), source=CORE)[2]["deadlines"])

    def test_attachment_evidence_uses_the_right_url_and_time(self):
        other = replace(BASE, url=BASE.url + "/2", attachments=[{"name": "申请表", "text": "申请截止12月19日17:00"}])
        first = replace(BASE, excerpt="报名截止12月19日")
        result = report._extract_validated_deadlines([], {1: [first, other]}, {"x": SOURCE}, NOW)
        self.assertEqual([(d["url"], d["due_display"]) for d in result], [(other.url, "12/19 17:00")])

    def test_dropped_and_ocr_only_cannot_create_calendar_entries(self):
        model = dict(EMPTY, deadlines=[dict(item_id=1, title="报名", due_date="2026-12-19")])
        result = render_one(replace(BASE, body_text="报名截止12月19日"), model=model)
        self.assertNotIn(BASE.url, result[0])
        self.assertFalse(result[2]["deadlines"])
        notes = {("x", BASE.url): "海报补识：报名截止12月19日"}
        text, _, meta = render_one(BASE, model=model, source=CORE, poster_notes=notes)
        self.assertIn("报名截止12月19日", text)
        self.assertFalse(meta["deadlines"])

    def test_summary_gets_complete_sentences(self):
        row = replace(BASE, body_text="第一句已完整。" + "无标点" * 50, excerpt="将于20...")
        self.assertIn("第一句已完整。", render_one(row, source=CORE)[0])
        lines = report._render_local_fallback([([row], False)], {"x": CORE}, [], [])[0]
        self.assertIn("第一句已完整。", "\n".join(lines))
        self.assertNotIn("将于20", "\n".join(lines))
        for label in ("报名截止", "讲座时间"):
            text = label + "12月20日17:00，" + "后续详细说明" * 20
            hint = report._extract_group_deadline_hint([replace(BASE, body_text=text)])
            self.assertEqual(hint, label + "12月20日17:00…")

    def test_ocr_deltas_and_url_cleanup(self):
        model = dict(EMPTY, dropped_ids=[], activities=[dict(item_ids=[1], title="讲座", summary="地点：图书馆。")])
        key = ("x", BASE.url)
        for extra in ("报名截止17:00", "限60人", "改在B305", "扫码报名", ""):
            done = set()
            notes = {key: "海报补识：地点图书馆；" + extra}
            body = render_one(BASE, model=model, poster_notes=notes, published_ocr_out=done)[0]
            self.assertNotIn("海报补识：地点", body)
            self.assertEqual(done, {key})
            if extra:
                self.assertIn("海报补识：" + extra, body)
            else:
                self.assertNotIn("海报补识", body)
        text = "赛事发布网站为fake.example，中文论坛为https://example.org，微信公众号为VEX，参见细则.pdf。"
        self.assertEqual(report._sanitize_model_text(text), "微信公众号为VEX，参见细则.pdf。")
        self.assertEqual(report._sanitize_model_text("请以官方网站为准，切勿访问仿冒网站。"), "请以官方网站为准，切勿访问仿冒网站。")
        self.assertEqual(report._sanitize_model_text("官方网址：https://example.org。"), "")

    def test_email_requires_evidence_in_the_cited_notice(self):
        address = "help.team+ug@sjtu.edu.cn"
        row = replace(BASE, body_text=f"反馈邮箱：\n{address}\n。")
        other = replace(BASE, url=BASE.url + "/2", body_text="学院邮箱：other@example.org")
        model = dict(EMPTY, dropped_ids=[2],
                     highlights=[dict(item_ids=[1], summary=f"可发邮件至{address}。")],
                     academic=[dict(item_ids=[1], title="公示", summary=f"有疑问请联系{address}或致电123。",
                                    me_note="另询other@example.org", shss_note="反馈至fake@unverified.org")])
        body = report._render_structured_ai_digest(model, {1: [row], 2: [other]}, {"x": SOURCE}, [], [], False)[0]
        self.assertIn(f"可发邮件至{address}。", body)
        self.assertIn(f"联系{address}或致电123。", body)
        self.assertNotIn("other@", body)
        self.assertNotIn("fake@", body)
        self.assertNotIn("unverified.org", body)

    def test_explicit_drop_is_required_to_suppress_and_ocr_still_wins(self):
        row = replace(BASE, title="选课通知", body_text="补齐内容")
        key = (row.source_id, row.url)
        text = render_one(row, recent_unchanged={key}, poster_notes={key: "海报补识：限60人"})[0]
        self.assertIn("限60人", text)
        text = render_one(row, recent_unchanged={key}, model=dict(EMPTY, dropped_ids=[]),
                          poster_notes={key: "海报细节待补识"})[0]
        self.assertIn(row.url, text)

    def test_local_topic_priorities(self):
        cfg = json.loads((digest.ROOT / "sources.json").read_text(encoding="utf-8-sig"))
        titles = ["纯爱", "约*话题", "预约X射线仪器", "想发鹊桥了", "邮箱", "鹊桥二号卫星学术讲座", "github"]
        topics = report.filter_and_rank_shuiyuan_topics([dict(title=t) for t in titles], cfg)
        self.assertEqual([t["title"] for t in topics], [titles[i] for i in (4, 5, 6, 2, 0, 3)])
        self.assertFalse(cfg["shuiyuan_allow_gemini"])


class SlotQuality(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.state = self.enterContext(State(self.root))
        self.enterContext(patch.object(digest, "ROOT", self.root))
        self.enterContext(patch.dict(os.environ, {"WECOM_WEBHOOK": "mock"}, clear=True))
        self.enterContext(patch.object(digest, "valid_webhook", return_value=True))
        self.alert = self.enterContext(patch.object(digest, "send_alert"))
        self.enterContext(patch.object(digest, "_wait_for_werss_sync_if_running"))
        self.enterContext(patch.object(digest, "collect_shuiyuan", return_value=([], "failed", "离线")))
        with patch.object(sys, "argv", ["digest.py", "--once", "--slot", "evening"]):
            self.args = digest.parse_args()
        self.cfg = dict(websites=[CORE], wechat=[], initial_lookback_days=3, publish_enabled=True,
                        sogou_enabled=False, shuiyuan_url="https://example.org")

    def test_both_silent_slot_exits_retain_work(self):
        for web, wx, pending in [
            (Counter(failed=10), Counter(ok=16), []),
            (Counter(ok=2, failed=2, deferred=6), Counter(deferred=16), [object()]),
        ]:
            with self.subTest(web=web), patch("digest.collect_websites", return_value=web), \
                    patch("digest.collect_wechat", return_value=wx), patch("digest.order_items", return_value=pending), \
                    patch("digest.render", return_value=("标题", "空", [], {}, [], [])):
                self.alert.reset_mock()
                self.assertEqual(digest.run_slot(self.args, self.cfg, NOW, self.state, "evening", "slot"), 2)
                self.assertEqual(self.alert.call_args.args[1], "alert-collect-2026-12-17")
                self.assertIsNone(self.state.delivery("slot"))

    def test_cap_and_status(self):
        cfg = dict(self.cfg, websites=[dict(CORE, url=BASE.url)], overlap_hours=6)
        with patch("digest.monotonic", return_value=100), patch("digest.fetch", side_effect=OSError), \
                patch("digest.request_budget", wraps=digest.request_budget) as budget:
            stats = digest.collect_websites(self.state, cfg, NOW, deadline=500)
        self.assertEqual(budget.call_args.args[0], 145)
        self.assertEqual(stats, Counter(failed=1))

    def test_degraded_collection_delivers_usable_content_and_tracks_evidence(self):
        row = replace(BASE, title="选课通知", body_text="选课截止12月19日", attachments=[{"name": "指南.pdf"}])
        self.state.record("x", NOW, "ok", "", [row])
        with patch("digest.collect_websites", return_value=Counter(failed=10)), \
                patch("digest.collect_wechat", return_value=Counter(ok=16)), \
                patch("digest.attempt", return_value=0):
            self.assertEqual(digest.run_slot(self.args, self.cfg, NOW, self.state, "evening", "slot"), 0)
        self.assertEqual(self.state.delivery("slot")["status"], "pending")
        self.assertFalse(self.state.recent_published_keys(NOW))
        self.state.update_delivery("slot", "uncertain", "")
        self.assertFalse(self.state.recent_published_keys(NOW))
        self.state.resolve("slot", "submitted", submitted_at=NOW)
        for current, same in [(replace(row, excerpt="重排"), True), (replace(row, body_text="选课截止12月20日"), False),
                              (replace(row, attachments=[{"name": "附件.pdf"}]), False)]:
            keys = self.state.recent_published_keys(NOW, evidence=report.publication_evidence([current], NOW))
            self.assertEqual(("x", row.url) in keys, same)
        self.alert.assert_not_called()

    def test_collection_recovery_and_alert_failure(self):
        enqueue_slot(self.root, "current", "evening", NOW)
        self.alert.side_effect = OSError("模拟断网")
        with patch("digest.collect_websites", side_effect=[Counter(failed=10), Counter(ok=10)]), \
                patch("digest.collect_wechat", return_value=Counter(ok=16)):
            self.assertEqual(digest.run(self.args, self.cfg, NOW, self.state), 2)
            self.assertEqual(len(self.state.pending_slots()), 1)
            self.assertEqual(digest.run(self.args, self.cfg, NOW, self.state), 0)
            self.assertEqual(len(self.state.pending_slots()), 0)
        self.assertFalse(digest._is_collection_degraded(Counter(failed=10), Counter(ok=16), "ok"))
        self.assertFalse(digest._is_collection_degraded(Counter(), Counter(), "skipped"))
        self.assertTrue(digest._is_collection_degraded(Counter(ok=10), Counter(ok=1, deferred=2), "ok"))

    def test_stale_queue_never_discards_unresolved_delivery(self):
        for name in ("stale", "pending", "uncertain", "recent"):
            enqueue_slot(self.root, name, "noon", NOW - timedelta(hours=36 if name == "recent" else 37))
        for name in ("pending", "uncertain"):
            self.state.save_digest(name, "标题", "正文", [], queue=True)
            self.state.update_delivery(name, name, "")
        with patch("digest.run_slot", return_value=2) as run:
            self.assertEqual(digest.run(self.args, self.cfg, NOW, self.state), 2)
        self.assertEqual({c.args[5] for c in run.call_args_list}, {"pending", "uncertain", "recent"})
        self.assertEqual(len(self.state.pending_slots()), 3)

    def test_unlimited_real_receipts_and_protected_dedupe(self):
        first = replace(BASE, title="选课通知", body_text="第一版")
        rows = [first] + [replace(BASE, url=BASE.url+str(i)) for i in range(26)]
        self.state.save_digest("first", "题", "文", rows, queue=True, published_items=rows)
        self.state.update_delivery("first", "submitted", "", submitted_at=NOW - timedelta(hours=48))
        self.assertTrue(hasattr(self.state, "recent_published_keys"))
        self.assertEqual(len(self.state.recent_published_keys(NOW)), 27)
        self.assertFalse(self.state.recent_published_keys(NOW + timedelta(seconds=1)))
        self.state.record("x", NOW, "ok", "", [replace(first, body_text="补齐正文")])
        with patch.dict(os.environ, LLM_PROVIDER="openai_compat", OPENAI_API_KEY="mock"), \
                patch.object(report, "_call_openai_compat_digest", return_value=dict(EMPTY, poster_reads=[])) as api:
            for changes, keep in [({}, False), (dict(title="选课时间调整"), True),
                                  (dict(attachments=[{"name": "细则.pdf"}]), True),
                                  (dict(body_text="选课截止12月20日"), True)]:
                with self.subTest(changes=changes):
                    current = replace(first, **{"body_text": "补齐正文", **changes})
                    self.state.record("x", NOW, "ok", "", [current])
                    text = report.render(self.state, self.cfg, NOW, use_model=True)[1]
                    self.assertEqual(BASE.url in text, keep)
            self.assertTrue(api.called)

    def test_legacy_title_already_proves_course_start_but_not_new_deadline(self):
        first = replace(BASE, title="校企通选课《芯片上的大国食安》选课明日开启！")
        self.state.save_digest("legacy", "标题", "正文", [first], queue=True, published_items=[first])
        self.state.update_delivery("legacy", "submitted", "", submitted_at=NOW)
        for change, same in [(dict(body_text="补齐课程介绍"), True), (dict(body_text="选课截止12月20日"), False),
                             (dict(published_at="2026-12-18"), False)]:
            with self.subTest(change=change):
                evidence = report.publication_evidence([replace(first, **change)], NOW)
                keys = self.state.recent_published_keys(NOW, evidence=evidence)
                self.assertEqual(("x", first.url) in keys, same)
