"""Acceptance of the screenshot corrections; every drained client message is inspected."""
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest

from tg_assistant.router import (MENU_TEXT, REGISTRATION_PROMPT, REGISTRATION_LINKS, REGISTRATION_SENT,
                                 TECHNICAL_LANDING, TRAFFIC_LANDING, QUESTION_PROMPT, TRAFFIC_QUESTION_PROMPT, TECHNICAL_SENT, TRAFFIC_SENT)
from tg_assistant.runtime import Application
from tg_assistant.telegram_api import TelegramError
import test_runtime as client
from test_telegram import ME


class ClientScreensTests(unittest.TestCase):
    setUp=client.RuntimeTests.setUp
    tx=client.RuntimeTests.tx
    enable=client.RuntimeTests.enable
    send=client.RuntimeTests.send
    click=client.RuntimeTests.click
    query=client.RuntimeTests.query
    screen=client.RuntimeTests.screen
    restart=client.RuntimeTests.restart

    def configured(self):
        self.s=replace(self.s,start_materials_chat_id=-100123456,start_materials_url='https://t.me/c/123456/238',
                       private_chat_invite_url='https://t.me/+SYNTHETIC_INVITE')
        self.app=Application(self.storage,self.api,self.s,ME)
        self.enable(); self.send('/start'); self.frames=[]

    def titles(self,m=None):
        return [b['text'] for row in (m or self.screen()).get('reply_markup',{}).get('inline_keyboard',[]) for b in row]

    def client_messages(self,start):
        return [m for m in self.api.messages[start:] if m['chat']['id']==30]

    def frame(self,name):
        m=self.screen()
        self.frames.append({'name':name,'text':m['text'],'buttons':self.titles(m)})
        return m

    def test_registration_exact_prompt_preview_links_success_and_every_back(self):
        self.configured(); self.click('Стать партнёром')
        self.assertEqual(self.frame('registration input')['text'],REGISTRATION_PROMPT)
        self.assertEqual(self.titles(),['Назад']); self.click('Назад'); self.assertEqual(self.screen()['text'],MENU_TEXT)
        self.click('Стать партнёром'); self.send('synthetic@example.org synthetic nickname')
        self.frame('registration preview'); self.assertEqual(self.titles(),['Отправить','Назад'])
        self.click('Назад'); self.assertEqual(self.screen()['text'],REGISTRATION_PROMPT)
        self.send('synthetic@example.org synthetic nickname'); start=len(self.api.messages); self.click('Отправить')
        all_messages=self.client_messages(start)
        self.assertEqual(len(all_messages),1); self.assertEqual(all_messages[0]['text'],REGISTRATION_LINKS)
        self.assertEqual(self.titles(),['Подписаться на канал','Вступить в закрытый чат','Я подписался','Назад'])
        self.frame('registration links')
        urls=[b['url'] for row in self.screen()['reply_markup']['inline_keyboard'] for b in row if 'url' in b]
        self.assertEqual(urls,[self.s.channel_url,self.s.private_chat_invite_url])
        start=len(self.api.messages); self.click('Я подписался')
        self.assertEqual([m['text'] for m in self.client_messages(start)],[REGISTRATION_SENT])
        self.frame('registration membership accepted'); self.assertNotIn('reply_markup',self.screen())
        self.send('/start'); self.assertEqual(self.screen()['text'],MENU_TEXT)
        self.assertEqual(len(self.tx(lambda r:r.list_tickets(owner_id=30))),1)
        self.assertEqual(self.tx(lambda r:r.get_ticket(1,30))['status'],'ready_registration')
        self.assertFalse(any(p.get('chat_id')==self.s.channel_chat_id for _,p in self.api.calls))

    def test_membership_negative_error_retry_success_always_visible_without_duplicates(self):
        self.configured(); self.click('Стать партнёром'); self.send('synthetic@example.org any'); self.click('Отправить')
        for value,expected in [({'status':'left'},'не удалось подтвердить вступление в закрытый чат'),
                               (TelegramError(429,2,rejected=True),'недоступна'),
                               ({'status':'restricted','is_member':False},'не удалось подтвердить'),
                               ({'status':'member'},REGISTRATION_SENT)]:
            self.api.member=value; start=len(self.api.messages); self.click('Я подписался')
            messages=self.client_messages(start)
            self.assertEqual(len(messages),1); self.assertIn(expected,messages[0]['text'])
            self.assertNotIn('проверки канала',messages[0]['text'])
            self.assertNotIn('готова к ручной',messages[0]['text'])
            if expected!=REGISTRATION_SENT:
                self.assertIn('Я подписался',self.titles())
        self.assertEqual(len(self.tx(lambda r:r.list_tickets())),1)

    def test_technical_landing_prompt_preview_receipt_order_and_all_back_steps(self):
        self.configured(); self.click('Тех проблема')
        self.assertEqual(self.frame('technical materials')['text'],TECHNICAL_LANDING)
        self.assertEqual(self.titles(),['Всё для старта','Другой вопрос','Назад'])
        self.assertIsNone(self.tx(lambda r:r.session(30))['draft_id'])
        self.click('Другой вопрос'); self.assertEqual(self.frame('technical input')['text'],QUESTION_PROMPT)
        self.assertEqual(self.titles(),['Назад']); self.click('Назад')
        self.assertEqual(self.screen()['text'],TECHNICAL_LANDING)
        self.click('Другой вопрос'); self.send('Synthetic technical issue',photo=[{'file_id':'TECH_PHOTO'}])
        self.send('Synthetic attempt'); self.frame('technical preview')
        self.assertEqual(self.titles(),['Отправить технический вопрос','Назад'])
        draft=self.tx(lambda r:r.session(30))['draft_id']
        self.click('Назад'); self.assertEqual(self.screen()['text'],QUESTION_PROMPT)
        self.send('',document={'file_id':'TECH_DOC'})
        self.assertIn('Synthetic technical issue',self.screen()['text']); start=len(self.api.messages)
        self.click('Отправить технический вопрос')
        self.assertEqual([m['text'] for m in self.client_messages(start)],[TECHNICAL_SENT])
        self.frame('technical receipt'); self.assertEqual(self.titles(),['Назад'])
        self.click('Назад'); self.assertEqual(self.screen()['text'],MENU_TEXT)
        self.assertEqual(self.tx(lambda r:r.get_ticket(1,30))['kind'],'technical')
        self.assertEqual(len(self.tx(lambda r:r.ticket_attachments(1,30))),2)
        self.assertEqual(self.tx(lambda r:r.get_draft(draft,30))['state'],'submitted')

    def test_traffic_explicit_no_answer_is_traffic_without_faq_consent_loop(self):
        self.configured(); self.click('Запуск трафика')
        self.assertEqual(self.frame('traffic materials')['text'],TRAFFIC_LANDING)
        self.assertEqual(self.titles(),['Смотреть','Нет ответа','Назад'])
        self.assertFalse(self.tx(lambda r:r._all('SELECT * FROM drafts')))
        self.click('Нет ответа'); self.assertEqual(self.frame('traffic input')['text'],TRAFFIC_QUESTION_PROMPT)
        self.click('Назад'); self.assertEqual(self.screen()['text'],TRAFFIC_LANDING)
        self.click('Нет ответа'); start=len(self.api.messages)
        update=self.send('Synthetic traffic question',document={'file_id':'TRAFFIC_DOC'})
        self.assertEqual([m['text'] for m in self.client_messages(start)],[TRAFFIC_SENT])
        self.frame('traffic receipt'); self.app.process(update); self.app.drain()
        self.assertEqual(len(self.tx(lambda r:r.list_tickets())),1)
        self.assertEqual(self.tx(lambda r:r.get_ticket(1,30))['kind'],'traffic')
        self.click('Назад'); self.assertEqual(self.screen()['text'],MENU_TEXT)

    def test_old_saved_url_drafts_do_not_reappear_at_landing_or_merge_with_new_intake(self):
        self.configured()
        def old(r):
            for kind in ('technical','traffic'):
                d=r.create_draft(30,kind)
                r.edit_draft(d,30,description='https://t.me/+SYNTHETIC_OLD_CONTEXT',step='preview')
        self.tx(old); self.restart()
        for kind,title,next_button in [('technical','Тех проблема','Другой вопрос'),('traffic','Запуск трафика','Нет ответа')]:
            self.send('/start'); start=len(self.api.messages); self.click(title)
            self.assertNotIn('SYNTHETIC_OLD_CONTEXT',json.dumps(self.client_messages(start)))
            self.assertIsNone(self.tx(lambda r:r.session(30))['draft_id'])
            self.click(next_button); self.assertEqual(self.screen()['text'],TRAFFIC_QUESTION_PROMPT if kind=='traffic' else QUESTION_PROMPT)
            self.send('New independent question')
            self.assertNotIn('SYNTHETIC_OLD_CONTEXT',self.screen()['text'])
        self.assertTrue(all('SYNTHETIC_OLD_CONTEXT' in d['description'] for d in self.tx(lambda r:r._all('SELECT * FROM drafts WHERE draft_id IN (1,2)'))))

    def test_materials_without_access_or_after_lost_rights_keep_other_question_available(self):
        self.configured(); self.api.member={'status':'left'}; self.click('Тех проблема')
        self.assertEqual(self.titles(),['Другой вопрос','Назад'])
        self.assertNotIn(self.s.start_materials_url,json.dumps(self.api.messages))
        self.click('Другой вопрос'); self.send('Issue without material access'); self.click('Отправить технический вопрос')
        self.assertEqual(self.screen()['text'],TECHNICAL_SENT)
        self.send('/start'); self.api.member={'status':'member'}; self.click('Запуск трафика',drain=False)
        self.app.drain(limit=2); self.api.own={'status':'member'}; start=len(self.api.messages); self.app.drain()
        self.assertNotIn(self.s.start_materials_url,json.dumps(self.client_messages(start)))
        self.assertEqual(self.titles(),['Нет ответа','Назад'])

    def test_started_form_back_resume_and_submit_work_after_off_without_new_ticket(self):
        self.configured(); self.click('Тех проблема'); self.click('Другой вопрос'); self.send('Started')
        self.enable(False); self.click('Назад'); self.assertEqual(self.screen()['text'],QUESTION_PROMPT)
        self.click('Назад'); self.click('Другой вопрос'); self.send('Completed after off')
        self.click('Отправить технический вопрос'); self.assertEqual(self.screen()['text'],TECHNICAL_SENT)
        self.click('Назад'); self.click('Запуск трафика'); self.click('Нет ответа')
        self.assertFalse(self.tx(lambda r:r._all("SELECT * FROM drafts WHERE kind='traffic'")))

    def test_anna_back_never_submits_and_new_branch_does_not_capture_old_input(self):
        self.configured(); self.click('Связаться с Оператором'); self.send('Saved Operator question')
        self.click('Назад'); self.click('Назад'); self.assertEqual(self.screen()['text'],MENU_TEXT)
        self.click('Запуск трафика'); self.send('Free FAQ question')
        self.assertEqual(self.tx(lambda r:r.get_draft(1,30))['description'],'Saved Operator question')
        self.assertFalse(self.tx(lambda r:r.list_tickets()))

    def test_delayed_membership_result_does_not_disable_newer_form_buttons(self):
        self.configured(); self.click('Стать партнёром'); self.send('synthetic@example.org any'); self.click('Отправить')
        self.click('Я подписался',drain=False); self.send('/start',drain=False); self.app.drain()
        menu=next(m for m in reversed(self.api.messages) if m['text']==MENU_TEXT)
        self.click('Связаться с Оператором',message=menu)
        self.assertIn('Опишите',self.screen()['text']); self.assertEqual(self.titles(),['Назад'])

    def test_walkthrough_collects_full_client_stream_for_human_visual_review(self):
        self.configured()
        self.click('Стать партнёром'); self.frame('registration prompt'); self.send('synthetic@example.org sample'); self.frame('registration preview')
        self.click('Отправить'); self.frame('registration links'); self.click('Я подписался'); self.frame('registration success'); self.send('/start')
        for title,next_button,submit in [('Тех проблема','Другой вопрос','Отправить технический вопрос'),('Запуск трафика','Нет ответа','Отправить')]:
            self.click(title); self.frame(title+' materials'); self.click(next_button); self.frame(title+' prompt')
            self.send('Synthetic example')
            if title=='Тех проблема':
                self.frame(title+' preview'); self.click(submit)
            self.frame(title+' success'); self.click('Назад')
        self.click('Связаться с Оператором'); self.frame('Operator prompt'); self.send('Synthetic question'); self.frame('Operator preview'); self.click('Отправить'); self.frame('Operator success')
        output=Path('/private/tmp/tg-assistant-client-corrections-walkthrough.json')
        output.write_text(json.dumps({'screens':self.frames,'all_client_messages':[{'text':m.get('text'), 'markup':m.get('reply_markup')} for m in self.api.messages if m['chat']['id']==30]},ensure_ascii=False,indent=2))
        output.chmod(0o600)
        texts=[m['text'] for m in self.api.messages if m['chat']['id']==30]
        for unwanted in ('готова к ручной регистрации','Уточнить email и ник','Обращение будет сохранено','Вложений:'):
            self.assertNotIn(unwanted,'\n'.join(texts))
        self.assertEqual(texts.count(TECHNICAL_SENT),1); self.assertEqual(texts.count(TRAFFIC_SENT),1); self.assertEqual(texts.count(REGISTRATION_SENT),1)

    def test_old_initial_outbox_and_old_registration_screen_coalesce_without_service_duplicate(self):
        self.configured()
        def old(r):
            d=r.create_draft(30,'registration');r.edit_draft(d,30,email='synthetic@example.org',nickname='old')
            t=r.confirm_draft(d,30,notifications={30:'client_receipt'})
            r.screen(30,'Заявка №1: ожидает членства. Email: synthetic@example.org','old-signup-screen',buttons=[('Я подписался','membership',{'ticket':t['ticket_id']}),('Уточнить email и ник','contacts',{'ticket':t['ticket_id']})])
        self.tx(old);start=len(self.api.messages);self.restart();self.app.drain()
        self.assertEqual([m['text'] for m in self.client_messages(start)],[REGISTRATION_LINKS])
        self.assertEqual(self.titles(),['Подписаться на канал','Вступить в закрытый чат','Я подписался','Назад'])
        self.click('Я подписался');self.assertEqual(self.screen()['text'],REGISTRATION_SENT)

    def test_old_readiness_outbox_and_queued_membership_result_do_not_duplicate_status(self):
        self.configured()
        def old(r):
            d=r.create_draft(30,'registration');r.edit_draft(d,30,email='synthetic@example.org',nickname='old')
            r.confirm_draft(d,30,notifications={});r.allow_membership_resource(self.s.private_chat_id,'registration_group')
            r.record_membership(30,self.s.private_chat_id,'member',ttl=300)
            r.change_status(1,'ready_registration',actor_id=30,event_key='old-ready',notifications={30:'client_status'})
            r.screen(30,'Закрытая группа: участие подтверждено. Заявка сохранена.','membership-result:old',buttons=[('Я подписался','membership_check',{}),('В меню','menu',{})])
        self.tx(old);start=len(self.api.messages);self.restart();self.app.drain()
        self.assertEqual([m['text'] for m in self.client_messages(start)],[REGISTRATION_SENT])
        self.assertNotIn('reply_markup',self.screen())

    def test_materials_back_goes_menu_and_registration_separate_fields_keep_email(self):
        self.configured()
        for title in ('Тех проблема','Запуск трафика'):
            self.click(title);self.click('Назад');self.assertEqual(self.screen()['text'],MENU_TEXT)
        self.click('Стать партнёром');self.send('synthetic@example.org');self.assertEqual(self.titles(),['Назад'])
        self.click('Назад');self.assertEqual(self.screen()['text'],REGISTRATION_PROMPT)
        self.assertEqual(self.tx(lambda r:r.get_draft(1,30))['email'],'synthetic@example.org')
        self.send('synthetic@example.org any');self.assertEqual(self.titles(),['Отправить','Назад'])

    def test_ready_registration_reopen_and_restart_show_persisted_plain_success(self):
        self.configured();self.click('Стать партнёром');self.send('synthetic@example.org any');self.click('Отправить');self.click('Я подписался')
        for restart in (False,True):
            if restart:
                self.restart()
            self.send('/start');before=len(self.api.calls);self.click('Стать партнёром')
            self.assertEqual(self.screen()['text'],REGISTRATION_SENT);self.assertNotIn('reply_markup',self.screen())
            self.assertFalse(any(method in {'getChat','getChatMember'} for method,_ in self.api.calls[before:]))
        self.assertEqual(len(self.tx(lambda r:r.list_tickets(owner_id=30))),1)
        self.tx(lambda r:r.change_status(1,'in_progress',actor_id=20,event_key='manual-registration',notifications={}))
        self.send('/start');self.click('Стать партнёром');self.assertEqual(self.screen()['text'],REGISTRATION_SENT)
        self.tx(lambda r:self.app.router.registration_screen(r,30,1,result='error'))
        self.app.drain();self.assertIn('недоступна',self.screen()['text']);self.assertIn('Я подписался',self.titles())
