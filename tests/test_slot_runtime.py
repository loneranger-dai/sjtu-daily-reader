import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import digest
from campus_digest.delivery import deliver
from campus_digest.state import State, enqueue_slot, run_lock


ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 6, 20, 30, tzinfo=ZoneInfo("Asia/Shanghai"))


class SlotRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.state = State(self.path)
        self.addCleanup(self.state.db.close)
        with patch.object(sys, "argv", ["digest.py", "--once", "--slot", "evening"]):
            self.args = digest.parse_args()
        self.config = json.loads((ROOT / "sources.json").read_text(encoding="utf-8-sig"))

    def test_staged_once_never_completes_a_production_slot(self):
        enqueue_slot(self.path, "2026-12-06-evening", "evening", NOW)
        with patch("digest.run_slot", return_value=0):
            digest.run(self.args, dict(self.config, publish_enabled=False), NOW, self.state)
        self.assertEqual(len(self.state.pending_slots()), 1)

    def test_unwritable_old_output_does_not_cancel_the_next_slot(self):
        for slot in ("noon", "evening"):
            enqueue_slot(self.path, "2026-12-06-" + slot, slot, NOW)
        with patch("digest.run_slot", side_effect=[PermissionError("locked"), 0]):
            self.assertNotEqual(digest.run(self.args, dict(self.config, publish_enabled=True), NOW, self.state), 0)
        self.assertEqual([row["slot"] for row in self.state.pending_slots()], ["noon"])

    def test_contention_does_not_report_a_successful_preview(self):
        with run_lock(self.path):
            rc = digest.run_with_slot_handoff(self.path, "preview", "noon", NOW, lambda: 0, is_once=False)
        self.assertNotEqual(rc, 0)

    def test_retry_only_poster_without_new_facts_does_not_create_an_outbox(self):
        self.args.report_only = True
        with patch("digest.ROOT", self.path), patch("digest.order_items", return_value=[object()]), patch(
            "digest.render", return_value=("标题", "仅覆盖状态", [], {"shuiyuan": [], "sogou": []}, [], [])
        ):
            rc = digest.run_slot(self.args, dict(self.config, publish_enabled=True), NOW, self.state, "noon", "empty")
        self.assertEqual((rc, self.state.delivery("empty")), (0, None))

    def test_process_interruption_outside_http_request_resumes_from_chunk_states(self):
        webhook = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=offline"
        for key, first_completed in [("before_request", False), ("after_ack", True)]:
            with self.subTest(key=key):
                self.state.save_digest(key, "标题", "通知", [], True)
                self.state.init_chunks(key, ["通知"])
                self.state.update_delivery(key, "uncertain", "分段推送进行中", increment=True)
                if first_completed:
                    self.state.update_chunk(key, 0, "submitted", "ok")
                with patch("campus_digest.delivery._post_wecom_text", return_value=(True, "ok")) as post:
                    self.assertEqual(deliver(self.state, key, webhook), "submitted")
                    self.assertEqual(post.call_count, 0 if first_completed else 1)

    @unittest.skipUnless(os.name == "nt", "Windows 服务启动脚本")
    def test_werss_launcher_propagates_exit_code_from_isolated_dummy_service(self):
        scripts = self.path / "scripts"
        scripts.mkdir()
        launcher = scripts / "start_we_mp_rss.ps1"
        shutil.copyfile(ROOT / "scripts" / launcher.name, launcher)
        (scripts / "run_we_mp_rss_safe.py").write_text("raise SystemExit(7)", encoding="utf-8")
        app = self.path / "we-mp-rss" / "app"
        app.mkdir(parents=True)
        (app / "web.py").write_text("", encoding="utf-8")
        envdir = self.path / "miniconda3" / "envs" / "we-mp-rss"
        # Windows venv uses Scripts/python.exe; the launcher expects Conda's top-level python.exe.
        envdir.mkdir(parents=True)
        (envdir / "pyvenv.cfg").write_text("home = " + str(Path(sys.base_prefix)) + "\n", encoding="utf-8")
        shim = Path(sys.executable)
        shutil.copyfile(shim, envdir / "python.exe")
        p = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                            "-File", str(launcher)], env={**os.environ, "USERPROFILE": str(self.path)},
                           capture_output=True, timeout=20)
        self.assertEqual(p.returncode, 7)

    def test_safe_werss_wrapper_forces_redis_loopback_even_when_env_sets_0000(self):
        import importlib.util
        import types

        spec = importlib.util.spec_from_file_location("run_we_mp_rss_safe", ROOT / "scripts" / "run_we_mp_rss_safe.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        redis_calls = []
        uvicorn_hosts = []

        fake_cfg = types.SimpleNamespace(
            args=types.SimpleNamespace(init="False", job="False"),
            get=lambda key, default=None: default,
        )
        fake_core = types.ModuleType("core")
        fake_core_cfg = types.ModuleType("core.config")
        fake_core_cfg.cfg = fake_cfg
        fake_core_print = types.ModuleType("core.print")
        fake_core_print.print_info = lambda *a, **k: None
        fake_core_print.print_success = lambda *a, **k: None
        fake_core_print.print_warning = lambda *a, **k: None

        fake_tools = types.ModuleType("tools")
        fake_redis = types.ModuleType("tools.redis_server")
        fake_redis.run_redis_server = lambda **kw: redis_calls.append(kw)

        fake_driver = types.ModuleType("driver")
        fake_auth = types.ModuleType("driver.auth")
        fake_auth.start_auth_service = lambda: None

        fake_uvicorn = types.ModuleType("uvicorn")

        class _FakeConfig:
            def __init__(self, app, host="127.0.0.1", port=8001, **kw):
                uvicorn_hosts.append(host)

        class _FakeServer:
            def __init__(self, cfg):
                self.cfg = cfg

            async def serve(self):
                return None

        fake_uvicorn.Config = _FakeConfig
        fake_uvicorn.Server = _FakeServer
        fake_uvicorn.run = lambda app, host="127.0.0.1", port=8001, **kw: uvicorn_hosts.append(host)

        injected = {
            "core": fake_core,
            "core.config": fake_core_cfg,
            "core.print": fake_core_print,
            "tools": fake_tools,
            "tools.redis_server": fake_redis,
            "driver": fake_driver,
            "driver.auth": fake_auth,
            "uvicorn": fake_uvicorn,
        }
        env_patch = {
            "WERSS_REDIS_ENABLED": "true",
            "REDIS_SERVER_HOST": "0.0.0.0",
            "HOST": "",
        }
        with patch.dict(sys.modules, injected), patch.dict(os.environ, env_patch, clear=False):
            mod.main()

        self.assertEqual(len(redis_calls), 1)
        self.assertEqual(redis_calls[0]["host"], "127.0.0.1")
        self.assertIsNone(redis_calls[0]["config_path"])
        self.assertEqual(uvicorn_hosts, ["127.0.0.1"])

    @unittest.skipUnless(os.name == "nt", "Windows 任务参数转义往返测试")
    def test_register_tasks_quotes_paths_with_spaces_and_trailing_backslash(self):
        import json as _json

        proj = self.path / "proj with space"
        scripts = proj / "scripts"
        venv_scripts = proj / ".venv" / "Scripts"
        custom_werss = self.path / "custom we rss"
        scripts.mkdir(parents=True)
        venv_scripts.mkdir(parents=True)
        custom_werss.mkdir(parents=True)
        (custom_werss / "web.py").write_text("", encoding="utf-8")
        shutil.copyfile(ROOT / "scripts" / "register_tasks.ps1", scripts / "register_tasks.ps1")
        # Dummy python.exe marker (only Test-Path is checked by register_tasks.ps1)
        (venv_scripts / "python.exe").write_text("", encoding="utf-8")
        # Dummy digest.py that echoes sys.argv as ASCII-safe JSON for real Python round-trip verification
        (proj / "digest.py").write_text(
            "import json, sys; print(json.dumps(sys.argv[1:], ensure_ascii=True))\n",
            encoding="utf-8",
        )
        # Dummy start_we_mp_rss.ps1 matching real parameter names, echoing received params as UTF-8 JSON
        (scripts / "start_we_mp_rss.ps1").write_text(
            'param([string]$AppDir="", [string]$PythonExe="", [string]$BindHost="", '
            '[string]$Port="", [string]$BaseUrl="", [string]$RedisEnabled="")\n'
            '[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n'
            '@{AppDir=$AppDir; BaseUrl=$BaseUrl} | ConvertTo-Json -Compress\n',
            encoding="utf-8",
        )

        # Run register_tasks.ps1 with mocked ScheduledTask cmdlets to capture exact task arguments
        capture_file = self.path / "captured.json"
        harness = (
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "$global:captured = [System.Collections.ArrayList]::new(); "
            "function New-ScheduledTaskAction { param($Execute, $Argument, $WorkingDirectory) "
            "  [pscustomobject]@{Execute=$Execute; Argument=$Argument; WorkingDirectory=$WorkingDirectory} }; "
            "function New-ScheduledTaskTrigger { param([switch]$Daily, $At, [switch]$AtLogOn, $User) @{} }; "
            "function New-ScheduledTaskSettingsSet { param([switch]$StartWhenAvailable, [switch]$AllowStartIfOnBatteries, "
            "  [switch]$DontStopIfGoingOnBatteries, $MultipleInstances, $RestartCount, $RestartInterval, $ExecutionTimeLimit) @{} }; "
            "function Register-ScheduledTask { param($TaskName, $Action, $Trigger, $Settings, $Description, [switch]$Force) "
            "  $null = $global:captured.Add([pscustomobject]@{TaskName=$TaskName; Execute=$Action.Execute; Argument=$Action.Argument}) }; "
            f"& '{scripts / 'register_tasks.ps1'}'; "
            f"$global:captured | ConvertTo-Json -Depth 4 | Set-Content -Path '{capture_file}' -Encoding UTF8"
        )
        trailing_dir = str(custom_werss) + "\\"
        base_url = "http://127.0.0.1:8009"
        env = {
            **os.environ,
            "WERSS_APP_DIR": trailing_dir,
            "WERSS_BASE_URL": base_url,
        }
        reg = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", harness],
            env=env,
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(reg.returncode, 0, reg.stderr.decode("utf-8", errors="replace"))
        tasks = {t["TaskName"]: t for t in _json.loads(capture_file.read_text(encoding="utf-8-sig"))}
        self.assertIn("SJTU-Daily-Radar-Noon", tasks)
        self.assertIn("SJTU-Daily-Radar-Evening", tasks)
        self.assertIn("SJTU-Daily-Radar-WeRSS", tasks)

        # Round-trip 1: real Python subprocess parsing Noon & Evening task Argument strings
        for name, expected_slot in [("SJTU-Daily-Radar-Noon", "noon"), ("SJTU-Daily-Radar-Evening", "evening")]:
            cmdline = f'"{sys.executable}" {tasks[name]["Argument"]}'
            py_proc = subprocess.run(cmdline, capture_output=True, timeout=20)
            self.assertEqual(py_proc.returncode, 0, py_proc.stderr.decode("utf-8", errors="replace"))
            argv = _json.loads(py_proc.stdout.decode("utf-8-sig").strip())
            self.assertEqual(
                argv,
                ["--once", "--slot", expected_slot, "--werss-app-dir", trailing_dir, "--werss-base-url", base_url],
            )

        # Round-trip 2: real PowerShell subprocess parsing WeRSS task Argument string
        ps_cmdline = f'powershell.exe {tasks["SJTU-Daily-Radar-WeRSS"]["Argument"]}'
        ps_proc = subprocess.run(ps_cmdline, capture_output=True, timeout=20)
        self.assertEqual(ps_proc.returncode, 0, ps_proc.stderr.decode("utf-8", errors="replace"))
        parsed = _json.loads(ps_proc.stdout.decode("utf-8-sig").strip())
        self.assertEqual(parsed["AppDir"], trailing_dir)
        self.assertEqual(parsed["BaseUrl"], base_url)

    def test_frozen_main_stops_before_handoff_collection_and_delivery(self):
        shutil.copyfile(ROOT / "sources.json", self.path / "sources.json")
        (self.path / ".env").write_text("MIGRATION_FREEZE=true\n", encoding="utf-8")
        with State(self.path / "data") as state, patch.object(digest, "ROOT", self.path), \
                patch.dict(os.environ, {}, clear=True), patch("digest.run_with_slot_handoff") as handoff, \
                patch("digest.collect_websites") as collect, patch("digest.deliver") as send:
            for flag in ("--once", "--send-test", "--retry-delivery"):
                for publish in ("true", "false"):
                    with self.subTest(flag=flag, publish=publish), patch.object(sys, "argv", ["digest.py", flag]):
                        os.environ["PUBLISH_ENABLED"] = publish
                        with self.assertLogs(level="ERROR") as logs:
                            self.assertEqual(digest.main(), 2)
                        self.assertIn("MIGRATION_FREEZE", str(logs.output))
                        for table in ("slot_queue", "outbox"):
                            self.assertEqual(state.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
            handoff.assert_not_called()
            collect.assert_not_called()
            send.assert_not_called()

    def test_migration_freeze_blocks_send_test_retry_and_once_publish(self):
        self.state.save_digest("d-freeze", "标题", "内容", [], queue=True)
        with patch.dict(os.environ, {"MIGRATION_FREEZE": "true", "WECOM_WEBHOOK": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=offline"}):
            with patch("campus_digest.delivery._post_wecom_text") as post:
                with patch.object(sys, "argv", ["digest.py", "--send-test"]):
                    self.assertEqual(digest.run(digest.parse_args(), dict(self.config, publish_enabled=False), NOW, self.state), 2)
                with patch.object(sys, "argv", ["digest.py", "--retry-delivery", "--date", "d-freeze"]):
                    self.assertEqual(digest.run(digest.parse_args(), dict(self.config, publish_enabled=False), NOW, self.state), 2)
                with patch.object(sys, "argv", ["digest.py", "--once", "--slot", "evening"]):
                    self.assertEqual(digest.run(digest.parse_args(), dict(self.config, publish_enabled=True), NOW, self.state), 2)
                post.assert_not_called()
