"""Independent button/error/async audit, first run against the installed release."""
from dataclasses import replace
import unittest

import test_runtime as client
import test_client_screens as screens
import test_faq as faq_tests
from tg_assistant.faq import Catalog
from tg_assistant.router import MENU_TEXT, REGISTRATION_PROMPT, QUESTION_PROMPT, TRAFFIC_LANDING


class AuditRegressionTests(unittest.TestCase):
    setUp=client.RuntimeTests.setUp
    tx=client.RuntimeTests.tx
    enable=client.RuntimeTests.enable
    send=client.RuntimeTests.send
    click=client.RuntimeTests.click
    query=client.RuntimeTests.query
    screen=client.RuntimeTests.screen
    restart=client.RuntimeTests.restart
    configured=screens.ClientScreensTests.configured
    titles=screens.ClientScreensTests.titles
    install=faq_tests.FAQTests.install
    approve=faq_tests.FAQTests.approve

    def test_technical_overlong_addition_correct_cta_and_back_returns_saved_preview(self):
        self.configured();self.click('Тех проблема');self.click('Другой вопрос');self.send('Valid saved text')
        draft=self.tx(lambda r:r.session(30))['draft_id']
        self.send('x'*1700,document={'file_id':'KEPT_ON_VALIDATION_ERROR'})
        self.assertEqual(self.titles(),['Отправить технический вопрос','Назад'])
        self.click('Назад')
        self.assertIn('Valid saved text',self.screen()['text'])
        self.assertNotEqual(self.screen()['text'],MENU_TEXT)
        self.assertEqual(self.tx(lambda r:r.get_draft(draft,30))['description'],'Valid saved text')
        self.assertEqual(self.tx(lambda r:r.draft_attachments(draft,30))[0]['file_id'],'KEPT_ON_VALIDATION_ERROR')
        self.click('Отправить технический вопрос');self.assertEqual(self.tx(lambda r:r.get_ticket(1,30))['description'],'Valid saved text')

    def test_invalid_registration_email_back_returns_form_not_menu(self):
        self.configured();self.click('Стать партнёром');self.send('not-email')
        self.click('Назад');self.assertEqual(self.screen()['text'],REGISTRATION_PROMPT)
        self.send('synthetic@example.org any');self.assertEqual(self.titles(),['Отправить','Назад'])

    def test_oversize_nickname_back_keeps_email_and_returns_nickname_prompt(self):
        self.configured();self.click('Стать партнёром');self.send('synthetic@example.org');self.send('n'*300)
        self.click('Назад');self.assertIn('никнейм',self.screen()['text'])
        self.assertNotEqual(self.screen()['text'],MENU_TEXT)
        self.assertEqual(self.tx(lambda r:r.get_draft(1,30))['email'],'synthetic@example.org')
        self.send('any nickname');self.assertEqual(self.titles(),['Отправить','Назад'])

    def test_media_only_limit_error_back_returns_form_with_all_ten_files(self):
        self.configured();self.click('Связаться с Оператором')
        for i in range(11):self.send('',document={'file_id':f'SYNTHETIC_{i}'})
        self.assertIn('10',self.screen()['text']);self.click('Назад')
        self.assertIn('Опишите',self.screen()['text']);self.assertNotEqual(self.screen()['text'],MENU_TEXT)
        self.send('Text for saved screenshots');self.click('Отправить')
        self.assertEqual(len(self.tx(lambda r:r.ticket_attachments(1,30))),10)

    def test_faq_revoked_during_queued_delivery_has_real_back_button(self):
        self.configured();c=faq_tests.card();self.install(c);self.approve(c.card_id)
        self.send('Где профиль',drain=False);self.approve(c.card_id,False);self.app.drain()
        self.assertNotIn(c.answer,self.screen()['text']);self.assertIn('Назад',self.titles())
        self.click('Назад');self.assertFalse(self.tx(lambda r:r.list_tickets()))

    def test_unconsumed_notification_reply_survives_menu_and_restart_after_off(self):
        self.configured();self.click('Связаться с Оператором');self.send('Ticket question');self.click('Отправить')
        self.tx(lambda r:r.change_status(1,'needs_data',actor_id=20,event_key='audit:needs',detail='Explain result',notifications={30:'client_status'}))
        self.app.drain();notification=self.screen()
        self.send('/start');self.enable(False);self.restart();self.click('Ответить',message=notification)
        self.assertEqual(self.tx(lambda r:r.session(30))['reply_ticket_id'],1)
        self.send('Reply after restart and off')
        self.assertEqual(self.tx(lambda r:r.ticket_events(1,30))[-1]['detail'],'Reply after restart and off')

    def test_stale_owned_buttons_get_ack_without_mutation_or_foreign_disclosure(self):
        self.configured();old=self.screen();self.click('Связаться с Оператором')
        before=len(self.api.calls);self.click('Стать партнёром',message=old)
        ack=[p for m,p in self.api.calls[before:] if m=='answerCallbackQuery']
        self.assertEqual(len(ack),1);self.assertIn('устарела',ack[0].get('text',''))
        self.assertEqual(self.tx(lambda r:r.get_draft(1,30))['kind'],'anna')
        before=len(self.api.calls);self.click('Стать партнёром',message=old,user=999)
        self.assertEqual(len(self.api.calls),before)

    def test_two_material_selections_before_drain_do_not_show_the_older_branch(self):
        self.configured();menu=self.screen()
        self.click('Тех проблема',message=menu,drain=False)
        self.send('/start',drain=False)
        self.app.drain(limit=1) # first callback answer, older read still pending
        # get the new menu once the remaining current pending messages drain
        self.app.drain();self.click('Запуск трафика')
        self.assertEqual(self.screen()['text'],TRAFFIC_LANDING)
        self.assertIsNone(self.tx(lambda r:r.session(30))['draft_id'])

    def test_old_saved_submit_never_replaces_another_active_form_with_hidden_capture(self):
        self.configured();self.click('Тех проблема');self.click('Другой вопрос');self.send('Technical issue')
        preview=self.screen();self.click('Отправить технический вопрос');self.click('Назад')
        self.click('Связаться с Оператором');self.send('Current Operator draft');current=self.screen()
        before=len(self.api.messages);calls=len(self.api.calls);self.click('Отправить технический вопрос',message=preview)
        self.assertEqual(len(self.api.messages),before)
        self.assertEqual(self.screen(),current)
        self.assertEqual(self.tx(lambda r:r.session(30))['draft_id'],2)
        ack=[p for m,p in self.api.calls[calls:] if m=='answerCallbackQuery']
        self.assertEqual(len(ack),1);self.assertIn('уже отправлена',ack[0].get('text',''))
        self.send('Explicit addition');self.assertEqual(self.tx(lambda r:r.get_draft(2,30))['description'],'Current Operator draft\nExplicit addition')

    def test_pending_material_navigation_acknowledges_second_old_menu_click_as_stale(self):
        self.configured();menu=self.screen()
        self.click('Тех проблема',message=menu,drain=False)
        self.click('Запуск трафика',message=menu,drain=False);self.app.drain()
        acks=[p for m,p in self.api.calls if m=='answerCallbackQuery']
        self.assertEqual(len(acks),2);self.assertIn('устарела',acks[-1]['text'])
        self.assertIn('Если ваша проблема',self.screen()['text'])
        self.assertIsNone(self.tx(lambda r:r.session(30))['draft_id'])

    def test_reply_validation_back_returns_to_reply_without_losing_pending_files(self):
        self.configured();self.click('Связаться с Оператором');self.send('Question');self.click('Отправить')
        self.tx(lambda r:r.change_status(1,'needs_data',actor_id=20,event_key='audit:reply-error',notifications={30:'client_status'},detail='Need details'))
        self.app.drain();self.click('Ответить');self.send('x'*2001,document={'file_id':'PENDING_REPLY'})
        self.click('Назад');self.assertEqual(self.tx(lambda r:r.session(30))['reply_ticket_id'],1)
        self.assertIn('уточнение',self.screen()['text'])
        self.send('Good reply');self.assertEqual(self.tx(lambda r:r.reply_attachments(1,30))[0]['file_id'],'PENDING_REPLY')

    def test_old_ticket_notification_explicitly_leaves_other_draft_preserving_it(self):
        self.configured();self.click('Связаться с Оператором');self.send('Question 1');self.click('Отправить')
        self.tx(lambda r:r.change_status(1,'in_progress',actor_id=20,event_key='audit:ticket-note',notifications={30:'client_status'}))
        self.app.drain();notification=self.screen();self.send('/start');self.click('Связаться с Оператором');self.send('Draft 2')
        self.click('К заявке',message=notification)
        self.assertIsNone(self.tx(lambda r:r.session(30))['draft_id'])
        self.assertEqual(self.tx(lambda r:r.get_draft(2,30))['description'],'Draft 2')

    def test_reply_notification_and_result_do_not_leave_hidden_other_draft(self):
        self.configured();self.click('Связаться с Оператором');self.send('Question 1');self.click('Отправить')
        self.tx(lambda r:r.change_status(1,'needs_data',actor_id=20,event_key='audit:reply-note',notifications={30:'client_status'},detail='Need detail'))
        self.app.drain();notification=self.screen();self.send('/start');self.click('Связаться с Оператором');self.send('Draft 2')
        self.click('Ответить',message=notification);self.send('Reply 1')
        self.assertIsNone(self.tx(lambda r:r.session(30))['draft_id'])
        self.assertIsNone(self.tx(lambda r:r.session(30))['reply_ticket_id'])
        self.assertEqual(self.tx(lambda r:r.get_draft(2,30))['description'],'Draft 2')

    def test_explicit_menu_start_and_tickets_never_forward_next_question_to_old_ticket(self):
        self.configured();self.click('Связаться с Оператором');self.send('Original ticket');self.click('Отправить')
        self.tx(lambda r:r.change_status(1,'needs_data',actor_id=20,event_key='audit:navigation',notifications={30:'client_status'},detail='Need detail'))
        self.app.drain();notification=self.screen()
        for command in ('/menu','/start','/tickets'):
            # A new notification capability is produced only to enter the reply form again.
            self.tx(lambda r:r.intent(30,'sendMessage',{'chat_id':30,'text':'No auto selection'},f'noop:{self.update}'))
            self.send(command)
            before=len(self.tx(lambda r:r.ticket_events(1,30)))
            self.send('Unrelated free question')
            self.assertEqual(len(self.tx(lambda r:r.ticket_events(1,30))),before)
            self.assertIsNone(self.tx(lambda r:r.session(30))['reply_ticket_id'])
            self.send('/menu')
        self.click('Ответить',message=notification);self.send('/menu');before=len(self.tx(lambda r:r.ticket_events(1,30)))
        self.send('Another free question');self.assertEqual(len(self.tx(lambda r:r.ticket_events(1,30))),before)

    def test_email_shaped_nickname_is_any_nickname_when_waiting_for_nickname(self):
        self.configured();self.click('Стать партнёром');self.send('synthetic@example.org');self.send('nickname@example.net')
        d=self.tx(lambda r:r.get_draft(1,30))
        self.assertEqual((d['email'],d['nickname']),('synthetic@example.org','nickname@example.net'))
        self.assertEqual(self.titles(),['Отправить','Назад'])
        self.click('Назад');self.send('changed@example.org any nickname')
        d=self.tx(lambda r:r.get_draft(1,30));self.assertEqual((d['email'],d['nickname']),('changed@example.org','any nickname'))

    def test_all_question_forms_limits_back_and_media_keep_kind_and_saved_content(self):
        self.configured()
        for title,entry,kind,submit in [('Тех проблема','Другой вопрос','technical','Отправить технический вопрос'),
                                       ('Запуск трафика','Нет ответа','traffic','Отправить'),
                                       ('Связаться с Оператором',None,'anna','Отправить')]:
            self.send('/menu');self.click(title)
            if entry:self.click(entry)
            self.send('x'*1601);self.assertEqual(self.titles(),['Назад']);self.click('Назад')
            self.assertIn('вопрос' if kind=='traffic' else 'Опишите',self.screen()['text'])
            for i in range(10):self.send('',document={'file_id':f'{kind}_{i}'})
            draft=self.tx(lambda r:r.session(30))['draft_id']
            if kind=='traffic':
                self.send('',document={'file_id':'traffic_overflow'});self.assertEqual(self.titles(),['Назад']);self.click('Назад')
                start=len(self.api.messages);self.send('Saved question')
                self.assertEqual(len([m for m in self.api.messages[start:] if m['chat']['id']==30]),1)
                ticket=self.tx(lambda r:r.list_tickets(owner_id=30))[-1]
                self.assertEqual(ticket['kind'],'traffic');self.assertEqual(len(self.tx(lambda r:r.ticket_attachments(ticket['ticket_id'],30))),10)
                continue
            self.send('Saved question')
            self.send('',document={'file_id':f'{kind}_overflow'})
            self.assertEqual(self.titles(),[submit,'Назад']);self.click('Назад')
            self.assertIn('Saved question',self.screen()['text'])
            self.assertEqual(len(self.tx(lambda r:r.draft_attachments(draft,30))),10)
            start=len(self.api.messages);self.click(submit)
            self.assertEqual(len([m for m in self.api.messages[start:] if m['chat']['id']==30]),1)
            self.assertEqual(self.tx(lambda r:r.list_tickets(owner_id=30))[-1]['kind'],kind)

    def test_legacy_anna_and_consented_unknown_back_keep_direct_intake(self):
        self.configured();self.click('Связаться с Оператором');self.send('Legacy original')
        self.tx(lambda r:r.edit_draft(1,30,step='preview'))
        self.send('/start');self.click('Связаться с Оператором');self.click('Назад');self.send('Explicit addition')
        self.assertEqual(self.tx(lambda r:r.get_draft(1,30))['description'],'Legacy original\nExplicit addition')
        self.assertEqual(self.titles(),['Отправить','Назад'])
        self.send('/start');self.send('Unknown synthetic question');self.click('Да, посмотреть перед отправкой')
        self.click('Назад');self.send('Extra detail');self.assertEqual(self.titles(),['Отправить','Назад'])
        self.assertIn('Unknown synthetic question',self.screen()['text']);self.assertIn('Extra detail',self.screen()['text'])
