"""Real files/SQLite, simulated transport, no working config and no Telegram."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
from threading import Event
import time
import unittest
from unittest.mock import patch

from tg_assistant.cli import main
from tg_assistant.faq import Catalog
from tg_assistant.operations import backup, restore, verify_backup, health, summary, checksum
from tg_assistant.runtime import serve
from tg_assistant.runtime_store import ClientRepository
from tg_assistant.service import lifecycle, request_stop, control_path, prevent_sleep
from tg_assistant.storage import Storage, StorageError, maintenance_lock, _migrations
from tg_assistant.telegram_api import TelegramError
from tg_assistant.telegram_test import receiver_lock, TestModeError
import test_runtime as runtime_fixtures


class OperationsTests(unittest.TestCase):
    def setUp(self):
        self.fx = runtime_fixtures.RuntimeTests()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.path, self.storage = self.fx.path, self.fx.storage
        self.backups = self.path.parent / 'copies'
        self.backups.mkdir(mode=0o700)
        self.target = self.path.parent / 'restored.sqlite3'

    def fixture(self):
        f = self.fx
        f.registration()
        f.send('/start', user=20)
        # Store unknown delivery, approvals, callbacks, attachments and an offset.
        with self.storage.transaction() as repo:
            r = ClientRepository(repo)
            catalog = Catalog.bundled()
            catalog.sync(r, f.s)
            r.operator_id = 20
            card = catalog.cards[0]
            row = r._one('SELECT epoch FROM faq_cards WHERE card_id=?', (card.card_id,))
            catalog.decide(r, f.s, card.card_id, card.revision, row['epoch'], approve=True)
            draft = r.create_draft(30, 'technical')
            r.edit_draft(draft, 30, description='Synthetic attachment draft')
            r.add_attachment(draft, 30, 'photo', 'SYNTHETIC_FILE_ID')
            r.intent(30, 'sendMessage', {'chat_id': 30, 'text': 'Synthetic private'}, 'synthetic-uncertain')
            job = r.claim_intent()
            r.begin_intent(job)
            r.finish_intent(job, 'uncertain')
        self.storage.bind_bot(10)

    def take(self):
        return Path(backup(self.path, self.backups)['backup'])

    def all_rows(self, storage):
        names = [r[0] for r in storage._db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {name: [tuple(r) for r in storage._db.execute(f'SELECT * FROM "{name}" ORDER BY rowid')]
                for name in names}

    def cli(self, *args):
        out, err = StringIO(), StringIO()
        with patch.dict(os.environ, {}, clear=True), patch('socket.socket', side_effect=AssertionError('No network')), redirect_stdout(out), redirect_stderr(err):
            code = main(list(map(str, args)))
        return code, out.getvalue(), err.getvalue()

    def test_backup_restore_preserves_every_row_and_callback_approval_offset(self):
        self.fixture()
        snapshot = self.take()
        manifest = verify_backup(snapshot)
        self.assertEqual(manifest['schema_version'], 8)
        self.assertEqual(manifest['summary']['open_tickets'], 1)
        self.assertNotIn('Synthetic private', Path(str(snapshot) + '.manifest.json').read_text())
        result = restore(snapshot, self.target)
        self.assertEqual(result['open_tickets'], 1)
        with Storage(snapshot, readonly=True) as source, Storage(self.target) as restored:
            self.assertEqual(self.all_rows(source), self.all_rows(restored))
            self.assertEqual(summary(source), summary(restored))
            self.assertEqual(restored.next_offset, self.storage.next_offset)
        for file in self.backups.iterdir():
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)
        self.assertFalse(any('.partial' in p.name for p in self.backups.iterdir()))
        self.assertIsNotNone(health(self.path)['last_backup_verified_at'])
        # A restored screen remains a real owner-bound button for the same bot.
        f = self.fx
        f.storage.close()
        f.storage = Storage(self.target, clock=lambda: f.now)
        from tg_assistant.runtime import Application
        f.app = Application(f.storage, f.api, f.s, f.app.me)
        f.api.storage = f.storage
        f.click('Меню Оператора', user=20)
        self.assertIn('Очередь Оператора', f.screen()['text'])

    def test_replace_retains_officially_restorable_previous_database(self):
        self.fixture()
        snapshot = self.take()
        restore(snapshot, self.target)
        with Storage(self.target) as target:
            target.process_update(999, lambda r: r.ensure_user(999))
            previous_rows = self.all_rows(target)
        with self.assertRaises(StorageError):
            restore(snapshot, self.target)
        result = restore(snapshot, self.target, replace=True)
        previous = Path(result['previous_database'])
        verify_backup(previous)
        # Official same command restores the before-replace image without bypasses.
        restored_previous = self.path.parent / 'previous-restored.sqlite3'
        restore(previous, restored_previous)
        with Storage(restored_previous) as old:
            self.assertEqual(self.all_rows(old), previous_rows)

    def test_restore_and_migration_refuse_active_service_or_other_storage(self):
        snapshot = self.take()
        original = checksum(self.path)
        with self.assertRaises(StorageError):
            restore(snapshot, self.path, replace=True)
        with self.assertRaises(StorageError):
            Storage(self.path, initialize=True)
        self.assertEqual(checksum(self.path), original)
        self.storage.close()
        with maintenance_lock(self.path):
            self.assertEqual(self.cli('--storage-init', '--database', self.path)[0], 4)
            self.assertEqual(self.cli('--absence-off', '--database', self.path)[0], 4)
            with self.assertRaises(StorageError):
                restore(snapshot, self.path, replace=True)
        with lifecycle(self.path):
            with Storage(self.path):
                self.assertEqual(health(self.path)['service_lock'], 'busy_or_unsafe')
                with self.assertRaises(StorageError):
                    restore(snapshot, self.path, replace=True)

    def test_legacy_receiver_excludes_restore_and_config_based_migration(self):
        snapshot = self.take()
        config = self.path.parent / 'synthetic.toml'
        settings = self.fx.s
        config.write_text(f'TELEGRAM_BOT_TOKEN="{settings.telegram_bot_token}"\nTEST_RUNTIME_DIR={json.dumps(str(settings.test_runtime_dir))}\nDATABASE_PATH={json.dumps(str(self.path))}\n')
        config.chmod(0o600)
        self.storage.close()
        with receiver_lock(settings.test_runtime_dir, settings.telegram_bot_token):
            self.assertEqual(self.cli('--config', config, '--storage-init')[0], 4)
            with self.assertRaises(TestModeError):
                restore(snapshot, self.target, settings=settings)
        self.assertEqual(self.cli('--config', config, '--storage-init')[0], 0)
        self.assertFalse(self.target.exists())

    def test_damage_bad_manifest_wrong_bot_and_unsafe_files_are_rejected(self):
        self.fixture()
        snapshot = self.take()
        manifest_path = Path(str(snapshot) + '.manifest.json')
        original = manifest_path.read_text()
        for content in ('{}', '{', original.replace('"schema_version": 8', '"schema_version": 700')):
            manifest_path.write_text(content)
            with self.assertRaises(StorageError):
                restore(snapshot, self.target)
        manifest_path.write_text(original)
        with self.assertRaises(StorageError):
            restore(snapshot, self.target, settings=replace(self.fx.s, test_bot_id=123))
        link = self.backups / 'symlink.sqlite3'
        link.symlink_to(snapshot)
        with self.assertRaises(StorageError):
            verify_backup(link)
        link.unlink()
        os.link(snapshot, link)
        with self.assertRaises(StorageError):
            verify_backup(snapshot)
        link.unlink()
        snapshot.chmod(0o644)
        with self.assertRaises(StorageError):
            verify_backup(snapshot)
        snapshot.chmod(0o600)
        # Correctly recomputed checksum does not make corrupt SQLite valid.
        snapshot.write_bytes(b'not SQLite; synthetic secret')
        manifest = json.loads(original)
        manifest['sha256'] = checksum(snapshot)
        manifest_path.write_text(json.dumps(manifest))
        with self.assertRaises(StorageError):
            restore(snapshot, self.target)
        self.assertFalse(self.target.exists())
        self.assertEqual(self.storage.check()['integrity'], 'ok')

    def test_backup_is_consistent_under_concurrent_transactions(self):
        # Multi-page database and a real second SQLite connection/thread writing pairs.
        with self.storage.transaction() as repo:
            for user in range(1000, 1700):
                repo.ensure_user(user)
                draft = repo.create_draft(user, 'technical')
                repo.edit_draft(draft, user, description='Synthetic padding ' * 200)
        ready, end = Event(), Event()
        commits = []
        def writer():
            with Storage(self.path) as other:
                ready.set()
                for user in range(2000, 2100):
                    with other.transaction() as repo:
                        repo.ensure_user(user)
                        draft = repo.create_draft(user, 'technical')
                        repo.edit_draft(draft, user, description='Concurrent synthetic ticket')
                        repo.confirm_draft(draft, user, notifications={})
                    commits.append(user)
                    if end.is_set():
                        break
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(writer)
            self.assertTrue(ready.wait(5))
            snapshot = self.take()
            end.set()
            future.result(timeout=10)
        self.assertTrue(commits)
        restore(snapshot, self.target)
        with Storage(self.target) as restored:
            self.assertEqual(restored.check()['integrity'], 'ok')
            # Every confirmed draft/ticket/event appears together; no torn transaction.
            self.assertEqual(restored._db.execute('SELECT count(*) FROM tickets').fetchone()[0],
                             restored._db.execute('SELECT count(*) FROM ticket_events').fetchone()[0])
            self.assertEqual(restored._db.execute("SELECT count(*) FROM drafts WHERE state='submitted'").fetchone()[0],
                             restored._db.execute('SELECT count(*) FROM tickets').fetchone()[0])

    def test_heartbeat_separate_from_atomic_update_failure_and_empty_poll(self):
        f = self.fx
        def call(method, **params):
            if method == 'getUpdates':
                return [{'update_id': 77}]
            raise AssertionError(method)
        f.api.call = call
        def fail(update):
            self.storage.process_update(update['update_id'], lambda repo: (_ for _ in ()).throw(ValueError('synthetic')))
        f.app.process = fail
        with self.assertRaises(ValueError):
            serve(f.app)
        d = health(self.path)
        self.assertEqual(d['last_poll_at'], 1000)
        self.assertIsNone(d['last_processed_at'])
        self.assertEqual(self.storage.next_offset, 0)
        count = [0]
        def empty(method, **params):
            count[0] += 1
            return []
        f.api.call = empty
        serve(f.app, stop=lambda: count[0] > 0)
        self.assertEqual(health(self.path)['last_poll_at'], 1000)
        self.assertEqual(d['telegram_availability'], 'not_checked')

    def test_stop_between_workers_leaves_outbox_untouched(self):
        stopped = [False]
        def first():
            stopped[0] = True
            return True
        with patch.object(self.fx.app, '_intent', side_effect=first), patch.object(self.fx.app, '_outbox') as second:
            self.fx.app.drain(stop=lambda: stopped[0])
        second.assert_not_called()

    def test_stop_local_request_and_sigterm_release_locks_without_children(self):
        with lifecycle(self.path) as (stop, wait):
            self.assertFalse(stop())
            self.assertEqual(request_stop(self.path)['status'], 'stop_requested')
            before = time.monotonic()
            wait(60)
            self.assertLess(time.monotonic() - before, 1)
            self.assertTrue(stop())
        self.assertFalse(control_path(self.path).exists())
        with self.assertRaises(StorageError):
            request_stop(self.path)
        self.storage.close()
        # A real child running only synthetic local state receives actual SIGTERM.
        script = '''from pathlib import Path
import sys
from tg_assistant.storage import Storage
from tg_assistant.service import lifecycle
with Storage(Path(sys.argv[1])):
    with lifecycle(Path(sys.argv[1])) as (stop, wait):
        print('ready',flush=True)
        while not stop(): wait(60)
print('stopped',flush=True)
'''
        proc = subprocess.Popen([sys.executable, '-c', script, str(self.path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: proc.kill() if proc.poll() is None else None)
        self.assertEqual(proc.stdout.readline().strip(), 'ready')
        proc.send_signal(signal.SIGTERM)
        stdout, stderr = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 0, stderr)
        self.assertIn('stopped', stdout)
        with Storage(self.path, initialize=True):
            pass
        with lifecycle(self.path):
            pass

    def test_health_cli_safe_no_network_and_identity_binding(self):
        self.storage.bind_bot(10)
        self.storage.bind_bot(10)
        with self.assertRaises(StorageError):
            self.storage.bind_bot(11)
        self.storage.poll_heartbeat(failed=True, error_code=429)
        code, out, err = self.cli('--health', '--database', self.path)
        self.assertEqual(code, 0, err)
        d = json.loads(out)
        self.assertEqual(d['poll_errors'], 1)
        self.assertEqual(d['last_poll_error_code'], 429)
        self.assertNotIn('bot_id', d)
        self.assertTrue(d['bot_bound'])
        self.assertNotIn('synthetic@example', out)
        self.storage.close()
        # Old-schema health reports actual version and never auto-migrates.
        old = self.path.parent / 'old.sqlite3'
        with patch('tg_assistant.storage._migrations', return_value=_migrations()[:5]):
            with Storage(old, initialize=True):
                pass
        code, out, err = self.cli('--health', '--database', old)
        self.assertEqual(code, 4, err)
        self.assertEqual(json.loads(out)['schema_version'], 5)
        self.assertFalse(json.loads(out)['schema_compatible'])

    def test_migration_five_to_six_preserves_every_old_table_and_manual_off(self):
        self.storage.close()
        self.path.unlink()
        with patch('tg_assistant.storage._migrations', return_value=_migrations()[:5]):
            with Storage(self.path, initialize=True, clock=lambda: 1000) as old:
                def seed(repo):
                    r = ClientRepository(repo)
                    r.ensure_user(30, direct_started=True)
                    r.ensure_user(20, direct_started=True)
                    draft = r.create_draft(30, 'technical')
                    r.edit_draft(draft, 30, description='Synthetic migration ticket')
                    r.add_attachment(draft, 30, 'photo', 'SYNTHETIC_MIGRATION_FILE')
                    r.confirm_draft(draft, 30, notifications={30: 'client_receipt'})
                    r.screen(30, 'Synthetic', 'migration-screen', buttons=[('Menu', 'menu', {})])
                    catalog = Catalog.bundled()
                    catalog.sync(r, self.fx.s)
                    r.operator_id = 20
                    card = catalog.cards[0]
                    # Seed the historical v5 shape, before provenance existed.
                    r._run('UPDATE faq_cards SET approved_revision=?,approved_by=20,approved_at=?,epoch=1 WHERE card_id=?', (card.revision, r.now, card.card_id))
                    r._run("INSERT INTO faq_audit(card_id,revision,actor_id,decision,epoch,created_at) VALUES (?,?,20,'approve',1,?)", (card.card_id, card.revision, r.now))
                    r.set_absence(False)
                old.process_update(100, seed)
                before = self.all_rows(old)
        with Storage(self.path, initialize=True) as new:
            after = self.all_rows(new)
            for table, rows in before.items():
                if table != 'schema_migrations':
                    actual = [row[:-1] for row in after[table]] if table == 'faq_cards' else after[table]
                    self.assertEqual(rows, actual, table)
            self.assertEqual(new.next_offset, 101)
            with new.transaction() as repo:
                self.assertFalse(ClientRepository(repo).absence()[0])
            self.assertEqual(new._db.execute('SELECT last_processed_at FROM operational_state').fetchone()[0], 1000)
            self.assertIsNone(new._db.execute('SELECT last_poll_at FROM operational_state').fetchone()[0])


    def test_cli_backup_verify_restore_chain_and_failed_backup_has_no_receipt(self):
        code, out, err = self.cli('--backup', '--database', self.path, '--backup-dir', self.backups)
        self.assertEqual(code, 0, err)
        copied = json.loads(out)['backup']
        self.assertEqual(self.cli('--verify-backup', copied)[0], 0)
        code, out, err = self.cli('--restore', copied, '--database', self.target)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)['status'], 'restore_verified')
        with self.storage.transaction() as repo:
            repo._run('UPDATE operational_state SET last_backup_verified_at=NULL')
        bad_dir = self.path.parent / 'public-dir'
        bad_dir.mkdir(mode=0o755)
        self.assertEqual(self.cli('--backup', '--database', self.path, '--backup-dir', bad_dir)[0], 4)
        self.assertIsNone(health(self.path)['last_backup_verified_at'])
        self.assertFalse(list(bad_dir.iterdir()))

    def test_recovery_notice_to_anna_is_durable_and_not_duplicated(self):
        self.storage.poll_heartbeat(failed=True, error_code=429)
        self.storage.poll_heartbeat(failed=True, error_code=0)
        self.storage.poll_heartbeat()
        self.fx.app.recovery_notice()
        self.fx.app.recovery_notice()
        with self.storage.transaction(write=False) as repo:
            jobs = repo._all("SELECT * FROM outgoing_intents WHERE intent_key LIKE 'poll-recovery:%'")
            self.assertEqual(len(jobs), 1)
            self.assertEqual(jobs[0]['user_id'], 20)
            self.assertEqual(jobs[0]['operator_id'], 20)
            self.assertNotIn('synthetic@example', jobs[0]['payload'])
        self.fx.app.drain()
        self.assertEqual(len(self.fx.api.messages), 1)
        self.assertIn('Polling снова', self.fx.api.messages[0]['text'])

    def test_delivery_alerts_do_not_alert_on_their_own_failed_delivery(self):
        with self.storage.transaction() as repo:
            r = ClientRepository(repo)
            r.ensure_user(30)
            r.intent(30, 'sendMessage', {'chat_id': 30, 'text': 'Synthetic'}, 'ordinary-job')
            job = r.claim_intent()
            r.begin_intent(job)
            r.finish_intent(job, 'uncertain')
        self.fx.app.recovery_notice()
        self.fx.api.error = TelegramError(403, rejected=True)
        self.fx.app.drain()
        self.fx.app.recovery_notice()
        self.fx.app.recovery_notice()
        with self.storage.transaction(write=False) as repo:
            alerts = repo._all("SELECT * FROM outgoing_intents WHERE intent_key LIKE 'delivery-alert:%'")
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]['state'], 'failed')
        self.assertEqual(alerts[0]['user_id'], 20)

    def test_replace_does_not_mix_two_bound_bot_databases_without_config(self):
        self.storage.bind_bot(10)
        copied = self.take()
        with Storage(self.target, initialize=True) as other:
            other.bind_bot(11)
        previous = checksum(self.target)
        with self.assertRaises(StorageError):
            restore(copied, self.target, replace=True)
        self.assertEqual(checksum(self.target), previous)

    def test_operator_health_is_role_checked(self):
        from tg_assistant.operator import Operator
        from tg_assistant.storage import OwnershipError
        op = Operator(self.fx.app.router)
        with self.storage.transaction() as repo:
            r = ClientRepository(repo)
            with self.assertRaises(OwnershipError):
                op.health(r)
        self.fx.send('/start', user=20)
        self.fx.click('Состояние сервиса', user=20)
        self.assertIn('Локальная диагностика', self.fx.screen()['text'])
        self.assertNotIn('synthetic@example', self.fx.screen()['text'])


if __name__ == '__main__':
    unittest.main()
