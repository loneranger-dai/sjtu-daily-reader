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


def reply(status=200, text=""):
    response = Mock(status_code=status, text=text)
    data = {
        "academic": [{"item_ids": [1], "title": "选课", "summary": "请及时提交", "me_note": "", "shss_note": ""}],
        "activities": [], "humanities": [], "highlights": [], "dropped_ids": [],
        "poster_reads": [{"poster_id": 1, "details": "12月6日17时截止"}],
        "deadlines": [{"item_id": 1, "title": "报名截止", "due_date": "2026-12-06", "due_display": "12/06 17:00"}],
    }
    response.json.return_value = {
        "choices": [{"message": {"reasoning_content": "private reasoning", "content": json.dumps(data)}}],
        "usage": {"prompt_tokens": 123, "completion_tokens": 45},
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
        os.environ["LLM_PROVIDER"] = "invalid"
        with self.assertLogs(level="WARNING"):
            self.assertEqual(report.get_llm_provider(), "gemini")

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
        self.assertTrue(body["response_format"]["json_schema"]["strict"])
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
        self.assertEqual(self.post.call_args.kwargs["timeout"], (15, 80))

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
