from copy import deepcopy
from datetime import datetime, timezone
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch

import requests

from campus_digest import report
from campus_digest.state import State
from campus_digest.types import Item


NOW = datetime(2026, 12, 6, tzinfo=timezone.utc)
CONFIG = {"websites": [{"id": "jwc", "category": "教务和馆务", "name": "教务处"}], "wechat": []}


def reply(status=200, text="", *, data=None, finish_reason="stop", usage=None):
    response = Mock(status_code=status, text=text)
    if data is None:
        data = {
            "academic": [{"item_ids": [1], "title": "选课", "summary": "请及时提交", "me_note": "", "shss_note": ""}],
            "activities": [], "humanities": [], "highlights": [], "dropped_ids": [],
            "poster_reads": [{"poster_id": 1, "details": "12月6日17时截止"}],
            "deadlines": [{"item_id": 1, "title": "报名截止", "due_date": "2026-12-06", "due_display": "12/06 17:00"}],
        }
    choice = {"message": {"reasoning_content": "private reasoning", "content": json.dumps(data)}}
    if finish_reason is not None:
        choice["finish_reason"] = finish_reason
    response.json.return_value = {
        "choices": [choice],
        "usage": {"prompt_tokens": 123, "completion_tokens": 45} if usage is None else usage,
    }
    return response


class CompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"LLM_PROVIDER": "openai_compat", "OPENAI_API_KEY": "offline-key"}, clear=True))
        self.session = self.enterContext(patch.object(report.requests, "Session")).return_value.__enter__.return_value
        self.post = self.session.post
        self.post.return_value = reply()
        self.sleep = self.enterContext(patch.object(report, "sleep"))
        self.enterContext(patch.object(report, "monotonic", return_value=0))
        self.enterContext(patch.object(report, "_wait_local_proxy_ready", side_effect=AssertionError))
        self.item = Item("jwc", "https://example.org/original", "选课报名", "2026-12-06", NOW.isoformat(),
                         body_text="报名截止 2026年12月6日 17:00")

    def generate(self, deadline=900):
        topics = [{"id": 7, "title": "private-topic", "url": "https://example.org/private"}]
        return report.build_gemini_digest([([self.item], False)], CONFIG, NOW, "evening", topics, [], deadline=deadline)

    def test_provider_selection(self):
        self.assertTrue(report.is_ai_configured(CONFIG))
        self.assertFalse(report.is_ai_configured({"gemini_enabled": False}))
        os.environ["OPENAI_API_KEY"] = " "
        self.assertFalse(report.is_ai_configured(CONFIG))
        self.assertIsNone(self.generate()[0])
        self.post.assert_not_called()
        # 空值保持默认 gemini 兼容 Windows；非空非法值绝不跨供应商回退到 Gemini
        os.environ["LLM_PROVIDER"] = ""
        self.assertEqual(report.get_llm_provider(), "gemini")
        os.environ.update(LLM_PROVIDER="bailian_typo", GEMINI_API_KEY="fake-gem", OPENAI_API_KEY="fake-oa")
        with self.assertLogs(level="WARNING"):
            self.assertEqual(report.get_llm_provider(), "invalid")
        with self.assertLogs(level="WARNING"):
            self.assertFalse(report.is_ai_configured(CONFIG))
        with patch.object(report, "_call_google_digest", side_effect=AssertionError("must not cross-fallback")), \
                self.assertLogs(level="WARNING"):
            text, *_ = self.generate()
        self.assertIsNone(text)
        self.post.assert_not_called()

    def test_schema_recursive_without_mutation(self):
        original = deepcopy(report.GEMINI_DIGEST_SCHEMA)
        schema = report.normalize_strict_schema(original)
        self.assertEqual(original, report.GEMINI_DIGEST_SCHEMA)
        self.assertEqual(set(schema["required"]), set(original["properties"]))
        for name in ("academic", "humanities", "activities", "deadlines", "poster_reads"):
            obj = schema["properties"][name]["items"]
            self.assertIs(obj["additionalProperties"], False)
            self.assertEqual(set(obj["required"]), set(obj["properties"]))
        for defs in ("definitions", "$defs"):
            for union in ("anyOf", "oneOf"):
                nested = {defs: {"x": {union: [{"type": "object"}]}}}
                obj = report.normalize_strict_schema(nested)[defs]["x"][union][0]
                self.assertEqual(obj["required"], [])
                self.assertFalse(obj["additionalProperties"])

    def test_multimodal_isolation_and_deadline(self):
        self.item.images = ["https://example.org/a.png", "https://example.org/b.png"]
        images = [("image/png", b"one"), ("image/jpeg", b"two")]
        with patch.object(report, "download_poster_images", return_value=images), \
                patch.object(report, "_prepare_openai_image", side_effect=images), self.assertLogs(level="INFO") as logs:
            text, items, meta, done, pending, status = self.generate()
        self.assertEqual((items, done, pending), ([self.item], [self.item], []))
        self.assertIn(self.item.url, text)
        self.assertEqual(meta["deadlines"][0]["url"], self.item.url)
        self.assertIn("private-topic", text)
        self.assertNotIn("private reasoning", text)
        self.assertIn("thinking=true", status)
        self.assertIn("prompt_tokens=123 completion_tokens=45", str(logs.output))
        self.assertNotIn("offline-key", str(logs.output))
        self.assertFalse(self.session.trust_env)
        request = self.post.call_args.kwargs
        self.assertEqual(request["timeout"], (15, 180))
        self.assertFalse(request["allow_redirects"])
        body = request["json"]
        self.assertNotIn("private-topic", str(body))
        self.assertNotIn("example.org/private", str(body))
        self.assertTrue(body["enable_thinking"])
        # P1-01: 含图多模态请求直接走 json_object 并在首轮系统提示词中附完整 Schema
        self.assertEqual(body["response_format"], {"type": "json_object"})
        self.assertIn("sogou_picks", body["messages"][0]["content"])
        self.assertIn("poster_reads", body["messages"][0]["content"])
        parts = body["messages"][1]["content"]
        self.assertEqual([p["image_url"]["url"] for p in parts if p["type"] == "image_url"],
                         ["data:image/png;base64,b25l", "data:image/jpeg;base64,dHdv"])

    def test_render_retries_reported_poster_without_gemini_key(self):
        self.item.images = ["https://example.org/poster.png"]
        config = {**CONFIG, "initial_lookback_days": 2}
        with TemporaryDirectory() as folder, State(Path(folder)) as state:
            state.record("jwc", NOW, "ok", "", [self.item])
            state.save_digest("earlier", "earlier", self.item.url, [self.item], queue=True)
            state.update_delivery("earlier", "submitted", "ok")
            state.mark_poster_pending([self.item], NOW)
            self.assertFalse(report.order_items(state, config, NOW))
            image = ("image/png", b"placeholder")
            with patch.object(report, "download_poster_images", return_value=[image]), \
                    patch.object(report, "_prepare_openai_image", return_value=image):
                _, body, _, _, pending, done = report.render(state, config, NOW, use_model=True, slot="noon")
            self.assertIn("qwen3.7-plus", body)
            self.assertEqual([item.url for item in done], [self.item.url])
            self.assertFalse(pending)

    def test_endpoint_and_budget(self):
        os.environ.update(OPENAI_BASE_URL="https://example.org/v1/chat/completions/", OPENAI_ENABLE_THINKING="false")
        self.generate(100)
        self.assertEqual(self.post.call_args.args[0], "https://example.org/v1/chat/completions")
        self.assertFalse(self.post.call_args.kwargs["json"]["enable_thinking"])
        # 纯文本首轮保留严格 json_schema
        self.assertTrue(self.post.call_args.kwargs["json"]["response_format"]["json_schema"]["strict"])
        # P1-08: 100s 总剩余扣除 50s 投递预留和 15s 建连后，读取超时为 35s
        self.assertEqual(self.post.call_args.kwargs["timeout"], (15.0, 35.0))

    def test_p109_openai_base_url_validation(self):
        self.assertEqual(report._validate_openai_base_url("https://example.org/v1"), "https://example.org/v1/chat/completions")
        self.assertEqual(report._validate_openai_base_url("https://example.org/v1/"), "https://example.org/v1/chat/completions")
        self.assertEqual(
            report._validate_openai_base_url("https://example.org/v1/chat/completions/"),
            "https://example.org/v1/chat/completions",
        )
        for bad in (
            "http://example.org/v1",
            "https://example.org/v1?x=1",
            "https://example.org/v1#frag",
            "https://user:pass@example.org/v1",
            "ftp://example.org/v1",
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                report._validate_openai_base_url(bad)
        with patch.dict(os.environ, {"OPENAI_ALLOW_INSECURE_HTTP": "true"}):
            self.assertEqual(
                report._validate_openai_base_url("http://127.0.0.1:8080/v1"),
                "http://127.0.0.1:8080/v1/chat/completions",
            )

    def test_p101_and_p102_finish_reason_usage_and_schema_repair(self):
        # finish_reason=length / content_filter 即使 JSON 完整也必须拒绝
        for bad_reason in ("length", "content_filter"):
            self.post.reset_mock()
            self.post.return_value = reply(finish_reason=bad_reason)
            self.assertIsNone(self.generate()[0])
            self.post.assert_called_once()

        # usage 非数字不得丢弃有效日报
        self.post.reset_mock()
        self.post.return_value = reply(usage={"prompt_tokens": "bad", "completion_tokens": None})
        with self.assertLogs(level="WARNING"):
            text, *_ = self.generate()
        self.assertIsNotNone(text)

        # choices=[] 与 content=None 直接拒绝不浪费修复请求
        for bad_payload in ({"choices": []}, {"choices": [{"finish_reason": "stop", "message": {"content": None}}]}):
            self.post.reset_mock()
            resp = Mock(status_code=200, text="")
            resp.json.return_value = bad_payload
            self.post.return_value = resp
            self.assertIsNone(self.generate()[0])
            self.post.assert_called_once()

        # HTTP 200 缺 poster_reads 或字段类型异常 -> 预算充足时最多修复一次，成功即采用
        missing_pr = {
            "academic": [{"item_ids": [1], "title": "选课", "summary": "请及时提交"}],
            "activities": [], "humanities": [], "highlights": [], "dropped_ids": [],
        }
        wrong_type = {**missing_pr, "poster_reads": [], "deadlines": "not-a-list"}
        for broken in (missing_pr, wrong_type):
            self.post.reset_mock()
            self.post.side_effect = [reply(data=broken), reply()]
            text, *_ = self.generate()
            self.assertIsNotNone(text)
            self.assertEqual(self.post.call_count, 2)
        # 修复仍失败则安全降级，绝不循环
        self.post.reset_mock()
        self.post.side_effect = [reply(data=missing_pr), reply(data=missing_pr)]
        self.assertIsNone(self.generate()[0])
        self.assertEqual(self.post.call_count, 2)

    def test_p103_model_invented_urls_stripped_from_all_free_text(self):
        self.item.url = "https://jwc.sjtu.edu.cn/info/(a(1))?id=__real__&v=2"
        self.item.images = ["https://example.org/p.png"]
        data = {
            "highlights": [{"item_ids": [1], "summary": "点击 [虚假入口](https://evil.example/h) 请访问fake.example/form"}],
            "academic": [{
                "item_ids": [1],
                "title": "选课通知 <https://evil.example/t>详情fake.example/t",
                "summary": "见细则.pdf、12.15，报名https://fake.example/form，12月15日17:00截止 或 www.evil.example/w 与 signup.evil.cn/f",
                "me_note": "机动前往fake.example/me，填写",
                "shss_note": "人文查看fake.example/shss；复核 fake.evil.org/shss",
            }],
            "activities": [], "humanities": [], "dropped_ids": [],
            "poster_reads": [{"poster_id": 1, "details": "12月6日17:00截止，报名见fake.example/ocr"}],
            "sogou_picks": [{"idx": 1, "note": "详情fake.example/sg"}],
            "deadlines": [{"item_id": 1, "title": "报名截止见fake.example/ddl", "due_date": "2026-12-06"}],
        }
        self.post.return_value = reply(data=data)
        sogou = [{"account": "交大某号", "title": "讲座", "url": "https://weixin.sogou.com/link?url=real_sg"}]
        image = ("image/png", b"img")
        with patch.object(report, "download_poster_images", return_value=[image]), \
                patch.object(report, "_prepare_openai_image", return_value=image):
            text, _, meta, *_ = report.build_gemini_digest([([self.item], False)], CONFIG, NOW, "evening", [], sogou, deadline=900)
        self.assertIsNotNone(text)
        self.assertNotIn("fake.example", text)
        self.assertNotIn("fake.example", str(meta))
        self.assertEqual(meta["deadlines"][0]["title"], "报名截止见")
        self.assertEqual(meta["deadlines"][0]["url"], self.item.url)
        self.assertIn("，12月15日17:00截止", text)
        self.assertIn("12.15", text)
        self.assertNotIn("evil.example", text)
        self.assertNotIn("evil.cn", text)
        self.assertNotIn("evil.org", text)
        self.assertIn("细则.pdf", text)
        self.assertIn(self.item.url, text)
        self.assertIn("https://weixin.sogou.com/link?url=real_sg", text)

    def test_mixed_url_punctuation_and_attachments(self):
        self.assertEqual(report._sanitize_model_text("请访问fake.example/form"), "请访问")
        for url in ("www.fake.example/form", "fake.example/form", "https://fake.example/form"):
            for sep in "，。；、！？（）()》」]\"'<>":
                with self.subTest(url=url, sep=sep):
                    self.assertEqual(report._sanitize_model_text(f"报名{url}{sep}12月15日17:00截止"),
                                     f"报名{sep}12月15日17:00截止")
        self.assertEqual(report._sanitize_model_text("[细则.pdf](https://fake.example/(form))，12.15"), "细则.pdf，12.15")

    def test_p104_long_summary_without_ocr_deadline_still_publishes_and_tracks_ocr(self):
        self.item.images = ["https://example.org/p.png"]
        long_summary = "本次选课面向全体本科生开放，涵盖通识课程、专业必修及实验课，请各位同学提前登录教学信息服务网核对培养计划。"
        self.assertGreater(len(long_summary), 35)
        data = {
            "academic": [{"item_ids": [1], "title": "选课通知", "summary": long_summary, "me_note": "", "shss_note": ""}],
            "activities": [], "humanities": [], "highlights": [], "dropped_ids": [],
            "poster_reads": [{"poster_id": 1, "details": "12月15日17:00报名截止"}],
            "deadlines": [],
        }
        self.post.return_value = reply(data=data)
        image = ("image/png", b"img")
        with patch.object(report, "download_poster_images", return_value=[image]), \
                patch.object(report, "_prepare_openai_image", return_value=image):
            text, _, _, done, pending, _ = self.generate()
        self.assertIn("海报补识：12月15日17:00报名截止", text)
        self.assertEqual(done, [self.item])
        self.assertEqual(pending, [])

        # 若摘要本身已完整包含识图文字，则不重复打印“海报补识：”且仍记为完成
        data_dup = deepcopy(data)
        data_dup["academic"][0]["summary"] = long_summary + " 12月15日17:00报名截止。"
        self.post.return_value = reply(data=data_dup)
        with patch.object(report, "download_poster_images", return_value=[image]), \
                patch.object(report, "_prepare_openai_image", return_value=image):
            text2, _, _, done2, _, _ = self.generate()
        self.assertNotIn("海报补识：", text2)
        self.assertEqual(done2, [self.item])

    def test_strict_connect_read_reserve_and_infinite_usage(self):
        self.post.return_value = reply(usage={"completion_tokens": float("inf")})
        for reserve in (50.0, 78.0):
            for budget in (15.0, 16.0, 19.99, 20.0, 22.5, 34.0, 60.0):
                remaining = reserve + budget
                self.post.reset_mock()
                with self.subTest(reserve=reserve, remaining=remaining):
                    def generate():
                        return report._call_openai_compat_digest(
                            "model", "offline", False, "prompt", [], remaining, delivery_reserve=reserve
                        )
                    if budget < 20.0:
                        with self.assertRaises(TimeoutError):
                            generate()
                        self.post.assert_not_called()
                    else:
                        with self.assertLogs(level="WARNING"):
                            self.assertTrue(generate()["academic"])
                        self.post.assert_called_once()
                        connect, read = self.post.call_args.kwargs["timeout"]
                        self.assertGreaterEqual(connect, 5.0)
                        self.assertGreaterEqual(read, 15.0)
                        self.assertLessEqual(connect + read, remaining - reserve)
        self.post.reset_mock()
        with patch.dict(os.environ, OPENAI_TIMEOUT_SEC="14"):
            self.assertIsNone(self.generate()[0])
        self.post.assert_not_called()

    def test_p108_budget_floor_and_post_image_recheck(self):
        # 剩余不足投递预留与最小连接、读取预算时直接中止。
        self.assertIsNone(self.generate(64)[0])
        self.post.assert_not_called()

        # 图片下载与压缩耗尽预算后，不再发起模型请求
        self.item.images = ["https://example.org/p.png"]
        clock = [0.0]

        def slow_prep(mime, raw):
            clock[0] = 850.0
            return mime, raw

        with patch.object(report, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(report, "download_poster_images", return_value=[("image/png", b"img")]), \
                patch.object(report, "_prepare_openai_image", side_effect=slow_prep):
            self.assertIsNone(self.generate(900)[0])
        self.post.assert_not_called()

    def test_schema_downgrade_once(self):
        self.post.side_effect = [reply(400, "unsupported json_schema"), reply()]
        self.assertTrue(self.generate()[0])
        self.assertEqual([c.kwargs["json"]["response_format"]["type"] for c in self.post.call_args_list],
                         ["json_schema", "json_object"])
        self.post.reset_mock()
        self.post.side_effect = [reply(400, "response_format")] * 3
        self.assertIsNone(self.generate()[0])
        self.assertEqual(self.post.call_count, 2)

    def test_nonretryable_and_malformed(self):
        malformed = reply()
        malformed.json.return_value = {"choices": [{"message": {"reasoning_content": "{}"}}]}
        for response in (reply(400, "bad model"), reply(401), reply(403), reply(307), malformed):
            self.post.reset_mock()
            self.post.return_value = response
            self.assertIsNone(self.generate()[0])
            self.post.assert_called_once()

    def test_transient_budget_and_cap(self):
        for failure in (reply(429), reply(503), requests.ReadTimeout(), requests.ConnectTimeout()):
            self.sleep.reset_mock()
            self.post.side_effect = [failure, failure, reply()]
            self.assertTrue(self.generate()[0])
            self.assertEqual(self.sleep.call_args_list, [call(4), call(12)])
            self.post.reset_mock()
            self.sleep.reset_mock()
            self.post.side_effect = [failure, reply()]
            self.assertIsNone(self.generate(119)[0])
            self.post.assert_called_once()
            self.sleep.assert_not_called()
        self.post.reset_mock()
        self.post.side_effect = [reply(500)] * 4
        self.assertIsNone(self.generate()[0])
        self.assertEqual(self.post.call_count, 3)

    def test_no_pillow_size_guard(self):
        with patch.dict("sys.modules", {"PIL": None}):
            self.assertEqual(report._prepare_openai_image("image/png", b"raw"), ("image/png", b"raw"))
            with self.assertLogs(level="WARNING"):
                self.assertIsNone(report._prepare_openai_image("image/png", bytes(7_000_001)))

    def test_pillow_resize_and_corrupt(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow unavailable")
        for width, padding in ((2000, 0), (800, 7_000_001)):
            buf = BytesIO()
            Image.new("RGBA", (width, 400)).save(buf, "PNG")
            mime, raw = report._prepare_openai_image("image/png", buf.getvalue() + bytes(padding))
            self.assertEqual(mime, "image/jpeg")
            with Image.open(BytesIO(raw)) as image:
                self.assertEqual(image.mode, "RGB")
                self.assertEqual(image.size, (1600, 320) if width == 2000 else (800, 400))
        self.assertIsNone(report._prepare_openai_image("image/png", b"invalid"))
