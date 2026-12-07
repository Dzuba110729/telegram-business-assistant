"""Customer journeys entirely through Operator's business connection."""
from dataclasses import replace
import unittest

import test_runtime as fixture
from tg_assistant.router import BUSINESS_AWAY_SENT, TECHNICAL_SENT, BUSINESS_REGISTRATION_CONFIRMED, REGISTRATION_LINKS
from test_telegram import CONNECTION, ME


class BusinessDialogTests(unittest.TestCase):
    tx = fixture.RuntimeTests.tx
    send = fixture.RuntimeTests.send
    click = fixture.RuntimeTests.click
    query = fixture.RuntimeTests.query
    restart = fixture.RuntimeTests.restart
    enable = fixture.RuntimeTests.enable

    def setUp(self):
        fixture.RuntimeTests.setUp(self)
        self.s = replace(self.s, start_materials_chat_id=self.s.private_chat_id,
                         start_materials_url='https://t.me/c/12/34')
        self.restart()
        self.enable()

    def screen(self):
        return next(m for m in reversed(self.api.messages) if m.get('business_connection_id') == CONNECTION['id'])

    def say(self, text, **kwargs):
        self.send(text, business=True, **kwargs)

    def labels(self):
        return [b['text'] for row in self.screen().get('reply_markup', {}).get('inline_keyboard', []) for b in row]

    def assert_finished(self, text):
        self.assertEqual(self.screen()['text'], text)
        self.assertEqual(self.labels(), ['Меню'])
        self.assertTrue(all(m.get('business_connection_id') == CONNECTION['id'] for m in self.api.messages))
        self.click('Меню')
        self.click('Назад')
        self.assertFalse(self.labels())

    def test_registration_retries_group_and_resumes_after_restart(self):
        self.say('Привет')
        self.assertIn('помощник оператора', self.api.messages[0]['text'])
        self.assertEqual(self.labels(), ['Стать партнёром', 'Запуск трафика', 'Тех проблема', 'Связаться с Оператором'])
        self.click('Стать партнёром')
        self.say('test@example.org')
        self.restart()
        self.say('Мой ник')
        self.click('Отправить')
        self.api.member = {'status': 'left'}
        before = len(self.api.messages)
        self.click('Я подписался')
        self.assertEqual([m['text'] for m in self.api.messages[before:]], [
            'Пока не удалось подтвердить вступление в закрытый чат. Вступите в него и нажмите «Я подписался» ещё раз.\n\n' + REGISTRATION_LINKS])
        self.assertEqual(self.tx(lambda r:r.list_tickets())[0]['status'], 'waiting_membership')
        self.assertNotIn(BUSINESS_REGISTRATION_CONFIRMED, [m['text'] for m in self.api.messages])
        before = len(self.api.messages)
        self.api.member = {'status': 'member'}
        self.click('Я подписался')
        self.assertEqual([m['text'] for m in self.api.messages[before:]], [BUSINESS_REGISTRATION_CONFIRMED])
        self.assert_finished(BUSINESS_REGISTRATION_CONFIRMED)
        self.assertEqual(self.tx(lambda r:r.list_tickets())[0]['status'], 'ready_registration')
        self.assertIsNone(self.tx(lambda r:r._one('SELECT direct_chat_id FROM users WHERE user_id=30'))['direct_chat_id'])

    def test_traffic_and_attachment_without_preview(self):
        self.say('Привет')
        self.click('Запуск трафика')
        self.assertIn('Смотреть', self.labels())
        self.click('Нет ответа')
        self.say('', photo=[{'file_id':'test-photo'}])
        self.say('Тестовый вопрос')
        self.assert_finished(BUSINESS_AWAY_SENT)
        self.assertEqual(self.tx(lambda r:r.ticket_attachments(1, 30))[0]['file_id'], 'test-photo')

    def test_technical_and_clarification_are_visible_in_the_chat(self):
        self.say('Привет')
        self.click('Тех проблема')
        self.click('Другой вопрос')
        self.click('Назад')
        self.click('Другой вопрос')
        self.say('Не загружается отчёт')
        self.click('Отправить технический вопрос')
        self.assert_finished(TECHNICAL_SENT)

    def test_anna_and_duplicate_submit(self):
        self.say('Привет')
        self.click('Связаться с Оператором')
        self.say('Вопрос про мой заказ')
        preview = self.screen()
        self.click('Отправить')
        self.click('Отправить', message=preview)
        self.assert_finished(BUSINESS_AWAY_SENT)
        self.assertEqual(len(self.tx(lambda r:r.list_tickets())), 1)

    def test_cross_chat_buttons_drafts_pause_and_absence(self):
        self.say('Регистрация')
        self.say('test@example.org любое имя')
        business = self.screen()
        self.send('/start')
        direct = self.api.messages[-1]
        self.click('Стать партнёром', message=direct)
        self.assertNotIn('test@example.org', self.api.messages[-1]['text'])
        forged = dict(business)
        forged.pop('business_connection_id')
        forged['from'] = ME
        self.click('Отправить', message=forged)
        self.assertFalse(self.tx(lambda r:r.list_tickets()))
        self.tx(lambda r:r.pause_business(CONNECTION['id'],30,paused=True))
        self.click('Отправить', message=business)
        self.enable(False)
        self.say('еще вопрос')
        self.assertFalse(self.tx(lambda r:r.list_tickets()))

    def test_greeting_choice_still_works_after_a_first_message_with_a_topic(self):
        self.say('Хочу зарегистрироваться')
        greeting = self.api.messages[0]
        self.assertIn('email', self.screen()['text'])
        self.click('Тех проблема', message=greeting)
        self.assertIn('Другой вопрос', self.labels())

    def test_unknown_membership_sends_only_retry_without_success(self):
        self.say('Хочу зарегистрироваться')
        self.say('test@example.org Ник')
        self.click('Отправить')
        self.api.member = {}
        before = len(self.api.messages)
        self.click('Я подписался')
        messages = self.api.messages[before:]
        self.assertEqual(len(messages), 1)
        self.assertIn('проверка вступления в закрытый чат недоступна', messages[0]['text'])
        self.assertEqual(self.tx(lambda r:r.list_tickets())[0]['status'], 'waiting_membership')

    def test_revoked_callback_rights_prevent_submission(self):
        self.say('Связаться с Оператором')
        self.say('Вопрос по заказу')
        self.api.connection = {**CONNECTION, 'rights': {'can_reply': False}}
        self.click('Отправить')
        self.assertFalse(self.tx(lambda r:r.list_tickets()))

    def test_no_private_material_after_access_lost_or_outside_business(self):
        self.say('Запуск трафика', drain=False)
        self.assertTrue(self.app._intent())  # Intro
        self.assertTrue(self.app._intent())  # Material access read
        self.api.member = {'status':'left'}
        self.app.drain()
        self.assertNotIn('Смотреть', self.labels())
        self.click('Нет ответа')
        self.say('Отправка без ссылки')
        self.assert_finished(BUSINESS_AWAY_SENT)
