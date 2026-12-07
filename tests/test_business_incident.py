"""Synthetic Business incident: native greeting, safe retries and delivery reasons."""
from dataclasses import replace
import json
import unittest
from unittest.mock import patch

import test_runtime as client
from test_telegram import ME, CONNECTION
from tg_assistant.runtime import Application, IncomingBusinessRetry, serve
from tg_assistant.router import BUSINESS_GREETING
from tg_assistant.storage import StateError


class BusinessIncidentTests(unittest.TestCase):
    setUp=client.RuntimeTests.setUp
    tx=client.RuntimeTests.tx
    enable=client.RuntimeTests.enable
    send=client.RuntimeTests.send
    restart=client.RuntimeTests.restart

    def configure(self):
        self.s=replace(self.s,direct_audience='open',business_audience='selected')
        self.app=Application(self.storage,self.api,self.s,ME);self.enable()

    def owner(self,*,offline=False,drain=True,**extra):
        self.update+=1
        msg={'message_id':self.update,'date':self.now,'from':{'id':20},'chat':{'id':32,'type':'private'},
             'business_connection_id':CONNECTION['id'],'text':'Synthetic owner action',**extra}
        if offline:msg['is_from_offline']=True
        self.app.process({'update_id':self.update,'business_message':msg})
        if drain:self.app.drain()

    def job(self,number=1):
        return self.tx(lambda r:r._one('SELECT * FROM outgoing_intents WHERE intent_id=?',(number,)))

    def test_builtin_owner_never_takes_over_before_after_same_batch_or_restart(self):
        for order in ('before','after','separate','restart'):
            with self.subTest(order=order):
                c=type(self)();c.setUp()
                try:
                    c.configure()
                    if order=='before':c.owner(offline=True,drain=False)
                    c.send('Synthetic new client',user=32,business=True,drain=order=='separate')
                    c.owner(offline=True,drain=False)
                    if order=='restart':c.restart()
                    c.app.drain()
                    self.assertEqual([m['text'] for m in c.api.messages],[BUSINESS_GREETING])
                    self.assertFalse(c.tx(lambda r:r.is_business_paused(CONNECTION['id'],32)))
                    c.tx(lambda r:r.pause_business(CONNECTION['id'],32,paused=True,origin='manual'))
                    before=c.tx(lambda r:r._one('SELECT * FROM business_chats WHERE chat_id=32'))
                    c.owner(offline=True)
                    self.assertEqual(c.tx(lambda r:r._one('SELECT * FROM business_chats WHERE chat_id=32')),before)
                finally:c.doCleanups()

    def test_real_owner_same_batch_still_pauses_and_local_refusal_makes_no_api_call(self):
        self.configure();self.send('Client question',user=32,business=True,drain=False)
        self.owner(drain=False);before=len(self.api.calls);self.app.drain()
        self.assertEqual(len(self.api.calls),before);self.assertFalse(self.api.messages)
        self.assertEqual((self.job()['state'],self.job()['error_code'],self.job()['error_kind']),('failed',400,'business_local_paused'))
        self.assertTrue(self.tx(lambda r:r.is_business_paused(CONNECTION['id'],32)))
        self.owner(offline=True);self.assertTrue(self.tx(lambda r:r.is_business_paused(CONNECTION['id'],32)))

    def test_bot_outgoing_and_client_offline_flag_do_not_impersonate_owner(self):
        self.configure();self.owner(sender_business_bot={'id':10});self.assertFalse(self.tx(lambda r:r._all('SELECT * FROM business_chats')))
        self.send('Scheduled client question',user=32,business=True,is_from_offline=True)
        self.assertEqual(self.api.messages[-1]['text'],BUSINESS_GREETING)
        self.enable(False);self.owner(offline=True);self.send('After off',user=33,business=True)
        self.assertEqual(len(self.api.messages),1)

    def retry_case(self,error):
        self.configure();base=self.api.call
        self.update+=1;u={'update_id':self.update,'business_message':{'message_id':self.update,'date':self.now,
            'from':{'id':32},'chat':{'id':32,'type':'private'},'business_connection_id':CONNECTION['id'],'text':'Unique unsaved body'}}
        offset=self.storage.next_offset
        def fail(method,**params):
            if method=='getBusinessConnection':raise error
            return base(method,**params)
        with patch.object(self.api,'call',side_effect=fail):
            with self.assertRaises(IncomingBusinessRetry):self.app.process(u)
        self.assertEqual(self.storage.next_offset,offset)
        self.assertFalse(self.tx(lambda r:r._all('SELECT * FROM telegram_updates')))
        self.assertFalse(self.tx(lambda r:r._all('SELECT * FROM business_chats')))
        self.restart();self.app.process(u);self.app.drain();self.app.process(u);self.app.drain()
        self.assertEqual([m['text'] for m in self.api.messages],[BUSINESS_GREETING])

    def test_incoming_transport_read_never_acks_and_restart_can_replay(self):
        self.retry_case(client.TelegramError())

    def test_incoming_429_never_acks(self):
        self.retry_case(client.TelegramError(429,7,rejected=True))

    def test_incoming_503_never_acks(self):
        self.retry_case(client.TelegramError(503,rejected=True))

    def test_single_serve_stops_batch_and_retries_same_offset_with_retry_after(self):
        self.configure();base=self.api.call;offsets=[];reads=[0];waits=[];events=[]
        direct=lambda i,user:{'update_id':i,'message':{'message_id':i,'date':self.now,'from':{'id':user},'chat':{'id':user,'type':'private'},'text':'/start'}}
        business={'update_id':2,'business_message':{'message_id':2,'date':self.now,'from':{'id':32},'chat':{'id':32,'type':'private'},'business_connection_id':CONNECTION['id'],'text':'Unstored private input'}}
        def api(method,**params):
            if method=='getUpdates':
                offsets.append(params['offset'])
                self.assertEqual(len(offsets),1)
                return [direct(1,31),business,direct(3,33)]
            if method=='getBusinessConnection':
                reads[0]+=1
                if reads[0]==1:raise client.TelegramError(429,7,rejected=True)
            return base(method,**params)
        def backoff(delay):
            waits.append(delay);self.assertEqual(self.storage.next_offset,2)
            self.assertFalse(self.tx(lambda r:r._one('SELECT 1 FROM telegram_updates WHERE update_id=3')))
        self.api.call=api;serve(self.app,stop=lambda:self.storage.next_offset>=4,sleep=backoff,emit=events.append);self.app.drain()
        self.assertEqual(offsets,[0]);self.assertEqual(waits,[7])
        self.assertEqual(events[0]['event'],'business_connection_retry')
        self.assertNotIn('Unstored private input',json.dumps(events));self.assertNotIn(CONNECTION['id'],json.dumps(events))
        self.assertEqual(len([m for m in self.api.messages if m.get('business_connection_id')]),1)

    def test_known_owner_read_retry_holds_queued_intro_and_restart_fetches_owner_first(self):
        for offline,restart in ((False,False),(True,False),(False,True)):
            with self.subTest(offline=offline,restart=restart):
                c=type(self)();c.setUp()
                try:
                    c.configure();c.send('Client before owner',user=32,business=True,drain=False)
                    owner={'update_id':2,'business_message':{'message_id':2,'date':c.now,'from':{'id':20},'chat':{'id':32,'type':'private'},'business_connection_id':CONNECTION['id'],'text':'Owner action'}}
                    if offline:owner['business_message']['is_from_offline']=True
                    base=c.api.call;reads=[0];interrupted=[False]
                    def api(method,**params):
                        if method=='getUpdates':return [owner]
                        if method=='getBusinessConnection':
                            reads[0]+=1
                            if reads[0]==1:raise client.TelegramError(503,rejected=True)
                        return base(method,**params)
                    def wait(delay):
                        self.assertEqual(c.storage.next_offset,2);self.assertFalse(c.api.messages)
                        if restart:interrupted[0]=True
                    c.api.call=api
                    serve(c.app,stop=lambda:interrupted[0] or c.storage.next_offset>=3,sleep=wait)
                    if restart:
                        self.assertEqual(c.job()['state'],'pending');c.restart();interrupted[0]=False
                        serve(c.app,stop=lambda:c.storage.next_offset>=3,sleep=wait)
                    c.app.drain()
                    self.assertEqual(c.tx(lambda r:r.is_business_paused(CONNECTION['id'],32)),not offline)
                    self.assertEqual(len(c.api.messages),1 if offline else 0)
                    if offline:self.assertEqual(c.api.messages[0]['text'],BUSINESS_GREETING)
                finally:c.doCleanups()

    def test_permanent_read_rejection_and_revoked_or_foreign_owner_stay_fail_closed(self):
        self.configure();base=self.api.call
        for code in (400,403):
            def fail(method,**params):
                if method=='getBusinessConnection':raise client.TelegramError(code,rejected=True)
                return base(method,**params)
            with patch.object(self.api,'call',side_effect=fail):self.send('Permanent rejection',user=32,business=True)
        for conn in ({**CONNECTION,'user':{'id':999}}, {**CONNECTION,'rights':{'can_reply':False}}, {**CONNECTION,'is_enabled':False}):
            self.api.connection=conn;self.send('Revoked',user=32,business=True)
        self.assertFalse(self.api.messages);self.assertFalse(self.tx(lambda r:r._all('SELECT * FROM business_chats')))
        self.assertEqual(self.storage.next_offset,self.update+1)

    def test_future_local_reasons_and_api_reasons_are_distinct_without_api_descriptions(self):
        cases=[('off','business_local_off'),('generation','business_local_generation'),('owner','business_local_owner'),
               ('rights','business_local_can_reply'),('disabled','business_local_disabled'),('scope','business_local_scope'),
               ('api_send','business_send_api_reject'),('api_connection','business_connection_api_reject')]
        for mode,reason in cases:
            with self.subTest(mode=mode):
                c=type(self)();c.setUp()
                try:
                    c.configure();c.send('Question',user=32,business=True,drain=False);base=c.api.call
                    if mode=='off':c.enable(False)
                    elif mode=='generation':c.enable(False);c.enable(True)
                    elif mode=='owner':c.api.connection={**CONNECTION,'user':{'id':999}}
                    elif mode=='rights':c.api.connection={**CONNECTION,'rights':{'can_reply':False}}
                    elif mode=='disabled':c.api.connection={**CONNECTION,'is_enabled':False}
                    elif mode=='scope':c.api.connection={**CONNECTION,'id':'foreign_scope'}
                    elif mode=='api_send':c.api.error=client.TelegramError(400,rejected=True)
                    elif mode=='api_connection':
                        def fail(method,**params):
                            if method=='getBusinessConnection':raise client.TelegramError(400,rejected=True)
                            return base(method,**params)
                        c.api.call=fail
                    c.app.drain();j=c.job();self.assertEqual((j['state'],j['error_code'],j['error_kind']),('failed',400,reason))
                    self.assertNotIn('Question',j['error_kind'])
                    if mode!='api_send':self.assertFalse(any(m=='sendMessage' for m,p in c.api.calls))
                finally:c.doCleanups()

    def test_full_intro_only_on_new_inbound_after_confirmed_failure_and_old_row_unchanged(self):
        self.configure();self.api.error=client.TelegramError(400,rejected=True);self.send('First',user=32,business=True)
        # A stored pre-upgrade 400 must stay unchanged, yet qualify after an
        # explicitly authorized resume; implicit owner greetings cannot resume it.
        self.tx(lambda r:r._run("UPDATE outgoing_intents SET error_kind='permanent_rejection' WHERE intent_id=1"))
        self.tx(lambda r:r.pause_business(CONNECTION['id'],32,paused=True,origin='automatic'))
        self.owner(offline=True);self.assertTrue(self.tx(lambda r:r.is_business_paused(CONNECTION['id'],32)))
        self.tx(lambda r:r.pause_business(CONNECTION['id'],32,paused=False,origin='manual'))
        failed=self.job();self.assertFalse(self.api.messages)
        self.api.error=None;self.send('New authorized inbound',user=32,business=True)
        self.assertEqual([m['text'] for m in self.api.messages],[BUSINESS_GREETING]);self.assertEqual(self.job(),failed)
        self.send('Third',user=32,business=True);self.assertNotEqual(self.api.messages[-1]['text'],BUSINESS_GREETING)

    def test_mixed_failed_and_uncertain_initial_attempts_never_repeat_full_intro(self):
        self.configure();self.api.error=client.TelegramError(400,rejected=True);self.send('First',user=32,business=True)
        self.api.error=client.TelegramError();self.send('Second',user=32,business=True)
        self.assertEqual(self.job(2)['state'],'uncertain')
        self.api.error=None;self.send('Third',user=32,business=True)
        self.assertNotEqual(self.api.messages[-1]['text'],BUSINESS_GREETING)
        self.assertEqual(self.job(2)['state'],'uncertain')

    def test_initial_pending_retry_claimed_sending_uncertain_or_delivered_blocks_full_intro(self):
        for state in ('pending','retry','claimed','sending','uncertain','delivered'):
            with self.subTest(state=state):
                c=type(self)();c.setUp()
                try:
                    c.configure();c.send('First',user=32,business=True,drain=False)
                    def setstate(r):
                        leased=state in {'claimed','sending'}
                        r._run('UPDATE outgoing_intents SET state=?,lease_token=?,lease_until=?,telegram_message_id=?,available_at=? WHERE intent_id=1',
                               (state,'synthetic_lease' if leased else None,c.now+600 if leased else None,555 if state=='delivered' else None,c.now+100))
                    c.tx(setstate);before=c.job();c.send('Second',user=32,business=True,drain=False)
                    payload=c.tx(lambda r:r._one('SELECT payload FROM outgoing_intents WHERE intent_id=2'))
                    self.assertNotEqual(json.loads(payload['payload'])['text'],BUSINESS_GREETING);self.assertEqual(c.job(),before)
                finally:c.doCleanups()

    def test_reason_is_whitelisted_business_only_and_default_direct_errors_remain(self):
        self.configure();self.send('/start',user=32,drain=False)
        def reject(r):
            job=r.claim_intent();r.begin_intent(job)
            with self.assertRaises(StateError):r.finish_intent(job,'permanent_rejection',code=400,reason='unsafe arbitrary text')
            with self.assertRaises(StateError):r.finish_intent(job,'permanent_rejection',code=400,reason='business_local_paused')
            r.finish_intent(job,'permanent_rejection',code=400)
        self.tx(reject);self.assertEqual(self.job()['error_kind'],'permanent_rejection')
