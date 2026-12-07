"""User-authorized auto submission only after explicit traffic intake."""
import unittest
from unittest.mock import patch

import test_runtime as client
import test_client_screens as screens
from tg_assistant.router import TRAFFIC_QUESTION_PROMPT, TRAFFIC_SENT, REGISTRATION_SENT
from tg_assistant.storage import Repository, StateError


class DirectTrafficTests(unittest.TestCase):
    setUp=client.RuntimeTests.setUp
    tx=client.RuntimeTests.tx
    enable=client.RuntimeTests.enable
    send=client.RuntimeTests.send
    click=client.RuntimeTests.click
    query=client.RuntimeTests.query
    restart=client.RuntimeTests.restart
    configured=screens.ClientScreensTests.configured
    titles=screens.ClientScreensTests.titles
    client_messages=screens.ClientScreensTests.client_messages

    def screen(self):
        return next(m for m in reversed(self.api.messages) if m['chat']['id']==30 and 'text'in m and not m.get('business_connection_id'))

    def start_traffic(self):
        self.configured();self.tx(lambda r:r.ensure_user(20,direct_started=True))
        self.click('Запуск трафика');self.click('Нет ответа')
        self.assertEqual(self.screen()['text'],TRAFFIC_QUESTION_PROMPT)
        return self.tx(lambda r:r.session(30))['draft_id']

    def message(self,text=None,**fields):
        self.update+=1
        msg={'message_id':self.update,'date':self.now,'from':{'id':30},'chat':{'id':30,'type':'private'},**fields}
        if text is not None:msg['text']=text
        return {'update_id':self.update,'message':msg}

    def test_first_text_commits_once_and_sends_one_receipt_and_anna_notification(self):
        self.start_traffic();start=len(self.api.messages);update=self.send('Synthetic direct question')
        self.assertEqual([m['text'] for m in self.client_messages(start)],[TRAFFIC_SENT])
        self.assertNotIn('Synthetic direct question',self.screen()['text'])
        self.assertNotIn('Отправить',self.titles());self.assertEqual(self.titles(),['Назад'])
        self.assertTrue(any(m['chat']['id']==20 and 'Заявка №'in m.get('text','') for m in self.api.messages[start:]))
        before=self.tx(lambda r:r._all('SELECT * FROM ticket_events'));self.app.process(update);self.app.drain()
        self.assertEqual(self.tx(lambda r:r._all('SELECT * FROM ticket_events')),before)
        self.assertEqual(len(self.tx(lambda r:r.list_tickets(owner_id=30))),1)
        self.assertIsNone(self.tx(lambda r:r.session(30))['draft_id'])
        self.send('Another unrelated question');self.assertEqual(len(self.tx(lambda r:r.list_tickets(owner_id=30))),1)
        self.assertIn('Передать вопрос Оператору',self.screen()['text'])

    def test_files_before_text_back_restart_and_caption_are_saved_without_legacy_merge(self):
        draft=self.start_traffic();self.send('',document={'file_id':'BEFORE_TEXT'})
        self.assertEqual(self.screen()['text'],TRAFFIC_QUESTION_PROMPT)
        self.click('Назад');self.restart();self.click('Нет ответа')
        self.assertEqual(self.tx(lambda r:r.session(30))['draft_id'],draft)
        update=self.message(caption='Caption is the authorized question',photo=[{'file_id':'WITH_CAPTION'}])
        start=len(self.api.messages);self.app.process(update);self.app.drain()
        self.assertEqual([m['text'] for m in self.client_messages(start)],[TRAFFIC_SENT])
        self.assertEqual(self.tx(lambda r:r.get_ticket(1,30))['description'],'Caption is the authorized question')
        self.assertEqual([a['file_id'] for a in self.tx(lambda r:r.ticket_attachments(1,30))],['BEFORE_TEXT','WITH_CAPTION'])

    def test_invalid_input_and_file_limit_never_offer_send_and_allow_correction_after_off(self):
        draft=self.start_traffic();self.send('x'*1601,document={'file_id':'KEPT'})
        self.assertEqual(self.titles(),['Назад']);self.click('Назад')
        self.assertEqual(self.screen()['text'],TRAFFIC_QUESTION_PROMPT)
        for i in range(9):self.send('',document={'file_id':f'LIMIT_{i}'})
        self.send('',document={'file_id':'ELEVENTH'});self.assertEqual(self.titles(),['Назад'])
        self.click('Назад');self.enable(False);self.restart();self.send('Valid correction after off')
        self.assertEqual(self.tx(lambda r:r.get_ticket(1,30))['description'],'Valid correction after off')
        self.assertEqual(len(self.tx(lambda r:r.ticket_attachments(1,30))),10)
        self.send('/start');self.click('Запуск трафика');self.click('Нет ответа')
        self.assertIsNone(self.tx(lambda r:r.session(30))['draft_id'])
        self.assertEqual(len(self.tx(lambda r:r._all('SELECT * FROM drafts'))),1)

    def test_legacy_preview_and_unconsented_traffic_are_not_reused_for_auto_submission(self):
        self.configured()
        def old(r):
            for step in ('client_preview','unknown'):
                d=r.create_draft(30,'traffic');r.edit_draft(d,30,description='Legacy text requiring its own approval',step=step)
                r.add_attachment(d,30,'document',f'LEGACY_{step}')
        self.tx(old);self.restart();self.click('Запуск трафика');self.click('Нет ответа')
        self.send('New explicit traffic question')
        t=self.tx(lambda r:r.get_ticket(1,30))
        self.assertEqual(t['description'],'New explicit traffic question');self.assertEqual(self.tx(lambda r:r.ticket_attachments(1,30)),[])
        for i in (1,2):
            d=self.tx(lambda r:r.get_draft(i,30));self.assertEqual(d['state'],'editing');self.assertIn('Legacy',d['description'])

    def test_delivered_legacy_preview_callback_keeps_explicit_submit_after_restart(self):
        self.configured()
        def old(r):
            d=r.create_draft(30,'traffic');r.edit_draft(d,30,description='Legacy explicitly approved text',step='client_preview')
            r.update_session(30,draft_id=d);self.app.router._draft(r,30,d)
        self.tx(old);self.app.drain();self.restart();self.click('Отправить')
        self.assertEqual(self.tx(lambda r:r.get_ticket(1,30))['description'],'Legacy explicitly approved text')

    def test_legacy_preview_can_finish_after_off_but_never_auto_submits(self):
        self.configured()
        def old(r):
            d=r.create_draft(30,'traffic');r.edit_draft(d,30,description='Legacy after off',step='client_preview')
        self.tx(old);self.enable(False);self.click('Запуск трафика');self.click('Нет ответа')
        self.assertEqual(self.titles(),['Отправить','Назад']);self.assertFalse(self.tx(lambda r:r.list_tickets()))
        self.click('Отправить');self.assertEqual(self.tx(lambda r:r.get_ticket(1,30))['description'],'Legacy after off')

    def test_auto_save_rolls_back_all_rows_and_replay_after_restart_saves_once(self):
        draft=self.start_traffic();update=self.message('Atomic traffic question',document={'file_id':'ATOMIC_FILE'})
        offset=self.storage.next_offset
        with patch.object(Repository,'confirm_draft',side_effect=StateError):
            with self.assertRaises(StateError):self.app.process(update)
        self.assertEqual(self.storage.next_offset,offset)
        self.assertIsNone(self.tx(lambda r:r.get_draft(draft,30))['description'])
        self.assertFalse(self.tx(lambda r:r.draft_attachments(draft,30)))
        self.restart();self.app.process(update);self.app.drain();self.app.process(update);self.app.drain()
        self.assertEqual(len(self.tx(lambda r:r.list_tickets())),1)
        self.assertEqual(len(self.tx(lambda r:r.ticket_events(1,30))),1)
        self.assertEqual(len(self.tx(lambda r:r.ticket_attachments(1,30))),1)

    def test_pending_old_success_screen_and_initial_receipt_for_ready_ticket_have_no_markup(self):
        self.configured();self.click('Стать партнёром');self.send('synthetic@example.org any');self.click('Отправить');self.click('Я подписался')
        self.assertNotIn('reply_markup',self.screen())
        def queued(r):
            r.screen(30,REGISTRATION_SENT,'old-terminal-screen',buttons=[('Назад','back',{'to':'menu'})])
        self.tx(queued);start=len(self.api.messages);self.app.drain()
        messages=self.client_messages(start);self.assertEqual(len(messages),1);self.assertNotIn('reply_markup',messages[0])
        self.tx(lambda r:r.enqueue(r.ticket_events(1,30)[0]['event_id'],30,'client_receipt'))
        start=len(self.api.messages);self.app.drain();messages=self.client_messages(start)
        self.assertEqual([m['text'] for m in messages],[REGISTRATION_SENT]);self.assertNotIn('reply_markup',messages[0])
        # Real old readiness outbox coverage lives in test_client_screens; every
        # newly generated ready/in-progress screen is also terminal on reopen.
        self.send('/start');self.click('Стать партнёром');self.assertNotIn('reply_markup',self.screen())
