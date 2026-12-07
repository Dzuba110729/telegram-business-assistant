"""Controlled rollout: real SQLite, multiple synthetic identities, no network."""
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

import test_operator as operator_tests
from tg_assistant.audience import Audience
from tg_assistant.config import ConfigError, load_settings, validate_audience, validate_network_settings
from tg_assistant.runtime import Application
from tg_assistant.runtime_store import ClientRepository
from tg_assistant.storage import OwnershipError
from tg_assistant.telegram_api import TelegramError
from test_telegram import ME, CONNECTION


class AudienceConfigTests(unittest.TestCase):
    def load(self, text, **environment):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'synthetic.toml'
            path.write_text(text)
            return load_settings(path, environ=environment)

    def test_default_is_same_pilot_and_modes_are_independent(self):
        s = replace(load_settings(environ={}), anna_telegram_id=20, test_bot_id=10, test_client_id=30,
                    test_business_connection_id='scope')
        a = Audience(s)
        self.assertTrue(a.client(30))
        self.assertTrue(a.direct(20))
        self.assertTrue(a.business('scope', 30))
        for user in (None, True, 0, -30, 10, 20, 31, 2**63):
            self.assertFalse(a.client(user))
        self.assertFalse(a.business('other', 30))
        s = replace(s, direct_audience='open')
        self.assertTrue(Audience(s).client(31))
        self.assertFalse(Audience(s).business('scope', 31))

    def test_lists_parse_from_toml_and_environment_without_printing_values(self):
        s = self.load('DIRECT_AUDIENCE="allowlist"\nDIRECT_CLIENT_IDS=[30,31]\n'
                      'BUSINESS_AUDIENCE="allowlist"\nBUSINESS_CLIENT_IDS=[31]')
        self.assertEqual(s.direct_client_ids, (30, 31))
        self.assertEqual(s.business_client_ids, (31,))
        s = self.load('', DIRECT_AUDIENCE='open', BUSINESS_AUDIENCE='allowlist', BUSINESS_CLIENT_IDS='31,32')
        self.assertEqual(s.business_client_ids, (31, 32))
        self.assertNotIn('31', repr(s))

    def test_invalid_or_conflicting_lists_fail_closed(self):
        for text in (
            'DIRECT_AUDIENCE="all"', 'BUSINESS_AUDIENCE="open"',
            'BUSINESS_AUDIENCE="selected"',
            'DIRECT_AUDIENCE="open"\nBUSINESS_AUDIENCE="selected"\nBUSINESS_CLIENT_IDS=[31]',
            'DIRECT_AUDIENCE="allowlist"', 'DIRECT_CLIENT_IDS=[30]',
            'DIRECT_AUDIENCE="open"\nDIRECT_CLIENT_IDS=[30]',
            'DIRECT_AUDIENCE="allowlist"\nDIRECT_CLIENT_IDS=[true]',
            'DIRECT_AUDIENCE="allowlist"\nDIRECT_CLIENT_IDS=[-30]',
            'DIRECT_AUDIENCE="allowlist"\nDIRECT_CLIENT_IDS=[30,30]',
            'DIRECT_AUDIENCE="allowlist"\nDIRECT_CLIENT_IDS=[9223372036854775808]',
            'DIRECT_AUDIENCE="allowlist"\nDIRECT_CLIENT_IDS=[30]\nANNA_TELEGRAM_ID=30',
            'DIRECT_AUDIENCE="allowlist"\nDIRECT_CLIENT_IDS=[30]\nTEST_BOT_ID=30',
            'DIRECT_AUDIENCE="allowlist"\nDIRECT_CLIENT_IDS=[30]\nTEST_EXCLUDED_CLIENT_ID=30',
            'DIRECT_AUDIENCE="allowlist"\nDIRECT_CLIENT_IDS=[30]\nBUSINESS_AUDIENCE="allowlist"\nBUSINESS_CLIENT_IDS=[31]',
        ):
            with self.subTest(text=text), self.assertRaises(ConfigError):
                self.load(text)


class RolloutTests(unittest.TestCase):
    # Reuse only fixtures/helpers, not the old tests themselves.
    setUp = operator_tests.OperatorTests.setUp
    tx = operator_tests.OperatorTests.tx
    enable = operator_tests.OperatorTests.enable
    send = operator_tests.OperatorTests.send
    click = operator_tests.OperatorTests.click
    screen = operator_tests.OperatorTests.screen
    query = operator_tests.OperatorTests.query
    op = operator_tests.OperatorTests.op
    open = operator_tests.OperatorTests.open
    restart = operator_tests.OperatorTests.restart

    def rollout(self, *, direct='allowlist', clients=(30, 31), business=(30, 31)):
        self.s = replace(self.s, direct_audience=direct, direct_client_ids=clients if direct == 'allowlist' else (),
                         business_audience='allowlist', business_client_ids=business)
        validate_audience(self.s)
        self.app = Application(self.storage, self.api, self.s, ME)

    def make_ticket(self, user, *, kind='Связаться с Оператором', drain=True):
        self.enable()
        self.send('/start', user=user)
        self.click(kind, user=user)
        if kind == 'Стать партнёром':
            self.send(f'person{user}@example.org', user=user)
            self.send(f'Synthetic {user}', user=user)
        else:
            self.send(f'SYNTHETIC_SECRET_{user}', user=user)
        preview = self.screen(user)
        self.click('Отправить', user=user, drain=drain)
        ticket = self.tx(lambda r: r.list_tickets(owner_id=user)[-1])
        return ticket, preview

    def business_reply(self, user):
        self.send(f'BUSINESS_SECRET_{user}', user=user, business=True)
        message = next(m for m in reversed(self.api.messages) if m.get('business_connection_id') and m['chat']['id'] == user)
        return message

    def test_default_still_ignores_other_direct_business_and_membership_events(self):
        self.enable()
        self.send('/start', user=31)
        self.send('Ignore', user=31, business=True)
        self.update += 1
        self.app.process({'update_id': self.update, 'chat_member': {'chat': {'id': self.s.private_chat_id},
                         'new_chat_member': {'user': {'id': 31}, 'status': 'member'}}})
        self.app.drain()
        self.assertFalse(self.api.calls)
        self.assertIsNone(self.tx(lambda r: r._one('SELECT 1 FROM users WHERE user_id=31')))

    def test_two_clients_dedup_restart_old_tickets_after_off_and_separate_notifications(self):
        self.rollout()
        self.send('/start', user=20)
        one, preview = self.make_ticket(30)
        two, _ = self.make_ticket(31)
        self.restart()
        self.click('Отправить', message=preview, user=30)
        self.assertEqual(len(self.tx(lambda r: r.list_tickets())), 2)
        self.enable(False)
        self.open(two['ticket_id'])
        self.op('Взять в работу')
        self.op('Запросить уточнение')
        self.send('Уточните второй вопрос', user=20)
        self.op('Подтвердить текст')
        notice = next(m for m in reversed(self.api.messages) if m['chat']['id'] == 31)
        self.assertIn(f"№{two['ticket_id']}", notice['text'])
        self.click('Ответить', user=31, message=notice)
        self.send('Второй ответ', user=31)
        self.assertEqual(self.tx(lambda r: r.get_ticket(one['ticket_id']))['status'], 'accepted')
        self.assertTrue(any(e['detail'] == 'Второй ответ' for e in self.tx(lambda r: r.ticket_events(two['ticket_id']))))
        self.assertFalse(any(m['chat']['id'] == 30 and f"№{two['ticket_id']}" in m.get('text', '') for m in self.api.messages))

    def test_open_direct_has_no_implicit_business_permission(self):
        self.rollout(direct='open', business=(30,))
        self.enable()
        self.send('/start', user=32)
        self.assertIn('Выберите ниже пункт по вашему вопросу', self.screen(32)['text'])
        before = len(self.api.calls)
        self.send('Not selected', user=32, business=True)
        self.assertEqual(len(self.api.calls), before)
        self.s = replace(self.s, test_excluded_client_id=33)
        self.app = Application(self.storage, self.api, self.s, ME)
        self.send('/start', user=33)
        self.assertFalse(any(m['chat']['id'] == 33 for m in self.api.messages))

    def test_forwarded_callback_and_handoff_do_not_consume_owner_capability(self):
        self.rollout(); self.enable(); self.send('/start', user=30)
        owner_menu = self.screen(30)
        self.send('/start', user=31)
        before = len(self.api.messages)
        self.click('Стать партнёром', user=31, message=owner_menu)
        self.assertEqual(len(self.api.messages), before)
        forged = {**owner_menu, 'chat': {'id': 31, 'type': 'private'}}
        self.click('Стать партнёром', user=31, message=forged)
        self.assertIsNone(self.tx(lambda r: r.session(31))['draft_id'])
        self.click('Стать партнёром', user=30, message=owner_menu)
        self.assertIsNotNone(self.tx(lambda r: r.session(30))['draft_id'])
        self.business_reply(30); self.send('/start foreign-legacy', user=31)
        self.assertNotIn('BUSINESS_SECRET_30', self.screen(31)['text'])
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM handoffs')))

    def test_operator_callback_forwarded_to_client_never_changes_status(self):
        self.rollout()
        ticket, _ = self.make_ticket(31)
        self.open(ticket['ticket_id'])
        operator_menu = self.screen(20)
        forged = {**operator_menu, 'chat': {'id': 31, 'type': 'private'}}
        self.click('Взять в работу', user=31, message=forged)
        self.assertEqual(self.tx(lambda r: r.get_ticket(ticket['ticket_id']))['status'], 'accepted')
        self.op('Взять в работу', message=operator_menu)
        self.assertEqual(self.tx(lambda r: r.get_ticket(ticket['ticket_id']))['status'], 'in_progress')

    def test_business_two_owners_pause_only_selected_real_chat(self):
        self.rollout()
        self.enable()
        self.business_reply(30)
        self.business_reply(31)
        self.send('/start', user=20)
        self.op('Отсутствие и переписка')
        self.assertNotIn('Пауза чата', str(self.screen(20)['reply_markup']))
        self.op('Переписка ID 31')
        self.op('Пауза чата')
        self.assertTrue(self.tx(lambda r: r.is_business_paused(CONNECTION['id'], 31)))
        self.assertFalse(self.tx(lambda r: r.is_business_paused(CONNECTION['id'], 30)))
        self.restart()
        before = len(self.api.messages)
        self.send('Paused', user=31, business=True)
        self.assertEqual(len(self.api.messages), before)
        self.send('Active', user=30, business=True)
        self.assertEqual(self.api.messages[-1]['chat']['id'], 30)
        self.send('/menu', user=20)
        self.op('Отсутствие и переписка')
        self.op('Переписка ID 31')
        self.op('Возобновить чат')
        self.send('Resumed', user=31, business=True)
        self.assertEqual(self.api.messages[-1]['chat']['id'], 31)

    def test_business_wrong_owner_scope_sender_or_revoked_connection_rejected(self):
        self.rollout()
        self.assert_business_rejected()

    def assert_business_rejected(self):
        self.enable()
        for overrides in ({'business_connection_id': 'foreign'}, {'from': {'id': 30}},
                          {'sender_business_bot': {'id': 10}}, {'from': {'id': 31, 'is_bot': True}}):
            self.update += 1
            self.app.process({'update_id': self.update, 'business_message': {
                'chat': {'id': 31, 'type': 'private'}, 'from': {'id': 31}, 'date': self.now,
                'business_connection_id': CONNECTION['id'], 'text': 'Ignore', **overrides}})
            self.app.drain()
        for change in ({'user': {'id': 999}}, {'is_enabled': False}, {'rights': {}}, {'id': 'foreign'},
                       {'user': None}, {'rights': None}):
            self.api.connection = {**CONNECTION, **change}
            self.send('Ignore', user=31, business=True)
        self.assertFalse(self.api.messages)
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM handoffs')))

    def test_queued_business_and_handoff_revalidate_policy_after_restart(self):
        self.rollout(); self.enable(); self.business_reply(31)
        self.send('Queued', user=31, business=True, drain=False)
        self.rollout(business=(30,)); self.restart()
        before = len(self.api.messages); self.app.drain()
        self.assertEqual(len(self.api.messages), before)
        self.send('/start legacy-token', user=31)
        self.assertIsNone(self.tx(lambda r: r.session(31))['draft_id'])
        self.assertFalse(self.tx(lambda r: r._all("SELECT 1 FROM outgoing_intents WHERE user_id=31 AND business_generation IS NOT NULL AND state IN ('pending','retry')")))

    def test_queued_outbox_operator_files_and_membership_revalidate_removed_client(self):
        self.rollout()
        self.send('/start', user=20)
        ticket, _ = self.make_ticket(31, drain=False)
        def queued(r):
            r.operator_id = 20
            r.ticket_id = ticket['ticket_id']
            r.intent(20, 'sendDocument', {'chat_id': 20, 'document': 'SYNTHETIC_FILE'}, 'operator-file')
            r.intent(20, 'membership', {'operator': 20, 'ticket': ticket['ticket_id'], 'resource': self.s.private_chat_id}, 'operator-read')
            r.operator_id = None
            r.intent(31, 'membership', {'resource': self.s.private_chat_id}, 'client-read')
        self.tx(queued)
        self.rollout(clients=(30,), business=(30,))
        before = len(self.api.calls)
        self.app.drain()
        self.assertFalse(any(p.get('chat_id') == 31 or m in {'getChatMember', 'sendDocument'} for m, p in self.api.calls[before:]))
        self.assertTrue(all(j['state'] == 'failed' for j in self.tx(lambda r: r.outbox_for_ticket(ticket['ticket_id']))))
        self.open(ticket['ticket_id'])
        self.assertNotIn('SYNTHETIC_SECRET_31', self.screen(20)['text'])
        with self.assertRaises(OwnershipError):
            def denied(r):
                op = operator_tests.Operator(self.app.router)
                op.authorize(r, 20)
                op.notify_status(r, ticket, 'in_progress')
            self.tx(denied)

    def test_registration_read_and_manual_account_for_second_client_uses_owner(self):
        self.rollout()
        ticket, _ = self.make_ticket(31, kind='Стать партнёром')
        self.open(ticket['ticket_id'])
        before = len(self.api.calls)
        self.op('Проверить и начать')
        users = [p['user_id'] for m, p in self.api.calls[before:] if m == 'getChatMember']
        self.assertEqual(users, [10, 31])
        self.enable(False)
        self.open(ticket['ticket_id'])
        self.op('Аккаунт создан')
        self.op('Подтверждаю: аккаунт создан вручную')
        self.assertTrue(any(m['chat']['id'] == 31 and 'Оператор передаст доступ лично' in m.get('text', '') for m in self.api.messages))

    def test_manual_retry_second_client_is_explicit_and_bound_to_ticket(self):
        self.rollout()
        ticket, _ = self.make_ticket(31)
        self.open(ticket['ticket_id'])
        self.op('Взять в работу', drain=False)
        self.api.error = TelegramError()
        self.app.drain()
        self.api.error = None
        self.open(ticket['ticket_id'])
        self.op('Доставка заявки')
        titles = [b['text'] for row in self.screen(20)['reply_markup']['inline_keyboard'] for b in row]
        title = next(t for t in titles if 'результат неизвестен' in t)
        self.op(title)
        self.op('Подтвердить повтор с риском копии')
        jobs = self.tx(lambda r: r.outbox_for_ticket(ticket['ticket_id']))
        self.assertEqual(jobs[-1]['state'], 'delivered')
        self.assertEqual(jobs[-1]['recipient_id'], 31)

    def test_rollout_config_only_runs_durable_service_not_legacy_harness(self):
        self.rollout()
        config = self.path.parent / 'synthetic.toml'
        config.touch(mode=0o600)
        s = replace(self.s, test_runtime_dir=self.path.parent / 'receiver')
        validate_network_settings(s, config, pilot=True)
        with self.assertRaises(ConfigError):
            validate_network_settings(s, config)

    def test_foreign_ticket_recipient_in_stored_intent_and_outbox_cannot_leak(self):
        self.rollout()
        ticket, _ = self.make_ticket(30)
        self.send('/start', user=31)
        def forged(r):
            r.ticket_id = ticket['ticket_id']
            r.intent(31, 'sendDocument', {'chat_id': 31, 'document': 'FOREIGN_FILE'}, 'wrong-client')
            r.change_status(ticket['ticket_id'], 'in_progress', actor_id=20, event_key='wrong-recipient',
                            notifications={31: 'client_status'})
        self.tx(forged)
        before = len(self.api.calls)
        self.app.drain()
        self.assertEqual(self.api.calls[before:], [])
        self.assertEqual(self.tx(lambda r: r.outbox_for_ticket(ticket['ticket_id']))[-1]['state'], 'failed')

    def test_removed_clients_callback_and_operator_pending_action_cannot_mutate(self):
        self.rollout()
        ticket, preview = self.make_ticket(31)
        self.open(ticket['ticket_id'])
        self.op('Запросить уточнение')
        self.rollout(clients=(30,), business=(30,))
        self.send('Не посылать', user=20)
        self.click('Отправить', user=31, message=preview)
        self.assertEqual(self.tx(lambda r: r.get_ticket(ticket['ticket_id']))['status'], 'accepted')
        self.assertEqual(len(self.tx(lambda r: r.list_tickets())), 1)

    def test_open_audience_group_event_does_not_start_chat_for_unknown_member(self):
        self.rollout(direct='open')
        self.update += 1
        self.app.process({'update_id': self.update, 'chat_member': {'chat': {'id': self.s.private_chat_id},
                         'new_chat_member': {'user': {'id': 35}, 'status': 'member'}}})
        self.app.drain()
        self.assertFalse(self.api.calls)
        self.assertIsNone(self.tx(lambda r: r._one('SELECT * FROM users WHERE user_id=35')))

    def test_ticketless_client_reply_manual_retry_requires_explicit_operator_audit(self):
        self.rollout()
        self.send('/start', user=31)
        self.send('/start', user=20)
        self.tx(lambda r: r.intent(31, 'sendMessage', {'chat_id': 31, 'text': 'Synthetic retry'}, 'ticketless'))
        self.api.error = TelegramError()
        self.app.drain()
        self.api.error = None
        self.op('Доставка сообщений')
        title = next(b['text'] for row in self.screen(20)['reply_markup']['inline_keyboard'] for b in row
                     if 'результат неизвестен' in b['text'])
        self.op(title)
        self.op('Подтвердить повтор с риском копии')
        self.assertEqual(self.api.messages[-2]['chat']['id'], 31)
        self.assertTrue(self.tx(lambda r: r._one("SELECT 1 FROM operator_audit WHERE target_type='intent'")))
        def unaudited(r):
            r.operator_id = 20
            r.intent(31, 'sendMessage', {'chat_id': 31, 'text': 'No audit'}, 'unaudited')
        self.tx(unaudited)
        before = len(self.api.calls)
        self.app.drain()
        self.assertEqual(len(self.api.calls), before)

    def selected(self):
        self.s = replace(self.s, direct_audience='open', direct_client_ids=(),
                         business_audience='selected', business_client_ids=())
        validate_audience(self.s)
        self.app = Application(self.storage, self.api, self.s, ME)

    def test_selected_accepts_multiple_actual_clients_and_keeps_owner_bound_transfer(self):
        self.selected(); self.enable()
        for user in (32,33):
            intro = self.business_reply(user)
            self.assertEqual([row[0]['text'] for row in intro['reply_markup']['inline_keyboard']],
                             ['Стать партнёром', 'Запуск трафика', 'Тех проблема', 'Связаться с Оператором'])
            self.send('/start arbitrary-legacy-token', user=user)
            self.assertEqual(self.screen(user)['text'], 'Выберите ниже пункт по вашему вопросу')
            self.assertIsNone(self.tx(lambda r: r.session(user))['draft_id'])
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM handoffs')))

    def test_selected_rejects_wrong_scope_owner_bots_and_wrong_sender(self):
        self.selected()
        self.assert_business_rejected()

    def test_selected_pending_replies_recheck_owner_connection_pause_and_off(self):
        self.selected()
        self.enable()
        self.send('Queue 32', user=32, business=True, drain=False)
        self.send('Queue 33', user=33, business=True, drain=False)
        self.tx(lambda r: r.pause_business(CONNECTION['id'], 32, paused=True))
        self.restart()
        self.app.drain()
        self.assertEqual([m['chat']['id'] for m in self.api.messages if m.get('business_connection_id')], [33])
        self.send('Revoke', user=33, business=True, drain=False)
        self.api.connection = {**CONNECTION, 'user': {'id': 999}}
        before = len(self.api.messages)
        self.app.drain()
        self.assertEqual(len(self.api.messages), before)
        self.api.connection = dict(CONNECTION)
        self.send('Off', user=33, business=True, drain=False)
        self.enable(False)
        self.app.drain()
        self.assertEqual(len(self.api.messages), before)

    def test_selected_operator_pause_targets_actual_new_client_and_revoked_policy_denies_handoff(self):
        self.selected()
        self.enable()
        self.business_reply(32)
        self.business_reply(33)
        self.send('/start', user=20)
        self.op('Отсутствие и переписка')
        self.op('Переписка ID 33')
        self.op('Пауза чата')
        self.assertTrue(self.tx(lambda r: r.is_business_paused(CONNECTION['id'], 33)))
        self.assertFalse(self.tx(lambda r: r.is_business_paused(CONNECTION['id'], 32)))
        self.business_reply(32)
        self.send('/start question', user=32)
        preview = self.screen(32)
        self.s = replace(self.s, business_audience='allowlist', business_client_ids=(33,))
        self.restart()
        self.send('/start legacy-token', user=32)
        self.assertIsNone(self.tx(lambda r: r.session(32))['draft_id'])

    def scope_message(self, scope, user=32, sender=None):
        self.update += 1
        self.app.process({'update_id': self.update, 'business_message': {
            'chat': {'id': user, 'type': 'private'}, 'from': {'id': user if sender is None else sender},
            'business_connection_id': scope, 'date': self.now, 'text': 'Synthetic scope change'}})
        self.app.drain()

    def test_selected_new_scope_validates_exact_owner_and_preserves_peer_pause(self):
        self.selected()
        self.enable()
        self.business_reply(32)
        self.tx(lambda r: r.pause_business(CONNECTION['id'], 32, paused=True))
        self.api.connection = {**CONNECTION, 'id': 'new_scope'}
        before = len(self.api.messages)
        self.scope_message('new_scope')
        self.assertEqual(len(self.api.messages), before)
        self.assertTrue(self.tx(lambda r: r.is_business_paused('new_scope', 32)))
        self.send('/start', user=20)
        self.op('Отсутствие и переписка')
        menu = self.screen(20)
        self.assertEqual(str(menu['reply_markup']).count('Переписка ID 32'), 1)
        self.op('Возобновить чат')
        self.assertFalse(self.tx(lambda r: r.is_business_paused(CONNECTION['id'], 32)))
        self.scope_message('new_scope')
        self.assertEqual(self.api.messages[-1]['business_connection_id'], 'new_scope')
        read_scopes = [p['business_connection_id'] for method, p in self.api.calls if method == 'getBusinessConnection']
        self.assertIn('new_scope', read_scopes)
        self.api.connection = {**CONNECTION, 'id': 'another_scope', 'user': {'id': 999}}
        before = len(self.api.messages)
        self.scope_message('another_scope')
        self.assertEqual(len(self.api.messages), before)
        self.assertIsNone(self.tx(lambda r: r._one("SELECT 1 FROM business_chats WHERE connection_id='another_scope'")))

    def test_selected_preflight_needs_no_stale_pin_but_pilot_remains_pinned(self):
        from tg_assistant.runtime import pilot_preflight
        from tg_assistant.telegram_test import TestModeError
        self.selected()
        self.s = replace(self.s, test_business_connection_id=None)
        self.assertEqual(pilot_preflight(self.api, self.s), ME)
        self.assertNotIn('getBusinessConnection', [m for m, _ in self.api.calls])
        self.api.connection = {**CONNECTION, 'id': 'different_scope'}
        s = replace(self.s, business_audience='pilot', test_business_connection_id=CONNECTION['id'])
        with self.assertRaises(TestModeError):
            pilot_preflight(self.api, s)

    def test_selected_first_outgoing_on_new_scope_preserves_manual_takeover(self):
        self.selected()
        self.enable()
        self.business_reply(32)
        self.tx(lambda r: r.pause_business(CONNECTION['id'], 32, paused=True))
        self.api.connection = {**CONNECTION, 'id': 'new_scope'}
        self.scope_message('new_scope', sender=20)
        row = self.tx(lambda r: r._one("SELECT * FROM business_chats WHERE connection_id='new_scope' AND chat_id=32"))
        self.assertEqual(row['pause_origin'], 'manual')
        self.enable(False)
        self.enable(True)
        self.assertTrue(self.tx(lambda r: r.is_business_paused('new_scope', 32)))
        before = len(self.api.messages)
        self.scope_message('new_scope')
        self.assertEqual(len(self.api.messages), before)
