"""Durable local state. No Telegram transport and no raw update storage.

All domain mutations require an explicit transaction. ``process_update`` commits
the deduplication marker, domain changes, outbox and polling offset together.
Callbacks must only perform local work; never send to Telegram inside them.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
from importlib.resources import files
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import time
from typing import Any


class StorageError(RuntimeError):
    """Safe messages: never include SQL, paths, customer fields or tokens."""


class OwnershipError(StorageError):
    def __init__(self):
        super().__init__("Объект недоступен этому пользователю.")


class StateError(StorageError):
    def __init__(self):
        super().__init__("Действие недоступно в текущем состоянии.")


class ActiveRegistration(StorageError):
    def __init__(self, ticket_id: int):
        self.ticket_id = ticket_id
        super().__init__("У пользователя уже есть активная заявка на регистрацию.")


@dataclass(frozen=True)
class UpdateResult:
    processed: bool
    next_offset: int
    value: Any = None


def _identifier(value: int, *, positive: bool = True):
    if (type(value) is not int or (value <= 0 if positive else value < 0)
            or value >= 2**63 - 1):
        raise StorageError("Некорректный числовой идентификатор.")


def _text(value: str, limit: int = 4096) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\x00" in value:
        raise StorageError("Некорректное текстовое поле.")
    return value


def _key(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value):
        raise StorageError("Некорректный ключ события или шаблона.")
    return value


def _migrations():
    root = files("tg_assistant").joinpath("migrations")
    result = []
    for resource in sorted(root.iterdir(), key=lambda item: item.name):
        if re.fullmatch(r"[0-9]{3}_[a-z_]+\.sql", resource.name):
            sql = resource.read_text(encoding="utf-8")
            result.append((int(resource.name[:3]), resource.name,
                           hashlib.sha256(sql.encode()).hexdigest(), sql))
    if not result or [item[0] for item in result] != list(range(1, len(result) + 1)):
        raise StorageError("Неполный комплект миграций.")
    return result


def _secure_path(path: Path, create: bool, *, missing_ok=False) -> Path:
    """Require a private pre-existing parent, outside any checkout, and 600 DB.

    The private parent is the trust boundary (same-UID hostile processes are
    outside this model). Do not silently chmod an existing user file.
    """
    path = Path(path)
    if not path.is_absolute() or "\x00" in str(path) or path.name in {"", ".", ".."}:
        raise StorageError("База требует абсолютный путь вне репозитория.")
    try:
        parent = path.parent.resolve(strict=True)
        resolved = parent / path.name
        root = Path(__file__).resolve().parents[2]
        if resolved.is_relative_to(root) or any((p / ".git").exists() for p in (parent, *parent.parents)):
            raise StorageError("База и данные должны находиться вне репозитория.")
        info = parent.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise StorageError("Родитель базы должен принадлежать пользователю и иметь права 700.")
        if create:
            try:
                fd = os.open(resolved, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(fd)
        for candidate in (resolved, *(Path(str(resolved) + suffix) for suffix in ("-journal", "-wal", "-shm"))):
            try:
                info = candidate.lstat()
            except FileNotFoundError:
                if candidate == resolved and not missing_ok:
                    raise StorageError("База не существует; нужна явная инициализация.") from None
                continue
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600):
                raise StorageError("Небезопасный файл базы или служебный файл SQLite; нужны права 600.")
        return resolved
    except OSError:
        raise StorageError("Путь базы недоступен.") from None


@contextmanager
def file_lock(path: Path, *, exclusive=True):
    """Persistent inode: never unlink a lock, including after crashes."""
    safe = _secure_path(path, False, missing_ok=True)
    fd = None
    try:
        fd = os.open(safe, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
                info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600):
            raise StorageError("Небезопасный файл блокировки.")
        try:
            fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError:
            raise StorageError("База занята: остановите сервис и другие операции обслуживания.") from None
        yield fd
    except OSError:
        raise StorageError("Блокировка недоступна.") from None
    finally:
        if fd is not None:
            os.close(fd)


def maintenance_lock(path: Path, *, exclusive=True):
    safe = _secure_path(path, False, missing_ok=True)
    return file_lock(safe.with_name(safe.name + '.maintenance.lock'), exclusive=exclusive)


class Storage:
    def __init__(self, path: Path, *, initialize: bool = False, readonly: bool = False,
                 clock: Callable[[], float] = time.time, _locked=False):
        self._lease = None
        self._db = None
        if initialize and readonly:
            raise StorageError("Нельзя инициализировать базу только для чтения.")
        safe = _secure_path(path, False, missing_ok=initialize)
        if not _locked:
            self._lease = maintenance_lock(safe, exclusive=initialize)
            self._lease_fd = self._lease.__enter__()
        try:
            safe = _secure_path(safe, initialize)
        except BaseException:
            self.close()
            raise
        self._active = False
        self._readonly = readonly
        self._clock = clock
        try:
            self._db = sqlite3.connect(safe.as_uri() + ("?mode=ro" if readonly else "?mode=rw"),
                                       uri=True, isolation_level=None, timeout=5)
            self._db.row_factory = sqlite3.Row
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.execute("PRAGMA synchronous=FULL")
            if self._db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
                raise StorageError("Ожидается SQLite journal_mode=DELETE.")
            if initialize:
                self._migrate()
            self._validate_schema()
            self._operational = len(_migrations()) >= 6
            if initialize and self._lease is not None:
                fcntl.flock(self._lease_fd, fcntl.LOCK_SH)
        except BaseException as error:
            self.close()
            if isinstance(error, sqlite3.Error):
                raise StorageError("Не удалось открыть или проверить хранилище SQLite.") from None
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        if self._db is not None:
            self._db.close()
            self._db = None
        if self._lease is not None:
            self._lease.__exit__(None, None, None)
            self._lease = None

    def _migrate(self):
        # executescript commits implicitly; execute individual statements instead.
        self._db.execute("BEGIN IMMEDIATE")
        try:
            self._db.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, checksum TEXT NOT NULL)")
            migrations = _migrations()
            self._validate_history(migrations, allow_pending=True)
            applied = {row[0] for row in self._db.execute("SELECT version FROM schema_migrations")}
            for version, name, checksum, script in migrations:
                if version in applied:
                    continue
                statement = ""
                for line in script.splitlines(keepends=True):
                    statement += line
                    if sqlite3.complete_statement(statement):
                        self._db.execute(statement)
                        statement = ""
                if statement.strip():
                    raise StorageError("Незавершённая миграция.")
                self._db.execute("INSERT INTO schema_migrations VALUES (?,?,?)", (version, name, checksum))
            self._db.commit()
        except BaseException:
            self._db.rollback()
            raise

    def _validate_history(self, migrations, *, allow_pending=False):
        history = [tuple(row) for row in self._db.execute("SELECT version,name,checksum FROM schema_migrations ORDER BY version")]
        expected = [item[:3] for item in migrations]
        if history != expected[:len(history)] or len(history) > len(expected) or (not allow_pending and history != expected):
            raise StorageError("Версия или контрольная сумма миграций не совпадает; требуется совместимая версия и явная инициализация.")

    def _validate_schema(self):
        self._validate_history(_migrations())
        if self._db.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
            raise StorageError("Проверка внешних ключей выключена.")

    def check(self) -> dict:
        """No rows, IDs or customer values in diagnostic output."""
        try:
            self._validate_schema()
            if [row[0] for row in self._db.execute("PRAGMA integrity_check")] != ["ok"] or self._db.execute("PRAGMA foreign_key_check").fetchone():
                raise StorageError("Нарушена целостность SQLite.")
            return {"status": "ok", "schema_version": len(_migrations()),
                    "integrity": "ok", "foreign_keys": True, "network": "disabled"}
        except sqlite3.Error:
            raise StorageError("Проверка SQLite не выполнена.") from None

    @contextmanager
    def transaction(self, *, write: bool = True) -> Iterator["Repository"]:
        if self._db is None or self._active or (write and self._readonly):
            raise StateError()
        self._active = True
        repo = Repository(self._db, int(self._clock()), write)
        try:
            self._db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield repo
            self._db.commit()
        except BaseException as error:
            self._db.rollback()
            if isinstance(error, sqlite3.Error):
                raise StorageError("Транзакция SQLite не выполнена; изменения отменены.") from None
            raise
        finally:
            repo._alive = False
            self._active = False

    @property
    def next_offset(self) -> int:
        with self.transaction(write=False) as repo:
            return repo.next_offset()

    def process_update(self, update_id: int, handler: Callable[["Repository"], Any]) -> UpdateResult:
        _identifier(update_id, positive=False)
        with self.transaction() as repo:
            if repo._one("SELECT 1 FROM telegram_updates WHERE update_id=?", (update_id,)):
                return UpdateResult(False, repo.next_offset())
            repo._run("INSERT INTO telegram_updates VALUES (?,?)", (update_id, repo.now))
            value = handler(repo)
            repo._run("UPDATE polling_state SET next_offset=max(next_offset,?) WHERE singleton=1", (update_id + 1,))
            if self._operational:
                repo._run("UPDATE operational_state SET last_processed_at=? WHERE singleton=1", (repo.now,))
            return UpdateResult(True, repo.next_offset(), value)


    def bind_bot(self, bot_id):
        _identifier(bot_id)
        with self.transaction() as repo:
            previous = repo._one('SELECT bot_id FROM operational_state WHERE singleton=1')['bot_id']
            if previous is not None and previous != bot_id:
                raise StorageError("База принадлежит другому боту; запуск запрещён.")
            repo._run('UPDATE operational_state SET bot_id=? WHERE singleton=1', (bot_id,))

    def poll_heartbeat(self, *, error_code=None, failed=False):
        # Separate from process_update: a successful empty poll is meaningful too.
        with self.transaction() as repo:
            if failed:
                repo._run('UPDATE operational_state SET last_poll_error_at=?,last_poll_error_code=?,poll_errors=poll_errors+1 WHERE singleton=1',
                          (repo.now, error_code))
            else:
                repo._run('UPDATE operational_state SET last_poll_at=? WHERE singleton=1', (repo.now,))


class Repository:
    """Short-lived transaction API; no commit or transport methods.

    Methods without owner_id are internal operator APIs: steps 4/5 must verify
    Operator's ID before calling these. Client access always uses owner_id methods.
    Time values are integer UTC Unix seconds; no default business timezone.
    """
    def __init__(self, db, now, write):
        self._db, self.now, self._write, self._alive = db, now, write, True

    def _run(self, sql, params=()):
        if not self._alive or not self._write:
            raise StateError()
        return self._db.execute(sql, params)

    def _one(self, sql, params=()):
        if not self._alive:
            raise StateError()
        row = self._db.execute(sql, params).fetchone()
        return dict(row) if row is not None else None

    def _all(self, sql, params=()):
        if not self._alive:
            raise StateError()
        return [dict(row) for row in self._db.execute(sql, params)]

    def next_offset(self):
        return self._one("SELECT next_offset FROM polling_state WHERE singleton=1")["next_offset"]

    def ensure_user(self, user_id: int, *, direct_started: bool = False):
        _identifier(user_id)
        if type(direct_started) is not bool:
            raise StateError()
        self._run("INSERT INTO users(user_id,direct_chat_id,created_at) VALUES (?,?,?) ON CONFLICT(user_id) DO UPDATE SET direct_chat_id=coalesce(excluded.direct_chat_id,users.direct_chat_id)",
                  (user_id, user_id if direct_started else None, self.now))

    def business_chat(self, connection_id: str, chat_id: int, user_id: int):
        _text(connection_id, 256)
        _identifier(chat_id)
        self.ensure_user(user_id)
        previous = self._one("SELECT * FROM business_chats WHERE connection_id=? AND chat_id=?", (connection_id, chat_id))
        if previous and previous["user_id"] != user_id:
            raise OwnershipError()
        self._run("INSERT INTO business_chats(connection_id,chat_id,user_id,updated_at) VALUES (?,?,?,?) ON CONFLICT DO NOTHING", (connection_id, chat_id, user_id, self.now))

    def pause_business(self, connection_id: str, chat_id: int, *, paused: bool):
        if type(paused) is not bool:
            raise StateError()
        if self._run("UPDATE business_chats SET paused=?,updated_at=? WHERE connection_id=? AND chat_id=?", (int(paused), self.now, connection_id, chat_id)).rowcount != 1:
            raise StateError()

    def is_business_paused(self, connection_id: str, chat_id: int) -> bool:
        row = self._one("SELECT paused FROM business_chats WHERE connection_id=? AND chat_id=?", (connection_id, chat_id))
        return row is None or bool(row["paused"])

    def create_draft(self, user_id: int, kind: str, *, source: str = "direct") -> int:
        if kind not in {"registration", "traffic", "technical", "anna"} or source not in {"direct", "business"}:
            raise StateError()
        self.ensure_user(user_id)
        return self._run("INSERT INTO drafts(user_id,kind,source,created_at,updated_at) VALUES (?,?,?,?,?)", (user_id, kind, source, self.now, self.now)).lastrowid

    def get_draft(self, draft_id: int, owner_id: int):
        row = self._one("SELECT * FROM drafts WHERE draft_id=? AND user_id=?", (draft_id, owner_id))
        if row is None:
            raise OwnershipError()
        return row

    def edit_draft(self, draft_id: int, owner_id: int, **fields):
        row = self.get_draft(draft_id, owner_id)
        if row["state"] != "editing" or not fields or fields.keys() - {"email", "nickname", "description", "step"}:
            raise StateError()
        for name, value in fields.items():
            if value is not None:
                _text(value, 128 if name == "step" else 4096)
            elif name == "step":
                raise StateError()
        names = ",".join(f"{name}=?" for name in fields)
        self._run(f"UPDATE drafts SET {names},updated_at=? WHERE draft_id=?", (*fields.values(), self.now, draft_id))

    def cancel_draft(self, draft_id: int, owner_id: int):
        if self.get_draft(draft_id, owner_id)["state"] != "editing":
            raise StateError()
        self._run("UPDATE drafts SET state='cancelled',updated_at=? WHERE draft_id=?", (self.now, draft_id))

    def add_attachment(self, draft_id: int, owner_id: int, media_type: str, file_id: str) -> int:
        if self.get_draft(draft_id, owner_id)["state"] != "editing" or media_type not in {"photo", "document"}:
            raise StateError()
        _text(file_id, 4096)
        self._run("INSERT INTO attachments(draft_id,media_type,file_id,created_at) VALUES (?,?,?,?) ON CONFLICT DO NOTHING", (draft_id, media_type, file_id, self.now))
        return self._one("SELECT attachment_id FROM attachments WHERE draft_id=? AND media_type=? AND file_id=?", (draft_id, media_type, file_id))["attachment_id"]

    def draft_attachments(self, draft_id: int, owner_id: int):
        self.get_draft(draft_id, owner_id)
        return self._all("SELECT * FROM attachments WHERE draft_id=? ORDER BY attachment_id", (draft_id,))

    def confirm_draft(self, draft_id: int, owner_id: int, *, notifications: dict[int, str]) -> dict:
        draft = self.get_draft(draft_id, owner_id)
        if draft["state"] == "submitted":
            return self.get_ticket(draft["submitted_ticket_id"], owner_id)
        if draft["state"] != "editing":
            raise StateError()
        if draft["kind"] == "registration":
            existing = self._one("SELECT ticket_id FROM tickets WHERE user_id=? AND kind='registration' AND status NOT IN ('completed','closed')", (owner_id,))
            if existing:
                raise ActiveRegistration(existing["ticket_id"])
        # Format/consent validation belongs to the approved dialogs in step 4.
        # Storage requires content, but does not invent nickname rules.
        required = ("email", "nickname") if draft["kind"] == "registration" else ("description",)
        if any(not draft[name] for name in required):
            raise StateError()
        status = "waiting_membership" if draft["kind"] == "registration" else "accepted"
        ticket_id = self._run("INSERT INTO tickets(draft_id,user_id,kind,source,status,email,nickname,description,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                              (draft_id, owner_id, draft["kind"], draft["source"], status, draft["email"], draft["nickname"], draft["description"], self.now, self.now)).lastrowid
        self._run("UPDATE drafts SET state='submitted',submitted_ticket_id=?,updated_at=? WHERE draft_id=?", (ticket_id, self.now, draft_id))
        self._run("UPDATE attachments SET ticket_id=? WHERE draft_id=?", (ticket_id, draft_id))
        self._event(ticket_id, f"ticket:{ticket_id}:created", "created", status, owner_id, None, notifications)
        return self.get_ticket(ticket_id, owner_id)

    def get_ticket(self, ticket_id: int, owner_id: int | None = None):
        row = self._one("SELECT * FROM tickets WHERE ticket_id=?" + (" AND user_id=?" if owner_id is not None else ""), (ticket_id, owner_id) if owner_id is not None else (ticket_id,))
        if row is None:
            raise OwnershipError()
        return row

    def list_tickets(self, *, owner_id: int | None = None, status: str | None = None,
                     kind: str | None = None, after: int = 0, limit: int = 50):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise StateError()
        clauses, values = ["ticket_id > ?"], [after]
        for name, value in (("user_id", owner_id), ("status", status), ("kind", kind)):
            if value is not None:
                clauses.append(f"{name}=?")
                values.append(value)
        return self._all("SELECT * FROM tickets WHERE " + " AND ".join(clauses) + " ORDER BY ticket_id LIMIT ?", (*values, limit))

    def ticket_attachments(self, ticket_id: int, owner_id: int | None = None):
        self.get_ticket(ticket_id, owner_id)
        return self._all("SELECT * FROM attachments WHERE ticket_id=? ORDER BY attachment_id", (ticket_id,))

    def ticket_events(self, ticket_id: int, owner_id: int | None = None):
        self.get_ticket(ticket_id, owner_id)
        return self._all("SELECT * FROM ticket_events WHERE ticket_id=? ORDER BY event_id", (ticket_id,))

    def _event(self, ticket_id, key, event_type, status, actor_id, detail, notifications):
        _key(key)
        self.ensure_user(actor_id)
        event_id = self._run("INSERT INTO ticket_events(ticket_id,event_key,event_type,status,actor_id,detail,created_at) VALUES (?,?,?,?,?,?,?)", (ticket_id, key, event_type, status, actor_id, detail, self.now)).lastrowid
        for recipient, template in notifications.items():
            self.enqueue(event_id, recipient, template)
        return event_id

    def change_status(self, ticket_id: int, status: str, *, actor_id: int, event_key: str,
                      notifications: dict[int, str], detail: str | None = None):
        ticket = self.get_ticket(ticket_id)
        _key(event_key)
        previous = self._one("SELECT * FROM ticket_events WHERE event_key=?", (event_key,))
        if previous:
            if (previous["ticket_id"], previous["event_type"], previous["status"], previous["actor_id"], previous["detail"]) != (ticket_id, "status_changed", status, actor_id, detail):
                raise StateError()
            return previous["event_id"]
        transitions = {
            "accepted": {"in_progress", "needs_data", "completed", "closed"},
            "waiting_membership": {"ready_registration", "needs_data", "closed"},
            "ready_registration": {"waiting_membership", "in_progress", "needs_data", "closed"},
            "in_progress": {"waiting_membership", "needs_data", "completed", "closed"},
            "needs_data": {"accepted", "waiting_membership", "ready_registration", "in_progress", "completed", "closed"},
            "completed": set(), "closed": set(),
        }
        if ticket["kind"] == "registration":
            transitions["needs_data"] = {"waiting_membership", "ready_registration", "in_progress", "closed"}
        if status not in transitions[ticket["status"]] or (ticket["kind"] != "registration" and status in {"waiting_membership", "ready_registration"}):
            raise StateError()
        if detail is not None:
            _text(detail)
        if ticket["kind"] == "registration" and status in {"ready_registration", "in_progress"}:
            group = self._one("SELECT resource_id FROM membership_resources WHERE purpose='registration_group' AND enabled=1")
            if group is None or not self.has_access(ticket["user_id"], group["resource_id"]):
                raise StateError()
        self._run("UPDATE tickets SET status=?,updated_at=? WHERE ticket_id=?", (status, self.now, ticket_id))
        return self._event(ticket_id, event_key, "status_changed", status, actor_id, detail, notifications)

    def client_reply(self, ticket_id: int, owner_id: int, text: str, *, event_key: str,
                     notifications: dict[int, str]):
        ticket = self.get_ticket(ticket_id, owner_id)
        _text(text)
        _key(event_key)
        previous = self._one("SELECT * FROM ticket_events WHERE event_key=?", (event_key,))
        if previous:
            if (previous["ticket_id"], previous["event_type"], previous["actor_id"], previous["detail"]) != (ticket_id, "client_reply", owner_id, text):
                raise StateError()
            return previous["event_id"]
        if ticket["status"] != "needs_data":
            raise StateError()
        return self._event(ticket_id, event_key, "client_reply", ticket["status"], owner_id, text, notifications)

    def allow_membership_resource(self, resource_id: int, purpose: str):
        if type(resource_id) is not int or resource_id >= 0 or purpose not in {"registration_group", "materials_group"}:
            raise StorageError("Разрешены только явно настроенные числовые ID закрытых групп.")
        if purpose == "registration_group":
            self._run("UPDATE membership_resources SET enabled=0 WHERE purpose='registration_group' AND resource_id!=?", (resource_id,))
        # Do not resurrect historical access if a resource is enabled/reassigned.
        previous = self._one("SELECT purpose,enabled FROM membership_resources WHERE resource_id=?", (resource_id,))
        if previous and (not previous["enabled"] or previous["purpose"] != purpose):
            self._run("DELETE FROM membership_checks WHERE resource_id=?", (resource_id,))
        self._run("INSERT INTO membership_resources(resource_id,purpose) VALUES (?,?) ON CONFLICT(resource_id) DO UPDATE SET purpose=excluded.purpose,enabled=1", (resource_id, purpose))

    def disable_membership_resource(self, resource_id: int):
        self._run("UPDATE membership_resources SET enabled=0 WHERE resource_id=?", (resource_id,))

    def record_membership(self, user_id: int, resource_id: int, result: str, *, ttl: int,
                          error_code: int | None = None):
        resource = self._one("SELECT * FROM membership_resources WHERE resource_id=? AND enabled=1", (resource_id,))
        if resource is None or result not in {"member", "not_member", "error", "unknown"}:
            raise StateError()
        if type(ttl) is not int or not 0 <= ttl <= 86400 or (error_code is not None and (result != "error" or type(error_code) is not int)):
            raise StateError()
        self.ensure_user(user_id)
        self._run("INSERT INTO membership_checks VALUES (?,?,?,?,?,?) ON CONFLICT(user_id,resource_id) DO UPDATE SET result=excluded.result,checked_at=excluded.checked_at,valid_until=excluded.valid_until,error_code=excluded.error_code", (user_id, resource_id, result, self.now, self.now + ttl, error_code))

    def membership(self, user_id: int, resource_id: int):
        return self._one("SELECT c.* FROM membership_checks c JOIN membership_resources r USING(resource_id) WHERE c.user_id=? AND c.resource_id=? AND r.enabled=1", (user_id, resource_id))

    def has_access(self, user_id: int, resource_id: int) -> bool:
        row = self.membership(user_id, resource_id)
        return bool(row and row["result"] == "member" and row["valid_until"] > self.now)

    def set_setting(self, key: str, value: str):
        if key in {"absence_enabled", "business_paused"}:
            valid = value in {"true", "false"}
        elif key in {"absence_start_utc", "absence_end_utc", "response_after_utc"}:
            valid = isinstance(value, str) and bool(re.fullmatch(r"[0-9]{1,12}", value))
        elif key == "app_timezone":
            from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
            try:
                ZoneInfo(value)
                valid = True
            except (ZoneInfoNotFoundError, ValueError, TypeError):
                valid = False
        else:
            valid = False
        if not valid:
            raise StateError()
        self._run("INSERT INTO settings VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at", (key, value, self.now))

    def get_setting(self, key: str):
        row = self._one("SELECT value FROM settings WHERE key=?", (key,))
        return row["value"] if row else None

    def issue_capability(self, owner_id: int, action: str, *, ttl: int = 600,
                         draft_id: int | None = None, attachment_id: int | None = None,
                         connection_id: str | None = None, chat_id: int | None = None,
                         message_id: int | None = None) -> str:
        if action not in {"handoff", "confirm_draft", "transfer_attachment", "pause_business"} or type(ttl) is not int or not 1 <= ttl <= 3600:
            raise StateError()
        self.ensure_user(owner_id)
        if (connection_id is None) != (chat_id is None):
            raise StateError()
        if connection_id is not None:
            chat = self._one("SELECT user_id FROM business_chats WHERE connection_id=? AND chat_id=?", (connection_id, chat_id))
            if chat is None or chat["user_id"] != owner_id:
                raise OwnershipError()
        if message_id is not None:
            _identifier(message_id)
        if ((action == "confirm_draft" and draft_id is None)
                or (action == "transfer_attachment" and attachment_id is None)
                or (action == "pause_business" and (connection_id is None or message_id is None))):
            raise StateError()
        if draft_id is not None:
            self.get_draft(draft_id, owner_id)
        if attachment_id is not None:
            attachment = self._one("SELECT * FROM attachments WHERE attachment_id=?", (attachment_id,))
            if attachment is None:
                raise OwnershipError()
            self.get_draft(attachment["draft_id"], owner_id)
            if draft_id is not None and attachment["draft_id"] != draft_id:
                raise OwnershipError()
        token = secrets.token_urlsafe(24)
        self._run("INSERT INTO capabilities VALUES (?,?,?,?,?,?,?,?,?,NULL,?)", (hashlib.sha256(token.encode()).hexdigest(), owner_id, action, draft_id, attachment_id, connection_id, chat_id, message_id, self.now + ttl, self.now))
        return token

    def consume_capability(self, token: str, owner_id: int, action: str, *,
                           connection_id: str | None = None, chat_id: int | None = None,
                           message_id: int | None = None):
        _text(token, 128)
        digest = hashlib.sha256(token.encode()).hexdigest()
        row = self._one("SELECT * FROM capabilities WHERE token_hash=? AND user_id=? AND action=? AND connection_id IS ? AND chat_id IS ? AND message_id IS ? AND consumed_at IS NULL AND expires_at>?", (digest, owner_id, action, connection_id, chat_id, message_id, self.now))
        if row is None:
            return None
        self._run("UPDATE capabilities SET consumed_at=? WHERE token_hash=?", (self.now, digest))
        return {name: row[name] for name in ("action", "draft_id", "attachment_id", "connection_id", "chat_id", "message_id")}

    def enqueue(self, event_id: int, recipient_id: int, template_key: str) -> int:
        _key(template_key)
        _identifier(recipient_id)
        if not self._one("SELECT direct_chat_id FROM users WHERE user_id=? AND direct_chat_id IS NOT NULL", (recipient_id,)):
            raise StorageError("Уведомление требует подтверждённого старта прямого чата.")
        existing = self._one("SELECT * FROM outbox WHERE event_id=? AND recipient_id=?", (event_id, recipient_id))
        if existing:
            if existing["template_key"] != template_key:
                raise StateError()
            return existing["outbox_id"]
        return self._run("INSERT INTO outbox(event_id,recipient_id,template_key,available_at,created_at,updated_at) VALUES (?,?,?,?,?,?)", (event_id, recipient_id, template_key, self.now, self.now, self.now)).lastrowid

    def outbox_for_ticket(self, ticket_id: int):
        return self._all("SELECT o.* FROM outbox o JOIN ticket_events e USING(event_id) WHERE e.ticket_id=? ORDER BY o.outbox_id", (ticket_id,))

    def outbox_context(self, outbox_id: int, lease_token: str):
        """Render from event.status/detail, not the ticket's later status.

        Read context while claimed, then commit begin_send in another transaction
        before doing network I/O. No raw Telegram payload is stored here.
        """
        job = self._leased(outbox_id, lease_token, "claimed")
        event = self._one("SELECT * FROM ticket_events WHERE event_id=?", (job["event_id"],))
        ticket = self.get_ticket(event["ticket_id"])
        return {"job": job, "event": event, "ticket": ticket,
                "attachments": self.ticket_attachments(ticket["ticket_id"])}

    def recover_outbox(self):
        # Claim alone has no network side effects; sending might have reached Telegram.
        self._run("UPDATE outbox SET state='retry',available_at=?,lease_token=NULL,lease_until=NULL,updated_at=? WHERE state='claimed' AND lease_until<=?", (self.now, self.now, self.now))
        self._run("UPDATE outbox SET state='uncertain',error_kind='worker_lost',lease_token=NULL,lease_until=NULL,updated_at=? WHERE state='sending' AND lease_until<=?", (self.now, self.now))

    def claim_outbox(self, *, lease_seconds: int = 60):
        if type(lease_seconds) is not int or not 1 <= lease_seconds <= 3600:
            raise StateError()
        self.recover_outbox()
        row = self._one("SELECT * FROM outbox WHERE state IN ('pending','retry') AND available_at<=? ORDER BY available_at,outbox_id LIMIT 1", (self.now,))
        if row is None:
            return None
        token = secrets.token_urlsafe(24)
        self._run("UPDATE outbox SET state='claimed',lease_token=?,lease_until=?,updated_at=? WHERE outbox_id=?", (token, self.now + lease_seconds, self.now, row["outbox_id"]))
        return self._one("SELECT * FROM outbox WHERE outbox_id=?", (row["outbox_id"],))

    def _leased(self, outbox_id, token, state):
        row = self._one("SELECT * FROM outbox WHERE outbox_id=? AND lease_token=? AND state=? AND lease_until>?", (outbox_id, token, state, self.now))
        if row is None:
            raise StateError()
        return row

    def begin_send(self, outbox_id: int, lease_token: str):
        self._leased(outbox_id, lease_token, "claimed")
        self._run("UPDATE outbox SET state='sending',attempts=attempts+1,updated_at=? WHERE outbox_id=?", (self.now, outbox_id))

    def finish_send(self, outbox_id: int, lease_token: str, *, outcome: str,
                    message_id: int | None = None, error_code: int | None = None,
                    retry_after: int | None = None):
        row = self._leased(outbox_id, lease_token, "sending")
        if error_code is not None and type(error_code) is not int:
            raise StateError()
        if outcome == "delivered":
            _identifier(message_id)
            if error_code is not None or retry_after is not None:
                raise StateError()
            state, kind, available = "delivered", None, row["available_at"]
        elif outcome in {"rate_limit", "temporary_rejection"}:
            # Only an unambiguous API rejection can reach these outcomes.
            if (error_code is None or (outcome == "rate_limit" and error_code != 429)
                    or (outcome == "temporary_rejection" and not 500 <= error_code <= 599)):
                raise StateError()
            if retry_after is not None and (type(retry_after) is not int or not 1 <= retry_after <= 604800):
                raise StateError()
            delay = min(3600, 5 * 2 ** min(row["attempts"] - 1, 10))
            available = self.now + max(delay, retry_after or 0)
            state, kind = "retry", outcome
        elif outcome in {"blocked", "permanent_rejection"}:
            if (error_code is None or not 400 <= error_code <= 499 or error_code == 429
                    or (outcome == "blocked" and error_code != 403)):
                raise StateError()
            state, kind, available = "failed", outcome, row["available_at"]
        elif outcome == "uncertain":
            state, kind, available = "uncertain", "transport_unknown", row["available_at"]
        else:
            raise StateError()
        if outcome != "delivered" and message_id is not None:
            raise StateError()
        self._run("UPDATE outbox SET state=?,available_at=?,telegram_message_id=?,error_kind=?,error_code=?,lease_token=NULL,lease_until=NULL,updated_at=? WHERE outbox_id=?", (state, available, message_id, kind, error_code, self.now, outbox_id))
