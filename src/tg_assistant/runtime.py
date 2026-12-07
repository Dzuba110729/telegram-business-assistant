"""Pilot application, durable workers and long polling. No network on import."""

import json
import secrets
import time

from tg_assistant.router import (Router, STATUS, BUSINESS_GREETING, MENU_TEXT, REGISTRATION_LINKS,
                                 REGISTRATION_SENT, TECHNICAL_SENT, TRAFFIC_SENT)
from tg_assistant.runtime_store import BusinessRepository, ClientRepository, digest
from tg_assistant.telegram_api import TelegramError
from tg_assistant.telegram_test import check_receiver, valid_connection, TestModeError
from tg_assistant.faq import Catalog

ALLOWED_UPDATES = ['message', 'business_connection', 'business_message', 'callback_query',
                   'my_chat_member', 'chat_member']


class MaterialsUnavailable(TelegramError):
    pass


class FAQUnavailable(TelegramError):
    """A local publication/access guard denied delivery; never retry its text."""

class IncomingBusinessRetry(TelegramError):
    """A read failed before this update could be safely acknowledged."""

class BusinessGuardDenied(TelegramError):
    def __init__(self, reason):
        self.reason=reason
        super().__init__(400,rejected=True)

def business_local_reason(r, job, scope):
    enabled,generation=r.absence()
    if not enabled:return 'business_local_off'
    if job['business_generation']!=generation:return 'business_local_generation'
    if r.is_business_paused(scope,job['user_id']):return 'business_local_paused'
    return None

def business_connection_reason(connection, scope, settings):
    if not isinstance(connection,dict):return 'business_local_connection'
    if connection.get('id')!=scope:return 'business_local_scope'
    owner=connection.get('user')
    if not isinstance(owner,dict) or type(owner.get('id')) is not int or owner['id']!=settings.anna_telegram_id:return 'business_local_owner'
    if connection.get('is_enabled') is not True:return 'business_local_disabled'
    if not isinstance(connection.get('rights'),dict) or connection['rights'].get('can_reply') is not True:return 'business_local_can_reply'
    if not valid_connection(connection,settings):return 'business_local_connection'
    return None

def failure(error):
    if not error.rejected:
        return 'uncertain'
    if error.code == 429:
        return 'rate_limit'
    if 500 <= error.code <= 599:
        return 'temporary_rejection'
    if 400 <= error.code <= 499:
        return 'permanent_rejection'
    return 'uncertain'


def membership_result(member):
    status = member.get('status') if isinstance(member, dict) else None
    if status in {'creator', 'administrator', 'member'} or (status == 'restricted' and member.get('is_member') is True):
        return 'member'
    if status in {'left', 'kicked'} or (status == 'restricted' and member.get('is_member') is False):
        return 'not_member'
    return 'unknown'


def pilot_preflight(api, settings):
    me = check_receiver(api, settings)
    if settings.business_audience == 'selected':
        # There is no API to enumerate current connections. A stale pilot pin
        # must not prevent receiving the first new scope. Each Business event
        # and each pending send validates its own exact scope before use.
        return me
    connection = api.call('getBusinessConnection', business_connection_id=settings.test_business_connection_id)
    if not valid_connection(connection, settings) or connection.get('id') != settings.test_business_connection_id:
        raise TestModeError('Пилот: Business-подключение не подтверждено для Оператора.')
    return me


class Application:
    def __init__(self, storage, api, settings, me, *, faq=None):
        self.storage, self.api, self.settings, self.me = storage, api, settings, me
        self.router = Router(settings, me, faq=faq)
        self.audience = self.router.audience

    def recovery_notice(self):
        # Durable aggregate notices; exclude monitoring intents from their own
        # failure count so an unavailable Operator cannot cause an alert feedback loop.
        with self.storage.transaction() as repo:
            r = ClientRepository(repo)
            state = r._one('SELECT * FROM operational_state WHERE singleton=1')
            queues = r._one("SELECT count(*) n FROM outbox WHERE state IN ('failed','uncertain')")['n']
            queues += r._one("SELECT count(*) n FROM outgoing_intents WHERE state IN ('failed','uncertain') AND intent_key NOT LIKE 'poll-recovery:%' AND intent_key NOT LIKE 'delivery-alert:%'")['n']
            recovery = state['poll_errors'] > state['notified_poll_errors']
            alert = queues > state['last_queue_alert_count']
            if recovery or alert:
                r.ensure_user(self.settings.anna_telegram_id)
                r.operator_id = self.settings.anna_telegram_id
                if recovery:
                    text = f"Polling снова получил успешный ответ Telegram. Ошибок с начала учёта: {state['poll_errors']}. Отказов/неизвестных доставок в очередях: {queues}. Подробности — «Состояние сервиса»."
                    key = f"poll-recovery:{state['poll_errors']}"
                else:
                    text = f"В очередях накопились отказы или неизвестные результаты доставки: {queues}. Откройте «Доставка сообщений» и «Состояние сервиса». Автоматического повтора неизвестных отправок нет."
                    key = f"delivery-alert:{state['queue_alert_sequence'] + 1}"
                r.intent(self.settings.anna_telegram_id, 'sendMessage',
                         {'chat_id': self.settings.anna_telegram_id, 'text': text}, key)
            r._run('UPDATE operational_state SET notified_poll_errors=?,last_queue_alert_count=?,queue_alert_sequence=queue_alert_sequence+? WHERE singleton=1',
                   (state['poll_errors'], queues, int(alert)))

    def process(self, update):
        connection = None
        msg = update.get('business_message', {})
        query = update.get('callback_query', {})
        button_message = query.get('message', {})
        if button_message.get('business_connection_id'):
            msg = button_message
            user = query.get('from', {})
            eligible = (user.get('id') == msg.get('chat', {}).get('id') and not user.get('is_bot')
                        and msg.get('from', {}).get('id') == self.settings.anna_telegram_id
                        and msg.get('sender_business_bot', self.me).get('id') == self.me['id'])
        else:
            sender = msg.get('from', {})
            eligible = (sender.get('id') in {self.settings.anna_telegram_id, msg.get('chat', {}).get('id')}
                        and not sender.get('is_bot') and not msg.get('sender_business_bot'))
        if (update['update_id'] >= self.storage.next_offset and eligible
                and self.audience.business(msg.get('business_connection_id'), msg.get('chat', {}).get('id'))):
            try:
                connection = self.api.call('getBusinessConnection', business_connection_id=msg['business_connection_id'])
            except TelegramError as error:
                if not error.rejected or error.code==429 or 500<=error.code<600:
                    raise IncomingBusinessRetry(error.code,error.retry_after,rejected=error.rejected) from None
                # Permanent rejection remains fail closed; no trusted cache.
        result = self.storage.process_update(update['update_id'], lambda repo: self.router.handle(repo, update, connection=connection))
        if self.router.pending_questions:
            with self.storage.transaction(write=False) as repo:
                self.router.prune_pending(repo)
        return result

    def drain(self, *, limit=100, stop=lambda: False):
        """Bounded work per poll to keep updates and shutdown responsive."""
        for _ in range(limit):
            if stop():
                return
            sent_intent = self._intent()
            if stop():
                return
            sent_event = self._outbox()
            if not sent_intent and not sent_event:
                return

    def _intent(self):
        with self.storage.transaction() as repo:
            r = ClientRepository(repo)
            r.cleanup_handoffs()
            if isinstance(self.router.faq, Catalog):
                self.router.faq.sync(r, self.settings)
            job = r.claim_intent(lease_seconds=600)
        if not job:
            return False
        self.router.key, self.router.sequence = f"intent:{job['intent_id']}", 0
        params = json.loads(job['payload'])
        ui_version = params.pop('_client_ui',None)
        if params.get('text')==REGISTRATION_SENT and not params.get('business_connection_id'):
            # Queued success screens from the previous UI must also be terminal.
            params.pop('reply_markup',None)
        materials = {key: params.pop(key) for key in tuple(params) if key.startswith('_materials_')}
        # Retire pending legacy transfer screens before their private content can escape.
        with self.storage.transaction() as repo:
            r = ClientRepository(repo)
            legacy = r._one("SELECT 1 FROM client_buttons WHERE intent_id=? AND action IN ('handoff','transfer')", (job['intent_id'],))
            menu = r._one("SELECT 1 FROM client_buttons WHERE intent_id=? AND action='new'", (job['intent_id'],))
            preview = r._one("SELECT arguments FROM client_buttons WHERE intent_id=? AND action='submit'", (job['intent_id'],))
            old_preview = preview and ui_version != 3
            old_menu = menu and r._one("SELECT 1 FROM client_buttons WHERE intent_id=? AND action IN ('tickets','resume','handoff')", (job['intent_id'],)) and params.get('text') != MENU_TEXT and not params.get('business_connection_id')
            old_registration = r._one("SELECT arguments FROM client_buttons WHERE intent_id=? AND action='membership'",(job['intent_id'],)) if ui_version != 3 else None
            old_materials = bool(materials) and ui_version != 3
            old_membership_result = ui_version != 3 and job['intent_key'].startswith('membership-result:') and params.get('text','').startswith('Закрытая группа:')
            if legacy or old_menu or old_preview or old_registration or old_materials or old_membership_result:
                r.begin_intent(job)
                r.finish_intent(job, 'permanent_rejection', code=400)
                if old_registration:
                    ticket = json.loads(old_registration['arguments']).get('ticket')
                    if ticket is not None:
                        pending=r._one("SELECT 1 FROM outbox o JOIN ticket_events e USING(event_id) WHERE e.ticket_id=? AND o.recipient_id=? AND o.template_key='client_receipt' AND o.state IN ('pending','retry')",(ticket,job['user_id']))
                        if not pending:
                            self.router.registration_screen(r,job['user_id'],ticket)
                elif old_materials:
                    if r.session(job['user_id'])['revision']==materials.get('_materials_revision'):
                        self.router.materials_screen(r,job['user_id'],materials.get('_materials_branch','traffic'),accessible=r.has_access(job['user_id'],materials.get('_materials_resource')))
                elif old_membership_result:
                    t=r._one("SELECT ticket_id,status FROM tickets WHERE user_id=? AND kind='registration' AND status NOT IN ('closed','completed')",(job['user_id'],))
                    if t:
                        pending=r._one("SELECT 1 FROM outbox o JOIN ticket_events e USING(event_id) WHERE e.ticket_id=? AND o.recipient_id=? AND o.template_key='client_status' AND e.status='ready_registration' AND o.state IN ('pending','retry')",(t['ticket_id'],job['user_id']))
                        if not pending:
                            self.router.registration_screen(r,job['user_id'],t['ticket_id'],result='member' if t['status'] in {'ready_registration','in_progress'} else 'not_member')
                elif old_preview:
                    draft = json.loads(preview['arguments']).get('draft')
                    if r.session(job['user_id'])['draft_id'] == draft:
                        self.router._draft(r, job['user_id'], draft)
                else:
                    self.router._menu(r, job['user_id'])
                return True
        if params.get('business_connection_id') and any('?start=' in b.get('url', '') for row in params.get('reply_markup', {}).get('inline_keyboard', []) for b in row):
            params['text'] = BUSINESS_GREETING
            params.pop('reply_markup', None)
        # Revalidate the current audience, including tasks queued before a rollout change.
        allowed = self.audience.direct(job['user_id'])
        ticket = None
        if job['ticket_id'] is not None:
            with self.storage.transaction(write=False) as repo:
                ticket = repo._one('SELECT user_id FROM tickets WHERE ticket_id=?', (job['ticket_id'],))
            allowed = allowed and bool(ticket and self.audience.client(ticket['user_id'])
                                       and job['user_id'] in {ticket['user_id'], self.settings.anna_telegram_id})
        if job['method'] in {'sendMessage', 'sendPhoto', 'sendDocument'}:
            allowed = allowed and params.get('chat_id') == job['user_id']
        if job['operator_id'] is not None:
            allowed = allowed and job['operator_id'] == self.settings.anna_telegram_id
            if job['user_id'] != self.settings.anna_telegram_id:
                # A menu/Business reply may have no ticket. Only an explicit,
                # audited manual retry by Operator may carry her authority to it.
                with self.storage.transaction(write=False) as repo:
                    retry = repo._one("SELECT 1 FROM operator_audit WHERE actor_id=? AND action='manual_retry_possible_duplicate' AND target_type='intent' AND target_id=?",
                                      (self.settings.anna_telegram_id, job['intent_id']))
                allowed = allowed and bool(ticket and ticket['user_id'] == job['user_id'] or retry)
        if job['method'] == 'membership' and job['operator_id'] is None:
            allowed = allowed and self.audience.client(job['user_id']) and params.get('operator') is None
        scope = params.get('business_connection_id')
        if scope:
            allowed = allowed and self.audience.business(scope, job['user_id'])
            with self.storage.transaction(write=False) as repo:
                chat = repo._one('SELECT user_id FROM business_chats WHERE connection_id=? AND chat_id=?', (scope, job['user_id']))
            allowed = allowed and bool(chat and chat['user_id'] == job['user_id'])
        with self.storage.transaction() as repo:
            ClientRepository(repo).begin_intent(job)
        outcome, mid, code, delay = 'delivered', None, None, None
        reason=None
        business_phase='resource'
        faq_denied = False
        materials_denied = False
        if not allowed:
            outcome, code = 'permanent_rejection', 400
            if scope and job['method'] != 'membership':
                reason=('business_local_audience' if not self.audience.business(scope,job['user_id']) else
                        'business_local_binding' if params.get('chat_id')!=job['user_id'] or not chat or chat['user_id']!=job['user_id'] else
                        'business_local_policy')
        elif job['method'] == 'membership':
            self._check_membership(job, params)
            return True
        else:
            try:
                if materials:
                    self._refresh_materials_access(job, materials)
                self._refresh_faq_access(job)
                if scope:
                    # Pending business replies must not escape a new pause/off/revoked connection.
                    with self.storage.transaction(write=False) as repo:
                        r = ClientRepository(repo)
                        denied=business_local_reason(r,job,scope)
                    if denied:raise BusinessGuardDenied(denied)
                    business_phase='connection'
                    current = self.api.call('getBusinessConnection', business_connection_id=scope)
                    denied=business_connection_reason(current,scope,self.settings)
                    if denied:raise BusinessGuardDenied(denied)
                    business_phase='resource'
                # Final local check follows all API reads, including Business checks.
                # Revoke, access loss, config/revision edits and retries fail closed.
                if isinstance(self.router.faq, Catalog):
                    with self.storage.transaction() as repo:
                        r = ClientRepository(repo)
                        self.router.faq.sync(r, self.settings)
                        if not self.router.faq.valid_guards(r, job, self.settings):
                            raise FAQUnavailable(400, rejected=True)
                        if scope:
                            denied=business_local_reason(r,job,scope)
                            if denied:raise BusinessGuardDenied(denied)
                if materials:
                    with self.storage.transaction(write=False) as repo:
                        if not self._materials_valid(ClientRepository(repo), job, materials):
                            raise MaterialsUnavailable(400, rejected=True)
                if scope:business_phase='send'
                result = self.api.call(job['method'], **params)
                if job['method'] == 'answerCallbackQuery':
                    if result is not True:
                        raise TelegramError()
                else:
                    mid = result.get('message_id') if isinstance(result, dict) else None
                    if type(mid) is not int or mid <= 0:
                        raise TelegramError()
            except TelegramError as error:
                faq_denied = isinstance(error, FAQUnavailable)
                materials_denied = isinstance(error, MaterialsUnavailable)
                outcome, code, delay = failure(error), error.code, error.retry_after
                if scope:
                    reason=(error.reason if isinstance(error,BusinessGuardDenied) else
                            'business_faq_unavailable' if faq_denied else
                            'business_materials_unavailable' if materials_denied else
                            f"business_{business_phase}_{'api_reject' if error.rejected else 'transport_unknown'}")
                mid = None
        with self.storage.transaction() as repo:
            r = ClientRepository(repo)
            r.finish_intent(job, outcome, message_id=mid, code=code, retry_after=delay,reason=reason)
            if scope:
                r = BusinessRepository(repo, scope)
            if materials_denied and (not scope or not business_local_reason(r, job, scope)) and r.session(job['user_id'])['revision'] == materials.get('_materials_revision'):
                self.router.materials_screen(r, job['user_id'], materials.get('_materials_branch', 'traffic'), accessible=False, draft=materials.get('_materials_draft'))
            if faq_denied and (r.absence()[0] or not scope):
                text = 'Ответ сейчас недоступен. Можно передать вопрос Оператору.'
                if scope:
                    if not business_local_reason(r, job, scope):
                        self.router._screen(r, job['user_id'], 'Оператор увидит ваш вопрос в этом чате.',
                                            [('Назад', 'back', {'to':'menu'})])
                else:
                    session=r.session(job['user_id'])
                    target={'to':'form','draft':session['draft_id']} if session['draft_id'] else {'to':'menu'}
                    self.router._screen(r,job['user_id'],text,[('Передать вопрос Оператору','consent',{}),('Назад','back',target)])
        return True

    def _materials_valid(self, r, job, guard):
        resource = guard.get('_materials_resource')
        urls = [b.get('url') for row in json.loads(job['payload']).get('reply_markup', {}).get('inline_keyboard', []) for b in row if 'url' in b]
        return bool(resource is not None and resource == self.settings.start_materials_chat_id
                    and self.settings.start_materials_url and self.settings.start_materials_url in urls
                    and self.audience.client(job['user_id']) and r.absence()[0]
                    and r.has_access(job['user_id'], resource))

    def _refresh_materials_access(self, job, guard):
        resource = guard.get('_materials_resource')
        if resource is None or resource != self.settings.start_materials_chat_id:
            raise MaterialsUnavailable(400, rejected=True)
        result, code = self._read_membership(job['user_id'], resource)
        with self.storage.transaction() as repo:
            r = ClientRepository(repo)
            if r._one('SELECT 1 FROM membership_resources WHERE resource_id=? AND enabled=1', (resource,)):
                r.record_membership(job['user_id'], resource, result, ttl=300 if result == 'member' else 0, error_code=code)
            valid = result == 'member' and self._materials_valid(r, job, guard)
        if not valid:
            raise MaterialsUnavailable(400, rejected=True)

    def _read_membership(self, user, resource):
        result, code = 'error', None
        if (resource in {self.settings.private_chat_id, self.settings.start_materials_chat_id}
                and type(resource) is int and resource < 0 and resource != self.settings.channel_chat_id):
            try:
                chat = self.api.call('getChat', chat_id=resource)
                if not isinstance(chat, dict) or chat.get('id') != resource or chat.get('type') not in {'group', 'supergroup'}:
                    raise TelegramError(400)
                own = self.api.call('getChatMember', chat_id=resource, user_id=self.me['id'])
                if not isinstance(own, dict) or own.get('status') not in {'creator', 'administrator'}:
                    raise TelegramError(403)
                result = membership_result(self.api.call('getChatMember', chat_id=resource, user_id=user))
            except TelegramError as error:
                code = error.code
        return result, code

    def _refresh_faq_access(self, job):
        if not isinstance(self.router.faq, Catalog):
            return
        with self.storage.transaction(write=False) as repo:
            r = ClientRepository(repo)
            if not self.router.faq.valid_guards(r, job, self.settings):
                raise FAQUnavailable(400, rejected=True)
            resources = {g['resource_id'] for g in r._all('SELECT resource_id FROM faq_intent_guards WHERE intent_id=?', (job['intent_id'],)) if g['resource_id'] is not None}
        for resource in resources:
            result, code = self._read_membership(job['user_id'], resource)
            with self.storage.transaction() as repo:
                r = ClientRepository(repo)
                if r._one('SELECT 1 FROM membership_resources WHERE resource_id=? AND enabled=1', (resource,)):
                    r.record_membership(job['user_id'], resource, result, ttl=300 if result == 'member' else 0, error_code=code)
            if result != 'member':
                raise FAQUnavailable(400, rejected=True)

    def _check_membership(self, job, params):
        user, resource = job['user_id'], params.get('resource')
        operator = params.get('operator')
        operator_job = operator is not None or job['operator_id'] is not None
        if operator_job:
            with self.storage.transaction() as repo:
                r = ClientRepository(repo)
                ticket = self._registration_job(r, job, params)
                if ticket is None:
                    r.finish_intent(job, 'permanent_rejection', code=400)
                    return
                user = ticket['user_id']
        scope = params.get('business_connection_id')
        if scope:
            try:
                current = self.api.call('getBusinessConnection', business_connection_id=scope)
                authorized = business_connection_reason(current, scope, self.settings) is None
            except TelegramError:
                authorized = False
        else:
            authorized = True
        result, code = self._read_membership(user, resource) if authorized else ('error', 400)
        with self.storage.transaction() as repo:
            r = BusinessRepository(repo, scope) if scope else ClientRepository(repo)
            if scope and (not authorized or business_local_reason(r, job, scope)
                          or r.session(user)['revision'] != params.get('revision')):
                r.finish_intent(job, 'permanent_rejection', code=400)
                return
            if operator_job:
                ticket = self._registration_job(r, job, params)
                if ticket is None:
                    r.finish_intent(job, 'permanent_rejection', code=400)
                    return
                r.operator_id, r.ticket_id = operator, ticket['ticket_id']
                r.record_membership(user, resource, result, ttl=300 if result == 'member' else 0, error_code=code)
                if result == 'member':
                    from tg_assistant.operator import Operator
                    op = Operator(self.router)
                    if ticket['status'] == 'waiting_membership':
                        op.notify_status(r, ticket, 'ready_registration', key=f"op-member:{job['intent_id']}:ready")
                    op.notify_status(r, r.get_ticket(ticket['ticket_id']), 'in_progress', key=f"op-member:{job['intent_id']}:start")
                elif result == 'not_member' and ticket['status'] == 'ready_registration':
                    from tg_assistant.operator import Operator
                    Operator(self.router).notify_status(r, ticket, 'waiting_membership', key=f"op-member:{job['intent_id']}:left")
                label = {'member': 'участие подтверждено; заявка в работе', 'not_member': 'участие не подтверждено; работа не начата',
                         'error': 'проверка недоступна; работа не начата', 'unknown': 'проверка недоступна; работа не начата'}[result]
                r.intent(operator, 'sendMessage', {'chat_id': operator, 'text': f"Заявка №{ticket['ticket_id']}: {label}. Откройте карточку заново."}, f"op-member-result:{job['intent_id']}")
                r.finish_intent(job, 'delivered')
                return
            configured = resource in {self.settings.private_chat_id, self.settings.start_materials_chat_id} and resource is not None
            if configured and r._one('SELECT 1 FROM membership_resources WHERE resource_id=? AND enabled=1', (resource,)):
                r.record_membership(user, resource, result, ttl=300 if result == 'member' else 0, error_code=code)
                # Only reliable results change registration readiness; errors never mean 'left'.
                for t in (r.list_tickets(owner_id=user, kind='registration', limit=100) if resource == self.settings.private_chat_id else []):
                    status = None
                    if result == 'member' and t['status'] == 'waiting_membership':
                        status = 'ready_registration'
                    elif result == 'not_member' and t['status'] == 'ready_registration':
                        status = 'waiting_membership'
                    if status:
                        r.change_status(t['ticket_id'], status, actor_id=user,
                                        event_key=f"membership:{job['intent_id']}:{t['ticket_id']}",
                                        notifications=self.router._notifications(r, user, 'client_status', include_client=False))
            else:
                result = 'unknown'
            if params.get('materials_branch') in {'traffic', 'technical'}:
                if r.session(user)['revision'] == params.get('revision'):
                    self.router.materials_screen(r, user, params['materials_branch'], accessible=result == 'member', draft=params.get('draft'))
                r.finish_intent(job, 'delivered')
                return
            label = {'member': 'участие подтверждено', 'not_member': 'участие не подтверждено',
                     'error': 'проверка временно недоступна', 'unknown': 'проверка временно недоступна'}[result]
            if params.get('faq'):
                text = 'Доступ к материалам: ' + label + '. Вернитесь к вопросу для повторного подбора.'
                self.router._screen(r,user,text,[('Вернуться к вопросу','resume',{}),('Назад','back',{'to':'menu'})],
                                    advance=r.session(user)['revision']==params.get('revision'))
            else:
                ticket = params.get('registration_ticket')
                if ticket is None:
                    active = r._one("SELECT ticket_id FROM tickets WHERE user_id=? AND kind='registration' AND status NOT IN ('completed','closed')",(user,))
                    ticket = active['ticket_id'] if active else None
                if ticket is not None:
                    self.router.registration_screen(r,user,ticket,result=result,
                                                    advance=r.session(user)['revision']==params.get('revision'))
                else:
                    self.router._screen(r,user,'Закрытый чат: '+label+'.',advance=False)
            r.finish_intent(job, 'delivered')

    def _registration_job(self, r, job, params):
        # Caller runs this both before the API and after it, in a fresh transaction.
        if (type(params.get('operator')) is not int or params['operator'] != self.settings.anna_telegram_id
                or job['user_id'] != self.settings.anna_telegram_id or job['operator_id'] != self.settings.anna_telegram_id
                or job['ticket_id'] != params.get('ticket') or params.get('resource') != self.settings.private_chat_id
                or self.settings.private_chat_id is None):
            return None
        t = r._one('SELECT * FROM tickets WHERE ticket_id=?', (params.get('ticket'),))
        if (not t or not self.audience.client(t['user_id']) or t['kind'] != 'registration'
                or t['status'] not in {'waiting_membership', 'ready_registration', 'needs_data'}
                or r.ticket_events(t['ticket_id'])[-1]['event_id'] != params.get('expected_event')):
            return None
        return t

    def _outbox(self):
        with self.storage.transaction() as repo:
            job = repo.claim_outbox(lease_seconds=120)
            if not job:
                return False
            context = repo.outbox_context(job['outbox_id'], job['lease_token'])
            repo.begin_send(job['outbox_id'], job['lease_token'])
            markup = None
            terminal_registration = context['ticket']['kind']=='registration' and (
                job['template_key']=='client_status' and context['event']['status']=='ready_registration'
                or job['template_key']=='client_receipt' and context['ticket']['status'] in {'ready_registration','in_progress'})
            if job['recipient_id'] == context['ticket']['user_id'] and not terminal_registration:
                r = ClientRepository(repo)
                user = job['recipient_id']
                token = secrets.token_urlsafe(24)
                action = 'reply' if (job['template_key'] == 'client_status' and context['event']['status'] == 'needs_data' and context['event']['event_type'] == 'status_changed') else 'ticket'
                repo._run('INSERT INTO notification_buttons VALUES (?,?,?,?,?,?,?,NULL)',
                          (digest(token), user, job['outbox_id'], r.session(user)['revision'], action,
                           json.dumps({'ticket': context['ticket']['ticket_id']}), repo.now + 86400))
                markup = {'inline_keyboard': [[{'text': 'Ответить' if action == 'reply' else 'К заявке', 'callback_data': token}]]}
                if job['template_key']!='client_receipt' and not (job['template_key']=='client_status' and context['ticket']['kind']=='registration' and context['event']['status'] in {'ready_registration','waiting_membership'}):
                    back=secrets.token_urlsafe(24)
                    repo._run('INSERT INTO notification_buttons VALUES (?,?,?,?,?,?,?,NULL)',(digest(back),user,job['outbox_id'],r.session(user)['revision'],'back',json.dumps({'to':'menu'}),repo.now+86400))
                    markup['inline_keyboard'].append([{'text':'Назад','callback_data':back}])
                if job['template_key'] == 'client_receipt' or (job['template_key']=='client_status' and context['ticket']['kind']=='registration' and context['event']['status'] in {'ready_registration','waiting_membership'}):
                    repo._run("UPDATE notification_buttons SET action='back',arguments=? WHERE token_hash=?",(json.dumps({'to':'menu'}),digest(token)))
                    markup={'inline_keyboard':[[{'text':'Назад','callback_data':token}]]}
                    if job['template_key']=='client_receipt' and context['ticket']['kind']=='registration':
                        member=secrets.token_urlsafe(24)
                        repo._run('INSERT INTO notification_buttons VALUES (?,?,?,?,?,?,?,NULL)',(digest(member),user,job['outbox_id'],r.session(user)['revision'],'membership',json.dumps({'ticket':context['ticket']['ticket_id']}),repo.now+86400))
                        rows=[[{'text':'Подписаться на канал','url':self.settings.channel_url}]]
                        if self.settings.private_chat_invite_url:
                            rows.append([{'text':'Вступить в закрытый чат','url':self.settings.private_chat_invite_url}])
                        markup={'inline_keyboard':rows+[[{'text':'Я подписался','callback_data':member}],[{'text':'Назад','callback_data':token}]]}
        outcome, mid, code, delay = 'delivered', None, None, None
        role_allowed = (job['recipient_id'] == self.settings.anna_telegram_id if job['template_key'] == 'anna_update'
                        else job['recipient_id'] == context['ticket']['user_id'])
        if (not self.audience.direct(job['recipient_id']) or not self.audience.client(context['ticket']['user_id']) or not role_allowed or
                (job['operator_id'] is not None and job['operator_id'] != self.settings.anna_telegram_id)):
            outcome, code = 'permanent_rejection', 400
        else:
            event, ticket = context['event'], context['ticket']
            text = render_notification(job, event, ticket)
            if text is None:
                outcome, code = 'permanent_rejection', 400
            if text:
                try:
                    result = self.api.call('sendMessage', chat_id=job['recipient_id'], text=text, **({'reply_markup': markup} if markup else {}))
                    mid = result.get('message_id') if isinstance(result, dict) else None
                    if type(mid) is not int or mid <= 0:
                        raise TelegramError()
                except TelegramError as error:
                    outcome, code, delay = failure(error), error.code, error.retry_after
                    mid = None
        with self.storage.transaction() as repo:
            repo.finish_send(job['outbox_id'], job['lease_token'], outcome=outcome,
                             message_id=mid, error_code=code, retry_after=delay)
        return True



def render_notification(job, event, ticket):
    template = job['template_key']
    if template == 'anna_update':
        text = f"Заявка №{ticket['ticket_id']}: {STATUS[event['status']]}."
        if event['event_type'] == 'client_reply':
            text += '\nКлиент прислал уточнение.'
    elif template == 'client_receipt':
        text = (REGISTRATION_SENT if ticket['status'] in {'ready_registration','in_progress'} else REGISTRATION_LINKS) if ticket['kind']=='registration' else TECHNICAL_SENT if ticket['kind']=='technical' else TRAFFIC_SENT if ticket['kind']=='traffic' else 'Спасибо! Ваш вопрос отправлен Оператору. Ожидайте ответа.'
    elif template == 'client_contacts_saved':
        text = f"Контактные данные заявки №{ticket['ticket_id']} обновлены."
    elif template == 'client_reply_saved':
        text = f"Уточнение к заявке №{ticket['ticket_id']} сохранено."
    elif template == 'client_status' and ticket['kind']=='registration' and event['status'] in {'ready_registration','waiting_membership'}:
        text = REGISTRATION_SENT if event['status']=='ready_registration' else 'Пока не удалось подтвердить вступление в закрытый чат. Нажмите «Я подписался» ещё раз.'
    elif template == 'client_status':
        text = f"Заявка №{ticket['ticket_id']}: {STATUS[event['status']]}."
        if event['detail']:
            text += '\n' + event['detail'][:3000]
        if ticket['kind'] == 'registration' and event['status'] == 'completed':
            text += '\nОператор передаст доступ лично.'
    else:
        return None
    return text


def serve(app, *, stop=lambda: False, sleep=time.sleep, emit=lambda _: None):
    """Persistent getUpdates offset; retries read failures, never clears webhook/queue."""
    polled=False
    while not stop():
        # On restart, fetch outstanding updates before releasing saved replies.
        # A fetched but unverified owner event must precede any queued greeting.
        if polled:
            app.drain(stop=stop)
        if stop():
            break
        try:
            updates = app.api.call('getUpdates', offset=app.storage.next_offset,
                                   timeout=20, limit=100, allowed_updates=ALLOWED_UPDATES)
        except TelegramError as error:
            app.storage.poll_heartbeat(failed=True, error_code=error.code)
            if error.rejected and error.code in {401, 403, 409}:
                raise
            emit({'event': 'poll_retry', 'code': error.code})
            sleep(min(60, max(1, error.retry_after or 5)))
            continue
        app.storage.poll_heartbeat()
        polled=True
        if not stop():
            app.recovery_notice()
        for update in updates:
            if stop():
                break
            if update['update_id'] < app.storage.next_offset:
                continue
            while not stop():
                try:
                    app.process(update)
                    break
                except IncomingBusinessRetry as error:
                    emit({'event':'business_connection_retry','code':error.code,'at_utc':int(time.time())})
                    sleep(min(60,max(1,error.retry_after or 5)))
        app.drain(stop=stop)
