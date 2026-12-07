"""Явная конфигурация без автоматического чтения локальных файлов с секретами."""

from collections.abc import Mapping
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import stat
import tomllib
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class ConfigError(ValueError):
    """Ошибка с безопасным сообщением: значения конфигурации не выводятся."""


@dataclass(frozen=True)
class Settings:
    app_mode: str
    ai_enabled: bool
    absence_enabled: bool
    telegram_bot_token: str | None = field(repr=False)
    anna_telegram_id: int | None
    channel_chat_id: str | int | None
    channel_url: str
    private_chat_id: int | None
    private_chat_invite_url: str | None = field(repr=False)
    start_materials_chat_id: int | None
    app_timezone: str | None
    database_path: Path | None
    backup_path: Path | None
    telegram_test_enabled: bool
    test_bot_id: int | None
    test_client_id: int | None
    test_excluded_client_id: int | None
    test_runtime_dir: Path | None
    test_business_connection_id: str | None = field(repr=False)
    direct_audience: str = 'pilot'
    direct_client_ids: tuple[int, ...] = field(default=(), repr=False)
    business_audience: str = 'pilot'
    business_client_ids: tuple[int, ...] = field(default=(), repr=False)
    start_materials_url: str | None = field(default=None, repr=False)


_DEFAULTS: dict[str, str | bool | int | list[int]] = {
    "APP_MODE": "test",
    "AI_ENABLED": False,
    "ABSENCE_ENABLED": False,
    "TELEGRAM_BOT_TOKEN": "",
    "ANNA_TELEGRAM_ID": "",
    "CHANNEL_CHAT_ID": "@example_channel",
    "CHANNEL_URL": "https://t.me/example_channel",
    "PRIVATE_CHAT_ID": "",
    "PRIVATE_CHAT_INVITE_URL": "",
    "START_MATERIALS_CHAT_ID": "",
    "START_MATERIALS_URL": "",
    "APP_TIMEZONE": "",
    "DATABASE_PATH": "",
    "BACKUP_PATH": "",
    "TELEGRAM_TEST_ENABLED": False,
    "TEST_BOT_ID": "",
    "TEST_CLIENT_ID": "",
    "TEST_EXCLUDED_CLIENT_ID": "",
    "TEST_RUNTIME_DIR": "",
    "TEST_BUSINESS_CONNECTION_ID": "",
    "DIRECT_AUDIENCE": "pilot",
    "DIRECT_CLIENT_IDS": [],
    "BUSINESS_AUDIENCE": "pilot",
    "BUSINESS_CLIENT_IDS": [],
}
_FLAGS = {"AI_ENABLED", "ABSENCE_ENABLED", "TELEGRAM_TEST_ENABLED"}


def _text(values: Mapping, key: str) -> str | None:
    value = values[key]
    if not isinstance(value, str):
        raise ConfigError(f"{key}: требуется строка.")
    return value.strip() or None


def _identifier(values: Mapping, key: str, *, positive: bool = False) -> int | None:
    value = values[key]
    if value == "":
        return None
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]+", value):
        # Ограничение длины также предотвращает исключение int() на огромном вводе.
        value = int(value) if len(value) <= 20 else None
    if type(value) is not int or (value <= 0 if positive else value >= 0):
        sign = "положительный" if positive else "отрицательный"
        raise ConfigError(f"{key}: требуется {sign} числовой ID или пустая строка.")
    return value


def _path(values: Mapping, key: str) -> Path | None:
    value = _text(values, key)
    if value is None:
        return None
    path = Path(value)
    if not path.is_absolute() or "\x00" in value:
        raise ConfigError(f"{key}: требуется абсолютный путь.")
    return path


def _ids(values, key):
    value = values[key]
    if isinstance(value, str):
        value = value.split(',') if value else []
    if not isinstance(value, list):
        raise ConfigError(f"{key}: требуется список положительных ID.")
    result = []
    for item in value:
        identifier = _identifier({key: item}, key, positive=True)
        if identifier is None or identifier >= 2**63 or identifier in result:
            raise ConfigError(f"{key}: пустые и повторяющиеся ID недопустимы.")
        result.append(identifier)
    return tuple(result)


def load_settings(
    config_path: Path | None = None, *, environ: Mapping[str, str] | None = None
) -> Settings:
    """Приоритет: окружение > явный TOML > безопасные значения по умолчанию.

    Сеть требует отдельного аргумента CLI и TELEGRAM_TEST_ENABLED=true.
    """
    values = dict(_DEFAULTS)
    if config_path is not None:
        try:
            with config_path.open("rb") as source:
                supplied = tomllib.load(source)
        except (OSError, ValueError) as error:
            raise ConfigError("Не удалось прочитать TOML-конфигурацию.") from error
        if supplied.keys() - _DEFAULTS.keys():
            raise ConfigError("В TOML есть неизвестные параметры.")
        values.update(supplied)

    environment = os.environ if environ is None else environ
    for key in _DEFAULTS:
        if key not in environment:
            continue
        value = environment[key]
        if key in _FLAGS:
            if value not in {"true", "false"}:
                raise ConfigError(f"{key}: в окружении допустимы только true/false.")
            values[key] = value == "true"
        else:
            values[key] = value

    for key in _FLAGS:
        if type(values[key]) is not bool:
            raise ConfigError(f"{key}: в TOML требуется true/false без кавычек.")
        if values[key] and key != "TELEGRAM_TEST_ENABLED":
            raise ConfigError(f"{key}: включение через конфигурацию недоступно; режим отсутствия управляется в БД.")
    mode = _text(values, "APP_MODE")
    if mode != "test":
        raise ConfigError("APP_MODE: доступен только test.")

    token = _text(values, "TELEGRAM_BOT_TOKEN")
    if token and not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise ConfigError("TELEGRAM_BOT_TOKEN: неверный формат.")

    channel = values["CHANNEL_CHAT_ID"]
    if isinstance(channel, str) and re.fullmatch(r"@[A-Za-z][A-Za-z0-9_]{4,31}", channel):
        channel_id = channel
    else:
        channel_id = _identifier(values, "CHANNEL_CHAT_ID")

    channel_url = _text(values, "CHANNEL_URL")
    if not channel_url or not re.fullmatch(r"https://t\.me/[A-Za-z][A-Za-z0-9_]{4,31}", channel_url):
        raise ConfigError("CHANNEL_URL: требуется публичная ссылка https://t.me/имя_канала.")

    invite = _text(values, "PRIVATE_CHAT_INVITE_URL")
    if invite:
        try:
            url = urlsplit(invite)
            valid = (
                url.scheme == "https" and url.netloc == "t.me"
                and url.path not in {"", "/"} and not url.query and not url.fragment
                and not any(char.isspace() for char in invite)
            )
        except ValueError:
            valid = False
        if not valid:
            raise ConfigError("PRIVATE_CHAT_INVITE_URL: требуется ссылка https://t.me/…")

    materials_url = _text(values, 'START_MATERIALS_URL')
    if materials_url:
        resource = _identifier(values, 'START_MATERIALS_CHAT_ID')
        match = re.fullmatch(r'https://t\.me/c/([0-9]+)/([1-9][0-9]*)', materials_url)
        if not match or not str(resource).startswith('-100') or match[1] != str(resource)[4:]:
            raise ConfigError('START_MATERIALS_URL: ссылка должна соответствовать настроенному закрытому ресурсу.')

    timezone = _text(values, "APP_TIMEZONE")
    if timezone:
        try:
            ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ConfigError("APP_TIMEZONE: неизвестный часовой пояс IANA.") from None

    direct = _text(values, 'DIRECT_AUDIENCE')
    business = _text(values, 'BUSINESS_AUDIENCE')
    if direct not in {'pilot', 'allowlist', 'open'} or business not in {'pilot', 'allowlist', 'selected'}:
        raise ConfigError('Недопустимый режим аудитории.')
    settings = Settings(
        app_mode=mode,
        ai_enabled=values["AI_ENABLED"],
        absence_enabled=values["ABSENCE_ENABLED"],
        telegram_bot_token=token,
        anna_telegram_id=_identifier(values, "ANNA_TELEGRAM_ID", positive=True),
        channel_chat_id=channel_id,
        channel_url=channel_url,
        private_chat_id=_identifier(values, "PRIVATE_CHAT_ID"),
        private_chat_invite_url=invite,
        start_materials_url=materials_url,
        start_materials_chat_id=_identifier(values, "START_MATERIALS_CHAT_ID"),
        app_timezone=timezone,
        database_path=_path(values, "DATABASE_PATH"),
        backup_path=_path(values, "BACKUP_PATH"),
        telegram_test_enabled=values["TELEGRAM_TEST_ENABLED"],
        test_bot_id=_identifier(values, "TEST_BOT_ID", positive=True),
        test_client_id=_identifier(values, "TEST_CLIENT_ID", positive=True),
        test_excluded_client_id=_identifier(values, "TEST_EXCLUDED_CLIENT_ID", positive=True),
        test_runtime_dir=_path(values, "TEST_RUNTIME_DIR"),
        test_business_connection_id=_text(values, "TEST_BUSINESS_CONNECTION_ID"),
        direct_audience=direct,
        direct_client_ids=_ids(values, 'DIRECT_CLIENT_IDS'),
        business_audience=business,
        business_client_ids=_ids(values, 'BUSINESS_CLIENT_IDS'),
    )
    validate_audience(settings)
    return settings


def validate_audience(settings):
    from tg_assistant.audience import Audience
    if settings.direct_audience not in {'pilot', 'allowlist', 'open'} or settings.business_audience not in {'pilot', 'allowlist', 'selected'}:
        raise ConfigError('Недопустимый режим аудитории.')
    if settings.business_audience == 'selected' and settings.direct_audience != 'open':
        raise ConfigError('Business selected требует открытого прямого чата для перехода клиентов.')
    for mode, ids in ((settings.direct_audience, settings.direct_client_ids),
                      (settings.business_audience, settings.business_client_ids)):
        if (mode == 'allowlist' and not ids) or (mode != 'allowlist' and ids):
            raise ConfigError('Список клиентов задаётся только для непустого allowlist.')
        if (len(set(ids)) != len(ids)
                or any(type(i) is not int or not 0 < i < 2**63 for i in ids)):
            raise ConfigError('Список клиентов содержит недопустимые или повторяющиеся ID.')
        if any(i in {settings.anna_telegram_id, settings.test_bot_id, settings.test_excluded_client_id} for i in ids):
            raise ConfigError('Список клиентов содержит ID другой роли или исключённого клиента.')
    if any(not Audience(settings).client(i) for i in settings.business_client_ids):
        raise ConfigError('Business-клиенты должны иметь доступ к прямому чату.')


def validate_network_settings(settings: Settings, config_path: Path | None, *, discovery: bool = False, pilot: bool = False) -> None:
    """Fail closed: только явная защищённая конфигурация вне checkout."""
    if not settings.telegram_test_enabled:
        raise ConfigError("Для сети требуется TELEGRAM_TEST_ENABLED=true.")
    validate_audience(settings)
    if not pilot and (settings.direct_audience != 'pilot' or settings.business_audience != 'pilot'):
        raise ConfigError('Стенд Telegram работает только с аудиторией pilot; rollout использует --pilot-service.')
    if config_path is None:
        raise ConfigError("Для сети требуется явный --config вне репозитория.")
    # Anchor to installed source, never to a caller-controlled working directory.
    root = Path(__file__).resolve().parents[2]
    try:
        resolved = config_path.resolve(strict=True)
        info = resolved.stat()
        if (not config_path.is_absolute() or config_path.is_symlink() or resolved.is_relative_to(root)
                or any((p / '.git').exists() for p in (resolved.parent, *resolved.parent.parents))
                or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600):
            raise ConfigError("Сетевой config: нужен файл владельца с правами 600 вне репозитория.")
    except OSError:
        raise ConfigError("Сетевой config недоступен.") from None
    required = ("telegram_bot_token", "test_bot_id", "test_runtime_dir")
    if not discovery:
        required += ("anna_telegram_id", "test_client_id")
        if not pilot:
            required += ("private_chat_id",)
        else:
            required += ("database_path",)
            if settings.business_audience != 'selected':
                required += ("test_business_connection_id",)
    if any(getattr(settings, name) is None for name in required):
        raise ConfigError("Заполните обязательные поля сетевого теста; см. README, раздел конфигурации.")
    if not discovery:
        ids = tuple(i for i in (settings.anna_telegram_id, settings.test_client_id,
               settings.test_excluded_client_id, settings.test_bot_id) if i is not None)
        if len(set(ids)) != len(ids):
            raise ConfigError("Заполненные ID бота, Оператора и клиентов должны различаться.")
    if (settings.telegram_bot_token.split(":", 1)[0].lstrip("0") or "0") != str(settings.test_bot_id):
        raise ConfigError("Токен не соответствует TEST_BOT_ID.")
    runtime = settings.test_runtime_dir.resolve()
    if (runtime.is_relative_to(root)
            or any((p / '.git').exists() for p in (runtime, *runtime.parents))):
        raise ConfigError("TEST_RUNTIME_DIR должен находиться вне репозитория.")
