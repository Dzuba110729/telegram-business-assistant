"""Full client paths with real external SQLite and synthetic Telegram only."""
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tg_assistant.cli import main
from tg_assistant.config import validate_network_settings, ConfigError
from tg_assistant.router import FAQAnswer
from tg_assistant.runtime import Application, serve, pilot_preflight
from tg_assistant.runtime_store import ClientRepository, digest
from tg_assistant.storage import Storage, StateError
from tg_assistant.telegram_api import TelegramError
from tg_assistant.telegram_test import TestModeError, receiver_lock
from test_telegram import ME, CONNECTION, settings


class API:
    def __init__(self, storage):
        self.storage = storage
        self.calls, self.messages = [], []
        self.member = {'status': 'member'}
        self.own = {'status': 'administrator'}
        self.connection = dict(CONNECTION)
        self.error = None
        self.counter = 100

    def call(self, method, **params):
        assert not self.storage._active, 'Telegram called inside SQLite transaction'
        assert params.get('chat_id') != -10011, 'channel API forbidden'
        self.calls.append((method, params))
        if self.error and method in {'sendMessage', 'sendDocument', 'sendPhoto'}:
            raise self.error
        if method == 'getBusinessConnection':
            return self.connection
        if method == 'getChat':
            return {'id': params['chat_id'], 'type': 'supergroup'}
        if method == 'getChatMember':
            response = self.own if params['user_id'] == ME['id'] else self.member
            if isinstance(response, Exception):
                raise response
            return response
        if method == 'getMe':
            return ME
        if method == 'getWebhookInfo':
            return {'url': ''}
        if method == 'answerCallbackQuery':
            return True
        if method.startswith('send'):
            self.counter += 1
            result = {**params, 'message_id': self.counter,
                      'chat': {'id': params['chat_id'], 'type': 'private'},
                      'from': {'id': 20 if params.get('business_connection_id') else 10}}
            self.messages.append(result)
            return result
        raise AssertionError(method)


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='tg-assistant-runtime-')
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'synthetic.sqlite3'
        self.now = 1000
        self.storage = Storage(self.path, initialize=True, clock=lambda: self.now)
        self.addCleanup(lambda: self.storage.close())
        self.s = replace(settings(), test_excluded_client_id=None, database_path=self.path,
                         test_business_connection_id=CONNECTION['id'])
        self.api = API(self.storage)
        self.app = Application(self.storage, self.api, self.s, ME)
        self.update = 0

    def tx(self, fn):
        with self.storage.transaction() as repo:
            return fn(ClientRepository(repo))

    def enable(self, enabled=True):
        self.tx(lambda r: r.set_absence(enabled))

    def send(self, text='', user=30, *, business=False, drain=True, **extra):
        self.update += 1
        msg = {'message_id': self.update, 'date': self.now, 'from': {'id': user},
               'chat': {'id': user, 'type': 'private'}, 'text': text, **extra}
        if business:
            msg['business_connection_id'] = CONNECTION['id']
        update = {'update_id': self.update, 'business_message' if business else 'message': msg}
        self.app.process(update)
        if drain:
            self.app.drain()
        return update

    def screen(self):
        return next(m for m in reversed(self.api.messages) if 'text' in m and not m.get('business_connection_id'))

    def query(self, title, *, message=None, user=30):
        msg = message or self.screen()
        button = next(b for row in msg['reply_markup']['inline_keyboard'] for b in row if b['text'] == title)
        return {'id': f'query-{self.update}', 'from': {'id': user}, 'message': msg, 'data': button['callback_data']}

    def click(self, title, *, message=None, user=30, drain=True):
        self.update += 1
        update = {'update_id': self.update, 'callback_query': self.query(title, message=message, user=user)}
        self.app.process(update)
        if drain:
            self.app.drain()
        return update

    def begin(self, title):
        self.enable()
        self.send('/start')
        self.click(title)
        if title == 'Тех проблема':
            self.click('Другой вопрос')

    def registration(self):
        self.begin('Стать партнёром')
        self.send('synthetic@example.org')
        self.send('Ник без придуманного формата !')
        self.click('Отправить')
        return self.tx(lambda r: r.list_tickets(owner_id=30)[-1])

    def anna(self):
        self.begin('Связаться с Оператором')
        self.send('Синтетический вопрос')
        self.click('Отправить')
        return self.tx(lambda r: r.list_tickets(owner_id=30)[-1])

    def restart(self):
        self.storage.close()
        self.storage = Storage(self.path, clock=lambda: self.now)
        self.api.storage = self.storage
        self.app = Application(self.storage, self.api, self.s, ME)

    def test_registration_fields_validation_preview_edit_and_no_channel_queries(self):
        self.begin('Стать партнёром')
        self.send('invalid email')
        self.assertIn('формат email', self.api.messages[-1]['text'])
        self.assertFalse(self.tx(lambda r: r.list_tickets(owner_id=30)))
        self.send('one@example.org')
        self.send('Любой введённый ник #')
        self.assertIn('one@example.org', self.screen()['text'])
        self.assertNotIn('Заявка №', self.screen()['text'])
        pass  # Contact fields can be replaced directly before Send.
        self.send('two@example.org')
        self.click('Отправить')
        t = self.tx(lambda r: r.list_tickets(owner_id=30)[0])
        self.assertEqual(t['email'], 'two@example.org')
        self.assertEqual(t['nickname'], 'Любой введённый ник #')
        self.assertEqual(t['status'], 'waiting_membership')
        self.assertIn('После этого нажмите', self.screen()['text'])
        self.assertEqual([m for m, _ in self.api.calls if m == 'getChatMember'], [])

    def test_active_registration_opens_existing_instead_of_second(self):
        t = self.registration()
        self.send('/menu')
        self.click('Стать партнёром')
        self.assertIn('Я подписался', self.screen()['text'])
        self.assertEqual(len(self.tx(lambda r: r.list_tickets(owner_id=30))), 1)
        self.assertEqual(self.tx(lambda r: r._one('SELECT count(*) AS n FROM drafts')['n']), 1)

    def test_double_submit_replay_and_restart_keep_one_ticket_and_event(self):
        self.begin('Связаться с Оператором')
        self.send('Тест')
        preview = self.screen()
        update = self.click('Отправить')
        count = len(self.api.messages)
        self.restart()
        self.assertFalse(self.app.process(update).processed)
        self.app.drain()
        self.assertEqual(len(self.api.messages), count)
        self.click('Отправить', message=preview)
        self.assertEqual(len(self.tx(lambda r: r.list_tickets(owner_id=30))), 1)
        self.assertEqual(len(self.tx(lambda r: r.ticket_events(1, 30))), 1)
        self.assertIn('отправлен Оператору', self.screen()['text'])

    def test_technical_description_fields_and_attachments_before_confirm(self):
        self.begin('Тех проблема')
        self.send('Описание', photo=[{'file_id': 'PHOTO-small'}, {'file_id': 'PHOTO-large'}])
        self.send('На этапе запуска ошибка 400')
        self.send('Пробовал перезапуск', document={'file_id': 'DOC'})
        self.assertIn('На этапе запуска ошибка 400', self.screen()['text'])
        self.assertNotIn('Вложений:', self.screen()['text'])
        self.assertEqual([b['text'] for row in self.screen()['reply_markup']['inline_keyboard'] for b in row], ['Отправить технический вопрос','Назад'])
        self.click('Отправить технический вопрос')
        self.send('/tickets'); self.click(next(b['text'] for row in self.screen()['reply_markup']['inline_keyboard'] for b in row if b['text'].startswith('№1')))
        self.click('Вложения')
        media = [(m, p) for m, p in self.api.calls if m in {'sendPhoto', 'sendDocument'}]
        self.assertEqual(media, [('sendPhoto', {'chat_id': 30, 'photo': 'PHOTO-large'}), ('sendDocument', {'chat_id': 30, 'document': 'DOC'})])

    def test_unknown_traffic_requires_consent_and_preview(self):
        self.enable(); self.send('/start')
        self.send('Как запустить неизвестный поток?')
        self.assertIn('Передать вопрос Оператору', self.screen()['text'])
        self.assertFalse(self.tx(lambda r: r.list_tickets(owner_id=30)))
        self.click('Да, посмотреть перед отправкой')
        self.assertIn('Как запустить', self.screen()['text'])
        self.click('Отправить')
        self.assertEqual(self.tx(lambda r: r.get_ticket(1, 30))['kind'], 'anna')

    def test_faq_unapproved_or_inaccessible_answer_is_never_exposed(self):
        class FAQ:
            def lookup(self, question):
                return FAQAnswer('PRIVATE MATERIAL', True, -10999)
        self.app.router.faq = FAQ()
        self.begin('Запуск трафика')
        self.send('Вопрос')
        self.assertNotIn('PRIVATE MATERIAL', self.screen()['text'])
        self.tx(lambda r: r.allow_membership_resource(-10999, 'materials_group'))
        self.tx(lambda r: r.record_membership(30, -10999, 'member', ttl=300))
        self.send('/back')
        self.send('Вопрос ещё раз')
        self.assertIn('PRIVATE MATERIAL', self.screen()['text'])
        self.click('Да')
        self.assertEqual(self.tx(lambda r: r.list_tickets(owner_id=30)), [])

    def test_cancel_back_and_menu_preserve_or_cancel_draft(self):
        self.begin('Стать партнёром')
        self.send('one@example.org')
        self.send('/back')
        self.send('two@example.org')
        self.send('/menu')
        self.click('Стать партнёром')
        self.send('Ник')
        self.send('/cancel')
        self.assertEqual(self.tx(lambda r: r._one('SELECT state FROM drafts')['state']), 'cancelled')
        self.assertFalse(self.tx(lambda r: r.list_tickets(owner_id=30)))

    def test_off_blocks_new_drafts_but_allows_finishing_started_after_restart(self):
        self.begin('Связаться с Оператором')
        self.enable(False)
        self.restart()
        self.send('Старый начатый вопрос')
        self.click('Отправить')
        self.send('/menu')
        titles = [b['text'] for row in self.screen()['reply_markup']['inline_keyboard'] for b in row]
        self.assertEqual(titles, ['Стать партнёром', 'Запуск трафика', 'Тех проблема', 'Связаться с Оператором'])
        self.assertEqual(len(self.tx(lambda r: r.list_tickets(owner_id=30))), 1)

    def test_old_menu_callback_cannot_start_after_off(self):
        self.enable()
        self.send('/start')
        self.enable(False)
        self.click('Тех проблема')
        self.assertIsNone(self.tx(lambda r: r.session(30))['draft_id'])

    def test_reply_after_off_with_multiple_tickets_and_status_notification(self):
        t1 = self.anna()
        self.send('/menu')
        self.click('Связаться с Оператором')
        self.send('Другой вопрос')
        self.click('Отправить')
        self.enable(False)
        self.tx(lambda r: r.change_status(t1['ticket_id'], 'needs_data', actor_id=20, event_key='test:needs',
                                         detail='Уточните этап', notifications={30: 'client_status'}))
        self.app.drain()
        self.assertTrue(any('Уточните этап' in m.get('text', '') for m in self.api.messages))
        self.send('/start')
        self.send('/tickets')
        buttons = [b for row in self.screen()['reply_markup']['inline_keyboard'] for b in row if b['text'].startswith('№')]
        self.assertEqual(len(buttons), 2)
        self.click(buttons[0]['text'])
        self.click('Ответить на уточнение')
        update = self.send('Синтетическое уточнение')
        self.app.process(update)
        events = self.tx(lambda r: r.ticket_events(1, 30))
        self.assertEqual([e['detail'] for e in events if e['event_type'] == 'client_reply'], ['Синтетическое уточнение'])
        self.assertFalse(self.tx(lambda r: r.ticket_events(2, 30))[0]['detail'])

    def test_foreign_direct_callback_forwarded_message_and_bot_are_ignored(self):
        self.enable()
        self.send('/start')
        screen = self.screen()
        for user in (31, 999, 20):
            self.click('Стать партнёром', message=screen, user=user)
        forged = {**screen, 'message_id': 9999}
        self.click('Стать партнёром', message=forged)
        self.send('/start', user=31)
        self.send('/start', **{'from': {'id': 30, 'is_bot': True}})
        self.assertIsNone(self.tx(lambda r: r.session(30))['draft_id'])
        self.click('Стать партнёром', message=screen)
        self.assertIsNotNone(self.tx(lambda r: r.session(30))['draft_id'])

    def test_atomic_rollback_covers_session_intents_draft_and_offset(self):
        self.enable()
        self.send('/start')
        offset = self.storage.next_offset
        original = self.app.router._draft
        self.app.router._draft = lambda *args: (_ for _ in ()).throw(RuntimeError('synthetic crash'))
        with self.assertRaises(RuntimeError):
            self.click('Стать партнёром', drain=False)
        self.assertEqual(self.storage.next_offset, offset)
        self.assertIsNone(self.tx(lambda r: r.session(30))['draft_id'])
        self.app.router._draft = original
        self.click('Стать партнёром')
        self.assertIsNotNone(self.tx(lambda r: r.session(30))['draft_id'])

    def test_crash_after_commit_before_sender_preserves_receipt(self):
        self.begin('Связаться с Оператором')
        self.send('Сохрани меня')
        self.click('Отправить', drain=False)
        self.restart()
        self.app.drain()
        self.assertTrue(any('Ваш вопрос отправлен Оператору' in m.get('text', '') for m in self.api.messages))
        self.assertEqual(len(self.tx(lambda r: r.list_tickets(owner_id=30))), 1)

    def test_group_member_left_restricted_error_and_no_channel(self):
        self.registration()
        for response, expected, status in [
            ({'status': 'member'}, 'member', 'ready_registration'),
            (TelegramError(429, 20), 'error', 'ready_registration'),
            ({'status': 'left'}, 'not_member', 'waiting_membership'),
            ({'status': 'restricted', 'is_member': True}, 'member', 'ready_registration'),
            ({'status': 'restricted', 'is_member': False}, 'not_member', 'waiting_membership'),
            ({'status': 'restricted'}, 'unknown', 'waiting_membership'),
        ]:
            with self.subTest(response=response):
                self.api.member = response
                self.tx(lambda r:self.app.router.registration_screen(r,30,1,result='error'))
                self.app.drain(); self.click('Я подписался')
                self.assertEqual(self.tx(lambda r: r.membership(30, -10012))['result'], expected)
                self.assertEqual(self.tx(lambda r: r.get_ticket(1, 30))['status'], status)
        self.assertTrue(all(p.get('chat_id') != -10011 for _, p in self.api.calls))

    def test_missing_group_and_lost_group_rights_keep_registration(self):
        self.app.settings = self.app.router.settings = replace(self.s, private_chat_id=None)
        self.registration()
        self.click('Я подписался')
        self.assertIn('недоступна', self.api.messages[-1]['text'])
        self.app.settings = self.app.router.settings = self.s
        self.send('/menu')
        self.click('Стать партнёром')
        self.api.own = {'status': 'member'}
        self.click('Я подписался')
        self.assertEqual(self.tx(lambda r: r.get_ticket(1, 30))['status'], 'waiting_membership')
        self.assertEqual(self.tx(lambda r: r.membership(30, -10012))['result'], 'error')

    def business_intro(self):
        self.enable()
        self.send('Business description', business=True, document={'file_id': 'BUSINESS_DOC'})
        return self.api.messages[-1]

    def test_business_handoff_owner_restart_consent_file_ids_and_replay(self):
        intro = self.business_intro()
        self.assertEqual([row[0]['text'] for row in intro['reply_markup']['inline_keyboard']],
                             ['Стать партнёром', 'Запуск трафика', 'Тех проблема', 'Связаться с Оператором'])
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM handoffs')))
        self.restart(); self.send('/start old-token'); self.send('/start old-token')
        self.assertEqual(self.screen()['text'], 'Выберите ниже пункт по вашему вопросу')
        self.assertIsNone(self.tx(lambda r: r.session(30))['draft_id'])
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM attachments')))

    def test_handoff_expiry_does_not_transfer_and_does_not_consume_foreign(self):
        self.business_intro(); self.now += 601
        self.send('/start foreign-expired-token')
        self.assertEqual(self.screen()['text'], 'Выберите ниже пункт по вашему вопросу')
        self.assertIsNone(self.tx(lambda r: r.session(30))['draft_id'])

    def test_business_greeting_once_per_period_pause_and_allowlist(self):
        self.business_intro()
        self.send('Повтор', business=True)
        business = [m for m in self.api.messages if m.get('business_connection_id')]
        self.assertEqual(sum('Добрый день!' in m['text'] for m in business), 1)
        self.send('Чужой', user=31, business=True)
        self.send('Бот', business=True, sender_business_bot={'id': 10})
        self.send('Оператор ответила', business=True, **{'from': {'id': 20}})
        self.restart()
        before = len(self.api.messages)
        self.send('После перехвата', business=True)
        self.assertEqual(len(self.api.messages), before)
        self.assertTrue(self.tx(lambda r: r.is_business_paused(CONNECTION['id'], 30)))
        self.tx(lambda r: r.pause_business(CONNECTION['id'], 30, paused=False))
        self.enable(False)
        self.enable(True)
        self.send('Новый период', business=True)
        self.assertIn('Добрый день!', self.api.messages[-1]['text'])

    def test_unconfirmed_or_revoked_business_never_replies(self):
        self.enable()
        for change in ({'is_enabled': False}, {'user': {'id': 999}}, {'rights': {}}, {'id': 'other'}):
            self.api.connection = {**CONNECTION, **change}
            self.send('Ignored', business=True)
        self.assertFalse(self.api.messages)

    def test_queued_business_reply_rechecks_pause_before_sending(self):
        self.enable()
        self.send('Вопрос', business=True, drain=False)
        self.tx(lambda r: r.pause_business(CONNECTION['id'], 30, paused=True))
        self.app.drain()
        self.assertFalse(self.api.messages)

    def test_direct_notifications_require_start_and_pilot_filters_stored_recipients(self):
        self.anna()
        jobs = self.tx(lambda r: r.outbox_for_ticket(1))
        self.assertEqual([j['recipient_id'] for j in jobs], [])
        self.send('/start', user=20)
        self.tx(lambda r: r.change_status(1, 'needs_data', actor_id=20, event_key='request',
                                         notifications={20: 'anna_update', 30: 'client_status'}))
        self.app.drain()
        self.assertTrue(any(m['chat']['id'] == 20 for m in self.api.messages))
        def unauthorized(r):
            r.ensure_user(999, direct_started=True)
            r.intent(999, 'sendMessage', {'chat_id': 999, 'text': 'Never send'}, 'forbidden')
        self.tx(unauthorized)
        self.app.drain()
        self.assertFalse(any(m['chat']['id'] == 999 for m in self.api.messages))

    def test_sender_errors_429_blocked_network_and_confirmed_server_rejection(self):
        self.send('/start',user=20)
        for error, expected in [(TelegramError(429, 20, rejected=True), 'retry'), (TelegramError(403, rejected=True), 'failed'),
                                (TelegramError(), 'uncertain'), (TelegramError(502, rejected=True), 'retry')]:
            with self.subTest(error=error):
                self.begin('Связаться с Оператором')
                self.send('Sender test')
                self.click('Отправить', drain=False)
                self.api.error = error
                self.app.drain()
                jobs = self.tx(lambda r: r.outbox_for_ticket(self.tx_ticket_count(r)))
                self.assertEqual(jobs[0]['state'], expected)
                self.assertIsNone(jobs[0]['telegram_message_id'])
                if error.code == 429:
                    self.assertGreaterEqual(jobs[0]['available_at'], self.now + 20)
                self.api.error = None
                # No new messages for uncertain/failed jobs on restart; only retry jobs recover.
                self.restart()
                self.now += 30
                self.app.drain()
                latest = self.tx(lambda r: r.outbox_for_ticket(self.tx_ticket_count(r)))[0]
                self.assertEqual(latest['state'], 'delivered' if expected == 'retry' else expected)
                self.send('/menu')

    @staticmethod
    def tx_ticket_count(r):
        return r._one('SELECT max(ticket_id) n FROM tickets')['n']

    def test_schedule_requires_explicit_zone_and_aware_dates_manual_off_wins(self):
        start = datetime.fromtimestamp(900, timezone.utc)
        end = datetime.fromtimestamp(1100, timezone.utc)
        self.tx(lambda r: r.schedule_absence(start, end, 'UTC'))
        self.assertTrue(self.tx(lambda r: r.absence())[0])
        self.enable(False)
        self.restart()
        self.assertFalse(self.tx(lambda r: r.absence())[0])
        for zone, s, e in [('Bad/Zone', start, end), ('UTC', start.replace(tzinfo=None), end), ('UTC', end, start)]:
            with self.assertRaises(StateError):
                self.tx(lambda r: r.schedule_absence(s, e, zone))

    def test_poll_offset_retry_and_restart_from_committed_state(self):
        self.enable()
        self.send('/start')
        offset = self.storage.next_offset
        calls, stopped = [], [False]
        base = self.api.call
        def call(method, **params):
            if method != 'getUpdates':
                return base(method, **params)
            calls.append(params)
            if len(calls) == 1:
                raise TelegramError(429, 2)
            stopped[0] = True
            return [{'update_id': offset, 'message': {'chat': {'id': 999, 'type': 'private'}, 'from': {'id': 999}}}]
        self.api.call = call
        waits = []
        serve(self.app, stop=lambda: self.storage.next_offset > offset, sleep=waits.append)
        self.assertEqual(waits, [2])
        self.assertTrue(all(c['offset'] == offset for c in calls))
        self.restart()
        self.assertEqual(self.storage.next_offset, offset + 1)

    def test_read_job_recovers_after_crash_but_sending_message_is_uncertain(self):
        self.send('/start', drain=False)
        self.tx(lambda r: r.intent(30, 'membership', {'resource': -10012}, 'read'))
        self.tx(lambda r: r.allow_membership_resource(-10012, 'registration_group'))
        for _ in range(2):
            job = self.tx(lambda r: r.claim_intent())
            self.tx(lambda r: r.begin_intent(job))
        self.now += 121
        self.restart()
        self.app.drain()
        states = self.tx(lambda r: r._all('SELECT method,state FROM outgoing_intents ORDER BY intent_id'))
        self.assertEqual(states[0], {'method': 'sendMessage', 'state': 'uncertain'})
        self.assertEqual(states[1], {'method': 'membership', 'state': 'delivered'})

    def test_registration_contact_changes_preview_same_ticket_owner_and_after_off(self):
        self.registration()
        self.enable(False)
        self.tx(lambda r:r.screen(30,'Legacy contacts','legacy-contacts',buttons=[('Уточнить email и ник','contacts',{'ticket':1})]))
        self.app.drain(); self.click('Уточнить email и ник')
        pass  # Contact fields can be replaced directly before Send.
        self.send('updated@example.org')
        pass  # Nickname can be replaced directly before Send.
        self.send('Обновлённый ник')
        preview = self.screen()
        self.assertEqual(self.tx(lambda r: r.get_ticket(1, 30))['email'], 'synthetic@example.org')
        self.restart()
        self.click('Отправить', message=preview)
        t = self.tx(lambda r: r.get_ticket(1, 30))
        self.assertEqual((t['email'], t['nickname']), ('updated@example.org', 'Обновлённый ник'))
        self.assertEqual(len(self.tx(lambda r: r.list_tickets(owner_id=30))), 1)
        self.click('Отправить', message=preview)
        events = self.tx(lambda r: r.ticket_events(1, 30))
        self.assertEqual(len([e for e in events if e['event_key'].startswith('contacts:')]), 1)
        self.assertTrue(any('Контактные данные заявки №1 обновлены' in m.get('text', '') for m in self.api.messages))

    def test_registration_contact_edit_cannot_modify_ticket_closed_during_preview(self):
        self.registration()
        self.tx(lambda r:r.screen(30,'Legacy contacts','legacy-contacts',buttons=[('Уточнить email и ник','contacts',{'ticket':1})]))
        self.app.drain(); self.click('Уточнить email и ник')
        pass  # Contact fields can be replaced directly before Send.
        self.send('not-applied@example.org')
        self.tx(lambda r: r.change_status(1, 'closed', actor_id=20, event_key='closed', notifications={}))
        self.click('Отправить')
        self.assertEqual(self.tx(lambda r: r.get_ticket(1, 30))['email'], 'synthetic@example.org')
        self.assertIn('не изменены', self.api.messages[-1]['text'])

    def test_clarification_photo_without_text_persists_then_document_with_caption_after_off(self):
        self.anna()
        self.enable(False)
        self.tx(lambda r: r.change_status(1, 'needs_data', actor_id=20, event_key='need', notifications={}))
        self.send('/start')
        self.send('/tickets')
        self.click(next(b['text'] for row in self.screen()['reply_markup']['inline_keyboard'] for b in row if b['text'].startswith('№1')))
        self.click('Ответить на уточнение')
        self.send('', photo=[{'file_id': 'REPLY_PHOTO'}])
        self.assertIn('файл сохранён', self.api.messages[-1]['text'])
        self.restart()
        update = self.send('Ответ с документом', document={'file_id': 'REPLY_DOC'})
        self.app.process(update)
        files = self.tx(lambda r: r.reply_attachments(1, 30))
        self.assertEqual([a['file_id'] for a in files], ['REPLY_PHOTO', 'REPLY_DOC'])
        self.assertEqual(len({a['event_id'] for a in files}), 1)
        self.assertEqual(len([e for e in self.tx(lambda r: r.ticket_events(1, 30)) if e['event_type'] == 'client_reply']), 1)
        self.click('К заявке')
        self.click('Вложения')
        self.assertEqual([p.get('photo', p.get('document')) for m, p in self.api.calls if m in {'sendPhoto', 'sendDocument'}], ['REPLY_PHOTO', 'REPLY_DOC'])

    def test_forged_owner_button_cannot_read_foreign_ticket_or_attachments(self):
        self.anna()
        def foreign(r):
            r.ensure_user(999)
            d = r.create_draft(999, 'technical')
            r.edit_draft(d, 999, description='FOREIGN_SECRET')
            r.add_attachment(d, 999, 'document', 'FOREIGN_FILE')
            r.confirm_draft(d, 999, notifications={})
            # Even an accidentally issued owner-scoped UI button cannot bypass ticket ownership.
            r.screen(30, 'Synthetic bad links', 'bad-links', buttons=[('Чужая карточка', 'ticket', {'ticket': 2}), ('Чужие файлы', 'attachments', {'ticket': 2})])
        self.tx(foreign)
        self.app.drain()
        screen = self.screen()
        self.click('Чужая карточка', message=screen)
        # New screen invalidates old buttons. Reissue to independently check attachment route.
        self.tx(lambda r: r.screen(30, 'Bad file link', 'bad-files', buttons=[('Чужие файлы', 'attachments', {'ticket': 2})]))
        self.app.drain()
        self.click('Чужие файлы')
        self.assertFalse(any('FOREIGN_SECRET' in m.get('text', '') for m in self.api.messages))
        self.assertFalse(any(p.get('document') == 'FOREIGN_FILE' for _, p in self.api.calls))

    def test_handoff_content_cleared_after_transfer_and_expiry_one_screen(self):
        self.business_intro()
        def seed(r):
            token = r.handoff(30, CONNECTION['id'], {'text': 'LEGACY', 'media': ['document', 'LEGACY_DOC']})
            h = r._one('SELECT handoff_id FROM handoffs')['handoff_id']
            r.update_session(30, handoff_id=h)
            r.screen(30, 'Legacy transfer screen', 'old-screen', buttons=[('Подтвердить перенос', 'transfer', {})])
            return token
        token = self.tx(seed)
        self.app.drain()
        self.assertFalse(any('Legacy transfer screen' in m.get('text', '') for m in self.api.messages))
        self.send('/start ' + token)
        self.assertEqual(self.tx(lambda r: r._one('SELECT content FROM handoffs'))['content'], '{}')
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM drafts')))

    def test_outbox_is_drained_with_nonempty_intents(self):
        self.anna()
        self.tx(lambda r: r.change_status(1, 'needs_data', actor_id=20, event_key='fairness', notifications={30: 'client_status'}))
        for n in range(3):
            self.tx(lambda r, n=n: r.intent(30, 'sendMessage', {'chat_id': 30, 'text': 'Menu'}, f'fair:{n}'))
        self.app.drain(limit=1)
        self.assertEqual(self.tx(lambda r: r.outbox_for_ticket(1))[-1]['state'], 'delivered')
        self.assertGreater(self.tx(lambda r: r._one("SELECT count(*) n FROM outgoing_intents WHERE state='pending'"))['n'], 0)

    def test_approved_flag_and_resource_access_are_independent(self):
        class FAQ:
            def lookup(self, question):
                return FAQAnswer('UNAPPROVED', False)
        self.app.router.faq = FAQ()
        self.begin('Запуск трафика')
        self.send('Вопрос')
        self.assertNotIn('UNAPPROVED', self.screen()['text'])

    def test_new_handoff_is_not_a_draft_and_cannot_begin_one_after_off(self):
        self.business_intro(); self.enable(False)
        self.send('/start legacy')
        self.click('Тех проблема')
        self.assertIsNone(self.tx(lambda r: r.session(30))['draft_id'])
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM handoffs')))

    def test_membership_event_is_hint_and_preserves_newer_dialog_buttons(self):
        self.registration()
        self.update += 1
        self.app.process({'update_id': self.update, 'chat_member': {'chat': {'id': -10012}, 'new_chat_member': {'user': {'id': 30}, 'status': 'member'}}})
        self.send('/menu', drain=False)
        self.app.drain()
        menu = next(m for m in reversed(self.api.messages) if m.get('text') == 'Выберите ниже пункт по вашему вопросу')
        self.click('Связаться с Оператором', message=menu)
        self.assertIsNotNone(self.tx(lambda r: r.session(30))['draft_id'])

    def test_invalid_success_message_id_is_uncertain_without_false_delivery(self):
        self.send('/start',user=20)
        self.begin('Связаться с Оператором')
        self.send('Неверный ответ транспорта')
        self.click('Отправить', drain=False)
        base = self.api.call
        self.api.call = lambda method, **params: {'message_id': -1} if method == 'sendMessage' else base(method, **params)
        self.app.drain()
        job = self.tx(lambda r: r.outbox_for_ticket(1))[0]
        self.assertEqual(job['state'], 'uncertain')
        self.assertIsNone(job['telegram_message_id'])
        uncertain = self.tx(lambda r: r._all("SELECT telegram_message_id FROM outgoing_intents WHERE state='uncertain'"))
        self.assertTrue(uncertain)
        self.assertTrue(all(j['telegram_message_id'] is None for j in uncertain))

    def test_repeated_absence_on_keeps_same_period_and_expired_callback_is_ignored(self):
        self.enable()
        generation = self.tx(lambda r: r.absence())[1]
        self.enable()
        self.assertEqual(self.tx(lambda r: r.absence())[1], generation)
        self.send('/start')
        menu = self.screen()
        self.now += 86401
        self.click('Стать партнёром', message=menu)
        self.assertIsNone(self.tx(lambda r: r.session(30))['draft_id'])

    def test_backlogged_business_message_before_period_does_not_greet(self):
        self.enable()
        self.send('Старая очередь', business=True, date=self.now - 1)
        self.assertFalse(self.api.messages)
        self.send('Новый вопрос', business=True)
        self.assertIn('Добрый день!', self.api.messages[-1]['text'])


class PilotCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='tg-assistant-pilot-cli-')
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.config = self.directory / 'synthetic.toml'
        self.config.touch(mode=0o600)
        self.path = self.directory / 'synthetic.sqlite3'
        with Storage(self.path, initialize=True):
            pass
        self.s = replace(settings(), test_excluded_client_id=None, test_business_connection_id=CONNECTION['id'],
                         database_path=self.path, test_runtime_dir=self.directory / 'runtime')

    def cli(self, *args, api=None):
        output, error = StringIO(), StringIO()
        with (patch('tg_assistant.cli.load_settings', return_value=self.s), redirect_stdout(output),
              redirect_stderr(error), patch('socket.socket', side_effect=AssertionError('No socket')),
              patch('tg_assistant.telegram_api.TelegramAPI', return_value=api),
              patch('tg_assistant.runtime.serve') as serve_mock):
            result = main(list(args))
            return result, output.getvalue(), error.getvalue(), serve_mock.called

    def test_optional_third_account_unique_filled_ids_and_pilot_requirements(self):
        validate_network_settings(self.s, self.config, pilot=True)
        validate_network_settings(replace(self.s, private_chat_id=None), self.config, pilot=True)
        for change in ({'test_client_id': 20}, {'test_excluded_client_id': 30}, {'test_business_connection_id': None},
                       {'database_path': None}, {'telegram_test_enabled': False}):
            with self.assertRaises(ConfigError):
                validate_network_settings(replace(self.s, **change), self.config, pilot=True)

    def test_pilot_requires_explicit_confirmation_and_existing_db_before_network(self):
        result, output, error, called = self.cli('--config', str(self.config), '--pilot-service')
        self.assertEqual(result, 2)
        self.assertFalse(called)
        self.s = replace(self.s, database_path=self.directory / 'missing.sqlite3')
        result, output, error, called = self.cli('--config', str(self.config), '--pilot-service', '--sole-receiver-confirmed')
        self.assertEqual(result, 4)
        self.assertFalse(called)
        self.assertFalse(self.s.database_path.exists())

    def test_service_preflight_rejects_webhook_without_delete_or_poll(self):
        class Fake:
            def __init__(self):
                self.calls = []
            def close(self):
                pass
            def call(self, method, **params):
                self.calls.append(method)
                return ME if method == 'getMe' else {'url': 'https://example.test/PRIVATE'}
        api = Fake()
        result, output, error, called = self.cli('--config', str(self.config), '--pilot-service', '--sole-receiver-confirmed', api=api)
        self.assertEqual(result, 4)
        self.assertFalse(called)
        self.assertEqual(api.calls, ['getMe', 'getWebhookInfo'])
        self.assertNotIn('PRIVATE', error)

    def test_runtime_uses_same_receiver_lock_as_harness(self):
        with receiver_lock(self.s.test_runtime_dir, self.s.telegram_bot_token):
            result, _, _, called = self.cli('--config', str(self.config), '--pilot-service', '--sole-receiver-confirmed')
        self.assertEqual(result, 4)
        self.assertFalse(called)

    def test_service_constructs_real_application_after_preflight(self):
        class Fake:
            def close(self):
                pass
            def call(self, method, **params):
                return {'getMe': ME, 'getWebhookInfo': {'url': ''}, 'getBusinessConnection': CONNECTION}[method]
        result, output, error, called = self.cli('--config', str(self.config), '--pilot-service', '--sole-receiver-confirmed', api=Fake())
        self.assertEqual(result, 0, error)
        self.assertTrue(called)
        self.assertEqual([json.loads(line)['status'] for line in output.splitlines()], ['pilot_service_started', 'pilot_service_stopped'])

    def test_absence_cli_on_off_schedule_are_offline_and_persist(self):
        for action, expected in [('--absence-on', True), ('--absence-off', False)]:
            result, output, error, _ = self.cli(action, '--database', str(self.path))
            self.assertEqual(result, 0, error)
            with Storage(self.path) as storage:
                with storage.transaction() as repo:
                    self.assertEqual(ClientRepository(repo).absence()[0], expected)
        for args, expected in [
            (['--absence-schedule'], 2),
            (['--absence-schedule', '--schedule-start', 'bad', '--schedule-end', 'bad', '--schedule-timezone', 'UTC'], 4),
            (['--absence-schedule', '--schedule-start', '2026-11-25T00:00:00+00:00', '--schedule-end', '2026-11-26T00:00:00+00:00', '--schedule-timezone', 'UTC'], 0),
            (['--absence-schedule', '--schedule-start', '2026-11-25T00:00:00', '--schedule-end', '2026-11-26T00:00:00', '--schedule-timezone', 'UTC'], 4),
        ]:
            result, _, _, _ = self.cli(*args, '--database', str(self.path))
            self.assertEqual(result, expected)
