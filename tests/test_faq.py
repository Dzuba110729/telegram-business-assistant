"""FAQ publication/access acceptance: temporary SQLite, synthetic Telegram only."""
from dataclasses import replace
import json
import unittest
from unittest.mock import patch

from tg_assistant.faq import Card, Catalog
from tg_assistant.operator import Operator
from tg_assistant.runtime import Application
from tg_assistant.runtime_store import ClientRepository, digest
from tg_assistant.storage import Storage, StateError, OwnershipError, _migrations
from tg_assistant.telegram_api import TelegramError
import test_runtime as client
import test_operator as operator_tests
from test_telegram import ME, CONNECTION


def card(ident='profile', **kw):
    return Card(**dict(dict(card_id=ident, title='Открыть профиль',
        questions=('Где профиль', 'Как открыть профиль', 'Настройки профиля'),
        answer='Откройте профиль через имя в кабинете.', access='public',
        source='https://example.org/help', checked_on='2026-11-25'), **kw))


class FAQTests(unittest.TestCase):
    setUp = client.RuntimeTests.setUp
    tx = client.RuntimeTests.tx
    enable = client.RuntimeTests.enable
    send = client.RuntimeTests.send
    click = client.RuntimeTests.click
    def begin(self, title):
        # FAQ matching now starts from an ordinary free question, not materials branch 2.
        if title == 'Запуск трафика':
            self.enable(); self.send('/start')
        else:
            client.RuntimeTests.begin(self, title)
    restart = client.RuntimeTests.restart
    screen = operator_tests.OperatorTests.screen
    query = operator_tests.OperatorTests.query
    op = operator_tests.OperatorTests.op

    def install(self, *cards):
        self.catalog = Catalog(cards)
        self.app.router.faq = self.catalog
        self.tx(lambda r: self.catalog.sync(r, self.s))

    def approve(self, ident, approve=True):
        def decide(r):
            r.ensure_user(20, direct_started=True)
            r.operator_id = 20
            c = self.catalog.by_id[ident]
            row = r._one('SELECT epoch FROM faq_cards WHERE card_id=?', (ident,))
            self.catalog.decide(r, self.s, ident, c.revision, row['epoch'], approve=approve)
        self.tx(decide)

    def access(self, resource=-19999, result='member', ttl=300):
        def store(r):
            r.ensure_user(30)
            r.allow_membership_resource(resource, 'materials_group')
            r.record_membership(30, resource, result, ttl=ttl)
        self.tx(store)

    def private(self):
        self.s = replace(self.s, start_materials_chat_id=-19999)
        self.app = Application(self.storage, self.api, self.s, ME)
        self.install(card('secret', title='СЕКРЕТНАЯ ТЕМА', answer='ЗАКРЫТЫЙ ТЕКСТ',
                          access='START_MATERIALS_CHAT_ID'))
        self.approve('secret')

    def client_texts(self):
        return json.dumps([m for m in self.api.messages if m['chat']['id'] == 30], ensure_ascii=False)

    def test_bundle_is_ten_drafts_separated_sources_and_no_approval_from_json(self):
        c = Catalog.bundled()
        self.assertEqual(len(c.cards), 10)
        self.assertEqual(sum(x.access != 'public' for x in c.cards), 1)
        self.assertTrue(all(x.status == 'draft' and x.checked_on == '2000-01-01' for x in c.cards))
        self.tx(lambda r: c.sync(r, self.s))
        self.assertFalse(self.tx(lambda r: c.available(r, 30, self.s)))
        with self.assertRaises(ValueError):
            card(status='approved')
        with self.assertRaises(TypeError):
            Card(**{**card().__dict__, 'approved': True})

    def test_anna_menu_full_preview_explicit_approval_revoke_audit_and_replay(self):
        self.install(card())
        self.send('/start', user=20)
        self.op('Материалы FAQ')
        self.op('Открыть профиль')
        full = '\n'.join(m['text'] for m in self.api.messages if m['chat']['id'] == 20)
        for value in ['Где профиль', card().answer, card().source, 'public', card().revision, '2026-11-25']:
            self.assertIn(value, full)
        self.assertFalse(self.tx(lambda r: self.catalog.available(r, 30, self.s)))
        preview = self.screen(20)
        u = self.op('Утвердить эту ревизию')
        self.assertTrue(self.tx(lambda r: self.catalog.available(r, 30, self.s)))
        self.app.process(u)
        self.op('Утвердить эту ревизию', message=preview)
        self.assertEqual(len(self.tx(lambda r: r._all('SELECT * FROM faq_audit'))), 1)
        self.op('Отозвать публикацию')
        self.assertFalse(self.tx(lambda r: self.catalog.available(r, 30, self.s)))
        self.assertEqual([a['decision'] for a in self.tx(lambda r: r._all('SELECT * FROM faq_audit'))], ['approve', 'revoke'])

    def test_client_forged_callback_wrong_chat_username_and_actor_cannot_approve(self):
        self.install(card())
        self.send('/start', user=20)
        self.op('Материалы FAQ')
        self.op('Открыть профиль')
        preview = self.screen(20)
        self.click('Утвердить эту ревизию', message=preview, user=30)
        self.assertFalse(self.tx(lambda r: self.catalog.published(r, card(), self.s)))
        for actor in [None, '20', True, 30]:
            def denied(r):
                r.operator_id = actor
                with self.assertRaises(OwnershipError):
                    self.catalog.decide(r, self.s, 'profile', card().revision, 0, approve=True)
                with self.assertRaises(OwnershipError):
                    Operator(self.app.router).faq_card(r, 'profile')
            self.tx(denied)
        wrong = {**preview, 'chat': {'id': 999, 'type': 'private'}}
        self.op('Утвердить эту ревизию', message=wrong)
        self.assertFalse(self.tx(lambda r: self.catalog.published(r, card(), self.s)))

    def test_unapproved_never_answers_and_question_is_not_saved_until_consent(self):
        self.install(card())
        self.begin('Запуск трафика')
        self.send('Где профиль')
        self.assertNotIn(card().answer, self.client_texts())
        self.assertIsNone(self.tx(lambda r: r.get_draft(1, 30))['description'])
        self.assertNotIn('Где профиль', '\n'.join(row['payload'] for row in self.tx(lambda r: r._all('SELECT payload FROM outgoing_intents WHERE user_id=30'))))
        self.assertFalse(self.tx(lambda r: r.list_tickets()))
        self.click('Да, посмотреть перед отправкой')
        self.assertEqual(self.tx(lambda r: r.get_draft(1, 30))['description'], 'Где профиль')
        self.assertFalse(self.tx(lambda r: r.list_tickets()))
        self.click('Отправить')
        self.assertEqual(self.tx(lambda r: r.get_ticket(1, 30))['description'], 'Где профиль')

    def test_pending_question_restart_has_no_text_and_asks_to_reenter(self):
        self.install(card())
        self.begin('Запуск трафика')
        self.send('Неизвестный вопрос')
        old = self.screen()
        self.restart()
        self.click('Да, посмотреть перед отправкой', message=old)
        self.assertIn('Напишите вопрос', self.screen()['text'])
        self.assertFalse(self.tx(lambda r: r.list_tickets()))
        self.assertIsNone(self.tx(lambda r: r.get_draft(1, 30))['description'])

    def test_revision_edit_each_field_revert_and_removed_card_need_new_approval(self):
        original = card()
        for changes in [dict(answer='Иной ответ'), dict(source='PLAN.md'), dict(access='START_MATERIALS_CHAT_ID'),
                        dict(questions=('Иной вопрос',)), dict(title='Иная тема'), dict(checked_on='2026-11-26')]:
            with self.subTest(changes=changes):
                self.install(original)
                self.approve('profile')
                self.install(replace(original, **changes))
                self.assertFalse(self.tx(lambda r: self.catalog.published(r, self.catalog.cards[0], self.s)))
                self.install(original)
                self.assertFalse(self.tx(lambda r: self.catalog.published(r, original, self.s)))
        self.approve('profile')
        self.install()
        self.install(original)
        self.assertFalse(self.tx(lambda r: self.catalog.published(r, original, self.s)))
        self.assertGreater(len(self.tx(lambda r: r._all('SELECT * FROM faq_revisions'))), 2)

    def test_stale_preview_cannot_approve_new_revision(self):
        self.install(card())
        self.send('/start', user=20)
        self.op('Материалы FAQ')
        self.op('Открыть профиль')
        old = self.screen(20)
        self.install(card(answer='Новая редакция'))
        self.op('Утвердить эту ревизию', message=old)
        self.assertIn('состояние изменилось', self.screen(20)['text'])
        self.assertFalse(self.tx(lambda r: self.catalog.available(r, 30, self.s)))

    def test_normalization_synonyms_unknown_threshold_and_ambiguity(self):
        c = Catalog.bundled()
        for question, ident in [('ГДЕ ПРОФИЛЬ?!', 'profile'), ('Подскажите, как открыть профиль?', 'profile'),
                                ('Где взять ключ?', 'api-key'), ('Неверный токен апи', 'api-key-error'),
                                ('Хочу зарегистрироваться', 'registration')]:
            with self.subTest(question=question):
                self.assertEqual([x.card_id for x in c.select(question, c.cards)], [ident])
        for question in ['помогите', 'всё сломалось', 'спасибо', 'какие цены на лиды', 'ключ от автомобиля', '']:
            self.assertEqual(c.select(question, c.cards), ())
        a, b = card('first'), card('second', title='Другой профиль')
        self.assertEqual(len(Catalog([a, b]).select('Где профиль', [a, b])), 2)

    def test_ambiguous_one_choice_uses_only_available_titles_and_rechecks_on_click(self):
        self.s = replace(self.s, start_materials_chat_id=-19999)
        self.app = Application(self.storage, self.api, self.s, ME)
        self.install(card('one'), card('two', title='Другой профиль'), card('hidden', title='СКРЫТОЕ', access='START_MATERIALS_CHAT_ID'))
        for ident in ['one', 'two', 'hidden']:
            self.approve(ident)
        self.begin('Запуск трафика')
        self.send('Где профиль')
        self.assertIn('Уточните тему', self.screen()['text'])
        self.assertNotIn('СКРЫТОЕ', self.client_texts())
        self.click('Другой профиль')
        self.assertIn(card().answer, self.screen()['text'])
        self.click('Да')
        self.assertFalse(self.tx(lambda r: r.list_tickets()))

    def test_access_filter_runs_before_matching_private_exact_does_not_mask_public(self):
        self.private()
        public = card('public', questions=('Настройки профиля пользователя',))
        secret = replace(self.catalog.cards[0], questions=('Настройки профиля',))
        self.install(secret, public)
        self.approve('public')
        self.approve('secret')
        allowed = self.tx(lambda r: self.catalog.available(r, 30, self.s))
        self.assertEqual([c.card_id for c in self.catalog.select('Настройки профиля', allowed)], ['public'])
        self.begin('Запуск трафика')
        self.send('Где профиль')
        self.assertNotIn('СЕКРЕТНАЯ', self.client_texts())
        self.assertNotIn('ЗАКРЫТЫЙ', self.client_texts())

    def test_stale_error_unknown_or_disabled_membership_fail_closed(self):
        self.private()
        for result, ttl in [('member', 0), ('error', 0), ('unknown', 0), ('not_member', 300)]:
            self.access(result=result, ttl=ttl)
            self.assertFalse(self.tx(lambda r: self.catalog.available(r, 30, self.s)))
        self.access()
        self.tx(lambda r: r.disable_membership_resource(-19999))
        self.assertFalse(self.tx(lambda r: self.catalog.available(r, 30, self.s)))
        self.begin('Запуск трафика')
        self.send('Где профиль')
        self.assertNotIn('СЕКРЕТНАЯ', self.client_texts())
        self.assertNotIn('ЗАКРЫТЫЙ', self.client_texts())

    def test_generic_access_button_checks_own_resource_and_only_then_private_answer(self):
        self.private()
        self.begin('Запуск трафика')
        self.send('Где профиль')
        self.assertNotIn('ЗАКРЫТЫЙ', self.client_texts())
        self.click('Проверить доступ к материалам')
        self.assertIn('участие подтверждено', self.screen()['text'])
        self.click('Вернуться к вопросу')
        self.assertIn('ЗАКРЫТЫЙ ТЕКСТ', self.screen()['text'])
        calls = [(m, p) for m, p in self.api.calls if m in {'getChat', 'getChatMember'}]
        self.assertTrue(all(p['chat_id'] == -19999 for m, p in calls))
        self.assertEqual([p['user_id'] for m, p in calls if m == 'getChatMember'], [10, 30, 10, 30])

    def test_revoked_answer_in_queue_is_suppressed_with_safe_handoff(self):
        self.install(card())
        self.approve('profile')
        self.begin('Запуск трафика')
        self.send('Где профиль', drain=False)
        self.approve('profile', False)
        self.app.drain()
        self.assertNotIn(card().answer, self.client_texts())
        self.assertIn('передать вопрос Оператору', self.screen()['text'])
        self.click('Передать вопрос Оператору')
        self.click('Отправить')
        self.assertEqual(len(self.tx(lambda r: r.list_tickets())), 1)

    def test_revoke_reapprove_same_revision_does_not_release_old_intent(self):
        self.install(card())
        self.approve('profile')
        self.begin('Запуск трафика')
        self.send('Где профиль', drain=False)
        self.approve('profile', False)
        self.approve('profile')
        self.app.drain()
        self.assertNotIn(card().answer, self.client_texts())

    def test_content_edit_before_sender_suppresses_old_revision(self):
        self.install(card())
        self.approve('profile')
        self.begin('Запуск трафика')
        self.send('Где профиль', drain=False)
        self.install(card(answer='Новая редакция'))
        self.app.drain()
        self.assertNotIn(card().answer, self.client_texts())
        self.assertNotIn('Новая редакция', self.client_texts())

    def test_private_queued_answer_requires_live_membership_admin_and_resource(self):
        self.private()
        self.access()
        self.begin('Запуск трафика')
        self.send('Где профиль', drain=False)
        self.api.member = {'status': 'left'}
        self.app.drain()
        self.assertNotIn('ЗАКРЫТЫЙ', self.client_texts())
        self.assertEqual(self.tx(lambda r: r.membership(30, -19999))['result'], 'not_member')

    def test_lost_admin_or_membership_error_at_send_never_releases_text(self):
        self.private()
        for own, member in [({'status': 'member'}, {'status': 'member'}),
                            ({'status': 'administrator'}, TelegramError(403, rejected=True))]:
            self.access()
            self.begin('Запуск трафика') if not self.tx(lambda r: r.session(30))['draft_id'] else self.send('/back')
            self.send('Где профиль', drain=False)
            self.api.own, self.api.member = own, member
            self.app.drain()
            self.assertNotIn('ЗАКРЫТЫЙ', self.client_texts())
            self.send('/cancel')

    def test_ambiguous_titles_in_pending_queue_are_guarded_too(self):
        self.install(card('one'), card('two', title='ВТОРАЯ ТЕМА'))
        self.approve('one'); self.approve('two')
        self.begin('Запуск трафика')
        self.send('Где профиль', drain=False)
        self.approve('two', False)
        self.app.drain()
        self.assertNotIn('ВТОРАЯ ТЕМА', self.client_texts())

    def test_approved_answer_restart_and_429_keep_guard(self):
        c = card()
        self.install(c); self.approve('profile')
        self.begin('Запуск трафика')
        self.send('Где профиль', drain=False)
        self.api.error = TelegramError(429, retry_after=10, rejected=True)
        self.app.drain()
        self.api.error = None
        self.restart()
        self.install(c)
        self.now += 10
        self.app.drain()
        self.assertIn(c.answer, self.screen()['text'])
        self.assertTrue(self.tx(lambda r: r._all('SELECT * FROM faq_intent_guards')))

    def test_publication_owner_config_change_does_not_send_old_approval(self):
        self.install(card()); self.approve('profile')
        self.begin('Запуск трафика')
        self.send('Где профиль', drain=False)
        self.app.settings = replace(self.s, anna_telegram_id=21)
        self.app.drain()
        self.assertNotIn(card().answer, self.client_texts())

    def test_business_approved_answer_and_unknown_handoff_with_restart_pause_and_off(self):
        self.install(card()); self.approve('profile'); self.enable()
        self.send('Где профиль', business=True)
        from tg_assistant.router import BUSINESS_GREETING
        self.assertEqual(self.api.messages[-2]['text'], BUSINESS_GREETING)
        self.assertIn(card().answer, self.api.messages[-1]['text'])
        self.send('Где профиль', business=True)
        self.assertIn(card().answer, self.api.messages[-1]['text'])
        self.assertEqual(self.api.messages[-1]['reply_markup']['inline_keyboard'][0][0]['text'], 'Назад')
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM handoffs')))
        self.send('Где профиль', business=True, drain=False)
        self.restart(); self.install(card()); self.tx(lambda r: r.pause_business(CONNECTION['id'],30,paused=True))
        before=len(self.api.messages); self.app.drain(); self.assertEqual(len(self.api.messages),before)
        self.tx(lambda r: r.pause_business(CONNECTION['id'],30,paused=False))
        self.send('Где профиль',business=True,drain=False); self.enable(False); self.app.drain()
        self.assertEqual(len(self.api.messages),before)

    def test_slow_business_private_checks_keep_lease_until_confirmed_send(self):
        self.private(); self.access(); self.enable()
        self.send('Приветствие', business=True)
        self.send('Где профиль', business=True, drain=False)
        original = self.api.call
        calls = []
        def slow(method, **params):
            # A valid multi-read job takes >120 seconds, no real waiting/network.
            self.now += 32
            calls.append(method)
            return original(method, **params)
        self.api.call = slow
        self.app.drain()
        self.assertIn('ЗАКРЫТЫЙ ТЕКСТ', self.client_texts())
        self.assertIn('getChatMember', calls)
        self.assertGreaterEqual(self.now, 1128)
        self.assertFalse(self.tx(lambda r: r._all("SELECT 1 FROM outgoing_intents WHERE state IN ('claimed','sending','uncertain')")))

    def test_business_private_loss_during_connection_read_rechecked_before_send(self):
        self.private(); self.access(); self.enable()
        self.send('Приветствие', business=True)
        self.send('Где профиль', business=True, drain=False)
        original = self.api.call
        def race(method, **params):
            result = original(method, **params)
            if method == 'getBusinessConnection':
                self.access(result='not_member')
            return result
        self.api.call = race
        self.app.drain()
        self.assertNotIn('ЗАКРЫТЫЙ', self.client_texts())

    def test_business_revocation_before_send_and_direct_off_no_new_intake(self):
        self.install(card()); self.approve('profile'); self.enable()
        self.send('Приветствие', business=True)
        self.send('Где профиль', business=True, drain=False)
        self.approve('profile', False)
        self.app.drain()
        self.assertNotIn(card().answer, self.client_texts())
        self.enable(False)
        self.send('/start')
        self.send('Где профиль')
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM drafts')))
        self.assertFalse(self.tx(lambda r: r.list_tickets()))

    def test_edited_question_consent_updates_text_before_submission(self):
        self.install(card())
        self.begin('Запуск трафика')
        self.send('Первый вопрос')
        self.click('Да, посмотреть перед отправкой')
        pass  # More text appends before the single Send button.
        self.send('Исправленный вопрос')
        self.assertIn('Исправленный вопрос', self.screen()['text'])
        self.click('Отправить')
        self.assertEqual(self.tx(lambda r: r.get_ticket(1, 30))['description'], 'Первый вопрос\nИсправленный вопрос')

    def test_misconfigured_material_resource_never_checks_channel(self):
        self.private()
        self.s = replace(self.s, start_materials_chat_id=self.s.channel_chat_id)
        self.app = Application(self.storage, self.api, self.s, ME, faq=self.catalog)
        self.begin('Запуск трафика')
        self.send('Где профиль')
        self.click('Проверить доступ к материалам')
        self.assertNotIn('ЗАКРЫТЫЙ', self.client_texts())
        self.assertFalse([m for m, p in self.api.calls if m in {'getChat', 'getChatMember'}])

    def test_private_answer_expired_before_sender_never_sends(self):
        self.private(); self.access(); self.begin('Запуск трафика')
        self.send('Где профиль', drain=False)
        self.now += 301
        self.app.drain()
        self.assertNotIn('ЗАКРЫТЫЙ', self.client_texts())

    def test_access_config_changed_before_sender_suppresses_old_resource(self):
        self.private(); self.access(); self.begin('Запуск трафика')
        self.send('Где профиль', drain=False)
        self.app.settings = replace(self.s, start_materials_chat_id=-18888)
        self.app.drain()
        self.assertNotIn('ЗАКРЫТЫЙ', self.client_texts())

    def test_approval_and_audit_roll_back_together(self):
        self.install(card())
        # The repository transaction itself owns both publication and audit.
        def interrupted(r):
            r.ensure_user(20); r.operator_id = 20
            self.catalog.decide(r, self.s, 'profile', card().revision, 0, approve=True)
            raise RuntimeError('synthetic interruption')
        with self.assertRaises(RuntimeError):
            self.tx(interrupted)
        self.assertFalse(self.tx(lambda r: self.catalog.published(r, card(), self.s)))
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM faq_audit')))

    def test_started_traffic_can_enter_edit_and_submit_after_off_without_faq(self):
        self.install(card()); self.approve('profile')
        self.begin('Запуск трафика')
        self.send('Начатый вопрос')
        self.enable(False)
        self.send('Где профиль')
        self.assertNotIn(card().answer, self.client_texts())
        self.click('Да, посмотреть перед отправкой')
        pass  # More text appends before the single Send button.
        self.send('Исправление после выключения')
        self.assertIn('Исправление после выключения', self.screen()['text'])
        self.click('Отправить')
        self.assertEqual(self.tx(lambda r: r.get_ticket(1, 30))['description'], 'Где профиль\nИсправление после выключения')
        self.assertFalse(self.app.router.pending_questions)

    def test_consent_rollback_keeps_volatile_question_for_retry(self):
        self.install(card()); self.begin('Запуск трафика'); self.send('Вопрос до согласия')
        message = self.screen()
        self.update += 1
        update = {'update_id': self.update, 'callback_query': self.query('Да, посмотреть перед отправкой', message=message)}
        with patch.object(self.app.router, '_draft', side_effect=RuntimeError('synthetic interruption')):
            with self.assertRaises(RuntimeError):
                self.app.process(update)
        self.assertIsNone(self.tx(lambda r: r.get_draft(1, 30))['description'])
        self.assertEqual(self.app.router.pending_questions[30][1], 'Вопрос до согласия')
        self.app.process(update); self.app.drain()
        self.assertIn('Вопрос до согласия', self.screen()['text'])
        self.click('Отправить')
        self.assertEqual(self.tx(lambda r: r.get_ticket(1, 30))['description'], 'Вопрос до согласия')
        self.assertFalse(self.app.router.pending_questions)

    def test_resolved_resource_rebinding_and_revert_require_new_approval(self):
        self.private(); self.access()
        self.assertTrue(self.tx(lambda r: self.catalog.available(r, 30, self.s)))
        changed = replace(self.s, start_materials_chat_id=-18888)
        self.tx(lambda r: self.catalog.sync(r, changed))
        self.assertFalse(self.tx(lambda r: self.catalog.published(r, self.catalog.cards[0], changed)))
        self.tx(lambda r: self.catalog.sync(r, self.s))
        self.assertFalse(self.tx(lambda r: self.catalog.available(r, 30, self.s)))
        self.approve('secret')
        self.assertTrue(self.tx(lambda r: self.catalog.available(r, 30, self.s)))
        self.assertEqual(self.tx(lambda r: r._all('SELECT resource_id FROM faq_audit'))[-1]['resource_id'], -19999)

    def test_unconfigured_private_resource_cannot_be_approved(self):
        self.install(card(access='START_MATERIALS_CHAT_ID'))
        with self.assertRaises(StateError):
            self.approve('profile')
        self.send('/start', user=20); self.op('Материалы FAQ'); self.op('Открыть профиль')
        self.assertIn('Для публикации настройте ресурс', self.screen(20)['text'])
        self.assertNotIn('Утвердить эту ревизию', json.dumps(self.screen(20)['reply_markup'], ensure_ascii=False))

    def test_version_four_upgrade_preserves_all_old_rows_and_checksums(self):
        self.storage.close(); self.path.unlink()
        migrations = _migrations()[:4]
        tables = ['tickets', 'ticket_events', 'outbox', 'client_buttons', 'notification_buttons',
                  'outgoing_intents', 'client_sessions', 'operator_audit', 'telegram_updates', 'polling_state']
        with patch('tg_assistant.storage._migrations', return_value=migrations):
            with Storage(self.path, initialize=True, clock=lambda: self.now) as old:
                def seed(repo):
                    r = ClientRepository(repo)
                    r.ensure_user(30, direct_started=True)
                    d = r.create_draft(30, 'anna'); r.edit_draft(d, 30, description='Синтетика')
                    r.confirm_draft(d, 30, notifications={30: 'client_receipt'})
                    r.screen(30, 'Сохранённый экран', 'saved', buttons=[('Заявка', 'ticket', {'ticket': 1})])
                    r._run('INSERT INTO notification_buttons VALUES (?,?,?,?,?,?,?,NULL)', (digest('OLD'), 30, 1, 1, 'ticket', '{"ticket":1}', 9999))
                old.process_update(42, seed)
                before = {t: [tuple(row) for row in old._db.execute('SELECT * FROM ' + t)] for t in tables}
                history = [tuple(row) for row in old._db.execute('SELECT * FROM schema_migrations')]
        self.storage = Storage(self.path, initialize=True, clock=lambda: self.now)
        self.api.storage = self.storage
        self.assertEqual(self.storage.check()['schema_version'], 8)
        for table in tables:
            self.assertEqual([tuple(row) for row in self.storage._db.execute('SELECT * FROM ' + table)], before[table], table)
        self.assertEqual([tuple(row) for row in self.storage._db.execute('SELECT * FROM schema_migrations')][:4], history)
        self.assertFalse(self.storage.process_update(42, lambda r: self.fail('duplicate')).processed)
        self.assertEqual(self.storage.next_offset, 43)
