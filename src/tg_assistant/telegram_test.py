"""Ограниченный технический стенд шага 2; не приём заявок и не продакшен."""

from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
import fcntl
import hashlib
import math
import os
from pathlib import Path
import re
import secrets
import stat
import time

from tg_assistant.config import Settings
from tg_assistant.telegram_api import TelegramError


ALLOWED_UPDATES = [
    "message", "business_connection", "business_message", "callback_query", "my_chat_member",
]
TTL = 600


class TestModeError(RuntimeError):
    """Безопасное сообщение о неподходящих условиях теста."""


def valid_connection(connection, settings):
    return (isinstance(connection, dict)
            and isinstance(connection.get("user"), dict)
            and isinstance(connection.get("rights"), dict)
            and type(connection["user"].get("id")) is int
            and connection.get("user", {}).get("id") == settings.anna_telegram_id
            and connection.get("is_enabled") is True
            and connection.get("rights", {}).get("can_reply") is True)


def check_receiver(api, settings: Settings):
    """Проверка идентичности и webhook без чтения/подтверждения обновлений."""
    me = api.call("getMe")
    if (me.get("id") != settings.test_bot_id or me.get("is_bot") is not True
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", me.get("username", ""))):
        raise TestModeError("getMe: получатель не совпадает с тестовым ботом.")
    if me.get("can_connect_to_business") is not True:
        raise TestModeError("В BotFather сначала разрешите Business-подключение тестового бота.")
    webhook = api.call("getWebhookInfo")
    if webhook.get("url") != "":
        raise TestModeError("Обнаружен webhook или некорректный ответ. Polling запрещён; webhook не изменён.")
    return me


def discover(api, settings: Settings):
    """Разовый peek новой тестовой очереди без offset, отправок и текстов."""
    me = check_receiver(api, settings)
    updates = api.call("getUpdates", timeout=0, limit=100)
    identifiers = []
    for update in updates:
        for kind in ("message", "business_message"):
            message = update.get(kind)
            if message:
                identifiers.append({"source": kind, "chat_id": message["chat"]["id"],
                                    "chat_type": message["chat"]["type"],
                                    "sender_id": message.get("from", {}).get("id")})
        member = update.get("my_chat_member")
        if member:
            identifiers.append({"source": "my_chat_member", "chat_id": member["chat"]["id"],
                                "chat_type": member["chat"]["type"]})
        connection = update.get("business_connection")
        if connection:
            identifiers.append({"source": "business_connection", "owner_id": connection["user"]["id"]})
    return {"status": "discovery", "bot_id": me["id"], "bot_username": me["username"],
            "identifiers": identifiers, "queue_may_have_more": len(updates) == 100,
            "updates_acknowledged": False, "telegram_acceptance": "pending"}


def preflight(api, settings: Settings):
    """Только чтение: даже при найденном webhook ничего не отключает."""
    me = check_receiver(api, settings)
    chat = api.call("getChat", chat_id=settings.private_chat_id)
    if chat.get("type") not in {"group", "supergroup"} or type(chat.get("id")) is not int:
        raise TestModeError("Проверьте ID закрытой группы.")
    member = api.call("getChatMember", chat_id=settings.private_chat_id, user_id=me["id"])
    if member.get("status") not in {"administrator", "creator"}:
        raise TestModeError("Боту нужны права администратора в закрытой группе.")
    connection = None
    if settings.test_business_connection_id:
        connection = api.call("getBusinessConnection", business_connection_id=settings.test_business_connection_id)
        if (not valid_connection(connection, settings)
                or connection.get("id") != settings.test_business_connection_id):
            raise TestModeError("Business-подключение не принадлежит Оператору, отключено или нет can_reply.")
    return me, connection


@contextmanager
def receiver_lock(directory: Path, token: str):
    """Один локальный получатель на токен; блокировку держит ОС до выхода."""
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = directory.stat()
        if directory.is_symlink() or not directory.is_dir() or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise TestModeError("TEST_RUNTIME_DIR: нужен каталог владельца с правами 700.")
        name = hashlib.sha256(token.encode()).hexdigest() + ".lock"
        fd = os.open(directory / name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "r+") as lock:
            info = os.fstat(lock.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise TestModeError("Небезопасный файл блокировки тестового получателя.")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise TestModeError("Другой локальный тестовый получатель уже запущен.") from None
            lock.seek(0)
            lock.truncate()
            lock.write(str(os.getpid()))
            lock.flush()
            yield
    except OSError:
        raise TestModeError("Не удалось создать защищённую блокировку получателя.") from None


@dataclass
class Capability:
    owner: int
    expires: float
    action: str
    scope: str | None = None
    message_id: int | None = None
    media: tuple[str, str] | None = field(default=None, repr=False)


class TelegramTestHarness:
    def __init__(self, api, settings: Settings, me, connection=None, *, clock=time.time, emit=None):
        self.api, self.settings, self.me = api, settings, me
        self.clock = clock
        # Telegram date имеет точность в секунду: не терять новый /start,
        # отправленный сразу после строки test_polling_started.
        self.started = int(clock())
        self.emit = emit or (lambda event: None)
        self.events = Counter()
        self.connections = {}
        if connection:
            self.connections[connection["id"]] = connection
        self.links: dict[str, Capability] = {}
        self.buttons: dict[str, Capability] = {}
        # Каждый новый тест начинает в паузе; перезапуск не включает автоответы.
        self.paused = True

    def event(self, name):
        self.events[name] += 1
        self.emit({"event": name})

    def _cap(self, store, owner, action, **kwargs):
        if len(store) >= 2048:
            raise TestModeError("Лимит тестовых кнопок/ссылок: завершите тест и перезапустите стенд.")
        key = secrets.token_urlsafe(24)
        store[key] = Capability(owner, self.clock() + TTL, action, **kwargs)
        return key

    def _send(self, chat_id, text, *, scope=None, buttons=(), urls=()):
        keyboard, created = [], []
        for title, action, media in buttons:
            key = self._cap(self.buttons, chat_id, action, scope=scope, media=media)
            keyboard.append([{"text": title, "callback_data": key}])
            created.append(key)
        keyboard += [[{"text": title, "url": url}] for title, url in urls]
        params = {"chat_id": chat_id, "text": text}
        if scope:
            params["business_connection_id"] = scope
        if keyboard:
            params["reply_markup"] = {"inline_keyboard": keyboard}
        result = self.api.call("sendMessage", **params)
        for key in created:
            self.buttons[key].message_id = result["message_id"]

    def _connection(self, identifier):
        if not identifier or (self.settings.test_business_connection_id
                              and identifier != self.settings.test_business_connection_id):
            return None
        if identifier not in self.connections:
            result = self.api.call("getBusinessConnection", business_connection_id=identifier)
            if result.get("id") != identifier:
                return None
            self.connections[identifier] = result
        result = self.connections[identifier]
        return result if valid_connection(result, self.settings) else None

    def handle(self, update):
        for store in (self.links, self.buttons):
            for key in list(store):
                if store[key].expires <= self.clock():
                    del store[key]
        if "business_connection" in update:
            connection = update["business_connection"]
            if connection.get("user", {}).get("id") == self.settings.anna_telegram_id:
                # Старый enable из pending queue не должен заменить свежий preflight.
                # Отзыв прав закрывает доступ сразу; включение перепроверяется API.
                if valid_connection(connection, self.settings):
                    self.connections.pop(connection["id"], None)
                else:
                    self.connections[connection["id"]] = connection
                self.event("business_connection_updated")
            return
        if "callback_query" in update:
            self._callback(update["callback_query"])
            return
        business = "business_message" in update
        message = update.get("business_message" if business else "message")
        if not message or message.get("date", 0) < self.started:
            return
        if message.get("chat", {}).get("type") != "private":
            return
        if business:
            self._business(message)
        elif not message.get("business_connection_id"):
            self._direct(message)

    def _business(self, message):
        s = self.settings
        chat_id = message["chat"]["id"]
        if chat_id != s.test_client_id:
            if chat_id == s.test_excluded_client_id:
                self.event("excluded_business_message_ignored")
            return
        sender = message.get("from", {})
        if message.get("sender_business_bot") or sender.get("is_bot"):
            return
        scope = message.get("business_connection_id")
        if not self._connection(scope):
            self.event("business_connection_rejected")
            return
        if sender.get("id") == s.anna_telegram_id:
            self.paused = True
            self.event("anna_outgoing_observed_paused")
            return
        if sender.get("id") != chat_id:
            return
        if self.paused:
            self.event("paused_business_message_ignored")
            return
        # Только тестовое фото/документ. Текст, подпись и имена не переносятся.
        media = None
        if message.get("photo"):
            media = ("photo", message["photo"][-1]["file_id"])
        elif message.get("document"):
            media = ("document", message["document"]["file_id"])
        key = self._cap(self.links, chat_id, "start", scope=scope, media=media)
        self._send(chat_id, "Технический тест помощника Оператора. Перейдите в прямой чат этого же бота. "
                   "Перенос тестового вложения потребует отдельного подтверждения.", scope=scope,
                   buttons=[("Проверить inline-кнопку", "business_ping", None)],
                   urls=[("Перейти в тестового бота", f"https://t.me/{self.me['username']}?start={key}")])
        self.event("business_reply_sent")

    def _menu(self, user):
        if user == self.settings.anna_telegram_id:
            self._send(user, "Тест выбранной переписки: " + ("пауза." if self.paused else "ответы включены."),
                       buttons=[("Пауза выбранной переписки", "pause", None),
                                ("Включить тестовые ответы", "resume", None)])
        else:
            self._send(user, "Технический тест. Заявки пока не принимаются.\n" + self._channel_reminder(),
                       buttons=[("Проверить вступление в группу", "group_membership", None)],
                       urls=[("Подписаться на канал", self.settings.channel_url)])

    @staticmethod
    def _channel_reminder():
        return ("Подпишитесь на канал компании. Подписку Оператор проверяет вручную; "
                "её отсутствие не ограничивает общение и заявки.")

    def _direct(self, message):
        user = message.get("from", {}).get("id")
        if (message.get("from", {}).get("is_bot") or user != message["chat"]["id"]
                or user not in {self.settings.anna_telegram_id, self.settings.test_client_id,
                                self.settings.test_excluded_client_id}):
            return
        text = message.get("text", "")
        command, _, payload = text.partition(" ")
        if command not in {"/start", "/help", "/settings"}:
            return
        if command == "/start" and payload:
            cap = self.links.get(payload)
            if cap and cap.owner == user and cap.expires > self.clock() and self._connection(cap.scope):
                del self.links[payload]
                self._send(user, "Переход подтверждён для владельца. " +
                           ("Перенести тестовое вложение в этот прямой чат?" if cap.media else "Вложения нет."),
                           buttons=[("Подтвердить перенос вложения", "media", cap.media)] if cap.media else [])
                self.event("owned_start_link_consumed")
            else:
                self.event("start_link_rejected")
                self._send(user, "Ссылка недействительна для этого запуска или пользователя. Открыто тестовое меню.")
        self._menu(user)

    def _callback(self, query):
        user = query.get("from", {}).get("id")
        message = query.get("message", {})
        key = query.get("data")
        cap = self.buttons.get(key) if isinstance(key, str) else None
        if (not cap or cap.expires <= self.clock() or cap.owner != user
                or message.get("chat", {}).get("id") != user
                or message.get("chat", {}).get("type") != "private"
                or message.get("message_id") != cap.message_id
                or message.get("business_connection_id") != cap.scope):
            return
        # Проверять происхождение сообщения: Business отправляет Оператор через бота,
        # прямой чат — сам бот. Чужие/пересланные клавиатуры ничего не меняют.
        expected_sender = self.settings.anna_telegram_id if cap.scope else self.me["id"]
        if message.get("from", {}).get("id") != expected_sender:
            return
        if cap.scope and not self._connection(cap.scope):
            return
        self.api.call("answerCallbackQuery", callback_query_id=query["id"], text="Тестовая кнопка принята")
        if cap.action == "business_ping":
            self.event("business_inline_callback_observed")
        elif cap.action in {"pause", "resume"} and user == self.settings.anna_telegram_id:
            self.paused = cap.action == "pause"
            self.event("manual_pause" if self.paused else "manual_resume")
            self._menu(user)
        elif cap.action == "group_membership":
            self._group_membership(user)
        elif cap.action == "media" and cap.media:
            del self.buttons[key]  # одно подтверждение, без повторной отправки по двойному нажатию
            kind, file_id = cap.media
            try:
                self.api.call("sendPhoto" if kind == "photo" else "sendDocument", chat_id=user, **{kind: file_id})
            except TelegramError:
                self.event("attachment_transfer_failed")
                raise
            self.event("attachment_sent_to_direct_chat")

    def _group_membership(self, user):
        result = "проверка недоступна"
        target = self.settings.private_chat_id
        try:
            own = self.api.call("getChatMember", chat_id=target, user_id=self.me["id"])
            if own.get("status") in {"administrator", "creator"}:
                member = self.api.call("getChatMember", chat_id=target, user_id=user)
                status = member.get("status")
                if status in {"creator", "administrator", "member"} or (status == "restricted" and member.get("is_member") is True):
                    result = "участие подтверждено"
                elif status in {"left", "kicked"} or (status == "restricted" and member.get("is_member") is False):
                    result = "участие не подтверждено"
        except TelegramError:
            pass  # Ошибка проверки группы не равна отсутствию членства.
        self._send(user, f"Группа: {result}.\n" + self._channel_reminder(),
                   urls=[("Подписаться на канал", self.settings.channel_url)])
        self.event("group_membership_checked")


def poll(api, harness, *, seconds, monotonic=time.monotonic):
    """Без отрицательного offset и очистки очереди. Состояние только в памяти."""
    deadline = monotonic() + seconds
    offset = None
    while monotonic() < deadline:
        timeout = max(1, min(20, math.ceil(deadline - monotonic())))
        params = {"timeout": timeout, "allowed_updates": ALLOWED_UPDATES, "limit": 100}
        if offset is not None:
            params["offset"] = offset
        updates = api.call("getUpdates", **params)
        for update in updates:
            if offset is not None and update["update_id"] < offset:
                continue
            harness.handle(update)
            offset = update["update_id"] + 1
