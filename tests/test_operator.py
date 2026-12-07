"""Operator acceptance locally: real SQLite, synthetic transport, no live Telegram."""
from dataclasses import replace
import json
import unittest
from unittest.mock import patch

import test_runtime as client
from tg_assistant.operator import Operator, parse_instant
from tg_assistant.router import Router
from tg_assistant.runtime import Application
from tg_assistant.runtime_store import ClientRepository
from tg_assistant.storage import Storage, OwnershipError, _migrations
from tg_assistant.telegram_api import TelegramError
from test_telegram import ME, CONNECTION


class OperatorTests(unittest.TestCase):
    setUp = client.RuntimeTests.setUp
    tx = client.RuntimeTests.tx
    enable = client.RuntimeTests.enable
    send = client.RuntimeTests.send
    click = client.RuntimeTests.click
    begin = client.RuntimeTests.begin
    registration = client.RuntimeTests.registration
    anna = client.RuntimeTests.anna
    restart = client.RuntimeTests.restart

    def screen(self, user=30):
        return next(m for m in reversed(self.api.messages) if 'text' in m and
                    m['chat']['id'] == user and not m.get('business_connection_id'))

    def query(self, title, *, message=None, user=30):
        msg = message or self.screen(user)
        b = next(b for row in msg['reply_markup']['inline_keyboard'] for b in row if b['text'] == title)
        return {'id': f'q-{self.update}', 'from': {'id': user}, 'message': msg, 'data': b['callback_data']}

    def op(self, title, **kw):
        return self.click(title, user=20, **kw)

    def open(self, number=1):
        self.send('/menu', user=20)
        self.op('Поиск по номеру')
        self.send(str(number), user=20)

    def status(self, number=1):
        return self.tx(lambda r: r.get_ticket(number)['status'])

    def op_texts(self):
        return '\n'.join(m.get('text', '') for m in self.api.messages if m['chat']['id'] == 20)

    def work_and_question(self):
        self.open()
        self.op('Взять в работу')
        self.op('Запросить уточнение')
        self.send('Какой результат проверки?', user=20)
        self.op('Подтвердить текст')

    def test_registration_full_cycle_fresh_target_manual_account_and_status_after_off(self):
        self.registration()
        self.click('Я подписался')
        self.assertEqual(self.status(), 'ready_registration')
        self.open()
        before = len(self.api.calls)
        self.op('Проверить и начать')
        reads = [(m, p) for m, p in self.api.calls[before:] if m in {'getChat', 'getChatMember'}]
        self.assertEqual([p['user_id'] for m, p in reads if m == 'getChatMember'], [10, 30])
        self.assertEqual([p['chat_id'] for m, p in reads], [self.s.private_chat_id] * 3)
        self.assertEqual(self.status(), 'in_progress')
        self.enable(False)
        self.restart()
        self.open()
        self.op('Аккаунт создан')
        confirmation = self.screen(20)
        self.assertEqual(self.status(), 'in_progress')
        update = self.op('Подтверждаю: аккаунт создан вручную')
        self.assertEqual(self.status(), 'completed')
        count = len(self.tx(lambda r: r.ticket_events(1)))
        self.op('Подтверждаю: аккаунт создан вручную', message=confirmation)
        self.app.process(update)
        self.assertEqual(len(self.tx(lambda r: r.ticket_events(1))), count)
        done = [m for m in self.api.messages if m['chat']['id'] == 30 and 'Оператор передаст доступ лично' in m.get('text', '')]
        self.assertEqual(len(done), 1)
        self.send('/start')
        self.send('/tickets')
        self.click('№1 · Стать партнёром · завершена')
        self.assertIn('завершена', self.screen()['text'])

    def test_fresh_membership_ignores_positive_cache_and_errors_never_start(self):
        for result in [TelegramError(403, rejected=True), {'status': 'left'}, {'status': 'restricted', 'is_member': False}, {}]:
            with self.subTest(result=result):
                if not self.tx(lambda r: r.list_tickets()):
                    self.registration()
                self.tx(lambda r: (r.allow_membership_resource(self.s.private_chat_id, 'registration_group'),
                                   r.record_membership(30, self.s.private_chat_id, 'member', ttl=300)))
                self.api.member = result
                self.open()
                self.op('Проверить и начать')
                self.assertEqual(self.status(), 'waiting_membership')
                membership = self.tx(lambda r: r.membership(30, self.s.private_chat_id))
                self.assertEqual(membership['result'], 'error' if isinstance(result, Exception) else
                                 'not_member' if result.get('status') in {'left', 'restricted'} else 'unknown')
        self.assertIn('проверка недоступна', self.op_texts())

    def test_missing_bot_group_admin_does_not_query_client_or_start(self):
        self.registration()
        self.api.own = {'status': 'member'}
        self.open()
        before = len(self.api.calls)
        self.op('Проверить и начать')
        self.assertEqual(self.status(), 'waiting_membership')
        self.assertEqual([p['user_id'] for m, p in self.api.calls[before:] if m == 'getChatMember'], [10])
        self.assertEqual(self.tx(lambda r: r.membership(30, self.s.private_chat_id))['result'], 'error')

    def test_registration_closed_before_job_makes_no_membership_reads(self):
        self.registration()
        self.open()
        self.op('Проверить и начать', drain=False)
        self.tx(lambda r: r.change_status(1, 'closed', actor_id=20, event_key='race-close', notifications={}))
        before = len(self.api.calls)
        self.app.drain()
        self.assertEqual(self.status(), 'closed')
        self.assertFalse(any(m == 'getChatMember' for m, _ in self.api.calls[before:]))

    def test_registration_closed_during_api_cannot_resurrect_or_record_access(self):
        self.registration()
        self.open()
        original = self.api.call
        def race(method, **p):
            result = original(method, **p)
            if method == 'getChatMember' and p['user_id'] == 30:
                self.tx(lambda r: r.change_status(1, 'closed', actor_id=20, event_key='during-api', notifications={}))
            return result
        self.api.call = race
        self.op('Проверить и начать')
        self.assertEqual(self.status(), 'closed')
        self.assertIsNone(self.tx(lambda r: r.membership(30, self.s.private_chat_id)))
        self.assertFalse(any(e['status'] == 'in_progress' for e in self.tx(lambda r: r.ticket_events(1))))

    def test_registration_changed_question_during_api_drops_stale_job(self):
        self.registration()
        self.open()
        original = self.api.call
        def race(method, **p):
            result = original(method, **p)
            if method == 'getChatMember' and p['user_id'] == 30:
                self.tx(lambda r: r.change_status(1, 'needs_data', actor_id=20, event_key='during-question', detail='Обновите данные', notifications={}))
            return result
        self.api.call = race
        self.op('Проверить и начать')
        self.assertEqual(self.status(), 'needs_data')
        self.assertIsNone(self.tx(lambda r: r.membership(30, self.s.private_chat_id)))

    def test_operator_membership_job_restart_and_replay_single_start(self):
        self.registration()
        self.open()
        self.op('Проверить и начать', drain=False)
        self.restart()
        self.app.drain()
        self.assertEqual(self.status(), 'in_progress')
        self.app.drain()
        starts = [e for e in self.tx(lambda r: r.ticket_events(1)) if e['status'] == 'in_progress']
        self.assertEqual(len(starts), 1)

    def test_deferred_authority_revoked_before_worker_blocks_all_operator_sends(self):
        self.registration()
        self.open()
        self.op('Проверить и начать', drain=False)
        before = len(self.api.calls)
        changed = replace(self.s, anna_telegram_id=21)
        self.app = Application(self.storage, self.api, changed, ME)
        self.app.drain()
        self.assertEqual(self.api.calls[before:], [])
        self.assertEqual(self.status(), 'waiting_membership')

    def test_membership_job_wrong_owner_target_and_resource_are_rejected(self):
        self.registration()
        self.open()
        self.op('Проверить и начать', drain=False)
        def tamper(r):
            job = r._one("SELECT * FROM outgoing_intents WHERE method='membership'")
            p = json.loads(job['payload'])
            p['resource'] = -10011
            p['user_id'] = 999
            r._run('UPDATE outgoing_intents SET payload=? WHERE intent_id=?', (json.dumps(p), job['intent_id']))
        self.tx(tamper)
        before = len(self.api.calls)
        self.app.drain()
        self.assertFalse(any(m in {'getChat', 'getChatMember'} for m, _ in self.api.calls[before:]))
        self.assertEqual(self.status(), 'waiting_membership')

    def test_technical_question_answer_files_after_off_and_close(self):
        self.begin('Тех проблема')
        self.send('Не открывается кабинет')
        self.send('Вход')
        self.send('Нет ответа')
        self.send('Перезапуск')
        self.send('', document={'file_id': 'ORIGINAL'})
        self.click('Отправить технический вопрос')
        self.work_and_question()
        self.assertEqual(self.status(), 'needs_data')
        self.assertIn('Какой результат проверки?', '\n'.join(m.get('text', '') for m in self.api.messages if m['chat']['id'] == 30))
        self.enable(False)
        self.click('Ответить')
        self.send('', photo=[{'file_id': 'ANSWER_PHOTO'}])
        self.restart()
        update = self.send('Проверено, помогло', document={'file_id': 'ANSWER_DOCUMENT'})
        self.app.process(update)
        files = self.tx(lambda r: r.reply_attachments(1, 30))
        self.assertEqual([f['file_id'] for f in files], ['ANSWER_PHOTO', 'ANSWER_DOCUMENT'])
        self.assertEqual(len({f['event_id'] for f in files}), 1)
        self.open()
        self.op('История')
        self.assertIn('Проверено, помогло', self.op_texts())
        self.open()
        self.op('Вложения')
        self.op('Файл 1 · документ · исходный')
        self.assertTrue(any(m == 'sendDocument' and p.get('document') == 'ORIGINAL' and p['chat_id'] == 20 for m, p in self.api.calls))
        self.open()
        self.op('Вложения')
        answer_title = next(b['text'] for row in self.screen(20)['reply_markup']['inline_keyboard'] for b in row if 'Файл 2' in b['text'])
        self.op(answer_title)
        self.assertTrue(any(m == 'sendPhoto' and p.get('photo') == 'ANSWER_PHOTO' and p['chat_id'] == 20 for m, p in self.api.calls))
        self.open()
        self.op('Закрыть с итогом')
        self.send('Проверили, проблема решена.', user=20)
        preview = self.screen(20)
        self.assertEqual(self.status(), 'needs_data')
        self.op('Подтвердить текст')
        self.assertEqual(self.status(), 'closed')
        self.op('Подтвердить текст', message=preview)
        closed = [e for e in self.tx(lambda r: r.ticket_events(1)) if e['status'] == 'closed']
        self.assertEqual(len(closed), 1)

    def test_single_question_plain_answer_without_draft_and_multi_question_choice(self):
        self.anna()
        self.work_and_question()
        self.enable(False)
        self.send('Ответ без кнопки')
        replies = [e for e in self.tx(lambda r: r.ticket_events(1)) if e['event_type'] == 'client_reply']
        self.assertEqual([e['detail'] for e in replies], ['Ответ без кнопки'])
        self.assertEqual(len(self.tx(lambda r: r.list_tickets())), 1)
        self.enable()
        self.send('/menu')
        self.click('Связаться с Оператором')
        self.send('Второй вопрос')
        self.click('Отправить')
        self.open(2)
        self.op('Запросить уточнение')
        self.send('Второе уточнение', user=20)
        self.op('Подтвердить текст')
        self.send('Нужно выбрать заявку')
        self.assertIn('Выберите заявку', self.screen()['text'])
        self.click('Ответить №2')
        self.send('Ответ второй', document={'file_id': 'SECOND'})
        self.assertEqual(self.tx(lambda r: r.reply_attachments(2, 30))[0]['file_id'], 'SECOND')
        self.assertEqual(self.tx(lambda r: r.reply_attachments(1, 30)), [])

    def test_client_forged_forwarded_operator_buttons_search_and_files_denied(self):
        self.anna()
        self.open()
        card = self.screen(20)
        before_events = self.tx(lambda r: r.ticket_events(1))
        before = len(self.api.messages)
        self.click('Запросить уточнение', user=30, message=card)
        self.assertEqual(len(self.api.messages), before)
        forged = {**card, 'chat': {'id': 30, 'type': 'private'}}
        self.click('Вложения', user=30, message=forged)
        self.assertEqual(self.tx(lambda r: r.ticket_events(1)), before_events)
        self.send('1', user=999)
        self.send('/search 1', user=30)
        self.assertFalse(self.tx(lambda r: r._one('SELECT * FROM operator_sessions WHERE user_id=30')))
        self.op('Вложения', message=card)
        self.assertIn('Вложения заявки №1', self.screen(20)['text'])

    def test_internal_operator_actions_need_existing_actor_context(self):
        self.anna()
        op = Operator(self.app.router)
        for actor in [None, 30, 999]:
            with self.subTest(actor=actor):
                def run(r):
                    r.operator_id = actor
                    with self.assertRaises(OwnershipError):
                        op.action(r, 'op_take', {'ticket': 1, 'status': 'accepted'})
                    with self.assertRaises(OwnershipError):
                        op.ticket(r, 1)
                    with self.assertRaises(OwnershipError):
                        op.settings(r)
                self.tx(run)
        self.assertEqual(self.status(), 'accepted')

    def test_question_preview_stale_after_close_does_not_send(self):
        self.anna()
        self.open()
        self.op('Запросить уточнение')
        self.send('Не отправлять', user=20)
        self.tx(lambda r: r.change_status(1, 'closed', actor_id=20, event_key='close-before-confirm', notifications={}))
        before = len(self.api.messages)
        self.op('Подтвердить текст')
        self.assertEqual(self.status(), 'closed')
        self.assertFalse(any('Не отправлять' in m.get('text', '') and m['chat']['id'] == 30 for m in self.api.messages[before:]))

    def test_queues_search_pagination_and_full_card(self):
        self.send('/start', user=20)
        self.tx(lambda r: r.ensure_user(30, direct_started=True))
        def seed(r):
            for n in range(12):
                d = r.create_draft(30, 'technical')
                r.edit_draft(d, 30, description=f'Поле {n}')
                r._run('INSERT INTO draft_details VALUES (?,?,?,?)', (d, 'Этап', 'Ошибка', 'Пробовали'))
                r.confirm_draft(d, 30, notifications={})
        self.tx(seed)
        self.op('Технические')
        self.assertIn('Далее', str(self.screen(20)))
        self.op('Далее')
        self.op('№11 · принята')
        self.assertIn('Поле 10', self.op_texts())
        self.assertIn('Пробовали: Пробовали', self.op_texts())
        self.assertIn('Источник: прямой чат бота', self.op_texts())
        self.assertIn('Создана:', self.op_texts())
        self.op('Меню Оператора')
        self.op('Поиск по номеру')
        self.send('999999', user=20)
        self.assertIn('не найдена', self.screen(20)['text'])
        self.send('12', user=20)
        self.assertIn('№12', self.screen(20)['text'])

    def test_turn_on_preview_stale_callback_and_manual_off_persist(self):
        self.send('/start', user=20)
        self.op('Отсутствие и переписка')
        self.op('Включить сейчас')
        preview = self.screen(20)
        self.assertIn('без даты окончания', preview['text'])
        self.assertFalse(self.tx(lambda r: r.absence())[0])
        self.op('Подтвердить включение')
        self.assertTrue(self.tx(lambda r: r.absence())[0])
        self.op('Выключить')
        self.restart()
        self.op('Подтвердить включение', message=preview)
        self.assertFalse(self.tx(lambda r: r.absence())[0])

    def test_stale_operator_button_acknowledged_without_repeating_action(self):
        self.send('/start',user=20);old=self.screen(20)
        self.op('Состояние сервиса');before=len(self.api.calls)
        self.op('Отсутствие и переписка',message=old)
        calls=self.api.calls[before:]
        self.assertEqual(len(calls),1);self.assertEqual(calls[0][0],'answerCallbackQuery')
        self.assertIn('устарела',calls[0][1]['text'])
        self.assertFalse(self.tx(lambda r:r.absence())[0])

    def test_schedule_wizard_explicit_zone_dates_and_manual_off_overrides_restart(self):
        self.send('/start', user=20)
        self.op('Отсутствие и переписка')
        self.op('Задать расписание')
        self.assertIn('Пояс заранее не выбран', self.screen(20)['text'])
        self.op('UTC')
        self.send('01.01.1970 00:10', user=20)
        self.send('01.01.1970 01:00', user=20)
        self.send('нет', user=20)
        self.assertFalse(self.tx(lambda r: r.absence())[0])
        self.op('Сохранить расписание')
        self.assertTrue(self.tx(lambda r: r.absence())[0])
        self.op('Выключить')
        self.restart()
        self.now += 10
        self.assertFalse(self.tx(lambda r: r.absence())[0])
        self.assertEqual(self.tx(lambda r: r._one('SELECT mode FROM runtime_control'))['mode'], 'off')

    def test_schedule_rejects_bad_zone_reverse_dates_dst_and_naive_iso(self):
        self.send('/start', user=20)
        self.op('Отсутствие и переписка')
        self.op('Задать расписание')
        self.op('Другой пояс')
        self.send('Invalid/Zone', user=20)
        self.assertIn('Не удалось', self.screen(20)['text'])
        self.send('UTC', user=20)
        self.send('1970-01-01T00:10:00', user=20)
        self.assertIn('Не удалось', self.screen(20)['text'])
        self.send('1970-01-01T00:10:00+00:00', user=20)
        self.send('01.01.1970 00:09', user=20)
        self.assertIn('Не удалось', self.screen(20)['text'])
        for value in ['08.03.2026 02:30', '01.11.2026 01:30']:
            with self.assertRaises(ValueError):
                parse_instant(value, 'America/Los_Angeles')
        self.assertIsInstance(parse_instant('2026-11-01T01:30:00-07:00', 'America/Los_Angeles'), int)

    def test_schedule_explicit_response_used_in_greeting_and_no_old_promise_after_off(self):
        self.send('/start', user=20)
        self.op('Отсутствие и переписка')
        self.op('Задать расписание')
        self.op('UTC')
        for value in ['01.01.1970 00:10', '01.01.1970 01:00', '01.01.1970 02:00']:
            self.send(value, user=20)
        self.op('Сохранить расписание')
        self.send('/start')
        self.assertEqual(self.screen()['text'], 'Выберите ниже пункт по вашему вопросу')
        self.click('Связаться с Оператором')
        self.send('Сохранить после выключения')
        self.enable(False)
        self.click('Отправить')
        recent = '\n'.join(m.get('text', '') for m in self.api.messages[-3:])
        self.assertNotIn('после возвращения', recent)
        self.assertNotIn('01.01.1970 02:00 (UTC)', recent)

    def test_manual_pause_resume_and_automatic_pause_period_semantics(self):
        # A real outgoing Operator message outside absence cannot freeze the next period.
        self.send('', business=True, **{'from': {'id': 20}})
        self.enable()
        before = len(self.api.messages)
        self.send('Проверка', business=True)
        self.assertGreater(len(self.api.messages), before)
        self.send('', business=True, **{'from': {'id': 20}})
        self.assertTrue(self.tx(lambda r: r.is_business_paused(CONNECTION['id'], 30)))
        self.restart()
        self.assertTrue(self.tx(lambda r: r.is_business_paused(CONNECTION['id'], 30)))
        self.enable(False)
        self.enable(True)
        self.assertFalse(self.tx(lambda r: r.is_business_paused(CONNECTION['id'], 30)))
        self.send('/start', user=20)
        self.op('Отсутствие и переписка')
        self.op('Пауза чата')
        self.enable(False)
        self.enable(True)
        self.restart()
        self.assertTrue(self.tx(lambda r: r.is_business_paused(CONNECTION['id'], 30)))
        before = len(self.api.messages)
        self.send('Молчать', business=True)
        self.assertEqual(len(self.api.messages), before)
        self.send('/menu', user=20)
        self.op('Отсутствие и переписка')
        self.op('Возобновить чат')
        self.assertFalse(self.tx(lambda r: r.is_business_paused(CONNECTION['id'], 30)))
        self.send('Отвечать', business=True)
        self.assertTrue(self.api.messages[-1].get('business_connection_id'))

    def test_old_pending_anna_message_before_period_and_old_queued_response(self):
        self.enable()
        self.send('В очередь', business=True, drain=False)
        self.enable(False)
        self.now += 10
        self.enable(True)
        self.app.drain()
        self.assertFalse(any(m.get('business_connection_id') for m in self.api.messages))
        self.send('', business=True, **{'from': {'id': 20}, 'date': self.now - 100})
        self.assertFalse(self.tx(lambda r: r.is_business_paused(CONNECTION['id'], 30)))

    def test_uncertain_manual_retry_audited_once_and_never_marked_delivered_without_id(self):
        self.anna()
        self.open()
        self.op('Взять в работу', drain=False)
        self.api.error = TelegramError()
        self.app.drain()
        self.api.error = None
        rows = self.tx(lambda r: r.outbox_for_ticket(1))
        uncertain = next(o for o in rows if o['state'] == 'uncertain' and o['recipient_id'] == 30)
        self.assertIsNone(uncertain['telegram_message_id'])
        self.restart()
        self.app.drain()
        self.assertEqual(self.tx(lambda r: r._one('SELECT state FROM outbox WHERE outbox_id=?', (uncertain['outbox_id'],)))['state'], 'uncertain')
        self.open()
        self.op('Доставка заявки')
        title = next(b['text'] for row in self.screen(20)['reply_markup']['inline_keyboard'] for b in row
                     if f"Сообщение {uncertain['outbox_id']} (уведомление)" in b['text'])
        self.op(title)
        preview = self.screen(20)
        self.assertIn('получатель ID 30', preview['text'])
        self.assertIn('может создать копию', preview['text'])
        self.op('Подтвердить повтор с риском копии')
        self.op('Подтвердить повтор с риском копии', message=preview)
        retried = self.tx(lambda r: r._one('SELECT * FROM outbox WHERE outbox_id=?', (uncertain['outbox_id'],)))
        self.assertEqual(retried['state'], 'delivered')
        self.assertGreater(retried['telegram_message_id'], 0)
        audits = self.tx(lambda r: r._all("SELECT * FROM operator_audit WHERE action='manual_retry_possible_duplicate'"))
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]['ticket_id'], 1)
        self.assertEqual(json.loads(audits[0]['previous_state'])['state'], 'uncertain')

    def test_attachment_error_and_manual_retry_keeps_ticket_and_needs_confirmation(self):
        self.anna()
        self.tx(lambda r: r._run("INSERT INTO attachments(draft_id,ticket_id,media_type,file_id,created_at) VALUES (1,1,'document','MISSING',?)", (self.now,)))
        self.open()
        self.op('Вложения')
        original = self.api.call
        def missing(method, **p):
            if method == 'sendDocument':
                raise TelegramError(400, rejected=True)
            return original(method, **p)
        self.api.call = missing
        self.op('Файл 1 · документ · исходный')
        failed = self.tx(lambda r: r._one("SELECT * FROM outgoing_intents WHERE method='sendDocument'"))
        self.assertEqual(failed['state'], 'failed')
        self.assertEqual(failed['ticket_id'], 1)
        self.api.call = original
        self.open()
        self.op('Доставка заявки')
        title = next(b['text'] for row in self.screen(20)['reply_markup']['inline_keyboard'] for b in row
                     if f"Сообщение {failed['intent_id']} (ответ бота)" in b['text'])
        self.op(title)
        self.assertIn('Вложение:', self.screen(20)['text'])
        self.op('Подтвердить повтор с риском копии')
        row = self.tx(lambda r: r._one('SELECT * FROM outgoing_intents WHERE intent_id=?', (failed['intent_id'],)))
        self.assertEqual(row['state'], 'delivered')
        self.assertTrue(any(m == 'sendDocument' and p['document'] == 'MISSING' for m, p in self.api.calls))

    def test_403_is_safe_rejection_and_block_only_from_direct_event(self):
        self.anna()
        self.open()
        self.op('Взять в работу', drain=False)
        self.api.error = TelegramError(403, rejected=True)
        self.app.drain()
        self.api.error = None
        row = next(o for o in self.tx(lambda r: r.outbox_for_ticket(1)) if o['state'] == 'failed')
        self.assertEqual(row['error_kind'], 'permanent_rejection')
        self.open()
        self.assertIn('блокировка пользователем не подтверждена', self.op_texts())
        self.assertNotIn('Блокировка бота подтверждена событием', self.op_texts())
        self.update += 1
        self.app.process({'update_id': self.update, 'my_chat_member': {'chat': {'id': 30, 'type': 'private'},
                         'new_chat_member': {'status': 'kicked'}}})
        self.open()
        self.assertIn('Блокировка бота подтверждена событием', self.op_texts())

    def test_429_respects_delay_and_operator_delivery_list_hides_read_jobs(self):
        self.registration()
        self.open()
        self.op('Проверить и начать')
        self.open()
        self.op('Доставка заявки')
        buttons = [b for row in self.screen(20)['reply_markup']['inline_keyboard'] for b in row if b['text'] != 'Меню Оператора']
        for b in buttons:
            if 'callback_data' in b and b['text'] != 'Далее':
                token = b['callback_data']
                from tg_assistant.runtime_store import digest
                args = self.tx(lambda r: json.loads(r._one('SELECT arguments FROM client_buttons WHERE token_hash=?', (digest(token),))['arguments']))
                if args['source'] == 'intent':
                    method = self.tx(lambda r: r._one('SELECT method FROM outgoing_intents WHERE intent_id=?', (args['id'],)))['method']
                    self.assertIn(method, {'sendMessage', 'sendPhoto', 'sendDocument'})
        self.open()
        self.op('Аккаунт создан')
        self.op('Подтверждаю: аккаунт создан вручную', drain=False)
        self.api.error = TelegramError(429, 20, rejected=True)
        self.app.drain()
        self.api.error = None
        retry = next(o for o in self.tx(lambda r: r.outbox_for_ticket(1)) if o['state'] == 'retry')
        self.assertGreaterEqual(retry['available_at'], self.now + 20)
        before = len(self.api.calls)
        self.app.drain()
        self.assertEqual(len(self.api.calls), before)
        self.now += 20
        self.app.drain()
        self.assertEqual(self.tx(lambda r: r._one('SELECT state FROM outbox WHERE outbox_id=?', (retry['outbox_id'],)))['state'], 'delivered')

    def test_version_three_upgrade_preserves_buttons_ticket_events_jobs_and_offset(self):
        self.storage.close()
        self.path.unlink()
        migrations = _migrations()[:3]
        with patch('tg_assistant.storage._migrations', return_value=migrations):
            with Storage(self.path, initialize=True, clock=lambda: self.now) as old:
                def seed(repo):
                    r = ClientRepository(repo)
                    r.ensure_user(30, direct_started=True)
                    d = r.create_draft(30, 'anna')
                    r.edit_draft(d, 30, description='Сохранить')
                    r.confirm_draft(d, 30, notifications={30: 'client_receipt'})
                    # v3 fixtures intentionally use v3 SQL, not the upgraded writer.
                    r._run("INSERT INTO client_sessions(user_id,revision) VALUES (30,1)")
                    r._run("INSERT INTO outgoing_intents(intent_key,user_id,method,payload,available_at,state,telegram_message_id) VALUES ('old',30,'sendMessage','{}',1000,'delivered',123)")
                    from tg_assistant.runtime_store import digest
                    r._run('INSERT INTO client_buttons VALUES (?,?,?,?,?,?,?,NULL)', (digest('OLD_BUTTON'), 30, 1, 1, 'ticket', '{"ticket":1}', 9999))
                old.process_update(50, seed)
                before = [tuple(row) for row in old._db.execute('SELECT * FROM schema_migrations')]
        self.storage = Storage(self.path, initialize=True, clock=lambda: self.now)
        self.api.storage = self.storage
        self.app = Application(self.storage, self.api, self.s, ME)
        self.update = 51
        self.assertEqual(self.storage.next_offset, 51)
        self.assertEqual(self.storage.check()['schema_version'], 8)
        self.assertEqual([tuple(row) for row in self.storage._db.execute('SELECT * FROM schema_migrations')][:3], before)
        message = {'message_id': 123, 'from': {'id': 10}, 'chat': {'id': 30, 'type': 'private'}}
        self.app.process({'update_id': 51, 'callback_query': {'id': 'old-q', 'from': {'id': 30}, 'message': message, 'data': 'OLD_BUTTON'}})
        self.app.drain()
        self.assertIn('№1', self.screen()['text'])
        self.assertEqual(len(self.tx(lambda r: r.ticket_events(1))), 1)
        self.assertEqual(self.tx(lambda r: r.outbox_for_ticket(1))[0]['state'], 'delivered')

    def test_membership_result_status_outbox_and_finish_roll_back_together(self):
        self.registration()
        self.open()
        self.op('Проверить и начать', drain=False)
        original = ClientRepository.audit
        def fail_after_domain(r, *args, **kw):
            original(r, *args, **kw)
            raise RuntimeError('synthetic transaction interruption')
        with patch.object(ClientRepository, 'audit', fail_after_domain):
            with self.assertRaises(RuntimeError):
                self.app.drain()
        self.assertEqual(self.status(), 'waiting_membership')
        self.assertIsNone(self.tx(lambda r: r.membership(30, self.s.private_chat_id)))
        self.assertEqual(len(self.tx(lambda r: r.ticket_events(1))), 1)
        self.assertEqual(len(self.tx(lambda r: r.outbox_for_ticket(1))), 0)
        self.now += 601
        self.restart()
        self.app.drain()
        self.assertEqual(self.status(), 'in_progress')
        self.assertEqual(len([e for e in self.tx(lambda r: r.ticket_events(1)) if e['status'] == 'in_progress']), 1)

    def test_operator_update_status_event_outbox_buttons_and_offset_atomic(self):
        self.anna()
        self.open()
        self.update += 1
        update = {'update_id': self.update, 'callback_query': self.query('Взять в работу', user=20)}
        offset = self.storage.next_offset
        with patch.object(ClientRepository, 'audit', side_effect=RuntimeError('synthetic')):
            with self.assertRaises(RuntimeError):
                self.app.process(update)
        self.assertEqual(self.storage.next_offset, offset)
        self.assertEqual(self.status(), 'accepted')
        self.assertEqual(len(self.tx(lambda r: r.ticket_events(1))), 1)
        self.assertTrue(self.app.process(update).processed)
        self.app.drain()
        self.assertEqual(self.status(), 'in_progress')
        self.assertFalse(self.app.process(update).processed)
        self.assertEqual(len(self.tx(lambda r: r.ticket_events(1))), 2)

    def test_operator_file_deferred_and_outbox_actor_rechecked_after_reconfiguration(self):
        self.anna()
        self.tx(lambda r: r._run("INSERT INTO attachments(draft_id,ticket_id,media_type,file_id,created_at) VALUES (1,1,'document','PRIVATE_FILE',?)", (self.now,)))
        self.open()
        self.op('Вложения')
        self.op('Файл 1 · документ · исходный', drain=False)
        self.tx(lambda r: (r.change_status(1, 'in_progress', actor_id=20, event_key='operator-new', notifications={30: 'client_status'}),
                           r._run("UPDATE outbox SET operator_id=20 WHERE event_id=(SELECT event_id FROM ticket_events WHERE event_key='operator-new')")))
        changed = replace(self.s, anna_telegram_id=21)
        self.app = Application(self.storage, self.api, changed, ME)
        before = len(self.api.calls)
        self.app.drain()
        self.assertEqual(self.api.calls[before:], [])
        self.assertEqual(self.tx(lambda r: r._one("SELECT state FROM outgoing_intents WHERE method='sendDocument'"))['state'], 'failed')
        self.assertEqual(self.tx(lambda r: r.outbox_for_ticket(1))[-1]['state'], 'failed')

    def test_anna_update_cannot_deliver_to_a_client_after_role_reassignment(self):
        self.anna()
        self.send('/start', user=20)
        self.tx(lambda r: r.change_status(1, 'in_progress', actor_id=20, event_key='old-role', notifications={20: 'anna_update'}))
        self.app = Application(self.storage, self.api, replace(self.s, anna_telegram_id=21, test_client_id=20), ME)
        before = len(self.api.calls)
        self.app.drain()
        self.assertEqual(self.api.calls[before:], [])
        self.assertEqual(self.tx(lambda r: r.outbox_for_ticket(1))[-1]['state'], 'failed')

    def test_callback_from_bot_or_wrong_chat_and_username_is_not_authority(self):
        self.anna()
        self.open()
        msg = self.screen(20)
        for sender, chat in [({'id': 30, 'username': 'Operator'}, {'id': 30, 'type': 'private'}),
                             ({'id': 20, 'is_bot': True}, {'id': 20, 'type': 'private'}),
                             ({'id': 20}, {'id': 20, 'type': 'group'}),
                             ({'id': 20}, {'id': 30, 'type': 'private'})]:
            q = self.query('Взять в работу', user=20)
            q['from'] = sender
            q['message'] = {**msg, 'chat': chat}
            self.update += 1
            self.app.process({'update_id': self.update, 'callback_query': q})
        self.app.drain()
        self.assertEqual(self.status(), 'accepted')
        self.op('Взять в работу', message=msg)
        self.assertEqual(self.status(), 'in_progress')

    def test_schedule_display_keeps_chosen_local_time_and_zone(self):
        self.send('/start', user=20)
        self.op('Отсутствие и переписка')
        self.op('Задать расписание')
        self.op('Москва')
        for value in ['01.01.1970 18:00', '02.01.1970 18:00', '03.01.1970 18:00']:
            self.send(value, user=20)
        self.assertIn('01.01.1970 18:00 (Europe/Moscow)', self.screen(20)['text'])
        self.op('Сохранить расписание')
        self.assertIn('02.01.1970 18:00 (Europe/Moscow)', self.screen(20)['text'])
        self.assertIn('03.01.1970 18:00 (Europe/Moscow)', self.screen(20)['text'])

    def test_explicit_off_invalidates_earlier_on_preview_even_when_already_off(self):
        self.send('/start', user=20)
        self.op('Отсутствие и переписка')
        self.op('Включить сейчас')
        preview = self.screen(20)
        self.enable(False)
        self.op('Подтвердить включение', message=preview)
        self.assertFalse(self.tx(lambda r: r.absence())[0])
        self.assertIn('Действие недоступно', self.screen(20)['text'])

    def test_account_confirmation_stale_after_client_contact_change_is_rejected(self):
        self.registration()
        self.open()
        self.op('Проверить и начать')
        self.open()
        self.op('Аккаунт создан')
        confirmation = self.screen(20)
        self.assertIn('synthetic@example.org', confirmation['text'])
        def contacts(r):
            r._run("UPDATE tickets SET email='new-synthetic@example.org' WHERE ticket_id=1")
            r._event(1, 'contacts:synthetic-change', 'client_reply', 'in_progress', 30, 'Контакты обновлены', {})
        self.tx(contacts)
        self.op('Подтверждаю: аккаунт создан вручную', message=confirmation)
        self.assertEqual(self.status(), 'in_progress')
        self.assertIn('Действие недоступно', self.screen(20)['text'])
