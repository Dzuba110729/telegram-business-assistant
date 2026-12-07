"""Natural FAQ and human public review; no live configuration or Telegram."""
from dataclasses import replace
import json
import unittest
from unittest.mock import patch

import test_faq as faq_tests
import test_runtime as client
from tg_assistant.faq import Catalog
from tg_assistant.runtime import Application
from tg_assistant.storage import StateError
from tg_assistant.telegram_api import TelegramError
from test_telegram import ME, CONNECTION


class NaturalFAQTests(unittest.TestCase):
    setUp = client.RuntimeTests.setUp
    tx = client.RuntimeTests.tx
    enable = client.RuntimeTests.enable
    send = client.RuntimeTests.send
    click = client.RuntimeTests.click
    begin = client.RuntimeTests.begin
    restart = client.RuntimeTests.restart
    screen = faq_tests.FAQTests.screen
    query = faq_tests.FAQTests.query
    op = faq_tests.FAQTests.op
    install = faq_tests.FAQTests.install
    approve = faq_tests.FAQTests.approve
    access = faq_tests.FAQTests.access
    private = faq_tests.FAQTests.private
    client_texts = faq_tests.FAQTests.client_texts

    def bundled(self):
        self.install(*Catalog.bundled().cards)
        for c in self.catalog.cards:
            if c.access == 'public':
                self.approve(c.card_id)

    def open_audience(self):
        self.s = replace(self.s, direct_audience='open', direct_client_ids=(),
                         business_audience='selected', business_client_ids=(),
                         test_business_connection_id='stale-pilot-pin')
        self.app = Application(self.storage, self.api, self.s, ME)

    def review(self, *, drain=True):
        self.send('/start', user=20)
        self.op('Материалы FAQ')
        self.op('Просмотреть публичный FAQ целиком', drain=drain)

    def test_free_question_answers_without_menu_or_form_and_can_follow_with_next(self):
        self.bundled(); self.enable(); self.send('/start')
        self.send('Где взять API ключ?')
        self.assertIn(self.catalog.by_id['api-key'].answer, self.screen()['text'])
        self.send('Как создать заявку в поддержку?')
        self.assertIn(self.catalog.by_id['support'].answer, self.screen()['text'])
        self.assertNotIn('Введите вопрос', self.screen()['text'])
        self.assertNotIn('Проверьте данные', self.screen()['text'])
        self.assertFalse(self.tx(lambda r: r.list_tickets()))
        self.assertEqual(len(self.tx(lambda r: r._all('SELECT * FROM drafts'))), 1)
        self.assertIsNone(self.tx(lambda r: r.get_draft(1, 30))['description'])
        self.click('Да')
        self.assertFalse(self.tx(lambda r: r.list_tickets()))
        self.assertFalse(self.app.router.pending_questions)

    def test_unknown_known_unknown_consent_submits_only_last_question(self):
        self.bundled(); self.enable(); self.send('/start')
        self.send('Какие страны принимаете?')
        self.assertIn('Не нашёл готового ответа', self.screen()['text'])
        self.send('Где взять ключ для API?')
        self.assertIn(self.catalog.by_id['api-key'].answer, self.screen()['text'])
        self.send('Когда выплата?')
        self.assertIn('Передать вопрос Оператору', self.screen()['text'])
        self.assertFalse(self.tx(lambda r: r.list_tickets()))
        self.assertIsNone(self.tx(lambda r: r.get_draft(1, 30))['description'])
        self.click('Да, посмотреть перед отправкой')
        self.assertIn('Когда выплата?', self.screen()['text'])
        self.click('Отправить')
        self.assertEqual(self.tx(lambda r: r.get_ticket(1, 30))['description'], 'Когда выплата?')
        self.assertEqual(self.tx(lambda r: r.get_ticket(1, 30))['kind'], 'anna')

    def test_no_human_approval_no_natural_answer_and_no_persisted_question(self):
        self.install(*Catalog.bundled().cards); self.enable()
        self.send('Где взять ключ для API?')
        self.assertNotIn(self.catalog.by_id['api-key'].answer, self.client_texts())
        self.assertFalse(self.tx(lambda r: r.list_tickets()))
        self.assertIsNone(self.tx(lambda r: r.get_draft(1, 30))['description'])
        persisted = json.dumps(self.tx(lambda r: r._all('SELECT payload FROM outgoing_intents WHERE user_id=30')), ensure_ascii=False)
        self.assertNotIn('Где взять ключ для API', persisted)

    def test_registration_and_technical_drafts_keep_input_priority(self):
        self.bundled(); self.begin('Стать партнёром')
        self.send('Где взять ключ для API?')
        self.assertIn('формат email', self.screen()['text'])
        self.assertNotIn(self.catalog.by_id['api-key'].answer, self.client_texts())
        self.send('/cancel'); self.click('Тех проблема'); self.click('Другой вопрос')
        self.send('Где взять ключ для API?')
        self.assertIn('Где взять ключ для API?', self.screen()['text'])
        self.assertNotIn(self.catalog.by_id['api-key'].answer, self.client_texts())
        self.assertEqual(self.tx(lambda r: r.get_draft(2, 30))['description'], 'Где взять ключ для API?')

    def test_reply_to_anna_has_priority_over_faq(self):
        self.bundled(); self.begin('Связаться с Оператором'); self.send('Синтетический вопрос'); self.click('Отправить')
        self.tx(lambda r: r.change_status(1, 'in_progress', actor_id=20, event_key='take', notifications={}))
        self.tx(lambda r: r.change_status(1, 'needs_data', actor_id=20, detail='Уточните вопрос', event_key='ask', notifications={30:'client_status'}))
        self.app.drain()
        self.send('Где взять ключ для API?')
        self.assertIn('Уточнение к заявке', self.screen()['text'])
        self.assertNotIn(self.catalog.by_id['api-key'].answer, self.client_texts())
        self.assertEqual(self.tx(lambda r: r.ticket_events(1))[-1]['detail'], 'Где взять ключ для API?')

    def test_off_does_not_start_intake_but_started_free_question_can_finish(self):
        self.bundled(); self.send('Где взять ключ для API?')
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM drafts')))
        self.assertNotIn(self.catalog.by_id['api-key'].answer, self.client_texts())
        self.enable(); self.send('Неизвестный вопрос'); self.enable(False)
        self.send('Новый текст начатого вопроса')
        self.click('Да, посмотреть перед отправкой'); self.click('Отправить')
        self.assertEqual(self.tx(lambda r: r.get_ticket(1, 30))['description'], 'Новый текст начатого вопроса')

    def test_restart_loses_unsaved_question_and_accepts_new_plain_question(self):
        self.bundled(); self.enable(); self.send('Неизвестный вопрос')
        old = self.screen()
        self.restart(); self.bundled()
        self.click('Да, посмотреть перед отправкой', message=old)
        self.assertIn('Напишите вопрос', self.screen()['text'])
        self.send('Где взять ключ для API?')
        self.assertIn(self.catalog.by_id['api-key'].answer, self.screen()['text'])
        self.assertFalse(self.tx(lambda r: r.list_tickets()))

    def test_media_question_and_followup_media_do_not_repeat_old_faq(self):
        self.bundled(); self.enable(); self.send(document={'file_id': 'SYNTHETIC_DOC'})
        self.assertIn('Напишите вопрос', self.screen()['text'])
        self.send('Где взять ключ для API?')
        self.assertIn(self.catalog.by_id['api-key'].answer, self.screen()['text'])
        self.send(photo=[{'file_id': 'SYNTHETIC_PHOTO'}])
        self.assertIn('Напишите вопрос к нему', self.screen()['text'])
        self.assertNotIn(self.catalog.by_id['api-key'].answer, self.screen()['text'])
        self.send('На снимке другая неизвестная ошибка')
        self.click('Да, посмотреть перед отправкой'); self.click('Отправить')
        self.assertEqual([a['file_id'] for a in self.tx(lambda r: r.ticket_attachments(1))], ['SYNTHETIC_DOC', 'SYNTHETIC_PHOTO'])

    def test_open_direct_multiple_clients_pending_questions_are_isolated(self):
        self.open_audience(); self.bundled(); self.enable()
        self.send('Первый неизвестный вопрос', user=31)
        first = self.screen(31)
        self.send('Другой неизвестный вопрос', user=32)
        self.click('Да, посмотреть перед отправкой', message=first, user=32)
        self.assertIsNone(self.tx(lambda r: r.get_draft(1, 31))['description'])
        self.click('Да, посмотреть перед отправкой', message=first, user=31)
        self.assertEqual(self.tx(lambda r: r.get_draft(1, 31))['description'], 'Первый неизвестный вопрос')
        self.assertIsNone(self.tx(lambda r: r.get_draft(2, 32))['description'])
        self.send('Где взять ключ для API?', user=32)
        self.assertIn(self.catalog.by_id['api-key'].answer, self.screen(32)['text'])
        self.assertFalse(self.tx(lambda r: r.list_tickets()))

    def test_selected_business_answers_before_handoff_for_actual_peer_not_stale_pin(self):
        self.open_audience(); self.bundled(); self.enable()
        self.send('Где взять ключ для API?',user=31,business=True)
        from tg_assistant.router import BUSINESS_GREETING
        self.assertEqual(self.api.messages[-2]['text'],BUSINESS_GREETING)
        self.assertIn(self.catalog.by_id['api-key'].answer,self.api.messages[-1]['text'])
        self.send('Где взять ключ для API?',user=31,business=True)
        self.assertIn(self.catalog.by_id['api-key'].answer,self.api.messages[-1]['text'])
        self.assertEqual(self.api.messages[-1]['business_connection_id'],CONNECTION['id'])
        self.assertFalse(self.tx(lambda r:r.list_tickets()))
        self.assertFalse(self.tx(lambda r:r._all('SELECT * FROM handoffs')))

    def test_private_natural_question_has_no_text_or_title_without_access(self):
        self.private(); self.enable(); self.send('Где профиль')
        self.assertNotIn('СЕКРЕТНАЯ', self.client_texts()); self.assertNotIn('ЗАКРЫТЫЙ', self.client_texts())
        self.access(); self.send('Где профиль', drain=False)
        self.api.member = {'status': 'left'}
        self.app.drain()
        self.assertNotIn('ЗАКРЫТЫЙ', self.client_texts())

    def test_conversational_aliases_and_mixed_unknown_domain_regressions(self):
        c = Catalog.bundled()
        positive = {
            'Подскажите, как мне зарегистрироваться у вас?': 'registration',
            'Хочу стать партнёром компании': 'registration',
            'Как стать вашим партнером?': 'registration',
            'Где мой личный профиль?': 'profile',
            'Где взять ключ для API?': 'api-key',
            'Обязательно ли подписываться на канал?': 'channel',
            'Дайте ссылку на ваш канал': 'channel',
            'Не нахожу личный профиль': 'profile',
            'У меня пишет access denied, что делать?': 'api-access',
            'API возвращает ошибку key': 'api-key-error',
            'Как создать заявку в поддержку?': 'support',
            'Привет! Подскажите пожалуйста где можно взять свой апи ключ?': 'api-key',
        }
        for question, ident in positive.items():
            with self.subTest(question=question):
                self.assertEqual([a.card_id for a in c.select(question, c.cards)], [ident])
        for question in ['Где взять токен бота?', 'Где взять API ключ и когда выплаты?',
                         'Где API ключ и выплаты', 'Где профиль и как создать тикет?',
                         'Сколько стоит регистрация?', 'Какие страны принимаете?', 'Когда выплата?',
                         'У меня не работает трафик', 'Токен работает', 'Нет профиля',
                         'Где ключ OpenAI API?', 'Как создать токен в BotFather?', 'Какой ник обязателен?', 'Не работает API токен', 'Почему у меня не работает API ключ?']:
            with self.subTest(question=question):
                self.assertEqual(c.select(question, c.cards), ())

    def test_batch_review_shows_all_public_texts_and_sources_then_one_real_actor_decision(self):
        one, two = faq_tests.card('one'), faq_tests.card('two', answer='Второй точный ответ')
        secret = faq_tests.card('secret', title='PRIVATE TITLE', access='START_MATERIALS_CHAT_ID')
        self.install(one, two, secret)
        self.review()
        state = self.tx(lambda r: r.operator_state(20))
        self.assertEqual([x['card'] for x in state['snapshot']], ['one', 'two'])
        for page, c in zip(state['pages'], [one, two]):
            job = self.tx(lambda r: r._one('SELECT * FROM outgoing_intents WHERE intent_id=?', (page['intent'],)))
            text = json.loads(job['payload'])['text']
            for value in [c.answer, c.source, c.checked_on, c.title, *c.questions]:
                self.assertIn(value, text)
            self.assertNotIn(c.revision, text)
            self.assertNotIn('Доступ: public', text)
            self.assertNotIn('PRIVATE TITLE', text)
            self.assertEqual(job['state'], 'delivered')
        before = self.screen(20)
        update = self.op('Утвердить 2 публичных ответов')
        self.assertEqual([c.card_id for c in self.tx(lambda r: self.catalog.available(r, 30, self.s))], ['one', 'two'])
        self.assertEqual(len(self.tx(lambda r: r._all('SELECT * FROM faq_audit'))), 2)
        self.app.process(update); self.op('Утвердить 2 публичных ответов', message=before)
        self.assertEqual(len(self.tx(lambda r: r._all('SELECT * FROM faq_audit'))), 2)

    def test_review_cannot_be_approved_by_client_or_wrong_message(self):
        self.install(faq_tests.card('one'), faq_tests.card('two')); self.review()
        before = self.screen(20)
        self.click('Утвердить 2 публичных ответов', message=before, user=30)
        wrong = {**before, 'message_id': before['message_id'] + 1000}
        self.op('Утвердить 2 публичных ответов', message=wrong)
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM faq_audit')))

    def test_review_requires_delivery_of_every_page_not_just_confirmation(self):
        self.install(faq_tests.card('one'), faq_tests.card('two'))
        original = self.api.call
        def fail_page(method, **params):
            if method == 'sendMessage' and params.get('text', '').startswith('Публичный FAQ · 1/'):
                raise TelegramError(403, rejected=True)
            return original(method, **params)
        self.api.call = fail_page
        self.review()
        self.op('Утвердить 2 публичных ответов')
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM faq_audit')))
        self.assertFalse(self.tx(lambda r: self.catalog.available(r, 30, self.s)))

    def test_uncertain_or_retry_review_page_cannot_publish(self):
        self.install(faq_tests.card('one')); self.review()
        state = self.tx(lambda r: r.operator_state(20))
        self.tx(lambda r: r._run("UPDATE outgoing_intents SET state='uncertain',telegram_message_id=NULL WHERE intent_id=?", (state['pages'][0]['intent'],)))
        self.op('Утвердить 1 публичных ответов')
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM faq_audit')))

    def test_review_rejects_changed_revision_atomically(self):
        a, b = faq_tests.card('one'), faq_tests.card('two')
        self.install(a, b); self.review()
        self.install(a, replace(b, answer='После просмотра изменено'))
        self.op('Утвердить 2 публичных ответов')
        self.assertFalse(self.tx(lambda r: self.catalog.available(r, 30, self.s)))
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM faq_audit')))

    def test_review_rejects_added_or_removed_public_set(self):
        a, b = faq_tests.card('one'), faq_tests.card('two')
        self.install(a, b); self.review(); self.install(a)
        self.op('Утвердить 2 публичных ответов')
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM faq_audit')))
        self.install(a); self.review(); self.install(a, b)
        self.op('Утвердить 1 публичных ответов')
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM faq_audit')))

    def test_review_rejects_changed_epoch_or_resource_access(self):
        a, b = faq_tests.card('one'), faq_tests.card('two')
        self.install(a, b); self.review(); self.approve('one'); self.approve('one', False)
        count = len(self.tx(lambda r: r._all('SELECT * FROM faq_audit')))
        self.op('Утвердить 2 публичных ответов')
        self.assertEqual(len(self.tx(lambda r: r._all('SELECT * FROM faq_audit'))), count)
        self.assertFalse(self.tx(lambda r: self.catalog.available(r, 30, self.s)))
        self.review(); self.install(a, replace(b, access='START_MATERIALS_CHAT_ID'))
        self.op('Утвердить 2 публичных ответов')
        self.assertFalse(self.tx(lambda r: self.catalog.available(r, 30, self.s)))

    def test_review_payload_hash_and_operator_recipient_are_checked(self):
        self.install(faq_tests.card('one')); self.review()
        state = self.tx(lambda r: r.operator_state(20))
        self.tx(lambda r: r._run('UPDATE outgoing_intents SET payload=? WHERE intent_id=?',
            (json.dumps({'chat_id': 20, 'text': 'Текст заменён'}), state['pages'][0]['intent'])))
        self.op('Утвердить 1 публичных ответов')
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM faq_audit')))

    def test_review_failure_after_partial_decisions_rolls_back_all_cards_and_audits(self):
        self.install(faq_tests.card('one'), faq_tests.card('two')); self.review()
        original = Catalog.decide
        def fail(catalog, r, settings, ident, *args, **kwargs):
            original(catalog, r, settings, ident, *args, **kwargs)
            if ident == 'two':
                raise StateError()
        with patch.object(Catalog, 'decide', fail):
            self.op('Утвердить 2 публичных ответов')
        self.assertFalse(self.tx(lambda r: self.catalog.available(r, 30, self.s)))
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM faq_audit')))

    def test_review_survives_restart_but_menu_navigation_cancels_old_confirmation(self):
        a = faq_tests.card('one')
        self.install(a); self.review(); before = self.screen(20)
        self.restart(); self.install(a)
        self.op('Утвердить 1 публичных ответов', message=before)
        self.assertTrue(self.tx(lambda r: self.catalog.available(r, 30, self.s)))
        self.approve('one', False); self.review(); before = self.screen(20)
        self.op('Вернуться без утверждения')
        self.op('Утвердить 1 публичных ответов', message=before)
        self.assertFalse(self.tx(lambda r: self.catalog.available(r, 30, self.s)))

    def test_review_proof_audit_failure_cannot_leave_published_cards(self):
        self.install(faq_tests.card('one'), faq_tests.card('two')); self.review()
        from tg_assistant.runtime_store import ClientRepository
        with patch.object(ClientRepository, 'audit', side_effect=StateError()):
            self.op('Утвердить 2 публичных ответов')
        self.assertFalse(self.tx(lambda r: self.catalog.available(r, 30, self.s)))
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM faq_audit')))
        self.assertFalse(self.tx(lambda r: r._all("SELECT * FROM operator_audit WHERE action='faq_public_review_approved'")))

    def test_free_unknown_is_anna_but_explicit_traffic_remains_traffic(self):
        self.bundled(); self.enable(); self.send('Когда выплата?')
        self.click('Да, посмотреть перед отправкой'); self.click('Отправить')
        self.assertEqual(self.tx(lambda r:r.get_ticket(1,30))['kind'],'anna')
        self.send('/menu'); self.click('Запуск трафика')
        self.assertIn('Всё для старта',self.screen()['text'])
        self.assertIsNone(self.tx(lambda r:r.session(30))['draft_id'])
        self.click('Нет ответа'); self.send('Неизвестный вопрос')
        self.assertEqual(self.tx(lambda r:r.get_ticket(2,30))['kind'],'traffic')

    def test_registration_faq_menu_new_registration_has_no_fake_draft_barrier(self):
        self.bundled(); self.enable(); self.send('Как стать вашим партнером?')
        self.assertIn(self.catalog.by_id['registration'].answer, self.screen()['text'])
        self.send('/menu'); self.click('Стать партнёром')
        self.assertIn('Для регистрации на платформе', self.screen()['text'])
        self.assertEqual(self.tx(lambda r: r.get_draft(1, 30))['state'], 'cancelled')
        d = self.tx(lambda r: r.get_draft(2, 30))
        self.assertEqual((d['kind'], d['step']), ('registration', 'email'))
        self.assertFalse(self.app.router.pending_questions)

    def test_faq_to_business_handoff_does_not_merge_old_question_or_attachment(self):
        self.bundled(); self.enable()
        self.send('Где взять ключ для API?',document={'file_id':'OLD_FAQ_FILE'})
        self.send('Новая проблема из переписки',business=True,document={'file_id':'NEW_BUSINESS_FILE'})
        self.send('/start old-token')
        self.assertEqual(self.screen()['text'],'Выберите ниже пункт по вашему вопросу')
        self.click('Тех проблема'); self.click('Другой вопрос'); self.send('Новое описание')
        d=self.tx(lambda r:r.get_draft(r.session(30)['draft_id'],30))
        self.assertEqual((d['kind'],d['source'],d['description']),('technical','direct','Новое описание'))
        self.assertFalse(self.tx(lambda r:r.draft_attachments(d['draft_id'],30)))

    def test_confirmed_general_preview_and_real_drafts_cannot_be_retired_by_new_topic(self):
        self.bundled(); self.enable(); self.send('Неизвестный вопрос')
        self.click('Да, посмотреть перед отправкой'); self.send('/menu'); self.click('Стать партнёром')
        self.assertEqual(self.tx(lambda r:r.get_draft(1,30))['state'],'editing')
        self.assertEqual(self.tx(lambda r:r.get_draft(1,30))['description'],'Неизвестный вопрос')
        self.send('/menu'); self.click('Связаться с Оператором')
        self.assertIn('Неизвестный вопрос',self.screen()['text'])
        self.assertEqual([b['text'] for row in self.screen()['reply_markup']['inline_keyboard'] for b in row],['Отправить','Назад'])

    def test_release_faq_context_rollback_preserves_old_question_and_draft(self):
        self.bundled(); self.enable(); self.send('Неизвестный вопрос'); self.send('/menu')
        message = self.screen()
        self.update += 1
        update = {'update_id': self.update, 'callback_query': self.query('Стать партнёром', message=message)}
        with patch.object(self.app.router, '_draft', side_effect=RuntimeError('synthetic interruption')):
            with self.assertRaises(RuntimeError):
                self.app.process(update)
        self.assertEqual(self.tx(lambda r: r.get_draft(1, 30))['state'], 'cancelled')
        self.assertFalse(self.app.router.pending_questions)
        self.assertEqual(len(self.tx(lambda r: r._all('SELECT * FROM drafts'))), 1)
        self.app.process(update); self.app.drain()
        self.assertIn('Для регистрации на платформе', self.screen()['text'])
        self.assertFalse(self.app.router.pending_questions)

    def test_full_nine_card_review_then_direct_and_business_send_synthetic_only(self):
        self.open_audience(); self.install(*Catalog.bundled().cards); self.enable(); self.review()
        state = self.tx(lambda r: r.operator_state(20))
        self.assertEqual(len(state['pages']), 9)
        for page in state['pages']:
            job = self.tx(lambda r: r._one('SELECT payload FROM outgoing_intents WHERE intent_id=?', (page['intent'],)))
            self.assertLessEqual(len(json.loads(job['payload'])['text']), 4096)
        self.op('Утвердить 9 публичных ответов')
        self.assertEqual(len(self.tx(lambda r: r._all('SELECT * FROM faq_audit'))), 9)
        proof = self.tx(lambda r: r._one("SELECT previous_state FROM operator_audit WHERE action='faq_public_review_approved'"))
        self.assertEqual(len(json.loads(proof['previous_state'])['pages']), 9)
        self.send('Где взять API ключ?', user=31)
        self.assertIn(self.catalog.by_id['api-key'].answer, self.screen(31)['text'])
        self.send('Начало', user=32, business=True)
        self.send('Как создать заявку в поддержку?', user=32, business=True)
        self.assertEqual(self.api.messages[-1]['text'], self.catalog.by_id['support'].answer.split(' Вопрос Оператору')[0])
        self.assertFalse(self.tx(lambda r: r.list_tickets()))
        self.assertFalse(self.tx(lambda r: self.catalog.published(r, self.catalog.by_id['start-materials'], self.s)))
