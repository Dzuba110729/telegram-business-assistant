"""Local maintenance. Only aggregate diagnostics leave the database."""
from contextlib import ExitStack, closing
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import time

from tg_assistant.storage import Storage, StorageError, _secure_path, maintenance_lock, file_lock


COUNTS = ('users', 'tickets', 'drafts', 'attachments', 'reply_files', 'ticket_events',
          'outbox', 'outgoing_intents', 'client_buttons', 'notification_buttons',
          'handoffs', 'faq_cards', 'faq_audit', 'faq_intent_guards', 'telegram_updates')


def summary(storage):
    db = storage._db
    return {'rows': {table: db.execute(f'SELECT count(*) FROM {table}').fetchone()[0] for table in COUNTS},
            'open_tickets': db.execute("SELECT count(*) FROM tickets WHERE status NOT IN ('completed','closed')").fetchone()[0],
            'next_offset': storage.next_offset,
            'approved_faq': db.execute('SELECT count(*) FROM faq_cards WHERE approved_revision IS NOT NULL').fetchone()[0]}


def diagnostics(repo):
    state = repo._one('SELECT * FROM operational_state WHERE singleton=1')
    return {k: v for k, v in state.items() if k not in {'singleton', 'bot_id'}} | {
        'bot_bound': state['bot_id'] is not None,
        'queues': {table: {r['state']: r['n'] for r in repo._all(f'SELECT state,count(*) n FROM {table} GROUP BY state')}
                   for table in ('outbox', 'outgoing_intents')}}


def health(path):
    from tg_assistant.storage import _migrations
    path = _secure_path(path, False)
    with maintenance_lock(path, exclusive=False):
        try:
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
                history = db.execute('SELECT version,name,checksum FROM schema_migrations ORDER BY version').fetchall()
                integrity = [r[0] for r in db.execute('PRAGMA integrity_check')] == ['ok']
                fk = db.execute('PRAGMA foreign_key_check').fetchone() is None
            compatible = history == [m[:3] for m in _migrations()]
            result = {'status': 'ok' if compatible and integrity and fk else 'needs_maintenance',
                      'schema_version': max((r[0] for r in history), default=0),
                      'schema_compatible': compatible, 'integrity': 'ok' if integrity else 'failed',
                      'foreign_keys': fk, 'network': 'disabled', 'telegram_availability': 'not_checked',
                      'timestamps': 'UTC Unix seconds'}
            if compatible and integrity and fk:
                with Storage(path, readonly=True, _locked=True) as storage:
                    with storage.transaction(write=False) as repo:
                        result.update(diagnostics(repo))
            try:
                with file_lock(Path(str(path) + '.service.lock')):
                    result['service_lock'] = 'free'
            except StorageError:
                result['service_lock'] = 'busy_or_unsafe'
            return result
        except sqlite3.Error:
            raise StorageError('Диагностика SQLite не выполнена; целостность не подтверждена.') from None


def checksum(path):
    h = hashlib.sha256()
    with path.open('rb') as source:
        for block in iter(lambda: source.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def sync_dir(directory):
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def new_file(path):
    safe = _secure_path(path, False, missing_ok=True)
    fd = os.open(safe, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    return safe, fd


def publish(temp, target):
    # No overwrite, even on an improbable name collision. Private directory.
    os.link(temp, target, follow_symlinks=False)
    temp.unlink()
    sync_dir(target.parent)


def verify_backup(path):
    path = _secure_path(path, False)
    manifest_path = _secure_path(Path(str(path) + '.manifest.json'), False)
    try:
        if manifest_path.stat().st_size > 65536:
            raise ValueError()
        manifest = json.loads(manifest_path.read_text())
        if (set(manifest) != {'format', 'created_at', 'schema_version', 'sha256', 'summary'} or
                manifest['format'] != 1 or type(manifest['created_at']) is not int or
                manifest['sha256'] != checksum(path)):
            raise ValueError()
        with Storage(path, readonly=True) as storage:
            check = storage.check()
            if manifest['schema_version'] != check['schema_version'] or manifest['summary'] != summary(storage):
                raise ValueError()
        return manifest
    except (ValueError, TypeError, KeyError, sqlite3.Error, OSError):
        raise StorageError('Резервная копия или manifest не прошли проверку.') from None


def write_manifest(snapshot_path, manifest_path):
    with Storage(snapshot_path, readonly=True) as snapshot:
        check = snapshot.check()
        manifest = {'format': 1, 'created_at': int(time.time()),
                    'schema_version': check['schema_version'], 'sha256': checksum(snapshot_path),
                    'summary': summary(snapshot)}
    with snapshot_path.open('rb') as data:
        os.fsync(data.fileno())
    _, fd = new_file(manifest_path)
    try:
        with os.fdopen(fd, 'w') as output:
            json.dump(manifest, output, sort_keys=True)
            output.flush()
            os.fsync(output.fileno())
    except BaseException:
        manifest_path.unlink(missing_ok=True)
        raise
    return manifest


def backup(source, directory):
    with maintenance_lock(source, exclusive=False):
        return _backup(source, directory)


def _backup(source, directory):
    directory = Path(directory)
    name = f'backup-{int(time.time())}-{secrets.token_hex(6)}.sqlite3'
    target = directory / name
    temp = directory / ('.' + name + '.partial')
    manifest_temp = Path(str(temp) + '.manifest.json')
    manifest_target = Path(str(target) + '.manifest.json')
    created = []
    try:
        temp, fd = new_file(temp)
        created.append(temp)
        os.close(fd)
        # sqlite3 backup API holds a consistent snapshot, even while writers commit.
        with Storage(source, readonly=True) as storage:
            with closing(sqlite3.connect(temp)) as destination:
                storage._db.backup(destination, pages=128, sleep=0.01)
        write_manifest(temp, manifest_temp)
        created.append(manifest_temp)
        publish(temp, target)
        publish(manifest_temp, manifest_target)
        verify_backup(target)
        # Only a verified published snapshot may advance the local receipt.
        with Storage(source) as storage:
            with storage.transaction() as repo:
                repo._run('UPDATE operational_state SET last_backup_verified_at=? WHERE singleton=1', (int(time.time()),))
        return {'status': 'backup_verified', 'backup': str(target), 'schema_version': verify_backup(target)['schema_version']}
    except (OSError, sqlite3.Error):
        raise StorageError('Резервирование не завершено; проверьте место и права.') from None
    finally:
        for path in created:
            if path.exists():
                path.unlink()
            lock = Path(str(path) + '.maintenance.lock')
            # Temporary snapshot locks have no concurrent users; retain all real locks.
            if lock.exists():
                lock.unlink()


def restore(backup_path, target, *, replace=False, settings=None):
    """Restore to a new DB; replacement requires exclusive lease + rollback copy.

    A legacy receiver using another UID/directory is outside local flock scope;
    deployment must stop it explicitly, never bypass its permission failures.
    """
    backup_path = Path(backup_path)
    target = _secure_path(target, False, missing_ok=True)
    if backup_path.resolve() == target:
        raise StorageError('Источник и назначение должны различаться.')
    temp = target.with_name('.restore-' + secrets.token_hex(8) + '.sqlite3')
    from tg_assistant.telegram_test import receiver_lock
    with ExitStack() as stack:
        # Token lock is the SAME protocol as the old pilot; taken before maintenance.
        if settings and settings.telegram_bot_token:
            if settings.test_runtime_dir is None:
                raise StorageError('Для восстановления с токеном нужен TEST_RUNTIME_DIR.')
            stack.enter_context(receiver_lock(settings.test_runtime_dir, settings.telegram_bot_token))
        stack.enter_context(maintenance_lock(target))
        manifest = verify_backup(backup_path)
        exists = target.exists()
        if exists and not replace:
            raise StorageError('Назначение существует; требуется явный --replace-existing.')
        # Any remaining journals signal an unclean old process. Never delete blindly.
        if any(Path(str(target) + suffix).exists() for suffix in ('-wal', '-shm', '-journal')):
            raise StorageError('Остались служебные файлы SQLite; выполните отдельную проверку восстановления.')
        with Storage(backup_path, readonly=True) as source:
            bound = source._db.execute('SELECT bot_id FROM operational_state').fetchone()[0]
            if settings and settings.test_bot_id and bound is not None and bound != settings.test_bot_id:
                raise StorageError('Копия принадлежит другому боту.')
        try:
            _, fd = new_file(temp)
            os.close(fd)
            with Storage(backup_path, readonly=True) as source:
                with closing(sqlite3.connect(temp)) as destination:
                    source._db.backup(destination)
            with Storage(temp, readonly=True) as restored:
                restored.check()
                result = summary(restored)
                if result != manifest['summary'] or checksum(temp) != manifest['sha256']:
                    raise StorageError('Сверка восстановленной базы не совпала.')
            with temp.open('rb') as data:
                os.fsync(data.fileno())
            preserved = None
            if exists:
                # Validate old target, including owner, permissions, integrity/schema.
                # Explicitly retain a separate verified online snapshot, never unlink it.
                with Storage(target, readonly=True, _locked=True) as old:
                    old.check()
                    previous_bot = old._db.execute('SELECT bot_id FROM operational_state').fetchone()[0]
                    if previous_bot is not None and bound != previous_bot:
                        raise StorageError('База и копия принадлежат разным ботам или копия не привязана.')
                # backup() normally takes a shared lease; we already hold exclusive.
                preserved = target.with_name('before-restore-' + secrets.token_hex(8) + '.sqlite3')
                _, fd = new_file(preserved)
                os.close(fd)
                with Storage(target, readonly=True, _locked=True) as old:
                    with closing(sqlite3.connect(preserved)) as destination:
                        old._db.backup(destination)
                with Storage(preserved, readonly=True) as old_copy:
                    old_copy.check()
                with preserved.open('rb') as data:
                    os.fsync(data.fileno())
                write_manifest(preserved, Path(str(preserved) + '.manifest.json'))
                verify_backup(preserved)
                sync_dir(target.parent)
                os.replace(temp, target)  # Same-directory rename; requires no open service.
                sync_dir(target.parent)
            else:
                publish(temp, target)
            return {'status': 'restore_verified', 'open_tickets': result['open_tickets'],
                    'schema_version': manifest['schema_version'], 'previous_database': str(preserved) if preserved else None}
        except (OSError, sqlite3.Error):
            raise StorageError('Восстановление не завершено; исходная копия сохранена.') from None
        finally:
            if temp.exists():
                temp.unlink()
            lock = Path(str(temp) + '.maintenance.lock')
            if lock.exists():
                lock.unlink()
