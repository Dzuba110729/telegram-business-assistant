from pathlib import Path
import tempfile
import unittest

from tg_assistant.config import ConfigError, load_settings


EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.toml"
FAKE_TOKEN = "123456:TEST_ONLY_NOT_A_REAL_TOKEN"
FAKE_INVITE = "https://t.me/+TEST_ONLY_NOT_A_REAL_INVITE"


class ConfigTests(unittest.TestCase):
    def from_toml(self, content, *, environ=None):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            path.write_text(content, encoding="utf-8")
            return load_settings(path, environ={} if environ is None else environ)

    def test_defaults_are_offline_and_unconfirmed_values_stay_unset(self):
        settings = load_settings(environ={})
        self.assertEqual(settings.app_mode, "test")
        self.assertFalse(settings.ai_enabled)
        self.assertFalse(settings.absence_enabled)
        self.assertEqual(settings.channel_chat_id, "@example_channel")
        self.assertIsNone(settings.telegram_bot_token)
        self.assertIsNone(settings.anna_telegram_id)
        self.assertIsNone(settings.app_timezone)
        self.assertIsNone(settings.database_path)
        self.assertIsNone(settings.backup_path)

    def test_example_is_runnable_without_credentials(self):
        self.assertEqual(load_settings(EXAMPLE, environ={}), load_settings(environ={}))

    def test_file_parses_all_optional_fields_without_network_or_file_creation(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "not-created.sqlite3"
            backup = Path(directory) / "not-created-backups"
            settings = self.from_toml(f'''
TELEGRAM_BOT_TOKEN = "{FAKE_TOKEN}"
ANNA_TELEGRAM_ID = 12345
CHANNEL_CHAT_ID = -10012345
PRIVATE_CHAT_ID = -10023456
START_MATERIALS_CHAT_ID = -10034567
PRIVATE_CHAT_INVITE_URL = "{FAKE_INVITE}"
APP_TIMEZONE = "Etc/UTC"
DATABASE_PATH = "{database}"
BACKUP_PATH = "{backup}"
''')
            self.assertEqual(settings.telegram_bot_token, FAKE_TOKEN)
            self.assertEqual(settings.anna_telegram_id, 12345)
            self.assertEqual(settings.channel_chat_id, -10012345)
            self.assertEqual(settings.private_chat_id, -10023456)
            self.assertEqual(settings.start_materials_chat_id, -10034567)
            self.assertEqual(settings.app_timezone, "Etc/UTC")
            self.assertEqual(settings.private_chat_invite_url, FAKE_INVITE)
            self.assertEqual(settings.database_path, database)
            self.assertEqual(settings.backup_path, backup)
            self.assertFalse(database.exists())
            self.assertFalse(backup.exists())

    def test_environment_overrides_file_and_can_clear_optional_values(self):
        settings = self.from_toml('''
ANNA_TELEGRAM_ID = 12345
APP_TIMEZONE = "Etc/UTC"
TELEGRAM_BOT_TOKEN = "123456:TEST_ONLY_NOT_A_REAL_TOKEN"
''', environ={
            "ANNA_TELEGRAM_ID": "23456",
            "APP_TIMEZONE": "",
            "TELEGRAM_BOT_TOKEN": "",
            "AI_ENABLED": "false",
            "ABSENCE_ENABLED": "false",
            "SHELL": "/bin/zsh",
        })
        self.assertEqual(settings.anna_telegram_id, 23456)
        self.assertIsNone(settings.app_timezone)
        self.assertIsNone(settings.telegram_bot_token)
        self.assertFalse(settings.ai_enabled)

    def test_environment_accepts_numeric_community_ids(self):
        settings = load_settings(environ={
            "CHANNEL_CHAT_ID": "-10012345",
            "PRIVATE_CHAT_ID": "-10023456",
            "START_MATERIALS_CHAT_ID": "-10034567",
        })
        self.assertEqual(settings.channel_chat_id, -10012345)
        self.assertEqual(settings.private_chat_id, -10023456)
        self.assertEqual(settings.start_materials_chat_id, -10034567)

    def test_unsupported_modes_and_features_fail_closed(self):
        for key, value in [
            ("APP_MODE", "production"), ("APP_MODE", ""),
            ("AI_ENABLED", "true"), ("ABSENCE_ENABLED", "true"),
        ]:
            with self.subTest(key=key, value=value), self.assertRaises(ConfigError):
                load_settings(environ={key: value})

    def test_environment_flags_are_strict(self):
        for key in ("AI_ENABLED", "ABSENCE_ENABLED"):
            for value in ("0", "1", "FALSE", "yes", "", " false "):
                with self.subTest(key=key, value=value), self.assertRaises(ConfigError):
                    load_settings(environ={key: value})

    def test_invalid_ids_and_field_formats_are_rejected(self):
        cases = {
            "ANNA_TELEGRAM_ID": ["-123", "0", "abc", "1.5", "9" * 5000],
            "CHANNEL_CHAT_ID": ["123", "@bad", "https://t.me/example_channel"],
            "PRIVATE_CHAT_ID": ["123", "0", "@example_channel"],
            "START_MATERIALS_CHAT_ID": ["123", "0"],
            "TELEGRAM_BOT_TOKEN": ["invalid-test-token", "123:bad token"],
            "PRIVATE_CHAT_INVITE_URL": ["http://t.me/test", "https://example.test/test",
                                        "https://t.me/", "https://t.me/[ bad"],
            "APP_TIMEZONE": ["Definitely/Not_A_Zone", "/invalid", "../invalid"],
            "DATABASE_PATH": ["relative.sqlite3", "~/database.sqlite3"],
            "BACKUP_PATH": ["relative-backups"],
        }
        for key, values in cases.items():
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaises(ConfigError):
                    load_settings(environ={key: value})

    def test_toml_types_are_strict(self):
        for content in (
            'AI_ENABLED = "false"', 'ABSENCE_ENABLED = 0',
            'ANNA_TELEGRAM_ID = true', 'PRIVATE_CHAT_ID = false',
            'APP_MODE = 1', 'TELEGRAM_BOT_TOKEN = []', 'APP_TIMEZONE = false',
            'DATABASE_PATH = 123', 'CHANNEL_CHAT_ID = []',
        ):
            with self.subTest(content=content), self.assertRaises(ConfigError):
                self.from_toml(content)

    def test_unknown_parameters_and_nested_tables_are_rejected(self):
        for content in ('APP_MOD = "test"', '[telegram]\ntoken = "fake"'):
            with self.subTest(content=content), self.assertRaises(ConfigError):
                self.from_toml(content)

    def test_file_errors_are_safe(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "missing.toml"
            with self.assertRaisesRegex(ConfigError, "Не удалось прочитать"):
                load_settings(path, environ={})
            path.write_bytes(b"\xff")
            with self.assertRaisesRegex(ConfigError, "Не удалось прочитать"):
                load_settings(path, environ={})
        with self.assertRaisesRegex(ConfigError, "Не удалось прочитать"):
            self.from_toml('SECRET_VALUE = "synthetic-secret\n')

    def test_repr_does_not_include_credentials_or_invite(self):
        settings = load_settings(environ={
            "TELEGRAM_BOT_TOKEN": FAKE_TOKEN,
            "PRIVATE_CHAT_INVITE_URL": FAKE_INVITE,
        })
        self.assertNotIn(FAKE_TOKEN, repr(settings))
        self.assertNotIn(FAKE_INVITE, repr(settings))
