import contextlib
import importlib.util
import io
import os
from pathlib import Path
import re
import sys
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class DeployConfigTests(unittest.TestCase):
    def test_safe_werss_wrapper_never_prints_environment_secrets(self):
        spec = importlib.util.spec_from_file_location(
            "run_we_mp_rss_safe_env_check", ROOT / "scripts" / "run_we_mp_rss_safe.py"
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        fake_cfg = types.SimpleNamespace(
            args=types.SimpleNamespace(init="False", job="False"),
            get=lambda key, default=None: default,
        )
        fake_core = types.ModuleType("core")
        fake_core_cfg = types.ModuleType("core.config")
        fake_core_cfg.cfg = fake_cfg
        fake_core_print = types.ModuleType("core.print")
        fake_core_print.print_info = lambda *a, **k: print(*a)
        fake_core_print.print_success = lambda *a, **k: print(*a)
        fake_core_print.print_warning = lambda *a, **k: print(*a)

        fake_driver = types.ModuleType("driver")
        fake_auth = types.ModuleType("driver.auth")
        fake_auth.start_auth_service = lambda: None

        fake_uvicorn = types.ModuleType("uvicorn")

        class _FakeConfig:
            def __init__(self, *a, **k):
                pass

        class _FakeServer:
            def __init__(self, cfg):
                pass

            async def serve(self):
                return None

        fake_uvicorn.Config = _FakeConfig
        fake_uvicorn.Server = _FakeServer
        fake_uvicorn.run = lambda *a, **k: None

        injected = {
            "core": fake_core,
            "core.config": fake_core_cfg,
            "core.print": fake_core_print,
            "driver": fake_driver,
            "driver.auth": fake_auth,
            "uvicorn": fake_uvicorn,
        }
        canary = "CANARY_SECRET_VALUE_998877"
        env_patch = {
            "CANARY_SECRET_KEY": canary,
            "WERSS_REDIS_ENABLED": "False",
            "HOST": "0.0.0.0",
        }
        buf_out, buf_err = io.StringIO(), io.StringIO()
        with patch.dict(sys.modules, injected), patch.dict(os.environ, env_patch, clear=False):
            with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
                mod.main()

        combined = buf_out.getvalue() + buf_err.getvalue()
        self.assertNotIn(canary, combined)
        self.assertNotIn("CANARY_SECRET_KEY", combined)

    def test_deploy_templates_enforce_security_and_lf_line_endings(self):
        entrypoint_bytes = (ROOT / "deploy" / "werss-entrypoint.sh").read_bytes()
        self.assertNotIn(b"\r\n", entrypoint_bytes, "Linux shell entrypoint must use LF line endings")
        entrypoint_text = entrypoint_bytes.decode("utf-8")
        self.assertIn("run_we_mp_rss_safe.py", entrypoint_text)
        self.assertNotIn("python3 main.py", entrypoint_text)
        self.assertIn("SAVED_BROWSER_TYPE", entrypoint_text)
        self.assertLess(entrypoint_text.index("SAVED_BROWSER_TYPE="), entrypoint_text.index("source /app/environment.sh"))
        self.assertGreater(entrypoint_text.index('export BROWSER_TYPE="${SAVED_BROWSER_TYPE}"'), entrypoint_text.index("source /app/environment.sh"))

        preflight = (ROOT / "deploy" / "preflight_check.sh").read_text(encoding="utf-8")
        self.assertIn("radar:radar", preflight)
        self.assertIn("sudo -u radar", preflight)

        guide = (ROOT / "deploy" / "CLOUD_DEPLOY.md").read_text(encoding="utf-8")
        for token in ("slot_queue", "MIGRATION_FREEZE", "sha256sum -c", "trap ", "set -euo pipefail", ".venv.next"):
            self.assertIn(token, guide)

        compose = (ROOT / "deploy" / "docker-compose.werss.yml").read_text(encoding="utf-8")
        self.assertIn('"127.0.0.1:8001:8001"', compose)
        self.assertIn('WERSS_REDIS_ENABLED: "False"', compose)
        self.assertIn("privileged: false", compose)
        self.assertIn("no-new-privileges:true", compose)
        self.assertIn("max-size:", compose)
        for setting in ('shm_size: "256m"', 'init: true', 'mem_limit: 1500m', 'memswap_limit: 2048m'):
            self.assertIn(setting, compose)
        self.assertIn("@sha256:", compose)
        self.assertNotIn("6379:", compose)

        service = (ROOT / "deploy" / "systemd" / "sjtu-radar@.service").read_text(encoding="utf-8")
        self.assertIn("User=radar", service)
        self.assertIn("UMask=0077", service)
        self.assertIn("TimeoutStartSec=1100", service)
        self.assertNotIn("flock", service)

    def test_release_scopes_permissions_and_checks_rollback(self):
        guide = (ROOT / "deploy/CLOUD_DEPLOY.md").read_text(encoding="utf-8")
        self.assertNotRegex(guide, r"(?m)^\s*(?:sudo )?ch(?:mod|grp) -R .+ (?:/opt/sjtu-daily-reader|\.)(?:/)?\s*$")
        self.assertIn('sudo chgrp -R radar "${code[@]}"', guide)
        self.assertIn('sudo -u radar bash -c \'head -n 40 "$1"/out/*.preview.txt\' _ "$trial"', guide)
        rollback, release = guide.split("### 5.1", 1)[1].split("### 5.2", 1)
        self.assertNotIn("assert ", rollback)
        self.assertIn("raise SystemExit(1)", rollback)
        self.assertIn("/var/lib/sjtu-radar/last_good_sha", release)
        self.assertRegex(release, r"if ! mv -T \.venv.next \.venv; then\s+mv -T \.venv.prev \.venv")
        self.assertIn("sudo bash deploy/preflight_check.sh", release)
        preflight = (ROOT / "deploy/preflight_check.sh").read_bytes()
        self.assertNotIn(b"\r", preflight)
        for token in (b"for dir in data logs out", b"radar:radar 700", b"sudo -u radar test -r /opt/sjtu-daily-reader/sources.json"):
            self.assertIn(token, preflight)

    def test_public_files_only(self):
        deploy = ROOT / "deploy"
        templates = [
            deploy / name for name in ("preflight_check.sh", "werss-entrypoint.sh", "CLOUD_DEPLOY.md",
                                       "werss-config.example.yaml", "docker-compose.werss.yml")
        ]
        templates.extend((deploy / "systemd").glob("sjtu-radar*"))
        templates.extend([ROOT / ".env.example", ROOT / ".gitattributes", ROOT / ".gitignore",
                          ROOT / "tests/test_openai_compat.py", Path(__file__)])
        forbidden = re.compile(
            r"\b(?!127\.0\.0\.1\b|0\.0\.0\.0\b)(?:\d{1,3}\.){3}\d{1,3}\b"
            r"|sk-[\w-]{20,}|AIza[\w-]{30,}|gh[pousr]_\w{20,}|github_pat_[\w_]{20,}"
            r"|-----BEGIN (?:RSA |OPENSSH )?PRIVATE KEY-----|webhook/send\?key=[\w-]{15,}"
            r"|^(?:OPENAI_API_KEY|GEMINI_API_KEY|WECOM_WEBHOOK|SHUIYUAN_API_KEY)=\S", re.M
        )
        for path in templates:
            raw = path.read_bytes()
            if path.suffix in {".sh", ".service", ".timer"}:
                self.assertFalse(b"\r" in raw, path.name)
            self.assertFalse(forbidden.search(raw.decode("utf-8")), path.name)

    def test_cleanup_scopes(self):
        cleanup = (ROOT / "deploy/systemd/sjtu-radar-cleanup.service").read_text(encoding="utf-8")
        for directory, suffix in (("logs", "log"), ("out", "txt")):
            self.assertIn(f'if [ -d {directory} ]; then find {directory}', cleanup)
            self.assertIn(f'-name "*.{suffix}"', cleanup)
        self.assertNotIn(".ics", cleanup)


if __name__ == "__main__":
    unittest.main()
