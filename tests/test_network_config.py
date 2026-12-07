from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tg_assistant.cli import main
from tg_assistant.config import ConfigError, load_settings, validate_network_settings
from test_telegram import FakeAPI, settings


class NetworkConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "test.toml"
        self.path.write_text("")
        self.path.chmod(0o600)
        self.settings = replace(settings(), test_runtime_dir=Path(self.temp.name) / "runtime")

    def test_explicit_opt_in_and_external_private_config_are_required(self):
        validate_network_settings(self.settings, self.path)
        for s, path in (
            (replace(self.settings, telegram_test_enabled=False), self.path),
            (self.settings, None),
            (self.settings, Path(__file__).resolve().parents[1] / "config.example.toml"),
            (replace(self.settings, test_runtime_dir=Path(__file__).resolve().parent), self.path),
        ):
            with self.subTest(settings=s), self.assertRaises(ConfigError):
                validate_network_settings(s, path)
        self.path.chmod(0o644)
        with self.assertRaises(ConfigError):
            validate_network_settings(self.settings, self.path)

    def test_mandatory_fields_distinct_people_token_identity_and_group(self):
        for key in ("telegram_bot_token", "anna_telegram_id", "private_chat_id",
                    "test_bot_id", "test_client_id", "test_runtime_dir"):
            with self.subTest(key=key), self.assertRaises(ConfigError):
                validate_network_settings(replace(self.settings, **{key: None}), self.path)
        for change in (
            {"test_client_id": 20}, {"test_excluded_client_id": 30}, {"test_bot_id": 99},
            {"telegram_bot_token": "9" * 5000 + ":SYNTHETIC"},
        ):
            with self.subTest(change=list(change)), self.assertRaises(ConfigError):
                validate_network_settings(replace(self.settings, **change), self.path)

    def test_legacy_channel_id_is_optional_and_never_a_network_requirement(self):
        for channel in (None, -10011, -10012, "@example_channel"):
            with self.subTest(channel=channel):
                validate_network_settings(replace(self.settings, channel_chat_id=channel), self.path)
        self.path.write_text('CHANNEL_CHAT_ID = -10011\n')
        legacy = load_settings(self.path, environ={})
        self.assertEqual(legacy.channel_url, "https://t.me/example_channel")
        self.assertEqual(load_settings(environ={"CHANNEL_CHAT_ID": ""}).channel_url, legacy.channel_url)

    def test_channel_link_is_public_and_environment_can_override_it(self):
        self.assertEqual(load_settings(environ={"CHANNEL_URL": "https://t.me/synthetic_channel"}).channel_url,
                         "https://t.me/synthetic_channel")
        for link in ("", "http://t.me/example_channel", "https://example.test/channel", "https://t.me/+PRIVATE", "https://t.me/example_channel?start=secret"):
            with self.subTest(link=link), self.assertRaises(ConfigError):
                load_settings(environ={"CHANNEL_URL": link})

    def test_runtime_and_config_symlinks_cannot_bypass_repository_boundary(self):
        root = Path(__file__).resolve().parents[1]
        link = Path(self.temp.name) / "linked-runtime"
        link.symlink_to(root, target_is_directory=True)
        with self.assertRaises(ConfigError):
            validate_network_settings(replace(self.settings, test_runtime_dir=link), self.path)
        self.path.unlink()
        self.path.symlink_to(root / "config.example.toml")
        with self.assertRaises(ConfigError):
            validate_network_settings(self.settings, self.path)

    def test_new_flags_and_ids_are_strict_and_connection_not_in_repr(self):
        for environment in (
            {"TELEGRAM_TEST_ENABLED": "yes"}, {"TEST_CLIENT_ID": "-1"},
            {"TEST_EXCLUDED_CLIENT_ID": "0"}, {"TEST_BOT_ID": "false"},
            {"TEST_RUNTIME_DIR": "relative"},
        ):
            with self.subTest(environment=environment), self.assertRaises(ConfigError):
                load_settings(environ=environment)
        self.assertNotIn("SYNTHETIC_CONNECTION_SECRET", repr(replace(self.settings, test_business_connection_id="SYNTHETIC_CONNECTION_SECRET")))

    def test_discovery_only_requires_token_bot_id_and_external_runtime(self):
        minimal = replace(self.settings, anna_telegram_id=None, test_client_id=None,
                          test_excluded_client_id=None, channel_chat_id=None, private_chat_id=None)
        validate_network_settings(minimal, self.path, discovery=True)
        with self.assertRaises(ConfigError):
            validate_network_settings(minimal, self.path)

    def test_cli_offline_even_when_network_flag_and_token_set(self):
        output = StringIO()
        with (patch.dict(os.environ, {"TELEGRAM_TEST_ENABLED": "true", "TELEGRAM_BOT_TOKEN": "10:SYNTHETIC"}, clear=True),
              patch("socket.socket", side_effect=AssertionError("No network")),
              patch("socket.getaddrinfo", side_effect=AssertionError("No DNS")),
              redirect_stdout(output)):
            self.assertEqual(main([]), 0)
        self.assertEqual(json.loads(output.getvalue())["network"], "disabled")

    def test_cli_refuses_poll_without_confirmation_before_any_api_request(self):
        output, error = StringIO(), StringIO()
        with (patch("tg_assistant.cli.load_settings", return_value=self.settings),
              patch("socket.socket", side_effect=AssertionError("No network")),
              redirect_stdout(output), redirect_stderr(error)):
            self.assertEqual(main(["--config", str(self.path), "--telegram-test-poll"]), 2)
        self.assertEqual(output.getvalue(), "")
        self.assertIn("sole-receiver-confirmed", error.getvalue())

    def test_cli_preflight_calls_no_poll_and_does_not_claim_acceptance(self):
        api = FakeAPI()
        api.close = lambda: None
        output = StringIO()
        with (patch("tg_assistant.cli.load_settings", return_value=self.settings),
              patch("tg_assistant.telegram_api.TelegramAPI", return_value=api),
              redirect_stdout(output)):
            self.assertEqual(main(["--config", str(self.path), "--telegram-preflight"]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["telegram_acceptance"], "pending")
        self.assertFalse(result["other_receiver_checked"])
        self.assertFalse(result["business_connection_checked"])
        self.assertTrue(result["bot_admin_in_group"])
        self.assertNotIn("bot_admin_in_both", result)
        self.assertFalse(any(m == "getUpdates" for m, _ in api.calls))

    def test_cli_invalid_network_inputs_safe_error_and_no_network(self):
        for args in (["--telegram-preflight"], ["--telegram-test-poll"], ["--seconds", "0"]):
            error = StringIO()
            with (patch.dict(os.environ, {}, clear=True),
                  patch("socket.socket", side_effect=AssertionError("No network")), redirect_stderr(error)):
                self.assertEqual(main(args), 2)
            self.assertNotIn("Traceback", error.getvalue())

    def test_cli_malformed_api_response_has_no_traceback_or_private_value(self):
        api = FakeAPI()
        api.me = "PRIVATE_RESPONSE_VALUE"
        api.close = lambda: None
        output, error = StringIO(), StringIO()
        with (patch("tg_assistant.cli.load_settings", return_value=self.settings),
              patch("tg_assistant.telegram_api.TelegramAPI", return_value=api),
              redirect_stdout(output), redirect_stderr(error)):
            self.assertEqual(main(["--config", str(self.path), "--telegram-preflight"]), 3)
        self.assertEqual(output.getvalue(), "")
        self.assertNotIn("PRIVATE_RESPONSE_VALUE", error.getvalue())
        self.assertNotIn("Traceback", error.getvalue())
