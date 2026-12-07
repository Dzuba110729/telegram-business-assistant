from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

from tg_assistant.storage import (
    ActiveRegistration, OwnershipError, StateError, Storage, StorageError, _migrations,
)


ROOT = Path(__file__).resolve().parents[1]


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="tg-assistant-storage-")
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "synthetic.sqlite3"
        self.now = 1000
        self.storage = Storage(self.path, initialize=True, clock=lambda: self.now)
        self.addCleanup(lambda: self.storage.close())

    def reopen(self):
        self.storage.close()
        self.storage = Storage(self.path, clock=lambda: self.now)

    def draft(self, repo, *, user=10, kind="technical"):
        repo.ensure_user(user, direct_started=True)
        draft = repo.create_draft(user, kind)
        repo.edit_draft(draft, user, email="synthetic@example.test", nickname="synthetic",
                        description="Synthetic issue", step="preview")
        return draft

    def ticket(self, *, user=10, kind="technical", notify=True):
        with self.storage.transaction() as repo:
            draft = self.draft(repo, user=user, kind=kind)
            ticket = repo.confirm_draft(draft, user, notifications={user: "ticket.created"} if notify else {})
        return draft, ticket

    def claim(self, *, start=True, lease=60):
        with self.storage.transaction() as repo:
            job = repo.claim_outbox(lease_seconds=lease)
        if start:
            with self.storage.transaction() as repo:
                repo.begin_send(job["outbox_id"], job["lease_token"])
        return job

    def finish(self, job, **outcome):
        with self.storage.transaction() as repo:
            repo.finish_send(job["outbox_id"], job["lease_token"], **outcome)

    def jobs(self, ticket):
        with self.storage.transaction(write=False) as repo:
            return repo.outbox_for_ticket(ticket["ticket_id"])

    def test_real_migrations_are_idempotent_and_enable_foreign_keys(self):
        self.assertEqual(self.storage.check()["schema_version"], 8)
        self.storage.close()
        with Storage(self.path, initialize=True) as storage:
            self.assertEqual(storage.check()["integrity"], "ok")
            history = storage._db.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
            self.assertEqual([row[0] for row in history], [1, 2, 3, 4, 5, 6, 7, 8])
            with self.assertRaises(StorageError):
                with storage.transaction() as repo:
                    repo.add_attachment(999, 10, "photo", "SYNTHETIC_FILE")
            with self.assertRaises(sqlite3.IntegrityError):
                storage._db.execute("INSERT INTO business_chats(connection_id,chat_id,user_id,paused,updated_at) VALUES ('fake',10,999,1,0)")

    def test_incremental_migration_of_version_one(self):
        self.storage.close()
        self.path.unlink()
        version, name, digest, script = _migrations()[0]
        connection = sqlite3.connect(self.path)
        os.chmod(self.path, 0o600)
        connection.executescript(script)
        connection.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY,name TEXT,checksum TEXT)")
        connection.execute("INSERT INTO schema_migrations VALUES (?,?,?)", (version, name, digest))
        connection.execute("INSERT INTO users VALUES (10,10,123)")
        connection.commit()
        connection.close()
        with self.assertRaises(StorageError):
            Storage(self.path)
        with Storage(self.path, initialize=True) as upgraded:
            self.assertEqual(upgraded.check()["schema_version"], 8)
            self.assertEqual(upgraded._db.execute("SELECT created_at FROM users").fetchone()[0], 123)

    def test_version_two_upgrade_preserves_ticket_attachment_outbox_offset_and_hashes(self):
        self.storage.close()
        self.path.unlink()
        first_two = _migrations()[:2]
        with patch('tg_assistant.storage._migrations', return_value=first_two):
            with Storage(self.path, initialize=True) as old:
                def original(repo):
                    d = self.draft(repo)
                    repo.add_attachment(d, 10, 'document', 'SYNTHETIC_OLD_FILE')
                    return repo.confirm_draft(d, 10, notifications={10: 'client_receipt'})
                old.process_update(42, original)
        with Storage(self.path, initialize=True) as upgraded:
            self.assertEqual(upgraded.check()['schema_version'], 8)
            self.assertEqual(upgraded.next_offset, 43)
            with upgraded.transaction() as repo:
                self.assertEqual(repo.get_ticket(1, 10)['description'], 'Synthetic issue')
                self.assertEqual(repo.ticket_attachments(1, 10)[0]['file_id'], 'SYNTHETIC_OLD_FILE')
                self.assertEqual(repo.outbox_for_ticket(1)[0]['state'], 'pending')
                self.assertEqual(repo.get_setting('absence_enabled'), 'false')
            history = [tuple(row) for row in upgraded._db.execute('SELECT version,name,checksum FROM schema_migrations ORDER BY version')]
            self.assertEqual(history[:2], [item[:3] for item in first_two])
            self.assertFalse(upgraded.process_update(42, lambda _: self.fail('replay')).processed)

    def test_failed_migration_rolls_back_ddl_and_history(self):
        broken = [(1, "001_bad.sql", "synthetic", "CREATE TABLE should_rollback (id INTEGER);\nINVALID SQL;\n")]
        self.storage.close()
        self.path.unlink()
        with patch("tg_assistant.storage._migrations", return_value=broken):
            with self.assertRaises(StorageError):
                Storage(self.path, initialize=True)
        with sqlite3.connect(self.path) as connection:
            self.assertEqual(connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(), [])

    def test_tampered_and_future_migrations_fail_closed(self):
        self.storage._db.execute("UPDATE schema_migrations SET checksum='tampered' WHERE version=1")
        self.storage.close()
        for initialize in (False, True):
            with self.subTest(initialize=initialize), self.assertRaises(StorageError):
                Storage(self.path, initialize=initialize)
        with sqlite3.connect(self.path) as connection:
            connection.execute("DELETE FROM schema_migrations")
            connection.execute("INSERT INTO schema_migrations VALUES (99,'future','synthetic')")
        with self.assertRaises(StorageError):
            Storage(self.path, initialize=True)

    def test_confirm_only_assigns_number_after_confirmation_and_is_idempotent(self):
        with self.storage.transaction() as repo:
            draft = self.draft(repo)
            self.assertEqual(repo.list_tickets(owner_id=10), [])
            self.assertIsNone(repo.get_draft(draft, 10)["submitted_ticket_id"])
            first = repo.confirm_draft(draft, 10, notifications={10: "ticket.created"})
        self.reopen()
        with self.storage.transaction() as repo:
            second = repo.confirm_draft(draft, 10, notifications={10: "ticket.created"})
            self.assertEqual(first, second)
            self.assertEqual(len(repo.ticket_events(first["ticket_id"], 10)), 1)
            self.assertEqual(len(repo.outbox_for_ticket(first["ticket_id"])), 1)
            self.assertEqual(len(repo.list_tickets(owner_id=10)), 1)

    def test_unique_active_registration_preserves_second_draft(self):
        _, ticket = self.ticket(kind="registration")
        with self.storage.transaction() as repo:
            other = self.draft(repo, kind="registration")
        with self.assertRaises(ActiveRegistration) as caught:
            with self.storage.transaction() as repo:
                repo.confirm_draft(other, 10, notifications={10: "ticket.created"})
        self.assertEqual(caught.exception.ticket_id, ticket["ticket_id"])
        self.reopen()
        with self.storage.transaction() as repo:
            self.assertEqual(repo.get_draft(other, 10)["state"], "editing")
            self.assertEqual(len(repo.list_tickets()), 1)
            repo.change_status(ticket["ticket_id"], "closed", actor_id=10, event_key="close:first", notifications={})
            second = repo.confirm_draft(other, 10, notifications={})
            self.assertGreater(second["ticket_id"], ticket["ticket_id"])

    def test_sqlite_index_enforces_active_registration_even_outside_api(self):
        self.ticket(kind="registration")
        with self.storage.transaction() as repo:
            other = self.draft(repo, kind="registration")
        with self.assertRaises(sqlite3.IntegrityError):
            self.storage._db.execute("INSERT INTO tickets(draft_id,user_id,kind,source,status,created_at,updated_at) VALUES (?,10,'registration','direct','waiting_membership',0,0)", (other,))

    def test_owner_checks_all_draft_and_ticket_paths(self):
        draft, ticket = self.ticket()
        with self.storage.transaction() as repo:
            other = self.draft(repo, user=20)
            attachment = repo.add_attachment(other, 20, "photo", "SYNTHETIC_FILE")
        operations = [
            lambda r: r.get_draft(draft, 20),
            lambda r: r.edit_draft(draft, 20, description="bad"),
            lambda r: r.cancel_draft(draft, 20),
            lambda r: r.add_attachment(draft, 20, "photo", "bad"),
            lambda r: r.draft_attachments(draft, 20),
            lambda r: r.confirm_draft(draft, 20, notifications={}),
            lambda r: r.get_ticket(ticket["ticket_id"], 20),
            lambda r: r.ticket_attachments(ticket["ticket_id"], 20),
            lambda r: r.ticket_events(ticket["ticket_id"], 20),
            lambda r: r.client_reply(ticket["ticket_id"], 20, "bad", event_key="bad", notifications={}),
            lambda r: r.issue_capability(10, "handoff", draft_id=other),
            lambda r: r.issue_capability(10, "transfer_attachment", attachment_id=attachment),
        ]
        for operation in operations:
            with self.subTest(operation=operation), self.assertRaises(OwnershipError):
                with self.storage.transaction() as repo:
                    operation(repo)

    def test_draft_attachments_ticket_status_and_events_survive_reopen(self):
        with self.storage.transaction() as repo:
            draft = self.draft(repo)
            first = repo.add_attachment(draft, 10, "photo", "SYNTHETIC_PHOTO")
            self.assertEqual(first, repo.add_attachment(draft, 10, "photo", "SYNTHETIC_PHOTO"))
            repo.add_attachment(draft, 10, "document", "SYNTHETIC_DOCUMENT")
        self.reopen()
        with self.storage.transaction() as repo:
            self.assertEqual(repo.get_draft(draft, 10)["step"], "preview")
            self.assertEqual(len(repo.draft_attachments(draft, 10)), 2)
            ticket = repo.confirm_draft(draft, 10, notifications={10: "ticket.created"})
            repo.change_status(ticket["ticket_id"], "needs_data", actor_id=10, event_key="request:1", detail="Synthetic question", notifications={10: "ticket.needs_data"})
        self.reopen()
        with self.storage.transaction() as repo:
            self.assertEqual(repo.get_ticket(ticket["ticket_id"], 10)["status"], "needs_data")
            self.assertEqual([a["file_id"] for a in repo.ticket_attachments(ticket["ticket_id"], 10)], ["SYNTHETIC_PHOTO", "SYNTHETIC_DOCUMENT"])
            events = repo.ticket_events(ticket["ticket_id"], 10)
            self.assertEqual(events[1]["detail"], "Synthetic question")
            self.assertEqual(len(repo.outbox_for_ticket(ticket["ticket_id"])), 2)

    def test_repeat_update_has_no_side_effects_and_persists_offset(self):
        def handle(repo):
            draft = self.draft(repo)
            return repo.confirm_draft(draft, 10, notifications={10: "ticket.created"})["ticket_id"]
        result = self.storage.process_update(42, handle)
        self.assertTrue(result.processed)
        self.assertEqual(result.next_offset, 43)
        self.reopen()
        duplicate = self.storage.process_update(42, lambda r: self.fail("replayed handler"))
        self.assertFalse(duplicate.processed)
        self.assertIsNone(duplicate.value)
        self.assertEqual(duplicate.next_offset, 43)
        self.storage.process_update(40, lambda r: None)
        self.assertEqual(self.storage.next_offset, 43)
        with self.storage.transaction(write=False) as repo:
            self.assertEqual(len(repo.list_tickets()), 1)
            self.assertEqual(len(repo.outbox_for_ticket(result.value)), 1)
        columns = [r[1] for r in self.storage._db.execute("PRAGMA table_info(telegram_updates)")]
        self.assertEqual(columns, ["update_id", "processed_at"])

    def test_handler_failure_rolls_back_update_ticket_event_outbox_and_offset(self):
        def broken(repo):
            draft = self.draft(repo)
            ticket = repo.confirm_draft(draft, 10, notifications={10: "ticket.created"})
            repo.set_setting("absence_enabled", "true")
            raise RuntimeError("synthetic failure after outbox")
        with self.assertRaises(RuntimeError):
            self.storage.process_update(100, broken)
        self.reopen()
        self.assertEqual(self.storage.next_offset, 0)
        for table in ("users", "drafts", "tickets", "ticket_events", "outbox", "telegram_updates"):
            self.assertEqual(self.storage._db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        with self.storage.transaction(write=False) as repo:
            self.assertEqual(repo.get_setting("absence_enabled"), "false")
        self.assertTrue(self.storage.process_update(100, lambda r: None).processed)
        self.assertEqual(self.storage.next_offset, 101)

    def test_error_during_enqueue_rolls_back_confirmation(self):
        with self.storage.transaction() as repo:
            draft = self.draft(repo)
        with self.assertRaises(StorageError):
            self.storage.process_update(70, lambda repo: repo.confirm_draft(draft, 10, notifications={10: "ticket.created", 20: "ticket.created"}))
        self.reopen()
        with self.storage.transaction(write=False) as repo:
            self.assertEqual(repo.get_draft(draft, 10)["state"], "editing")
            self.assertEqual(repo.list_tickets(), [])
            self.assertEqual(repo.next_offset(), 0)

    def test_abrupt_process_exit_rolls_back_uncommitted_update(self):
        self.storage.close()
        script = """
import os
from pathlib import Path
import sys
from tg_assistant.storage import Storage
with Storage(Path(sys.argv[1])) as storage:
    def handler(repo):
        repo.ensure_user(10, direct_started=True)
        draft = repo.create_draft(10, 'technical')
        repo.edit_draft(draft, 10, description='Synthetic crash test')
        repo.confirm_draft(draft, 10, notifications={10: 'ticket.created'})
        os._exit(17)
    storage.process_update(700, handler)
"""
        result = subprocess.run([sys.executable, "-c", script, str(self.path)],
                                cwd=self.path.parent, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 17, result.stderr)
        self.reopen()
        self.assertEqual(self.storage.check()["integrity"], "ok")
        self.assertEqual(self.storage.next_offset, 0)
        for table in ("users", "drafts", "tickets", "ticket_events", "outbox", "telegram_updates"):
            self.assertEqual(self.storage._db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        self.assertTrue(self.storage.process_update(700, lambda r: None).processed)

    def test_invalid_update_identifiers_do_not_start_processing(self):
        for identifier in (-1, True, "42", 2**63):
            with self.subTest(identifier=identifier), self.assertRaises(StorageError):
                self.storage.process_update(identifier, lambda r: self.fail("invalid update processed"))
        self.assertEqual(self.storage.next_offset, 0)

    def test_two_connections_process_same_update_once(self):
        self.storage.close()
        barrier = Barrier(2)
        def worker():
            with Storage(self.path) as storage:
                barrier.wait(timeout=5)
                def handler(repo):
                    draft = self.draft(repo)
                    return repo.confirm_draft(draft, 10, notifications={10: "ticket.created"})["ticket_id"]
                return storage.process_update(200, handler).processed
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: worker(), range(2)))
        self.assertEqual(sorted(results), [False, True])
        self.reopen()
        with self.storage.transaction(write=False) as repo:
            self.assertEqual(len(repo.list_tickets()), 1)
            self.assertEqual(repo.next_offset(), 201)

    def test_event_and_outbox_keys_are_idempotent_and_conflicts_fail(self):
        _, ticket = self.ticket()
        with self.storage.transaction() as repo:
            kwargs = dict(actor_id=10, event_key="status:1", notifications={10: "ticket.status"})
            first = repo.change_status(ticket["ticket_id"], "in_progress", **kwargs)
            self.assertEqual(first, repo.change_status(ticket["ticket_id"], "in_progress", **kwargs))
            self.assertEqual(repo.enqueue(first, 10, "ticket.status"), repo.enqueue(first, 10, "ticket.status"))
            self.assertEqual(len(repo.outbox_for_ticket(ticket["ticket_id"])), 2)
        with self.assertRaises(StateError):
            with self.storage.transaction() as repo:
                repo.change_status(ticket["ticket_id"], "closed", **kwargs)
        with self.assertRaises(StateError):
            with self.storage.transaction() as repo:
                repo.enqueue(first, 10, "different.template")

    def test_reply_and_processing_old_ticket_do_not_depend_on_absence(self):
        _, ticket = self.ticket()
        with self.storage.transaction() as repo:
            repo.set_setting("absence_enabled", "false")
            repo.change_status(ticket["ticket_id"], "needs_data", actor_id=10, event_key="question", notifications={10: "ticket.question"})
            reply = repo.client_reply(ticket["ticket_id"], 10, "Synthetic answer", event_key="reply:1", notifications={10: "ticket.reply"})
            self.assertEqual(reply, repo.client_reply(ticket["ticket_id"], 10, "Synthetic answer", event_key="reply:1", notifications={10: "ticket.reply"}))
            repo.change_status(ticket["ticket_id"], "completed", actor_id=10, event_key="done", notifications={10: "ticket.completed"})
        self.reopen()
        self.assertEqual(len(self.jobs(ticket)), 4)

    def test_membership_requires_allowlist_and_separates_error_denial_and_expiry(self):
        with self.storage.transaction() as repo:
            repo.allow_membership_resource(-101, "registration_group")
            repo.allow_membership_resource(-202, "materials_group")
            repo.record_membership(10, -101, "member", ttl=10)
            repo.record_membership(10, -202, "not_member", ttl=10)
            self.assertTrue(repo.has_access(10, -101))
            self.assertFalse(repo.has_access(10, -202))
            repo.record_membership(10, -202, "error", ttl=10, error_code=403)
            self.assertEqual(repo.membership(10, -202)["result"], "error")
            self.assertFalse(repo.has_access(10, -202))
        self.reopen()
        self.now += 10
        with self.storage.transaction() as repo:
            self.assertFalse(repo.has_access(10, -101))
            repo.record_membership(10, -101, "member", ttl=100)
            repo.disable_membership_resource(-101)
            self.assertFalse(repo.has_access(10, -101))
        for resource in ("@example_channel", 123, -999):
            with self.subTest(resource=resource), self.assertRaises(StorageError):
                with self.storage.transaction() as repo:
                    repo.record_membership(10, resource, "member", ttl=100)
        with self.assertRaises(StorageError):
            with self.storage.transaction() as repo:
                repo.allow_membership_resource(-555, "channel")

    def test_registration_readiness_and_start_require_fresh_group_access(self):
        _, ticket = self.ticket(kind="registration")
        kwargs = dict(actor_id=10, event_key="ready", notifications={10: "ticket.ready"})
        with self.assertRaises(StateError):
            with self.storage.transaction() as repo:
                repo.change_status(ticket["ticket_id"], "ready_registration", **kwargs)
        with self.storage.transaction() as repo:
            repo.allow_membership_resource(-101, "registration_group")
            repo.record_membership(10, -101, "member", ttl=10)
            repo.change_status(ticket["ticket_id"], "ready_registration", **kwargs)
        self.now += 10
        with self.assertRaises(StateError):
            with self.storage.transaction() as repo:
                repo.change_status(ticket["ticket_id"], "in_progress", actor_id=10, event_key="start", notifications={})
        with self.storage.transaction() as repo:
            repo.record_membership(10, -101, "error", ttl=10, error_code=429)
            repo.change_status(ticket["ticket_id"], "waiting_membership", actor_id=10, event_key="wait", notifications={})

    def test_capabilities_owner_action_ttl_once_and_rollback(self):
        with self.storage.transaction() as repo:
            draft = self.draft(repo)
            token = repo.issue_capability(10, "handoff", draft_id=draft, ttl=60)
        self.reopen()
        digest = self.storage._db.execute("SELECT token_hash FROM capabilities").fetchone()[0]
        self.assertEqual(digest, hashlib.sha256(token.encode()).hexdigest())
        with self.storage.transaction() as repo:
            self.assertIsNone(repo.consume_capability(token, 20, "handoff"))
            self.assertIsNone(repo.consume_capability(token, 10, "confirm_draft"))
        with self.assertRaises(RuntimeError):
            with self.storage.transaction() as repo:
                self.assertEqual(repo.consume_capability(token, 10, "handoff")["draft_id"], draft)
                raise RuntimeError("rollback consumed link")
        with self.storage.transaction() as repo:
            self.assertIsNotNone(repo.consume_capability(token, 10, "handoff"))
            self.assertIsNone(repo.consume_capability(token, 10, "handoff"))
            expired = repo.issue_capability(10, "handoff", ttl=1)
        self.now += 1
        with self.storage.transaction() as repo:
            self.assertIsNone(repo.consume_capability(expired, 10, "handoff"))

    def test_registration_cannot_bypass_group_after_request_for_data(self):
        _, ticket = self.ticket(kind="registration")
        with self.storage.transaction() as repo:
            repo.change_status(ticket["ticket_id"], "needs_data", actor_id=10, event_key="question", notifications={})
        for status in ("accepted", "completed", "in_progress", "ready_registration"):
            with self.subTest(status=status), self.assertRaises(StateError):
                with self.storage.transaction() as repo:
                    repo.change_status(ticket["ticket_id"], status, actor_id=10, event_key="bypass", notifications={})
        with self.storage.transaction() as repo:
            repo.allow_membership_resource(-101, "registration_group")
            repo.record_membership(10, -101, "member", ttl=100)
            repo.change_status(ticket["ticket_id"], "in_progress", actor_id=10, event_key="start", notifications={})
            repo.change_status(ticket["ticket_id"], "needs_data", actor_id=10, event_key="question:2", notifications={})
        with self.assertRaises(StateError):
            with self.storage.transaction() as repo:
                repo.change_status(ticket["ticket_id"], "completed", actor_id=10, event_key="bypass:2", notifications={})
        with self.storage.transaction() as repo:
            repo.change_status(ticket["ticket_id"], "in_progress", actor_id=10, event_key="resume", notifications={})
            repo.change_status(ticket["ticket_id"], "completed", actor_id=10, event_key="done", notifications={})

    def test_capability_binds_callback_to_business_connection_chat_and_message(self):
        with self.storage.transaction() as repo:
            repo.business_chat("CONNECTION_A", 10, 10)
            repo.business_chat("CONNECTION_B", 10, 10)
            token = repo.issue_capability(10, "pause_business", connection_id="CONNECTION_A", chat_id=10, message_id=99)
        self.reopen()
        for context in ({}, {"connection_id": "CONNECTION_B", "chat_id": 10, "message_id": 99},
                        {"connection_id": "CONNECTION_A", "chat_id": 20, "message_id": 99},
                        {"connection_id": "CONNECTION_A", "chat_id": 10, "message_id": 100}):
            with self.storage.transaction() as repo:
                self.assertIsNone(repo.consume_capability(token, 10, "pause_business", **context))
        with self.storage.transaction() as repo:
            self.assertIsNotNone(repo.consume_capability(token, 10, "pause_business", connection_id="CONNECTION_A", chat_id=10, message_id=99))

    def test_switch_registration_group_disables_old_access_and_requires_new_check(self):
        _, ticket = self.ticket(kind="registration")
        with self.storage.transaction() as repo:
            repo.allow_membership_resource(-101, "registration_group")
            repo.allow_membership_resource(-201, "materials_group")
            repo.allow_membership_resource(-202, "materials_group")
            repo.record_membership(10, -101, "member", ttl=100)
            repo.allow_membership_resource(-102, "registration_group")
            self.assertFalse(repo.has_access(10, -101))
            self.assertEqual(len(repo._all("SELECT * FROM membership_resources WHERE purpose='registration_group' AND enabled=1")), 1)
            self.assertEqual(len(repo._all("SELECT * FROM membership_resources WHERE purpose='materials_group' AND enabled=1")), 2)
        with self.assertRaises(StateError):
            with self.storage.transaction() as repo:
                repo.change_status(ticket["ticket_id"], "ready_registration", actor_id=10, event_key="ready", notifications={})
        with self.storage.transaction() as repo:
            repo.record_membership(10, -102, "member", ttl=100)
            repo.change_status(ticket["ticket_id"], "ready_registration", actor_id=10, event_key="ready", notifications={})
            repo.allow_membership_resource(-101, "registration_group")
            self.assertFalse(repo.has_access(10, -101))

    def test_pause_and_settings_persist_with_safe_defaults(self):
        with self.storage.transaction() as repo:
            self.assertEqual(repo.get_setting("absence_enabled"), "false")
            self.assertEqual(repo.get_setting("business_paused"), "true")
            self.assertIsNone(repo.get_setting("app_timezone"))
            repo.business_chat("SYNTHETIC_CONNECTION", 10, 10)
            self.assertTrue(repo.is_business_paused("SYNTHETIC_CONNECTION", 10))
            repo.pause_business("SYNTHETIC_CONNECTION", 10, paused=False)
            repo.set_setting("absence_end_utc", "1234567890")
        self.reopen()
        with self.storage.transaction() as repo:
            self.assertFalse(repo.is_business_paused("SYNTHETIC_CONNECTION", 10))
            self.assertTrue(repo.is_business_paused("OTHER", 10))
            repo.pause_business("SYNTHETIC_CONNECTION", 10, paused=True)
            self.assertEqual(repo.get_setting("absence_end_utc"), "1234567890")
        self.reopen()
        with self.storage.transaction(write=False) as repo:
            self.assertTrue(repo.is_business_paused("SYNTHETIC_CONNECTION", 10))

    def test_mutations_require_live_write_transaction(self):
        with self.storage.transaction() as repo:
            repo.ensure_user(10)
        with self.assertRaises(StateError):
            repo.ensure_user(20)
        with self.assertRaises(StateError):
            repo.list_tickets()
        with self.assertRaises(StateError):
            with self.storage.transaction(write=False) as reader:
                reader.ensure_user(20)
        with self.storage.transaction() as outer:
            with self.assertRaises(StateError):
                with self.storage.transaction():
                    pass
        with Storage(self.path, readonly=True) as reader:
            with self.assertRaises(StateError):
                with reader.transaction():
                    pass

    def test_invalid_draft_fields_and_terminal_status_cannot_change(self):
        with self.storage.transaction() as repo:
            draft = repo.create_draft(10, "registration")
        with self.assertRaises(StateError):
            with self.storage.transaction() as repo:
                repo.confirm_draft(draft, 10, notifications={})
        for field in ("raw_update", "token", "telegram_username"):
            with self.assertRaises(StateError):
                with self.storage.transaction() as repo:
                    repo.edit_draft(draft, 10, **{field: "synthetic"})
        _, ticket = self.ticket(user=20)
        with self.storage.transaction() as repo:
            repo.change_status(ticket["ticket_id"], "closed", actor_id=20, event_key="closed", notifications={})
        with self.assertRaises(StateError):
            with self.storage.transaction() as repo:
                repo.change_status(ticket["ticket_id"], "in_progress", actor_id=20, event_key="reopen", notifications={})

    def test_outbox_confirmed_delivery_requires_message_id(self):
        _, ticket = self.ticket()
        job = self.claim()
        with self.assertRaises(StorageError):
            self.finish(job, outcome="delivered")
        self.assertEqual(self.jobs(ticket)[0]["state"], "sending")
        self.finish(job, outcome="delivered", message_id=123)
        self.reopen()
        delivered = self.jobs(ticket)[0]
        self.assertEqual(delivered["state"], "delivered")
        self.assertEqual(delivered["telegram_message_id"], 123)
        self.assertEqual(delivered["attempts"], 1)
        with self.storage.transaction() as repo:
            self.assertIsNone(repo.claim_outbox())

    def test_rate_limit_and_temporary_rejection_backoff(self):
        _, ticket = self.ticket()
        job = self.claim()
        self.finish(job, outcome="rate_limit", error_code=429, retry_after=90)
        self.assertEqual(self.jobs(ticket)[0]["available_at"], 1090)
        self.now = 1089
        with self.storage.transaction() as repo:
            self.assertIsNone(repo.claim_outbox())
        self.reopen()
        self.now = 1090
        retry = self.claim()
        self.assertEqual(retry["attempts"], 1)
        self.finish(retry, outcome="temporary_rejection", error_code=503)
        self.assertEqual(self.jobs(ticket)[0]["available_at"], 1100)
        self.now = 1100
        retry2 = self.claim()
        self.finish(retry2, outcome="delivered", message_id=1)
        self.assertEqual(self.jobs(ticket)[0]["attempts"], 3)

    def test_blocked_and_permanent_rejection_are_not_retried(self):
        for outcome, code in (("blocked", 403), ("permanent_rejection", 400)):
            with self.subTest(outcome=outcome):
                _, ticket = self.ticket(user=10 if code == 403 else 20)
                job = self.claim()
                self.finish(job, outcome=outcome, error_code=code)
                self.assertEqual(self.jobs(ticket)[0]["state"], "failed")
                self.assertEqual(self.jobs(ticket)[0]["error_kind"], outcome)
        self.now += 10000
        with self.storage.transaction() as repo:
            self.assertIsNone(repo.claim_outbox())

    def test_unknown_send_outcome_is_never_automatically_retried(self):
        _, ticket = self.ticket()
        job = self.claim()
        self.finish(job, outcome="uncertain")
        self.reopen()
        self.now += 10000
        with self.storage.transaction() as repo:
            self.assertIsNone(repo.claim_outbox())
        state = self.jobs(ticket)[0]
        self.assertEqual(state["state"], "uncertain")
        self.assertEqual(state["error_kind"], "transport_unknown")
        self.assertIsNone(state["telegram_message_id"])

    def test_crashed_claim_is_recoverable_but_crashed_send_is_uncertain(self):
        _, ticket = self.ticket()
        first = self.claim(start=False, lease=10)
        self.reopen()
        with self.storage.transaction() as repo:
            self.assertIsNone(repo.claim_outbox())
        self.now += 10
        replacement = self.claim(start=False, lease=10)
        self.assertNotEqual(first["lease_token"], replacement["lease_token"])
        self.assertEqual(first["outbox_id"], replacement["outbox_id"])
        with self.assertRaises(StateError):
            with self.storage.transaction() as repo:
                repo.begin_send(first["outbox_id"], first["lease_token"])
        with self.storage.transaction() as repo:
            repo.begin_send(replacement["outbox_id"], replacement["lease_token"])
        self.reopen()
        self.now += 10
        with self.storage.transaction() as repo:
            self.assertIsNone(repo.claim_outbox())
        self.assertEqual(self.jobs(ticket)[0]["state"], "uncertain")
        self.assertEqual(self.jobs(ticket)[0]["error_kind"], "worker_lost")
        with self.assertRaises(StateError):
            self.finish(replacement, outcome="delivered", message_id=100)

    def test_two_workers_cannot_claim_same_job(self):
        _, ticket = self.ticket()
        with Storage(self.path, clock=lambda: self.now) as other:
            first = self.claim(start=False)
            with other.transaction() as repo:
                self.assertIsNone(repo.claim_outbox())
                with self.assertRaises(StateError):
                    repo.begin_send(first["outbox_id"], "STALE_TOKEN")
        self.assertEqual(self.jobs(ticket)[0]["attempts"], 0)

    def test_outbox_context_preserves_event_status_and_rejects_wrong_lease(self):
        _, ticket = self.ticket()
        with self.storage.transaction() as repo:
            repo.change_status(ticket["ticket_id"], "needs_data", actor_id=10, event_key="question", detail="Synthetic request", notifications={10: "ticket.question"})
        job = self.claim(start=False)
        with self.storage.transaction(write=False) as repo:
            context = repo.outbox_context(job["outbox_id"], job["lease_token"])
            self.assertEqual(context["event"]["status"], "accepted")
            self.assertEqual(context["ticket"]["status"], "needs_data")
            self.assertEqual(context["job"]["recipient_id"], 10)
            with self.assertRaises(StateError):
                repo.outbox_context(job["outbox_id"], "wrong-token")

    def test_outbox_invalid_outcomes_cannot_acknowledge_or_schedule_retry(self):
        _, ticket = self.ticket()
        job = self.claim()
        for outcome in (
            {"outcome": "unknown"},
            {"outcome": "rate_limit", "error_code": 403},
            {"outcome": "rate_limit", "error_code": 429, "retry_after": -1},
            {"outcome": "temporary_rejection", "error_code": 0},
            {"outcome": "blocked", "error_code": 429},
            {"outcome": "permanent_rejection", "error_code": 500},
            {"outcome": "uncertain", "message_id": 10},
            {"outcome": "delivered", "message_id": True},
        ):
            with self.subTest(outcome=outcome), self.assertRaises(StorageError):
                self.finish(job, **outcome)
        self.assertEqual(self.jobs(ticket)[0]["state"], "sending")

    def test_path_permissions_symlink_hardlink_sidecars_and_repository_rejected(self):
        self.storage.close()
        for mode in (0o644, 0o666):
            os.chmod(self.path, mode)
            with self.assertRaises(StorageError):
                Storage(self.path)
        os.chmod(self.path, 0o600)
        link = self.path.with_name("link.sqlite3")
        link.symlink_to(self.path)
        with self.assertRaises(StorageError):
            Storage(link)
        link.unlink()
        os.link(self.path, link)
        with self.assertRaises(StorageError):
            Storage(link)
        link.unlink()
        sidecar = Path(str(self.path) + "-journal")
        sidecar.symlink_to(self.path)
        with self.assertRaises(StorageError):
            Storage(self.path)
        sidecar.unlink()
        os.chmod(self.path.parent, 0o755)
        with self.assertRaises(StorageError):
            Storage(self.path)
        os.chmod(self.path.parent, 0o700)
        for path in (ROOT / "forbidden.sqlite3", Path("relative.sqlite3")):
            with self.assertRaises(StorageError):
                Storage(path, initialize=True)
            self.assertFalse(path.exists())
        alias = self.path.parent / "checkout"
        alias.symlink_to(ROOT, target_is_directory=True)
        with self.assertRaises(StorageError):
            Storage(alias / "forbidden.sqlite3", initialize=True)
        self.assertFalse((ROOT / "forbidden.sqlite3").exists())

    def test_missing_database_does_not_get_created_without_initialization(self):
        target = self.path.with_name("missing.sqlite3")
        for readonly in (False, True):
            with self.assertRaises(StorageError):
                Storage(target, readonly=readonly)
            self.assertFalse(target.exists())

    def test_storage_errors_do_not_echo_customer_values_or_sql(self):
        secret = "SYNTHETIC_SECRET_DO_NOT_LOG"
        with self.assertRaises(StorageError) as caught:
            with self.storage.transaction() as repo:
                repo._run("INSERT INTO settings VALUES (?,?,?)", (secret, secret, 0))
        self.assertNotIn(secret, str(caught.exception))
        self.assertNotIn("INSERT", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
