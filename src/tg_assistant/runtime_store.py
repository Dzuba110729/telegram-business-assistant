"""Transactional client state and durable intents. Never performs network I/O."""

from datetime import datetime, timezone
import hashlib
import json
import secrets
from zoneinfo import ZoneInfo

from tg_assistant.storage import StateError

BUSINESS_FAILURE_REASONS = frozenset({
    'business_local_policy','business_local_binding','business_local_audience',
    'business_local_paused','business_local_off','business_local_generation',
    'business_local_owner','business_local_disabled','business_local_can_reply',
    'business_local_scope','business_local_connection',
    'business_connection_api_reject','business_send_api_reject','business_resource_api_reject',
    'business_connection_transport_unknown','business_send_transport_unknown','business_resource_transport_unknown',
    'business_faq_unavailable','business_materials_unavailable',
})

def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


class ClientRepository:
    scope = None
    def __init__(self, repo):
        self.repo = repo
        self.operator_id = None
        self.ticket_id = None

    def __getattr__(self, name):
        return getattr(self.repo, name)

    def set_absence(self, enabled: bool):
        if type(enabled) is not bool:
            raise StateError()
        self._run("UPDATE runtime_control SET mode=?,generation=generation+1,start_utc=CASE WHEN ?='on' THEN ? ELSE start_utc END WHERE singleton=1 AND (mode!=? OR ?='off')",
                  ('on' if enabled else 'off', 'on' if enabled else 'off', self.now, 'on' if enabled else 'off', 'on' if enabled else 'off'))
        if enabled:
            self._run('UPDATE runtime_control SET end_utc=NULL,timezone=NULL,response_after_utc=NULL WHERE singleton=1')
        self.set_setting('absence_enabled', 'true' if enabled else 'false')

    def schedule_absence(self, start: datetime, end: datetime, timezone: str):
        # Caller must supply an explicit IANA zone AND aware instants; never guess.
        try:
            ZoneInfo(timezone)
            valid = start.utcoffset() is not None and end.utcoffset() is not None and start < end
        except (ValueError, TypeError, AttributeError, KeyError):
            valid = False
        if not valid:
            raise StateError()
        self._run("UPDATE runtime_control SET mode='schedule',start_utc=?,end_utc=?,timezone=?,response_after_utc=NULL,generation=generation+1 WHERE singleton=1",
                  (int(start.timestamp()), int(end.timestamp()), timezone))

    def absence(self):
        row = self._one('SELECT * FROM runtime_control WHERE singleton=1')
        return (row['mode'] == 'on' or (row['mode'] == 'schedule' and row['start_utc'] <= self.now < row['end_utc']), row['generation'])

    def pause_business(self, connection_id, chat_id, *, paused, origin='manual'):
        if origin not in {'manual', 'automatic'}:
            raise StateError()
        self.repo.pause_business(connection_id, chat_id, paused=paused)
        self._run('UPDATE business_chats SET pause_origin=?,pause_generation=? WHERE connection_id=? AND chat_id=?',
                  (origin, self.absence()[1], connection_id, chat_id))

    def is_business_paused(self, connection_id, chat_id):
        row = self._one('SELECT * FROM business_chats WHERE connection_id=? AND chat_id=?', (connection_id, chat_id))
        if row is None:
            return True
        if row['pause_origin'] == 'automatic' and row['pause_generation'] != self.absence()[1]:
            return False
        return bool(row['paused'])

    def absence_greeting(self):
        row = self._one('SELECT * FROM runtime_control WHERE singleton=1')
        if self.absence()[0] and row['response_after_utc'] is not None:
            zone = ZoneInfo(row['timezone']) if row['timezone'] else timezone.utc
            value = datetime.fromtimestamp(row['response_after_utc'], zone).strftime('%d.%m.%Y %H:%M') + ' (' + (row['timezone'] or 'UTC') + ')'
            return 'Начало разбора обращений: ' + value + '.'
        return 'Обращение будет сохранено для Оператора. Об изменениях сообщим здесь.'

    def operator_state(self, user, state=None):
        self._run('INSERT INTO operator_sessions(user_id) VALUES (?) ON CONFLICT DO NOTHING', (user,))
        if state is not None:
            self._run('UPDATE operator_sessions SET state=? WHERE user_id=?', (json.dumps(state, ensure_ascii=False), user))
        return json.loads(self._one('SELECT state FROM operator_sessions WHERE user_id=?', (user,))['state'])

    def audit(self, actor, action, *, ticket=None, target_type=None, target_id=None, previous=None):
        self._run('INSERT INTO operator_audit(actor_id,action,ticket_id,target_type,target_id,previous_state,created_at) VALUES (?,?,?,?,?,?,?)',
                  (actor, action, ticket, target_type, target_id, json.dumps(previous) if previous else None, self.now))

    def session(self, user):
        self._run('INSERT INTO client_sessions(user_id) VALUES (?) ON CONFLICT DO NOTHING', (user,))
        return self._one('SELECT * FROM client_sessions WHERE user_id=?', (user,))

    def update_session(self, user, **fields):
        if not fields or fields.keys() - {'draft_id', 'reply_ticket_id', 'handoff_id'}:
            raise StateError()
        self.session(user)
        names = ','.join(f'{name}=?' for name in fields)
        self._run(f'UPDATE client_sessions SET {names} WHERE user_id=?', (*fields.values(), user))

    def advance_revision(self, user):
        self.session(user)
        self._run('UPDATE client_sessions SET revision=revision+1 WHERE user_id=?', (user,))

    def editing_draft(self, user, kind, steps=()):
        conditions = ["d.user_id=?", "d.kind=?", "d.state='editing'"]
        args = [user, kind]
        if self.scope:
            conditions.extend(["b.connection_id=?", "b.generation=?"])
            args.extend([self.scope, self.absence()[1]])
        else:
            conditions.append("b.draft_id IS NULL")
        if steps:
            conditions.append("d.step IN (" + ",".join("?" for _ in steps) + ")")
            args.extend(steps)
        return self._one("SELECT d.draft_id FROM drafts d LEFT JOIN business_dialog_drafts b USING(draft_id) WHERE "
                         + " AND ".join(conditions) + " ORDER BY d.draft_id DESC LIMIT 1", args)

    def intent(self, user, method, payload, key):
        if self.scope and method != 'answerCallbackQuery':
            payload = {**payload, 'business_connection_id': self.scope}
        self._run('INSERT INTO outgoing_intents(intent_key,user_id,method,payload,available_at,operator_id,ticket_id,business_generation) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING',
                  (key, user, method, json.dumps(payload, ensure_ascii=False), self.now, self.operator_id, self.ticket_id, self.absence()[1] if payload.get('business_connection_id') else None))
        return self._one('SELECT intent_id FROM outgoing_intents WHERE intent_key=?', (key,))['intent_id']

    def screen(self, user, text, key, *, buttons=(), urls=(), urls_first=False, advance=True):
        session = self.session(user)
        revision = session['revision'] + int(advance)
        if advance:
            self.advance_revision(user)
        intent = self.intent(user, 'sendMessage', {}, key)
        keyboard = []
        for title, action, arguments in buttons:
            token = secrets.token_urlsafe(24)
            self._run('INSERT INTO client_buttons VALUES (?,?,?,?,?,?,?,NULL)',
                      (digest(token), user, intent, revision, action, json.dumps(arguments), self.now + 86400))
            keyboard.append([{'text': title, 'callback_data': token}])
        url_rows = [[{'text': title, 'url': url}] for title, url in urls]
        keyboard = url_rows + keyboard if urls_first else keyboard + url_rows
        payload = {'chat_id': user, 'text': text}
        if self.scope:
            payload['business_connection_id'] = self.scope
        if keyboard:
            payload['reply_markup'] = {'inline_keyboard': keyboard}
        self._run('UPDATE outgoing_intents SET payload=? WHERE intent_id=?', (json.dumps(payload, ensure_ascii=False), intent))
        return intent

    def bound_button(self, token, user, message, bot_id):
        if not isinstance(token, str) or len(token) > 64:
            return None
        row = self._one("SELECT b.*,i.telegram_message_id,i.business_generation,json_extract(i.payload,'$.business_connection_id') AS scope FROM client_buttons b JOIN outgoing_intents i USING(intent_id) WHERE token_hash=? AND b.user_id=?", (digest(token), user))
        notification = row is None
        if notification:
            row = self._one("SELECT b.*,o.telegram_message_id FROM notification_buttons b JOIN outbox o USING(outbox_id) WHERE token_hash=? AND b.user_id=? AND o.state='delivered'", (digest(token), user))
        if self.scope:
            if (not row or notification or row['scope'] != self.scope or row['business_generation'] != self.absence()[1]
                    or message.get('business_connection_id') != self.scope):
                return None
        elif message.get('business_connection_id') or row and not notification and row['scope']:
            return None
        if (not row or type(row['telegram_message_id']) is not int or row['telegram_message_id'] <= 0
                or message.get('chat', {}).get('id') != user
                or message.get('chat', {}).get('type') != 'private'
                or (not self.scope and message.get('from', {}).get('id') != bot_id)
                or message.get('message_id') != row['telegram_message_id']):
            return None
        return row,notification

    def button(self, token, user, message, bot_id):
        bound=self.bound_button(token,user,message,bot_id)
        if not bound:
            return None
        row,notification=bound
        if row['expires_at']<=self.now:
            return None
        current = self.session(user)
        # The greeting remains a topic selector if the first message also opened a form.
        greeting_topic = self.scope and row['action'] == 'greeting_topic'
        if row['consumed_at'] is not None or (not notification and not greeting_topic and row['revision'] != current['revision']):
            # A repeated submit may display the same saved receipt, never submit again.
            if row['action'] != 'submit':
                return None
            args = json.loads(row['arguments'])
            draft = self.get_draft(args['draft'], user)
            if draft['state'] != 'submitted':
                return None
            row['action'] = 'saved'
        table = 'notification_buttons' if notification else 'client_buttons'
        self._run(f'UPDATE {table} SET consumed_at=? WHERE token_hash=?', (self.now, digest(token)))
        return row['action'], json.loads(row['arguments'])

    def handoff(self, user, connection, content):
        token = secrets.token_urlsafe(24)
        self._run('INSERT INTO handoffs(token_hash,user_id,connection_id,chat_id,content,expires_at) VALUES (?,?,?,?,?,?)',
                  (digest(token), user, connection, user, json.dumps(content, ensure_ascii=False), self.now + 600))
        return token

    def consume_handoff(self, user, token, *, permitted=lambda row: True):
        if not isinstance(token, str) or len(token) > 64:
            return None
        row = self._one('SELECT * FROM handoffs WHERE token_hash=? AND user_id=? AND consumed_at IS NULL AND expires_at>?', (digest(token), user, self.now))
        if row and not permitted(row):
            return None
        if row:
            self._run('UPDATE handoffs SET consumed_at=? WHERE handoff_id=?', (self.now, row['handoff_id']))
        return row

    def claim_intent(self, *, lease_seconds=120):
        if type(lease_seconds) is not int or not 120 <= lease_seconds <= 600:
            raise StateError()
        self._run("UPDATE outgoing_intents SET state='retry',lease_token=NULL,lease_until=NULL WHERE lease_until<=? AND (state='claimed' OR (state='sending' AND method='membership'))", (self.now,))
        self._run("UPDATE outgoing_intents SET state='uncertain',error_kind='worker_lost',lease_token=NULL,lease_until=NULL WHERE state='sending' AND lease_until<=?", (self.now,))
        job = self._one("SELECT * FROM outgoing_intents WHERE state IN ('pending','retry') AND available_at<=? ORDER BY intent_id LIMIT 1", (self.now,))
        if not job:
            return None
        token = secrets.token_urlsafe(24)
        self._run("UPDATE outgoing_intents SET state='claimed',lease_token=?,lease_until=? WHERE intent_id=?", (token, self.now + lease_seconds, job['intent_id']))
        return self._one('SELECT * FROM outgoing_intents WHERE intent_id=?', (job['intent_id'],))

    def begin_intent(self, job):
        if self._run("UPDATE outgoing_intents SET state='sending',attempts=attempts+1 WHERE intent_id=? AND lease_token=? AND state='claimed' AND lease_until>?", (job['intent_id'], job['lease_token'], self.now)).rowcount != 1:
            raise StateError()

    def finish_intent(self, job, outcome, *, message_id=None, code=None, retry_after=None, reason=None):
        if reason is not None and (reason not in BUSINESS_FAILURE_REASONS or outcome=='delivered'
                                   or job['method'] not in {'sendMessage','sendPhoto','sendDocument'}
                                   or not json.loads(job['payload']).get('business_connection_id')):
            raise StateError()
        if outcome == 'delivered' and job['method'] in {'sendMessage', 'sendPhoto', 'sendDocument'}:
            if type(message_id) is not int or message_id <= 0:
                raise StateError()
        if outcome != 'delivered' and message_id is not None:
            raise StateError()
        if outcome == 'rate_limit' and code != 429:
            raise StateError()
        if outcome == 'blocked' and code != 403:
            raise StateError()
        if outcome == 'temporary_rejection' and (type(code) is not int or not 500 <= code <= 599):
            raise StateError()
        if outcome == 'permanent_rejection' and (type(code) is not int or not 400 <= code <= 499 or code == 429):
            raise StateError()
        state = {'rate_limit': 'retry', 'temporary_rejection': 'retry', 'blocked': 'failed',
                 'permanent_rejection': 'failed', 'uncertain': 'uncertain', 'delivered': 'delivered'}[outcome]
        delay = max(min(3600, 5 * 2 ** min(job['attempts'], 10)), retry_after or 0)
        if self._run("UPDATE outgoing_intents SET state=?,telegram_message_id=?,error_kind=?,error_code=?,available_at=?,lease_token=NULL,lease_until=NULL WHERE intent_id=? AND state='sending' AND lease_token=? AND lease_until>?",
                     (state, message_id, None if state == 'delivered' else reason or outcome, code, self.now + delay, job['intent_id'], job['lease_token'], self.now)).rowcount != 1:
            raise StateError()

    def cleanup_handoffs(self):
        self._run("UPDATE handoffs SET content='{}' WHERE expires_at<=? AND content!='{}'", (self.now,))

    def reply_attachments(self, ticket_id, owner_id):
        self.get_ticket(ticket_id, owner_id)
        return self._all('SELECT * FROM reply_files WHERE ticket_id=? AND user_id=? AND event_id IS NOT NULL ORDER BY reply_file_id', (ticket_id, owner_id))

    def update_registration_contacts(self, draft_id, user, *, notifications):
        d = self.get_draft(draft_id, user)
        target = self._one('SELECT ticket_id FROM contact_updates WHERE draft_id=?', (draft_id,))
        t = self.get_ticket(target['ticket_id'], user)
        if d['state'] == 'submitted':
            return t
        if d['state'] != 'editing' or t['kind'] != 'registration' or t['status'] in {'closed', 'completed'}:
            raise StateError()
        self._run('UPDATE tickets SET email=?,nickname=?,updated_at=? WHERE ticket_id=?', (d['email'], d['nickname'], self.now, t['ticket_id']))
        self._event(t['ticket_id'], f'contacts:{draft_id}', 'client_reply', t['status'], user,
                    f"Контактные данные обновлены. Email: {d['email']}\nНик: {d['nickname']}", notifications)
        self._run("UPDATE drafts SET state='submitted',submitted_ticket_id=?,updated_at=? WHERE draft_id=?", (t['ticket_id'], self.now, draft_id))
        return self.get_ticket(t['ticket_id'], user)

class BusinessRepository(ClientRepository):
    """Keep the live conversation and its callbacks separate from private bot DMs."""

    def __init__(self, repo, scope):
        super().__init__(repo)
        self.scope = scope

    def _key(self, user):
        return (self.scope, user, self.absence()[1])

    def session(self, user):
        key = self._key(user)
        self._run('INSERT OR IGNORE INTO business_sessions(connection_id,user_id,generation) VALUES (?,?,?)', key)
        return self._one('SELECT *, NULL AS reply_ticket_id, NULL AS handoff_id FROM business_sessions '
                         'WHERE connection_id=? AND user_id=? AND generation=?', key)

    def update_session(self, user, **fields):
        if fields.get('reply_ticket_id') or fields.get('handoff_id'):
            raise StateError()
        self.session(user)
        if 'draft_id' in fields:
            self._run('UPDATE business_sessions SET draft_id=? WHERE connection_id=? AND user_id=? AND generation=?',
                      (fields['draft_id'], *self._key(user)))

    def advance_revision(self, user):
        self.session(user)
        self._run('UPDATE business_sessions SET revision=revision+1 WHERE connection_id=? AND user_id=? AND generation=?',
                  self._key(user))

    def create_draft(self, user, kind, *, source='business'):
        self.session(user)
        draft = self.repo.create_draft(user, kind, source='business')
        self._run('INSERT INTO business_dialog_drafts VALUES (?,?,?,?)', (draft, *self._key(user)))
        return draft
