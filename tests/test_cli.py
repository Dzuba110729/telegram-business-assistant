from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tg_assistant.cli import main


ROOT = Path(__file__).resolve().parents[1]
CONFIG_KEYS = (
    "APP_MODE", "AI_ENABLED", "ABSENCE_ENABLED", "TELEGRAM_BOT_TOKEN",
    "ANNA_TELEGRAM_ID", "CHANNEL_CHAT_ID", "CHANNEL_URL", "PRIVATE_CHAT_ID",
    "PRIVATE_CHAT_INVITE_URL", "START_MATERIALS_CHAT_ID", "APP_TIMEZONE",
    "DATABASE_PATH", "BACKUP_PATH", "PYTHONPATH",
    "TELEGRAM_TEST_ENABLED", "TEST_BOT_ID", "TEST_CLIENT_ID",
    "TEST_EXCLUDED_CLIENT_ID", "TEST_RUNTIME_DIR", "TEST_BUSINESS_CONNECTION_ID",
    "DIRECT_AUDIENCE", "DIRECT_CLIENT_IDS", "BUSINESS_AUDIENCE", "BUSINESS_CLIENT_IDS",
)
EXPECTED = {
    "status": "ok", "implemented_step": 9, "mode": "test", "network": "disabled",
    "telegram_polling": False, "ai_enabled": False, "absence_enabled": False,
}


class CliTests(unittest.TestCase):
    def run_cli(self, *args, environment=None, module=False):
        env = {key: value for key, value in os.environ.items() if key not in CONFIG_KEYS}
        env.update(environment or {})
        script = Path(sys.executable).parent / "tg-assistant"
        # Development installs have the console script. The relocatable service
        # deliberately omits build-machine shebangs and runs python -I -B -m.
        command = ([sys.executable, "-I", "-B", "-m", "tg_assistant"] if module or not script.exists()
                   else [str(script)])
        with tempfile.TemporaryDirectory() as directory:
            return subprocess.run(
                [*command, *map(str, args)], cwd=directory, env=env,
                capture_output=True, text=True, timeout=10,
            )

    def test_installed_cli_runs_from_outside_repository(self):
        result = self.run_cli("--config", ROOT / "config.example.toml")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(json.loads(result.stdout), EXPECTED)

    def test_module_runs_with_no_file_and_no_credentials(self):
        result = self.run_cli(module=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), EXPECTED)

    def test_missing_file_returns_error_instead_of_silent_defaults(self):
        result = self.run_cli("--config", "/missing-test-directory/config.toml")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("Не удалось прочитать", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_invalid_configuration_and_parse_errors_do_not_expose_values(self):
        secret = "SYNTHETIC_SECRET_DO_NOT_LOG"
        for content in (
            f'TELEGRAM_BOT_TOKEN = "{secret}"',
            f'PRIVATE_CHAT_INVITE_URL = "https://example.test/{secret}"',
            f'TELEGRAM_BOT_TOKEN = "{secret}\n',
            f'{secret} = true',
        ):
            with self.subTest(content=content), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.toml"
                path.write_text(content, encoding="utf-8")
                result = self.run_cli("--config", path)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertNotIn(secret, result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_no_network_even_when_token_is_configured(self):
        # Это проверка офлайн-контракта CLI, а не приёмка сетевого подключения.
        stdout, stderr = StringIO(), StringIO()
        with (
            patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "123456:ONLY_A_TEST_TOKEN"},
                       clear=True),
            patch("socket.socket", side_effect=AssertionError("Network is forbidden")),
            patch("socket.getaddrinfo", side_effect=AssertionError("DNS is forbidden")),
            redirect_stdout(stdout), redirect_stderr(stderr),
        ):
            code = main([])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout.getvalue()), EXPECTED)
        self.assertEqual(stderr.getvalue(), "")

    def test_activation_attempts_return_error(self):
        for environment in (
            {"APP_MODE": "production"}, {"AI_ENABLED": "true"},
            {"ABSENCE_ENABLED": "true"},
        ):
            with self.subTest(environment=environment):
                result = self.run_cli(environment=environment)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertNotIn("Traceback", result.stderr)

    def test_storage_cli_init_and_readonly_check_from_outside_repository(self):
        with tempfile.TemporaryDirectory(prefix="tg-assistant-cli-") as directory:
            path = Path(directory) / "synthetic.sqlite3"
            result = self.run_cli("--storage-check", "--database", path)
            self.assertEqual(result.returncode, 4)
            self.assertFalse(path.exists())
            for action in ("--storage-init", "--storage-init", "--storage-check"):
                with self.subTest(action=action):
                    result = self.run_cli(action, "--database", path)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout), {
                        "status": "ok", "schema_version": 8, "integrity": "ok",
                        "foreign_keys": True, "network": "disabled",
                    })
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_default_cli_never_creates_configured_database(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "not_created.sqlite3"
            result = self.run_cli(environment={"DATABASE_PATH": str(path)})
            self.assertEqual(result.returncode, 0)
            self.assertEqual(json.loads(result.stdout), EXPECTED)
            self.assertFalse(path.exists())

    def test_storage_commands_do_not_use_network_or_implicitly_read_secrets(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "synthetic.sqlite3"
            for action in ("--storage-init", "--storage-check"):
                stdout, stderr = StringIO(), StringIO()
                with (
                    patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "123456:ONLY_TEST",
                                            "TELEGRAM_TEST_ENABLED": "true", "TEST_RUNTIME_DIR": directory}, clear=True),
                    patch("socket.socket", side_effect=AssertionError("Network forbidden")),
                    patch("socket.getaddrinfo", side_effect=AssertionError("DNS forbidden")),
                    redirect_stdout(stdout), redirect_stderr(stderr),
                ):
                    code = main([action, "--database", str(path)])
                self.assertEqual(code, 0, stderr.getvalue())
                self.assertEqual(json.loads(stdout.getvalue())["network"], "disabled")
                self.assertEqual(stderr.getvalue(), "")

    def test_storage_cli_path_config_and_argument_failures_are_safe(self):
        secret = "SYNTHETIC_SECRET_DO_NOT_LOG"
        result = self.run_cli("--storage-init")
        self.assertEqual(result.returncode, 4)
        result = self.run_cli("--database", "/private/tmp/unused.sqlite3")
        self.assertEqual(result.returncode, 2)
        for path in (ROOT / f"{secret}.sqlite3", Path("relative.sqlite3")):
            result = self.run_cli("--storage-init", "--database", path)
            self.assertEqual(result.returncode, 4)
            self.assertNotIn(secret, result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertFalse(path.exists())
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "synthetic.sqlite3"
            result = self.run_cli("--storage-init", environment={"DATABASE_PATH": str(path)})
            self.assertEqual(result.returncode, 0, result.stderr)
            result = self.run_cli("--storage-init", "--telegram-preflight", "--database", path)
            self.assertEqual(result.returncode, 2)

    def test_storage_cli_corrupt_file_does_not_echo_data(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "synthetic.sqlite3"
            secret = "SYNTHETIC_CUSTOMER_DATA_DO_NOT_LOG"
            path.write_text(secret, encoding="utf-8")
            path.chmod(0o600)
            for action in ("--storage-check", "--storage-init"):
                result = self.run_cli(action, "--database", path)
                self.assertEqual(result.returncode, 4)
                self.assertEqual(result.stdout, "")
                self.assertNotIn(secret, result.stderr)
                self.assertNotIn("Traceback", result.stderr)
