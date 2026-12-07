"""User-approved minimal UX on schema 7, with full storage and delivery guards."""
from dataclasses import replace
import json
import unittest

from tg_assistant.config import ConfigError, load_settings
from tg_assistant.router import BUSINESS_GREETING, MENU_TEXT, greeting_version
from tg_assistant.runtime import Application
from tg_assistant.telegram_api import TelegramError
import test_runtime as client
from test_telegram import ME, CONNECTION


class SimpleClientTests(unittest.TestCase):
    setUp = client.RuntimeTests.setUp
    tx = client.RuntimeTests.tx
    enable = client.RuntimeTests.enable
    send = client.RuntimeTests.send
    click = client.RuntimeTests.click
    query = client.RuntimeTests.query
    screen = client.RuntimeTests.screen
    restart = client.RuntimeTests.restart
    begin = client.RuntimeTests.begin

    def titles(self, message=None):
        return [b['text'] for row in (message or self.screen()).get('reply_markup', {}).get('inline_keyboard', []) for b in row]

    def materials(self):
        self.s = replace(self.s, start_materials_chat_id=-100123456, start_materials_url='https://t.me/c/123456/238')
        self.app = Application(self.storage, self.api, self.s, ME)

    def test_start_payloads_and_off_all_show_exactly_same_four_buttons(self):
        for enabled in (False, True):
            self.enable(enabled)
            for command in ('/start', '/start faq_done', '/start foreign', '/start expired', '/start replay'):
                self.send(command)
                self.assertEqual(self.screen()['text'], MENU_TEXT)
                self.assertEqual(self.titles(), ['Стать партнёром', 'Запуск трафика', 'Тех проблема', 'Связаться с Оператором'])
        self.assertFalse(self.tx(lambda r: r._all('SELECT * FROM drafts')))

    def test_business_first_version_exact_despite_old_greeting_no_context_persisted(self):
        self.enable()
        def old(r):
            r.business_chat(CONNECTION['id'],30,30)
            r.pause_business(CONNECTION['id'],30,paused=False)
            r._run('INSERT INTO business_greetings VALUES (?,?,?)',(CONNECTION['id'],30,r.absence()[1]))
        self.tx(old)
        self.send('DO_NOT_PERSIST',business=True,document={'file_id':'DO_NOT_TRANSFER'})
        msg=self.api.messages[-1]
        self.assertEqual(msg['text'], BUSINESS_GREETING)
        self.assertEqual([row[0]['text'] for row in msg['reply_markup']['inline_keyboard']],
                             ['Стать партнёром', 'Запуск трафика', 'Тех проблема', 'Связаться с Оператором'])
        self.assertFalse(self.tx(lambda r:r._all('SELECT * FROM handoffs')))
        self.assertFalse(self.tx(lambda r:r._all('SELECT * FROM attachments')))
        self.assertNotIn('DO_NOT_PERSIST',json.dumps(self.tx(lambda r:r._all('SELECT payload FROM outgoing_intents'))))
        self.restart(); self.send('Ещё',business=True)
        self.assertNotEqual(self.api.messages[-1]['text'], BUSINESS_GREETING)
        self.assertEqual(self.tx(lambda r:r.absence())[1],1)

    def test_registration_both_fields_single_send_and_resume_without_barrier(self):
        self.begin('Стать партнёром'); self.send('synthetic@example.org любой ник #')
        expected=self.screen()['text']
        self.assertNotIn('Вложени',expected); self.assertEqual(self.titles(),['Отправить','Назад'])
        self.send('/start'); self.click('Стать партнёром')
        self.assertEqual(self.screen()['text'],expected); self.assertEqual(self.titles(),['Отправить','Назад'])
        preview=self.screen(); update=self.click('Отправить'); self.app.process(update)
        self.click('Отправить',message=preview)
        self.assertEqual(len(self.tx(lambda r:r.list_tickets())),1)
        self.assertIn('Я подписался',self.titles())
        self.assertFalse([m for m,p in self.api.calls if m in {'getChat','getChatMember'}])

    def test_switch_traffic_does_not_feed_old_registration_then_restores_fields(self):
        self.begin('Стать партнёром'); self.send('synthetic@example.org saved')
        self.send('/start'); self.click('Запуск трафика')
        self.assertIsNone(self.tx(lambda r:r.session(30))['draft_id'])
        self.send('Свободный вопрос')
        self.assertIn('Передать вопрос Оператору',self.screen()['text'])
        self.assertEqual(self.tx(lambda r:r.get_draft(1,30))['email'],'synthetic@example.org')
        self.send('/start'); self.click('Стать партнёром')
        self.assertIn('saved',self.screen()['text']); self.assertEqual(self.titles(),['Отправить','Назад'])

    def test_simple_technical_append_screenshots_and_old_fields_survive(self):
        self.begin('Тех проблема'); self.send('Описание',photo=[{'file_id':'PHOTO'}]); self.send('Дополнение')
        d=self.tx(lambda r:r.session(30))['draft_id']
        self.tx(lambda r:r._run('INSERT INTO draft_details VALUES (?,?,?,?)',(d,'Старый этап',None,'Старая попытка')))
        self.restart(); self.send('/start'); self.click('Тех проблема')
        self.assertNotIn('Описание',self.screen()['text']); self.assertIn('Другой вопрос',self.titles())
        self.click('Другой вопрос'); self.send('',document={'file_id':'DOC'})
        text=self.screen()['text']
        for value in ('Описание','Дополнение','Старый этап','Старая попытка'):
            self.assertIn(value,text)
        self.assertNotIn('None',text); self.assertNotIn('Вложений',text)
        self.assertEqual(self.titles(),['Отправить технический вопрос','Назад'])
        self.click('Отправить технический вопрос')
        self.assertEqual([a['file_id'] for a in self.tx(lambda r:r.ticket_attachments(1,30))],['PHOTO','DOC'])

    def test_materials_branch_has_no_intake_and_requires_own_admin_and_live_member(self):
        self.materials(); self.enable(); self.send('/start'); self.click('Запуск трафика')
        self.assertIn('Смотреть',self.titles())
        self.assertFalse(self.tx(lambda r:r._all('SELECT * FROM drafts')))
        requests=[p for m,p in self.api.calls if m=='getChatMember']
        self.assertTrue(any(p['user_id']==10 for p in requests)); self.assertTrue(any(p['user_id']==30 for p in requests))
        self.assertTrue(all(p['chat_id']==-100123456 for p in requests))
        self.assertFalse(self.tx(lambda r:r._all("SELECT * FROM faq_cards WHERE approved_revision IS NOT NULL")))

    def test_material_denial_never_labels_user_non_partner_or_blocks_technical_ticket(self):
        self.materials(); self.api.member={'status':'left'}
        self.begin('Тех проблема')
        self.assertNotIn('Всё для старта',self.titles())
        self.send('Описание'); self.click('Отправить технический вопрос')
        self.assertEqual(self.tx(lambda r:r.get_ticket(1,30))['kind'],'technical')
        self.assertNotIn('не партнёр',json.dumps(self.api.messages,ensure_ascii=False))

    def test_material_delivery_rechecks_lost_membership_after_read_before_send(self):
        self.materials(); self.enable(); self.send('/start'); self.click('Запуск трафика',drain=False)
        self.app.drain(limit=1)  # callback acknowledgment
        self.app.drain(limit=1)  # positive read creates guarded link
        self.api.member={'status':'restricted','is_member':False}
        self.app.drain()
        self.assertNotIn(self.s.start_materials_url,json.dumps(self.api.messages))
        self.assertEqual(self.tx(lambda r:r.membership(30,self.s.start_materials_chat_id))['result'],'not_member')

    def test_material_retry_rechecks_admin_and_does_not_release_private_url(self):
        self.materials(); self.enable(); self.send('/start'); self.click('Запуск трафика',drain=False)
        self.app.drain(limit=2)
        self.api.error=TelegramError(429,10,rejected=True); self.app.drain()
        self.api.error=None; self.now+=11; self.api.own={'status':'member'}
        self.restart(); self.app.drain()
        self.assertNotIn(self.s.start_materials_url,json.dumps(self.api.messages))

    def test_material_resource_config_switch_and_off_suppress_pending_link(self):
        self.materials(); self.enable(); self.send('/start'); self.click('Запуск трафика',drain=False)
        self.app.drain(limit=2)
        self.s=replace(self.s,start_materials_chat_id=-100654321,start_materials_url='https://t.me/c/654321/238')
        self.restart(); self.app.drain()
        self.assertNotIn('https://t.me/c/123456/238',json.dumps(self.api.messages))
        self.send('/start'); self.click('Запуск трафика',drain=False); self.app.drain(limit=2)
        self.enable(False); self.app.drain()
        self.assertNotIn(self.s.start_materials_url,json.dumps(self.api.messages))

    def test_old_transfer_callback_owned_or_forwarded_never_creates_draft(self):
        self.enable(); self.send('/start')
        self.tx(lambda r:r.screen(30,'old','legacy-button',buttons=[('Подтвердить перенос','transfer',{})]))
        # Simulate a keyboard already delivered by the previous release.
        self.tx(lambda r:r._run("UPDATE outgoing_intents SET state='delivered',telegram_message_id=999 WHERE intent_key='legacy-button'"))
        token=self.tx(lambda r:r._one("SELECT payload FROM outgoing_intents WHERE intent_key='legacy-button'"))
        keyboard=json.loads(token['payload'])
        old={'chat':{'id':30,'type':'private'},'from':{'id':10},'message_id':999,**keyboard}
        self.click('Подтвердить перенос',message=old,user=31)
        self.click('Подтвердить перенос',message=old)
        self.assertEqual(self.screen()['text'],MENU_TEXT)
        self.assertFalse(self.tx(lambda r:r._all('SELECT * FROM drafts')))

    def test_private_url_config_validates_resource_and_stays_out_of_repr(self):
        s=load_settings(environ={'START_MATERIALS_CHAT_ID':'-100123456','START_MATERIALS_URL':'https://t.me/c/123456/238'})
        self.assertNotIn('https://t.me/c/',repr(s))
        for url in ('https://t.me/c/654321/238','https://t.me/public','http://t.me/c/123456/238'):
            with self.assertRaises(ConfigError):
                load_settings(environ={'START_MATERIALS_CHAT_ID':'-100123456','START_MATERIALS_URL':url})

    def test_main_menu_detaches_registration_input_but_preserves_fields(self):
        self.begin('Стать партнёром'); self.send('synthetic@example.org saved nickname')
        self.send('/start'); self.send('Неизвестный свободный вопрос')
        d=self.tx(lambda r:r.get_draft(1,30))
        self.assertEqual((d['email'],d['nickname']),('synthetic@example.org','saved nickname'))
        self.send('/start'); self.click('Стать партнёром')
        self.assertIn('saved nickname',self.screen()['text']); self.assertEqual(self.titles(),['Отправить','Назад'])

    def test_switch_back_restores_saved_anna_description_without_free_faq_overwrite(self):
        self.begin('Связаться с Оператором'); self.send('Сохранённое описание')
        self.send('/menu'); self.send('Неизвестный свободный вопрос')
        self.assertEqual(self.tx(lambda r:r.get_draft(1,30))['description'],'Сохранённое описание')
        self.send('/menu'); self.click('Связаться с Оператором')
        self.assertIn('Сохранённое описание',self.screen()['text'])

    def test_queued_legacy_menu_and_preview_are_rendered_in_new_version_after_restart(self):
        self.begin('Стать партнёром'); self.send('synthetic@example.org nickname')
        draft=self.tx(lambda r:r.session(30))['draft_id']
        self.tx(lambda r:r.screen(30,'Legacy preview Вложений: 0','queued-old-preview',buttons=[('Отправить','submit',{'draft':draft}),('Исправить: Email','edit',{'field':'email'})]))
        self.restart(); before=len(self.api.messages); self.app.drain()
        self.assertNotIn('Legacy preview',json.dumps(self.api.messages[before:]))
        self.assertEqual(self.titles(),['Отправить','Назад'])
        self.tx(lambda r:r.screen(30,'Ссылка истекла','queued-old-menu',buttons=[('Стать партнёром','new',{'kind':'registration'}),('Мои заявки','tickets',{'after':0})]))
        self.restart(); self.app.drain()
        self.assertEqual(self.screen()['text'],MENU_TEXT); self.assertEqual(len(self.titles()),4)
        self.assertEqual(self.tx(lambda r:r.get_draft(draft,30))['nickname'],'nickname')
