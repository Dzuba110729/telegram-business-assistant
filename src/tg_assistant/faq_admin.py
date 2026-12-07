"""Explicit, offline local-administrator publication; never a Telegram action.

The public entry point requires root and a pinned, protected consent receipt.
It drops to the managed account before SQLite work. No receipt is discovered
or trusted automatically, and this module is not called by the bot router.
"""
from contextlib import ExitStack
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from tg_assistant.faq import Catalog
from tg_assistant.storage import OwnershipError, StateError, Storage, file_lock, maintenance_lock

SOURCE = 'codex_user_chat'
PERFORMER = 'Codex local administrator'


def _validate(raw, expected_sha256, catalog):
    if (not isinstance(raw, bytes) or len(raw) > 100_000
            or not re.fullmatch(r'[0-9a-f]{64}', expected_sha256)
            or hashlib.sha256(raw).hexdigest() != expected_sha256):
        raise StateError()
    try:
        proof = json.loads(raw)
        cards = [c for c in catalog.cards if c.access == 'public']
        expected = [{'card_id': c.card_id, 'title': c.title, 'answer': c.answer,
                     'revision': c.revision, 'access': 'public'} for c in cards]
        valid = (type(proof['format']) is int and proof['format'] == 1 and proof['approval_source'] == SOURCE
                 and proof['performed_by'] == PERFORMER and proof['cards'] == expected
                 and bool(expected) and isinstance(proof['approval_text'], str)
                 and 0 < len(proof['approval_text']) <= 4000
                 and re.fullmatch(r'[0-9a-f]{20}', proof['installed_release'])
                 and datetime.fromisoformat(proof['captured_at_utc']).utcoffset() is not None)
    except (ValueError, TypeError, KeyError):
        raise StateError() from None
    if not valid:
        raise StateError()
    return proof


def _publish_verified(r, settings, catalog, raw, expected_sha256):
    """Trusted internal mutation called only after the root gate, never by JSON/UI.

    Tests use synthetic receipts directly. Host-local Python/SQLite access is
    already privileged; Telegram clients have no route to this internal API.
    """
    if getattr(r, 'operator_id', None) is not None:
        raise OwnershipError()  # No borrowed/fabricated Telegram actor.
    proof = _validate(raw, expected_sha256, catalog)
    cards = [catalog.by_id[c['card_id']] for c in proof['cards']]
    rows = [r._one('SELECT * FROM faq_cards WHERE card_id=?', (c.card_id,)) for c in cards]
    old = r._all('SELECT * FROM faq_admin_approvals WHERE receipt_sha256=?', (expected_sha256,))
    if old:
        if (len(old) != len(cards) or {a['card_id'] for a in old} != {c.card_id for c in cards}
                or any(not catalog.published(r, c, settings) or row['approval_source'] != SOURCE
                       or not any(a['card_id'] == c.card_id and a['epoch'] == row['epoch'] for a in old)
                       for c, row in zip(cards, rows))):
            raise StateError()  # Replaying old consent cannot undo a later revoke/edit.
        return {'status': 'already_published', 'public': len(cards), 'approval_source': SOURCE}
    if any(not row or not row['active'] or row['current_revision'] != c.revision
           or row['current_resource_id'] is not None or row['approved_revision'] is not None
           for c, row in zip(cards, rows)):
        raise StateError()
    r._run('SAVEPOINT faq_admin_publication')
    try:
        quote_hash = hashlib.sha256(proof['approval_text'].encode()).hexdigest()
        for c, row in zip(cards, rows):
            epoch = row['epoch'] + 1
            r._run("UPDATE faq_cards SET approved_revision=?,approved_by=NULL,approved_at=?,approval_source=?,epoch=? WHERE card_id=?",
                   (c.revision, r.now, SOURCE, epoch, c.card_id))
            r._run('INSERT INTO faq_admin_approvals(card_id,revision,epoch,resource_id,approval_source,performed_by,receipt_sha256,approval_text_sha256,reviewed_release,created_at) VALUES (?,?,?,NULL,?,?,?,?,?,?)',
                   (c.card_id, c.revision, epoch, SOURCE, PERFORMER, expected_sha256,
                    quote_hash, proof['installed_release'], r.now))
    except BaseException:
        r._run('ROLLBACK TO faq_admin_publication')
        r._run('RELEASE faq_admin_publication')
        raise
    r._run('RELEASE faq_admin_publication')
    return {'status': 'faq_published', 'public': len(cards), 'approval_source': SOURCE}


def _private_file(path, uid):
    path = Path(path)
    info = path.lstat()
    if (not path.is_absolute() or path.is_symlink() or not stat.S_ISREG(info.st_mode)
            or info.st_uid != uid or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
        raise OwnershipError()
    return path


def _publish_stopped(config, catalog, raw, expected_sha256):
    """Service-account worker; the root gate passes verified bytes by fork."""
    from tg_assistant.config import load_settings
    from tg_assistant.runtime_store import ClientRepository
    from tg_assistant.telegram_test import receiver_lock
    settings = load_settings(config, environ={})
    path = settings.database_path
    if path is None or settings.ai_enabled:
        raise StateError()
    with ExitStack() as stack:
        stack.enter_context(file_lock(Path(str(path) + '.service.lock')))
        if settings.telegram_bot_token:
            stack.enter_context(receiver_lock(settings.test_runtime_dir, settings.telegram_bot_token))
        stack.enter_context(maintenance_lock(path))
        # The exclusive maintenance lease is already held on this same DB.
        # Storage must not acquire a second, conflicting shared flock.
        storage = stack.enter_context(Storage(path, _locked=True))
        with storage.transaction() as repo:
            return _publish_verified(ClientRepository(repo), settings, catalog, raw, expected_sha256)


def publish_receipt(receipt_path, expected_sha256, config_path, *, uid, gid):
    """Root-only maintenance entry. Requires stopped service and protected proof.

    The caller keeps the exact receipt outside Git under a root-owned 700 parent.
    Human consent is an input to an explicit administrator operation, never an
    editable approved flag. The root gate is checked before reading any file.
    """
    if os.geteuid() != 0 or type(uid) is not int or type(gid) is not int or uid <= 0 or gid <= 0:
        raise OwnershipError()
    receipt = _private_file(receipt_path, 0)
    parent = receipt.parent.lstat()
    if receipt.parent.is_symlink() or parent.st_uid != 0 or stat.S_IMODE(parent.st_mode) != 0o700:
        raise OwnershipError()
    config = _private_file(config_path, uid)
    raw = receipt.read_bytes()
    catalog = Catalog.bundled()
    _validate(raw, expected_sha256, catalog)  # Use the same verified bytes below.
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(read_fd)
        try:
            os.setgroups([])
            os.setgid(gid)
            os.setuid(uid)
            result = _publish_stopped(config, catalog, raw, expected_sha256)
            payload = json.dumps(result).encode()
        except BaseException:
            payload = b'{"status":"publication_rejected"}'
        try:
            os.write(write_fd, payload)
        finally:
            os.close(write_fd)
            os._exit(0)
    os.close(write_fd)
    try:
        with os.fdopen(read_fd, 'rb') as stream:
            payload = stream.read(4096)
    finally:
        _, status = os.waitpid(pid, 0)
    result = json.loads(payload)
    if status != 0 or result.get('status') not in {'faq_published', 'already_published'}:
        raise StateError()
    return result
