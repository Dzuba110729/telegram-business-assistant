"""Synthetic administrative consent; never real user quotes or Telegram actors."""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import test_faq as fixtures
import test_faq_natural as natural
from tg_assistant.faq import Catalog
from tg_assistant.faq_admin import _publish_verified, _publish_stopped, _validate, publish_receipt
from tg_assistant.operator import Operator
from tg_assistant.runtime_store import ClientRepository
from tg_assistant.storage import Storage, Repository, StateError, OwnershipError, StorageError, file_lock, _migrations


def receipt(catalog):
    proof = {'format': 1, 'approval_source': 'codex_user_chat',
             'performed_by': 'Codex local administrator',
             'approval_text': 'Синтетическое одобрение тестовых ответов',
             'captured_at_utc': '2026-11-25T12:00:00+00:00', 'installed_release': 'a' * 20,
             'cards': [{'card_id': c.card_id, 'title': c.title, 'answer': c.answer,
                        'revision': c.revision, 'access': c.access}
                       for c in catalog.cards if c.access == 'public']}
    raw = json.dumps(proof, ensure_ascii=False).encode()
    return raw, hashlib.sha256(raw).hexdigest()


class AdminFAQTests(unittest.TestCase):
    setUp = fixtures.FAQTests.setUp
    tx = fixtures.FAQTests.tx
    install = fixtures.FAQTests.install
    approve = fixtures.FAQTests.approve
    enable = fixtures.FAQTests.enable
    send = fixtures.FAQTests.send
    screen = fixtures.FAQTests.screen
    click = fixtures.FAQTests.click
    query = fixtures.FAQTests.query
    op = fixtures.FAQTests.op
    open_audience = natural.NaturalFAQTests.open_audience
    client_texts = fixtures.FAQTests.client_texts

    def publish(self):
        raw, sha = receipt(self.catalog)
        return self.tx(lambda r: _publish_verified(r, self.s, self.catalog, raw, sha))

    def test_publication_is_truthful_and_creates_no_anna_actor_or_telegram_audit(self):
        self.install(fixtures.card('one'), fixtures.card('two'), fixtures.card('secret', access='START_MATERIALS_CHAT_ID'))
        self.assertEqual(self.publish()['public'], 2)
        rows = self.tx(lambda r: r._all('SELECT * FROM faq_admin_approvals'))
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(a['approval_source'] == 'codex_user_chat' and a['performed_by'] == 'Codex local administrator' for a in rows))
        approved = self.tx(lambda r: r._all('SELECT approved_by,approval_source FROM faq_cards WHERE approved_revision IS NOT NULL'))
        self.assertTrue(all(a['approved_by'] is None and a['approval_source'] == 'codex_user_chat' for a in approved))
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM faq_audit')))
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM users')))
        self.assertEqual(len(self.tx(lambda r: self.catalog.available(r, 31, self.s))), 2)
        self.assertFalse(self.tx(lambda r: self.catalog.published(r, self.catalog.by_id['secret'], self.s)))

    def test_exact_receipt_hash_required_and_unapproved_json_is_not_a_permission(self):
        self.install(fixtures.card())
        raw, sha = receipt(self.catalog)
        for bad in ['0' * 64, sha[:-1], 'not-a-hash']:
            with self.assertRaises(StateError):
                self.tx(lambda r: _publish_verified(r, self.s, self.catalog, raw, bad))
        self.assertFalse(self.tx(lambda r: self.catalog.available(r, 30, self.s)))

    def test_receipt_scope_rejects_changed_answer_revision_source_actor_and_private(self):
        self.install(fixtures.card('one'), fixtures.card('two'), fixtures.card('secret', access='START_MATERIALS_CHAT_ID'))
        raw, sha = receipt(self.catalog)
        proof = json.loads(raw)
        for mutate in [
            lambda p: p['cards'][0].update(answer='Другой ответ'),
            lambda p: p['cards'][0].update(revision='0' * 64),
            lambda p: p['cards'].append({'card_id': 'secret', 'access': 'START_MATERIALS_CHAT_ID'}),
            lambda p: p['cards'].pop(),
            lambda p: p.update(approval_source='telegram'),
            lambda p: p.update(performed_by='Оператор'),
            lambda p: p.update(approval_text=''),
            lambda p: p.update(captured_at_utc='2026-11-25'),
            lambda p: p.update(format=True),
        ]:
            bad = json.loads(raw); mutate(bad); data = json.dumps(bad).encode()
            with self.subTest(bad=mutate), self.assertRaises(StateError):
                self.tx(lambda r: _publish_verified(r, self.s, self.catalog, data, hashlib.sha256(data).hexdigest()))
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM faq_admin_approvals')))

    def test_root_gate_denies_before_reading_files(self):
        with patch('tg_assistant.faq_admin.os.geteuid', return_value=501), patch.object(Path, 'read_bytes', side_effect=AssertionError('must not read')):
            with self.assertRaises(OwnershipError):
                publish_receipt(Path('/not/read'), '0' * 64, Path('/not/read/config'), uid=299, gid=299)

    def test_telegram_actor_cannot_masquerade_as_local_administrator(self):
        self.install(fixtures.card()); raw, sha = receipt(self.catalog)
        def wrong(r):
            r.operator_id = 20
            _publish_verified(r, self.s, self.catalog, raw, sha)
        with self.assertRaises(OwnershipError):
            self.tx(wrong)
        self.send('/start', user=20)
        self.tx(lambda r: Operator(self.app.router).authorize(r, 20))
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM faq_admin_approvals')))

    def test_one_stale_card_rejects_all_before_publication(self):
        a, b = fixtures.card('one'), fixtures.card('two')
        self.install(a, b); raw, sha = receipt(self.catalog)
        self.install(a, replace(b, source='PLAN.md'))
        with self.assertRaises(StateError):
            self.tx(lambda r: _publish_verified(r, self.s, self.catalog, raw, sha))
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM faq_admin_approvals')))
        self.assertFalse(self.tx(lambda r: self.catalog.available(r, 30, self.s)))

    def test_administrative_record_is_atomic_even_when_state_error_caught(self):
        self.install(fixtures.card('one'), fixtures.card('two')); raw, sha = receipt(self.catalog)
        original = Repository._run
        def fail(repo, sql, args=()):
            if sql.startswith('INSERT INTO faq_admin_approvals') and args[0] == 'two':
                raise StateError()
            return original(repo, sql, args)
        with self.storage.transaction() as repo, patch.object(Repository, '_run', fail):
            try:
                _publish_verified(ClientRepository(repo), self.s, self.catalog, raw, sha)
            except StateError:
                pass
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM faq_admin_approvals')))
        self.assertFalse(self.tx(lambda r: self.catalog.available(r, 30, self.s)))

    def test_receipt_replay_is_idempotent_but_cannot_undo_anna_revoke(self):
        self.install(fixtures.card())
        self.assertEqual(self.publish()['status'], 'faq_published')
        self.assertEqual(self.publish()['status'], 'already_published')
        self.assertEqual(len(self.tx(lambda r: r._all('SELECT * FROM faq_admin_approvals'))), 1)
        self.approve('profile', False)
        with self.assertRaises(StateError):
            self.publish()
        self.assertFalse(self.tx(lambda r: self.catalog.available(r, 30, self.s)))
        self.assertEqual(self.tx(lambda r: r._all('SELECT * FROM faq_audit'))[-1]['decision'], 'revoke')

    def test_admin_source_flag_without_matching_audit_does_not_publish(self):
        self.install(fixtures.card())
        self.tx(lambda r: r._run("UPDATE faq_cards SET approved_revision=current_revision,approval_source='codex_user_chat'"))
        self.assertFalse(self.tx(lambda r: self.catalog.available(r, 30, self.s)))

    def test_edit_invalidates_admin_approval_and_old_queue_guard(self):
        c = fixtures.card(); self.install(c); self.publish(); self.enable()
        self.send('Где профиль', drain=False)
        self.install(replace(c, answer='Изменённый ответ'))
        self.app.drain()
        self.assertNotIn(c.answer, self.client_texts())
        self.assertNotIn('Изменённый ответ', self.client_texts())
        self.assertFalse(self.tx(lambda r: self.catalog.available(r, 30, self.s)))

    def test_anna_revoke_blocks_queued_admin_answer_and_can_use_telegram_approval_later(self):
        c = fixtures.card(); self.install(c); self.publish(); self.enable()
        self.send('Где профиль', drain=False); self.approve('profile', False); self.app.drain()
        self.assertNotIn(c.answer, self.client_texts())
        self.approve('profile')
        self.assertTrue(self.tx(lambda r: self.catalog.available(r, 30, self.s)))
        self.assertEqual(self.tx(lambda r: r._one('SELECT approval_source FROM faq_cards'))['approval_source'], 'telegram')

    def test_telegram_ui_states_real_admin_provenance(self):
        self.install(fixtures.card()); self.publish()
        self.send('/start', user=20); self.op('Материалы FAQ'); self.op('Опубликованные FAQ'); self.op('Открыть профиль')
        self.assertIn('согласована через Codex', self.screen(20)['text'])
        self.assertNotIn('утверждена Оператором', self.screen(20)['text'])
        self.op('Отозвать публикацию')
        self.assertFalse(self.tx(lambda r: self.catalog.available(r, 30, self.s)))

    def test_all_nine_available_direct_business_unknown_private_excluded(self):
        self.open_audience(); self.install(*Catalog.bundled().cards); self.publish(); self.enable()
        allowed = self.tx(lambda r: self.catalog.available(r, 31, self.s))
        self.assertEqual(len(allowed), 9)
        for question, ident in [('Где взять API ключ?', 'api-key'), ('Как стать вашим партнером?', 'registration')]:
            self.assertEqual([c.card_id for c in self.catalog.select(question, allowed)], [ident])
        self.assertEqual(self.catalog.select('Когда выплата?', allowed), ())
        self.assertEqual(self.catalog.select('Где стартовые материалы?', allowed), ())
        self.send('Где взять API ключ?', user=31)
        self.assertIn(self.catalog.by_id['api-key'].answer, self.screen(31)['text'])
        self.send('Начало', user=32, business=True)
        self.send('Как создать заявку в поддержку?', user=32, business=True)
        self.assertEqual(self.api.messages[-1]['text'], self.catalog.by_id['support'].answer.split(' Вопрос Оператору')[0])
        self.assertFalse(self.tx(lambda r: r.list_tickets()))
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM faq_audit')))

    def test_actual_worker_owns_exclusive_lease_without_conflicting_second_lock(self):
        self.install(*Catalog.bundled().cards)
        raw, sha = receipt(self.catalog)
        config = self.path.parent / 'synthetic-admin.toml'
        config.write_text('DATABASE_PATH = ' + json.dumps(str(self.path)) + '\n')
        self.storage.close()
        result = _publish_stopped(config, self.catalog, raw, sha)
        self.assertEqual(result['public'], 9)
        self.storage = Storage(self.path, clock=lambda: self.now); self.api.storage = self.storage
        self.assertEqual(len(self.tx(lambda r: self.catalog.available(r, 31, self.s))), 9)

    def test_running_service_lease_blocks_worker_before_publication(self):
        self.install(*Catalog.bundled().cards)
        raw, sha = receipt(self.catalog)
        config = self.path.parent / 'synthetic-admin.toml'
        config.write_text('DATABASE_PATH = ' + json.dumps(str(self.path)) + '\n')
        self.storage.close()
        with file_lock(Path(str(self.path) + '.service.lock')):
            with self.assertRaises(StorageError):
                _publish_stopped(config, self.catalog, raw, sha)
        self.storage = Storage(self.path, clock=lambda: self.now); self.api.storage = self.storage
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM faq_admin_approvals')))

    def test_schema_six_upgrade_preserves_every_old_column_and_telegram_approvals(self):
        self.storage.close(); self.path.unlink()
        migrations = _migrations()[:6]
        catalog = Catalog.bundled()
        with patch('tg_assistant.storage._migrations', return_value=migrations):
            with Storage(self.path, initialize=True, clock=lambda: self.now) as old:
                def seed(repo):
                    r = ClientRepository(repo); r.ensure_user(20); r.ensure_user(30, direct_started=True)
                    d = r.create_draft(30, 'anna'); r.edit_draft(d, 30, description='Синтетическая заявка')
                    r.confirm_draft(d, 30, notifications={30: 'client_receipt'})
                    r.screen(30, 'Синтетический экран', 'old', buttons=[('Открыть', 'ticket', {'ticket': 1})])
                    catalog.sync(r, self.s)
                    r._run("UPDATE faq_cards SET approved_revision=current_revision,approved_by=20,approved_at=? WHERE card_id='api-key'", (r.now,))
                old.process_update(42, seed)
                tables = [row[0] for row in old._db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
                columns = {t: [r[1] for r in old._db.execute('PRAGMA table_info("'+t+'")')] for t in tables}
                before = {t: [tuple(r) for r in old._db.execute('SELECT * FROM "'+t+'" ORDER BY rowid')] for t in tables}
        self.storage = Storage(self.path, initialize=True, clock=lambda: self.now); self.api.storage = self.storage
        self.assertEqual(self.storage.check()['schema_version'], 8)
        for table in tables:
            names = ','.join('"'+n+'"' for n in columns[table])
            after = [tuple(r) for r in self.storage._db.execute('SELECT '+names+' FROM "'+table+'" ORDER BY rowid')]
            self.assertEqual(after[:6] if table == 'schema_migrations' else after, before[table], table)
        self.assertTrue(self.tx(lambda r: catalog.published(r, catalog.by_id['api-key'], self.s)))
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM faq_admin_approvals')))
        self.assertEqual(self.storage.next_offset, 43)
