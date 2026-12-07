"""Client dialogs: local routing inside Storage.process_update, no Telegram calls."""

from dataclasses import dataclass
import json
import re

from tg_assistant.runtime_store import BusinessRepository, ClientRepository
from tg_assistant.storage import ActiveRegistration, OwnershipError, StateError
from tg_assistant.telegram_test import valid_connection
from tg_assistant.faq import Catalog
from tg_assistant.audience import Audience

KINDS = {'registration': 'Стать партнёром', 'traffic': 'Запуск трафика',
         'technical': 'Тех проблема', 'anna': 'Связаться с Оператором'}
MENU_TEXT = 'Выберите ниже пункт по вашему вопросу'
BUSINESS_GREETING = ('Добрый день! Я помощник оператора. Сейчас оператор недоступен. '
                     'Оператор увидит ваше сообщение в этом чате. Я могу помочь с регистрацией, запуском трафика '
                     'или техническим вопросом. Напишите, что вам нужно.')
BUSINESS_REGISTRATION_CONFIRMED = ('Хорошо, передаю Ваши контакты специалисту по данному направлению, '
                                   'он с Вами свяжется.')
REGISTRATION_PROMPT = 'Для регистрации на платформе пришлите ваш email и никнейм.'
REGISTRATION_LINKS = ('Подпишись на наш канал и так же закрытый чат.\n'
                      'Будь в курсе всех событий и полезной информации!\n'
                      'После этого нажмите кнопку «Я подписался».')
REGISTRATION_SENT = 'Ваш запрос на регистрацию отправлен! Ожидайте сообщение с данными для входа'
TECHNICAL_LANDING = 'Если ваша проблема связана с настройкой трафика, сначала посмотрите раздел «Всё для старта»:'
TRAFFIC_LANDING = 'В разделе «Всё для старта» собраны основные материалы и ответы на вопросы по запуску трафика:'
QUESTION_PROMPT = ('Опишите ваш вопрос или проблему. Если возникла ошибка, приложите скриншот и укажите, '
                   'на каком этапе она появилась и что вы уже пробовали сделать.')
TRAFFIC_QUESTION_PROMPT = ('Если нужен скриншот, сначала приложите его. Затем отправьте ваш вопрос '
                           'или описание проблемы. Если возникла ошибка, укажите, на каком этапе она '
                           'появилась и что вы уже пробовали сделать. Вопрос сразу поступит Оператору.')
TECHNICAL_SENT = 'Ваш технический вопрос отправлен Оператору. Ожидайте ответа.'
TRAFFIC_SENT = 'Спасибо! Ваше обращение отправлено.\nСейчас я в отпуске и отвечу вам после 14 декабря'

BUSINESS_AWAY_SENT = 'Спасибо! Ваше обращение отправлено. Сейчас я в отпуске и отвечу вам после 14 декабря.'

# Negative generations are the simplified greeting version; absence itself is untouched.
def greeting_version(generation):
    return -(1 << 32) - generation

STATUS = {'waiting_membership': 'ожидает вступления в группу', 'ready_registration': 'готова к ручной регистрации',
          'accepted': 'принята', 'in_progress': 'в работе', 'needs_data': 'нужно уточнение',
          'completed': 'завершена', 'closed': 'закрыта'}
LABELS = {'email': 'Email', 'nickname': 'Ник', 'description': 'Описание',
          'stage': 'Этап', 'error_text': 'Текст ошибки', 'attempts_text': 'Что уже пробовали'}
PROMPTS = {'email': 'Для ручной регистрации Оператору нужны email и ник. Введите email отдельным сообщением.',
           'nickname': 'Введите ник, который нужно передать Оператору для регистрации. Telegram ID хранится отдельно.',
           'description': 'Опишите вопрос или проблему. Можно добавить фото или документ до отправки.',
           'stage': 'На каком этапе возникла проблема?', 'error_text': 'Какой текст ошибки вы видите? Если ошибки нет, так и напишите.',
           'attempts_text': 'Что уже пробовали сделать?'}


@dataclass(frozen=True)
class FAQAnswer:
    text: str
    approved: bool
    resource_id: int | None = None


class EmptyFAQ:
    def lookup(self, question: str) -> FAQAnswer | None:
        return None


class Router:
    def __init__(self, settings, me, *, faq=None):
        self.settings, self.me = settings, me
        self.audience = Audience(settings)
        self.faq = faq if faq is not None else Catalog.bundled()
        self.pending_questions = {}  # Volatile until explicit consent; lost safely on restart.
        self.sequence = 0

    def handle(self, repo, update, *, connection=None):
        r = ClientRepository(repo)
        if isinstance(self.faq, Catalog):
            self.faq.sync(r, self.settings)
        self.key = f"update:{update['update_id']}"
        self.sequence = 0
        r.cleanup_handoffs()
        query = update.get('callback_query')
        if query:
            message = query.get('message', {})
            scope = message.get('business_connection_id')
            if scope:
                user = query.get('from', {}).get('id')
                if (self.audience.business(scope, user) and message.get('chat', {}).get('id') == user
                        and valid_connection(connection, self.settings) and connection.get('id') == scope
                        and r.absence()[0] and not r.is_business_paused(scope, user)):
                    self._callback(BusinessRepository(repo, scope), query)
            elif query.get('from', {}).get('id') == self.settings.anna_telegram_id:
                from tg_assistant.operator import Operator
                Operator(self).callback(r, query)
            else:
                self._callback(r, query)
            return
        access = update.get('my_chat_member')
        if access and access.get('chat', {}).get('type') == 'private':
            user = access['chat'].get('id')
            status = access.get('new_chat_member', {}).get('status')
            if self.audience.direct(user) and status in {'kicked', 'member'}:
                r.ensure_user(user)
                r._run('INSERT INTO direct_chat_access VALUES (?,?,?) ON CONFLICT(user_id) DO UPDATE SET blocked=excluded.blocked,checked_at=excluded.checked_at',
                       (user, int(status == 'kicked'), r.now))
            return
        member = update.get('chat_member')
        if member and member.get('chat', {}).get('id') == self.settings.private_chat_id:
            # Events are hints; confirm live membership/admin rights through a read job.
            user = member.get('new_chat_member', {}).get('user', {}).get('id')
            if (self.audience.client(user)
                    and r._one('SELECT 1 FROM users WHERE user_id=? AND direct_chat_id IS NOT NULL', (user,))):
                if not r._one("SELECT 1 FROM tickets t JOIN business_dialog_drafts b USING(draft_id) WHERE t.user_id=? AND t.kind='registration' AND t.status NOT IN ('completed','closed')", (user,)):
                    self._membership(r, user)
            return
        msg = update.get('business_message')
        if msg:
            self._business(r, msg, connection)
            return
        msg = update.get('message')
        if not msg or msg.get('business_connection_id'):
            return
        user = msg.get('from', {}).get('id')
        if (not self.audience.direct(user)
                or msg.get('from', {}).get('is_bot') or msg.get('chat', {}).get('id') != user
                or msg.get('chat', {}).get('type') != 'private'):
            return
        text = msg.get('text', msg.get('caption', '')).strip()
        r.ensure_user(user, direct_started=(text.split(' ', 1)[0] == '/start'))
        if user == self.settings.anna_telegram_id:
            from tg_assistant.operator import Operator
            Operator(self).message(r, user, text)
            return
        session = r.session(user)
        if text.startswith('/start') and text.split(' ', 1)[0] == '/start':
            # Legacy, foreign, expired and replayed start payloads all open the same menu.
            # No new handoff consumes or persists Business content.
            self._menu(r, user)
        elif text in {'/menu', '/help'}:
            self._menu(r, user)
        elif text == '/tickets':
            self._tickets(r, user)
        elif text == '/cancel':
            self._cancel(r, user)
        elif text == '/back':
            self._back(r, user)
        elif session['reply_ticket_id']:
            self._reply(r, user, session['reply_ticket_id'], text, msg)
        elif session['draft_id']:
            self._input(r, user, session['draft_id'], text, msg)
        else:
            waiting = r.list_tickets(owner_id=user, status='needs_data', limit=100)
            visible_request = r._one("SELECT 1 FROM notification_buttons b JOIN outbox o USING(outbox_id) JOIN ticket_events e USING(event_id) JOIN tickets t USING(ticket_id) WHERE b.user_id=? AND b.action='reply' AND b.revision=? AND b.expires_at>? AND o.state='delivered' AND t.user_id=? AND t.status='needs_data'",(user,session['revision'],r.now,user))
            if visible_request and len(waiting) == 1 and (text or self.media(msg)):
                r.update_session(user, reply_ticket_id=waiting[0]['ticket_id'])
                self._reply(r, user, waiting[0]['ticket_id'], text, msg)
            elif visible_request and waiting and (text or self.media(msg)):
                self._screen(r, user, 'Выберите заявку, затем отправьте ответ ещё раз.',
                             [(f"Ответить №{t['ticket_id']}", 'reply', {'ticket': t['ticket_id']}) for t in waiting])
            elif (text and not text.startswith('/') or self.media(msg)) and r.absence()[0]:
                # A free question follows the same guarded FAQ path without a menu
                # or an intake form. Only an empty draft is durable before consent.
                draft = r.create_draft(user, 'anna')
                r.update_session(user, draft_id=draft)
                r.edit_draft(draft, user, step='faq_question')
                self._input(r, user, draft, text, msg)
            else:
                self._menu(r, user)

    def _id(self):
        self.sequence += 1
        return f'{self.key}:{self.sequence}'

    def prune_pending(self, repo):
        """Drop volatile questions only after their cancel/submit has committed."""
        for user, (draft_id, _) in list(self.pending_questions.items()):
            row = repo._one("SELECT 1 FROM drafts d JOIN client_sessions s ON s.draft_id=d.draft_id WHERE s.user_id=? AND d.draft_id=? AND d.state='editing'", (user, draft_id))
            if not row:
                del self.pending_questions[user]

    def _screen(self, r, user, text, buttons=(), urls=(), *, urls_first=False, advance=True, terminal=False):
        buttons = list(buttons)
        if self.audience.client(user) and text != MENU_TEXT and not terminal:
            buttons = [('Назад', 'back', {'to': 'menu'}) if title == 'В меню' and action == 'menu' else (title, action, args)
                       for title, action, args in buttons]
            if not any(title == 'Назад' for title, _, _ in buttons):
                buttons.append(('Назад', 'back', {'to': 'menu'}))
        intent = r.screen(user, text, self._id(), buttons=buttons, urls=urls, urls_first=urls_first, advance=advance)
        if self.audience.client(user):
            payload = json.loads(r._one('SELECT payload FROM outgoing_intents WHERE intent_id=?',(intent,))['payload'])
            payload['_client_ui'] = 3
            r._run('UPDATE outgoing_intents SET payload=? WHERE intent_id=?',(json.dumps(payload,ensure_ascii=False),intent))
        return intent

    @staticmethod
    def _topic_buttons(action='new'):
        return [(title, action, {'kind': kind}) for kind, title in KINDS.items()]

    def _menu(self, r, user, *, notice=None):
        self._release_faq_context(r, user)
        r.update_session(user, draft_id=None, reply_ticket_id=None, handoff_id=None)
        if not r.scope:
            r._run("UPDATE handoffs SET content='{}' WHERE user_id=? AND content!='{}'", (user,))
        buttons = self._topic_buttons()
        if r.scope:
            buttons.append(('Назад', 'back', {'to':'conversation'}))
        self._screen(r, user, MENU_TEXT, buttons)

    def _nav(self):
        return [('Назад', 'back', {})]

    def _release_faq_context(self, r, user):
        """An explicit new topic may retire only an unconsented free FAQ context."""
        session = r.session(user)
        if session['draft_id']:
            d = r.get_draft(session['draft_id'], user)
            if (d['state'] == 'editing' and d['kind'] == 'anna'
                    and d['step'] in {'faq_question', 'faq_pending'} and d['description'] is None):
                r.cancel_draft(d['draft_id'], user)
                r.update_session(user, draft_id=None)
                # Application.prune_pending clears the old cache after commit.

    def _new(self, r, user, kind, *, source='direct', render=True):
        if kind not in KINDS:
            return
        if r.absence()[0]:
            self._release_faq_context(r, user)
        session = r.session(user)
        if session['draft_id'] and r.get_draft(session['draft_id'],user)['kind']!=kind:
            r.update_session(user,draft_id=None,reply_ticket_id=None)
            session=r.session(user)
        if kind in {'traffic', 'technical'}:
            r.update_session(user, draft_id=None, reply_ticket_id=None)
            self._materials(r, user, kind)
            return
        if session['draft_id']:
            current = r.get_draft(session['draft_id'], user)
            if current['state'] == 'editing' and current['kind'] == kind:
                if render:
                    self._draft(r, user, current['draft_id'])
                return
        existing = r.editing_draft(user, kind)
        if existing:
            r.update_session(user, draft_id=existing['draft_id'], reply_ticket_id=None)
            if render:
                self._draft(r, user, existing['draft_id'])
            return
        if kind == 'registration':
            active = r._one("SELECT * FROM tickets WHERE user_id=? AND kind='registration' AND status NOT IN ('completed','closed')", (user,))
            if active:
                self.registration_screen(r, user, active['ticket_id'])
                return
        if not r.absence()[0]:
            self._screen(r, user, 'Сейчас новые обращения принимает Оператор. Сохранённые заявки доступны по /tickets.', [('В меню', 'menu', {})])
            return
        draft = r.create_draft(user, kind, source=source)
        r.update_session(user, draft_id=draft, reply_ticket_id=None)
        r.edit_draft(draft, user, step='email' if kind == 'registration' else 'client_description')
        if render:
            self._draft(r, user, draft)

    def _draft(self, r, user, draft_id):
        d = r.get_draft(draft_id, user)
        if d['state'] != 'editing':
            if d['submitted_ticket_id']:
                self._ticket(r, user, d['submitted_ticket_id'])
            else:
                self._menu(r, user)
            return
        step = d['step']
        if d['kind'] == 'technical' and step.removeprefix('edit:') in {'stage', 'error_text', 'attempts_text'}:
            r.edit_draft(draft_id, user, step='preview' if d['description'] else 'description')
            step = 'preview' if d['description'] else 'description'
            d = r.get_draft(draft_id, user)
        if step in {'preview', 'client_preview'}:
            self._preview(r, user, d)
        elif step in {'unknown', 'answer', 'faq_pending'}:
            self._traffic(r, user, d)
        else:
            field = step.removeprefix('edit:')
            prompt = ('Напишите вопрос.' if field == 'faq_question' else
                      REGISTRATION_PROMPT if d['kind'] == 'registration' and field == 'email' else
                      'Пришлите любой никнейм.' if d['kind'] == 'registration' else
                      TRAFFIC_QUESTION_PROMPT if d['kind']=='traffic' and step=='traffic_question' else
                      QUESTION_PROMPT if d['kind'] in {'technical','traffic'} else
                      'Опишите ваш вопрос или проблему. При необходимости приложите скриншот.')
            target = {'to': 'materials', 'kind': d['kind']} if d['kind'] in {'technical','traffic'} else {'to':'menu'}
            if d['kind'] == 'registration' and field == 'nickname':
                target = {'to':'form','draft':draft_id,'field':'email'}
            self._screen(r, user, prompt, [('Назад','back',target)])

    def _start_intake(self, r, user, kind):
        if kind not in {'technical','traffic'}:
            return
        r.update_session(user, draft_id=None, reply_ticket_id=None)
        # Older drafts are preserved, never silently reused as a new question.
        steps = ('traffic_question',) if kind=='traffic' else ('client_description','client_preview')
        existing = r.editing_draft(user, kind, steps)
        if not existing and not r.absence()[0]:
            existing = r.editing_draft(user, kind)
            if existing and kind=='traffic':
                # A legacy form can still finish after off, with its explicit Send.
                r.update_session(user,draft_id=existing['draft_id'])
                self._draft(r,user,existing['draft_id'])
                return
        if existing:
            draft = existing['draft_id']
        elif r.absence()[0]:
            draft = r.create_draft(user, kind)
        else:
            self._screen(r,user,'Сейчас новые обращения принимает Оператор.')
            return
        r.update_session(user,draft_id=draft)
        r.edit_draft(draft,user,step='traffic_question' if kind=='traffic' else 'client_description')
        self._draft(r,user,draft)

    def _draft_error(self, r, user, draft, text):
        # The invalid candidate is never stored. Back returns to the saved view.
        valid = (all(draft[k] for k in ('email','nickname')) if draft['kind']=='registration' else bool(draft['description']))
        buttons=[]
        if valid and draft['step']!='traffic_question':
            step='client_preview' if draft['step'].startswith('client_') else 'preview'
            r.edit_draft(draft['draft_id'],user,step=step)
            title='Отправить технический вопрос' if draft['kind']=='technical' else 'Отправить'
            buttons.append((title,'submit',{'draft':draft['draft_id']}))
        buttons.append(('Назад','back',{'to':'draft','draft':draft['draft_id']}))
        self._screen(r,user,text,buttons)

    def _input(self, r, user, draft_id, text, msg):
        d = r.get_draft(draft_id, user)
        if d['state'] != 'editing':
            self._menu(r, user)
            return
        free_faq = d['kind'] == 'anna' and d['step'] in {'faq_question', 'faq_pending'}
        media = self.media(msg)
        if media:
            attachments = r.draft_attachments(draft_id, user)
            if len(attachments) >= 10:
                message = ('В черновике уже 10 вложений. Отправьте вопрос текстом или вернитесь к форме.'
                           if d['step']=='traffic_question' else
                           'В черновике уже 10 вложений. Можно отправить сохранённые данные или вернуться к форме.')
                self._draft_error(r,user,d,message)
                return
            r.add_attachment(draft_id, user, *media)
        if d['kind']=='traffic' and d['step']=='traffic_question':
            if text:
                if len(text)>1600 or any(ord(c)<32 and c not in '\n\t' for c in text):
                    self._draft_error(r,user,d,'Описание может содержать до 1600 символов. Сократите вопрос.')
                    return
                # This explicit intake authorizes this message only. Legacy
                # descriptions never enter the auto-submit path.
                r.edit_draft(draft_id,user,description=text,step='client_preview')
                self._submit(r,user,draft_id)
            else:
                self._draft(r,user,draft_id)
            return
        if not free_faq and (d['kind'] in {'technical', 'anna'} or d['kind'] == 'traffic' and (d['step'].startswith('client_') or d['step'] in {'preview','edit:description'} and d['description'])):
            if text:
                previous = d['description'] or ''
                description = (previous + '\n' + text).strip() if previous and not d['step'].startswith('edit:') else text
                if len(description) > 1600 or any(ord(c) < 32 and c not in '\n\t' for c in description):
                    self._draft_error(r,user,d,'Описание может содержать до 1600 символов. Сократите дополнение.')
                    return
                r.edit_draft(draft_id, user, description=description, step='client_preview' if d['step'].startswith('client_') else 'preview')
            if media and d['description'] and not text:
                r.edit_draft(draft_id,user,step='client_preview' if d['step'].startswith('client_') else 'preview')
            self._draft(r, user, draft_id)
            return
        if d['kind'] == 'registration' and text and not d['step'].startswith('edit:'):
            email_pattern = r'[^\s@]+@[^\s@.]+(?:\.[^\s@.]+)+'
            parts = text.split(maxsplit=1)
            if d['step']=='nickname' and d['email'] and len(parts)==1:
                fields={'nickname':text}
            elif re.fullmatch(email_pattern, parts[0]) and len(parts[0]) <= 254:
                fields = {'email': parts[0]}
                if len(parts) == 2:
                    fields['nickname'] = parts[1]
            elif d['email'] and d['step'] in {'nickname', 'preview'}:
                fields = {'nickname': text}
            else:
                self._draft_error(r,user,d,'Проверьте формат email, например name@example.org. После него укажите любой ник.')
                return
            if len(fields.get('nickname', '')) > 256 or any(ord(c) < 32 and c not in '\n\t' for c in text):
                self._draft_error(r,user,d,'Ник может содержать до 256 символов.')
                return
            r.edit_draft(draft_id, user, **fields)
            current = r.get_draft(draft_id, user)
            r.edit_draft(draft_id, user, step='preview' if current['nickname'] else 'nickname')
            self._draft(r, user, draft_id)
            return
        if not text:
            if media and (d['kind'] == 'traffic' or free_faq) and d['step'] in {'unknown', 'answer', 'faq_pending'} and not d['description']:
                self._screen(r, user, 'Вложение добавлено. Напишите вопрос к нему или передайте предыдущий вопрос Оператору.',
                             [('Передать вопрос Оператору', 'consent', {}), *self._nav()])
                return
            self._draft(r, user, draft_id)
            return
        field = d['step'].removeprefix('edit:')
        if free_faq:
            field = 'description'
        if d['kind'] == 'traffic' and field in {'unknown', 'answer'} and not d['description']:
            field = 'description'  # A follow-up question may replace an unsubmitted FAQ query.
        if field not in PROMPTS:
            self._screen(r, user, 'Чтобы изменить текст, нажмите «Исправить». Вложения добавлены, если были приложены.',
                         [('К карточке', 'resume', {}), *self._nav()])
            return
        limit = {'email': 254, 'nickname': 256, 'description': 1600}.get(field, 400)
        if len(text) > limit or any(ord(c) < 32 and c not in '\n\t' for c in text):
            self._draft_error(r,user,d,f'Введите текст до {limit} символов без служебных символов.')
            return
        if field == 'email' and not re.fullmatch(r'[^\s@]+@[^\s@.]+(?:\.[^\s@.]+)+', text):
            self._draft_error(r,user,d,'Проверьте формат email, например name@example.org.')
            return
        if (d['kind'] == 'traffic' or free_faq) and field == 'description':
            self.pending_questions[user] = (draft_id, text)
            r.edit_draft(draft_id, user, step='faq_pending' if free_faq else 'unknown')
            self._traffic(r, user, r.get_draft(draft_id, user))
            return
        if field in {'stage', 'error_text', 'attempts_text'}:
            r._run('INSERT INTO draft_details(draft_id) VALUES (?) ON CONFLICT DO NOTHING', (draft_id,))
            r._run(f'UPDATE draft_details SET {field}=? WHERE draft_id=?', (text, draft_id))
        else:
            r.edit_draft(draft_id, user, **{field: text})
        steps = self._steps(d['kind'])
        next_step = 'preview' if d['step'].startswith('edit:') else steps[steps.index(field) + 1]
        r.edit_draft(draft_id, user, step=next_step)
        self._draft(r, user, draft_id)

    @staticmethod
    def _steps(kind):
        return {'registration': ['email', 'nickname', 'preview'],
                'technical': ['description', 'preview'],
                'traffic': ['description', 'unknown'], 'anna': ['description', 'preview']}[kind]

    def _preview(self, r, user, d):
        text = self._draft_text(r, user, d)
        title = 'Отправить технический вопрос' if d['kind'] == 'technical' else 'Отправить'
        target = {'to':'form','draft':d['draft_id']}
        self._screen(r, user, text, [(title, 'submit', {'draft': d['draft_id']}), ('Назад','back',target)])

    def _draft_text(self, r, user, d):
        if d['kind'] == 'registration':
            content = f"Email: {d['email']}\nНик: {d['nickname']}"
        else:
            content = d['description'] or ''
        details = r._one('SELECT * FROM draft_details WHERE draft_id=?', (d['draft_id'],))
        if details:
            content += '\n' + '\n'.join(f'{LABELS[k]}: {details[k]}' for k in ('stage', 'error_text', 'attempts_text') if details[k])
        return f"{KINDS[d['kind']]}\n{content}"

    def _traffic(self, r, user, d):
        pending = self.pending_questions.get(user)
        question = pending[1] if pending and pending[0] == d['draft_id'] else d['description']
        if not question:
            r.edit_draft(d['draft_id'], user, step='faq_question' if d['kind'] == 'anna' else 'description')
            self._screen(r, user, 'Напишите вопрос.' if d['kind'] == 'anna' else 'Введите вопрос по трафику.', self._nav())
            return
        if not r.absence()[0]:
            self._faq_unknown(r, user)
            return
        if isinstance(self.faq, Catalog):
            cards = self.faq.select(question, self.faq.available(r, user, self.settings))
            if len(cards) == 1:
                self._faq_answer(r, user, cards[0])
            elif cards:
                intent = self._screen(r, user, 'Уточните тему одним выбором или передайте вопрос Оператору.',
                             [(c.title, 'faq_choice', {'card': c.card_id, 'revision': c.revision}) for c in cards] +
                             [('Передать вопрос Оператору', 'consent', {}), *self._nav()])
                self.faq.guard(r, intent, cards, self.settings)
            else:
                self._faq_unknown(r, user)
            return
        # Compatibility for the pre-catalog port and existing test doubles.
        answer = self.faq.lookup(question)
        if (isinstance(answer, FAQAnswer) and answer.approved and len(answer.text) <= 2800
                and (answer.resource_id is None or r.has_access(user, answer.resource_id))):
            self._screen(r, user, answer.text + '\nПомог ли ответ?',
                         [('Да', 'helped', {}), ('Отправить вопрос Оператору', 'consent', {}), *self._nav()])
        else:
            self._faq_unknown(r, user)

    def _faq_unknown(self, r, user):
        access = [('Проверить доступ к материалам', 'faq_access', {})] if self.settings.start_materials_chat_id and r.absence()[0] else []
        self._screen(r, user, 'Не нашёл готового ответа. Передать вопрос Оператору?',
                     [('Да, посмотреть перед отправкой', 'consent', {}), *access, *self._nav()])

    def _faq_answer(self, r, user, card):
        intent = self._screen(r, user, card.answer + '\nПомог ли ответ?',
                     [('Да', 'helped', {}), ('Отправить вопрос Оператору', 'consent', {}), *self._nav()])
        self.faq.guard(r, intent, (card,), self.settings)

    def _submit(self, r, user, draft_id):
        d = r.get_draft(draft_id, user)
        if d['state'] == 'submitted':
            self._receipt(r, user, r.get_ticket(d['submitted_ticket_id'], user))
            return
        if d['step'] not in {'preview','client_preview'}:
            return
        contact = r._one('SELECT ticket_id FROM contact_updates WHERE draft_id=?', (draft_id,))
        if contact:
            t = r.get_ticket(contact['ticket_id'], user)
            if t['status'] in {'closed', 'completed'}:
                r.cancel_draft(draft_id, user)
                r.update_session(user, draft_id=None)
                self._screen(r, user, 'Эта регистрация уже завершена или закрыта. Контактные данные не изменены.', [('В меню', 'menu', {})])
                return
            ticket = r.update_registration_contacts(draft_id, user, notifications=self._notifications(r, user, 'client_contacts_saved'))
            r.update_session(user, draft_id=None)
            self._ticket(r, user, ticket['ticket_id'])
            return
        try:
            ticket = r.confirm_draft(draft_id, user, notifications=self._notifications(r, user, 'client_receipt', include_client=False))
        except ActiveRegistration as error:
            self._ticket(r, user, error.ticket_id)
            return
        r.update_session(user, draft_id=None)
        self._receipt(r, user, ticket)

    def _receipt(self, r, user, ticket):
        if ticket['kind'] == 'registration':
            self.registration_screen(r,user,ticket['ticket_id'])
        else:
            text = TECHNICAL_SENT if ticket['kind'] == 'technical' else TRAFFIC_SENT if ticket['kind'] == 'traffic' else 'Спасибо! Ваш вопрос отправлен Оператору. Ожидайте ответа.'
            if r.scope:
                text = TECHNICAL_SENT if ticket['kind'] == 'technical' else BUSINESS_AWAY_SENT
                self._finished(r, user, text)
            else:
                self._screen(r,user,text)

    def _finished(self, r, user, text, *, advance=True):
        self._screen(r, user, text, [('Меню', 'menu', {})], advance=advance, terminal=True)

    def registration_screen(self, r, user, ticket_id=None, *, result=None, advance=True):
        verified_now = result == 'member'
        if ticket_id is not None:
            ticket=r.get_ticket(ticket_id,user)
            if result is None and ticket['status'] in {'ready_registration','in_progress'}:
                result='member'
        if result == 'member':
            if r.scope:
                self._finished(r, user, BUSINESS_REGISTRATION_CONFIRMED if verified_now else REGISTRATION_SENT + '.', advance=advance)
            else:
                self._screen(r,user,REGISTRATION_SENT,advance=advance,terminal=True)
            return
        prefix = '' if result is None else ('Пока не удалось подтвердить вступление в закрытый чат. Вступите в него и нажмите «Я подписался» ещё раз.\n\n' if result == 'not_member' else 'Сейчас проверка вступления в закрытый чат недоступна. Нажмите «Я подписался» ещё раз позже.\n\n')
        urls = [('Подписаться на канал',self.settings.channel_url)]
        if self.settings.private_chat_invite_url:
            urls.append(('Вступить в закрытый чат',self.settings.private_chat_invite_url))
        self._screen(r,user,prefix+REGISTRATION_LINKS,[('Я подписался','membership',{'ticket':ticket_id})] if ticket_id else [('Я подписался','membership_check',{})],urls,urls_first=True,advance=advance)

    def _notifications(self, r, user, template, *, include_client=True):
        if r.scope:
            return {}
        result = {}
        for recipient, key in ((user, template), (self.settings.anna_telegram_id, 'anna_update')):
            if recipient == user and not include_client:
                continue
            if r._one('SELECT 1 FROM users WHERE user_id=? AND direct_chat_id IS NOT NULL', (recipient,)):
                result[recipient] = key
        return result

    def _ticket(self, r, user, ticket_id):
        t = r.get_ticket(ticket_id, user)
        r.update_session(user,draft_id=None,reply_ticket_id=None)
        if t['kind'] == 'registration' and t['status'] not in {'needs_data','completed','closed'}:
            self.registration_screen(r,user,ticket_id)
            return
        text = f"Заявка №{ticket_id}: {STATUS[t['status']]}.\n{KINDS[t['kind']]}\n"
        text += f"Email: {t['email']}\nНик: {t['nickname']}" if t['kind'] == 'registration' else (t['description'] or '')
        details = r._one('SELECT * FROM draft_details WHERE draft_id=?', (t['draft_id'],))
        if details:
            text += '\n' + '\n'.join(f'{LABELS[k]}: {details[k]}' for k in ('stage', 'error_text', 'attempts_text') if details[k])
        events = r.ticket_events(ticket_id, user)
        request = next((e['detail'] for e in reversed(events) if e['event_type'] == 'status_changed' and e['status'] == 'needs_data'), None)
        if t['status'] == 'needs_data' and request:
            text += '\nОператор просит уточнить: ' + request[:1000]
        buttons = [('Вложения', 'attachments', {'ticket': ticket_id})] if r.ticket_attachments(ticket_id, user) or r.reply_attachments(ticket_id, user) else []
        if t['status'] == 'needs_data':
            buttons += [('Ответить на уточнение', 'reply', {'ticket': ticket_id})]
        urls = []
        if t['kind'] == 'registration':
            text += '\nПодпишитесь на канал и вступите в закрытый чат, затем нажмите «Я подписался». Проверяем только вступление в закрытый чат. Оператор создаст аккаунт вручную.'
            if t['status'] not in {'completed', 'closed'}:
                buttons += [('Уточнить email и ник', 'contacts', {'ticket': ticket_id})]
            buttons += [('Я подписался', 'membership', {'ticket': ticket_id})]
            urls += [('Канал компании', self.settings.channel_url)]
            if self.settings.private_chat_invite_url:
                urls += [('Вступить в закрытую группу', self.settings.private_chat_invite_url)]
        if r.absence()[0]:
            text += '\n' + r.absence_greeting()
        self._screen(r, user, text[:4000], buttons, urls)

    def _tickets(self, r, user, after=0):
        r.update_session(user,draft_id=None,reply_ticket_id=None)
        tickets = r.list_tickets(owner_id=user, after=after, limit=10)
        buttons = [(f"№{t['ticket_id']} · {KINDS[t['kind']]} · {STATUS[t['status']]}", 'ticket', {'ticket': t['ticket_id']}) for t in tickets]
        if len(tickets) == 10:
            buttons += [('Далее', 'tickets', {'after': tickets[-1]['ticket_id']})]
        self._screen(r, user, 'Выберите номер заявки.' if tickets else 'Заявок пока нет.', [*buttons, ('В меню', 'menu', {})])

    def _reply_prompt(self, r, user, ticket_id):
        ticket=r.get_ticket(ticket_id,user)
        if ticket['status']!='needs_data':
            self._ticket(r,user,ticket_id)
            return
        r.update_session(user,draft_id=None,reply_ticket_id=ticket_id)
        self._screen(r,user,f'Пришлите уточнение к заявке №{ticket_id} одним сообщением.',
                     [('Назад','back',{'to':'ticket','ticket':ticket_id})])

    def _reply(self, r, user, ticket_id, text, msg):
        t = r.get_ticket(ticket_id, user)
        if t['status'] != 'needs_data':
            r.update_session(user, reply_ticket_id=None)
            self._ticket(r, user, ticket_id)
            return
        media = self.media(msg)
        if media:
            count = r._one('SELECT count(*) n FROM reply_files WHERE ticket_id=? AND user_id=? AND event_id IS NULL', (ticket_id, user))['n']
            if count >= 10:
                self._screen(r,user,'К уточнению уже добавлено 10 вложений. Пришлите текст.',[('Назад','back',{'to':'reply','ticket':ticket_id})])
                return
            r._run('INSERT INTO reply_files(ticket_id,user_id,media_type,file_id) VALUES (?,?,?,?) ON CONFLICT DO NOTHING', (ticket_id, user, *media))
        if not text or len(text) > 2000 or any(ord(c) < 32 and c not in '\n\t' for c in text):
            self._screen(r, user, 'Пришлите уточнение текстом до 2000 символов. Приложенный файл сохранён для этого уточнения.' if media else 'Пришлите уточнение текстом до 2000 символов.', [('Назад','back',{'to':'reply','ticket':ticket_id})])
            return
        event_id = r.client_reply(ticket_id, user, text, event_key=self.key + ':reply',
                                  notifications=self._notifications(r, user, 'client_reply_saved'))
        r._run('UPDATE reply_files SET event_id=? WHERE ticket_id=? AND user_id=? AND event_id IS NULL', (event_id, ticket_id, user))
        r.update_session(user, reply_ticket_id=None)
        self._screen(r, user, f'Уточнение к заявке №{ticket_id} сохранено и будет доступно Оператору.', [('К заявке', 'ticket', {'ticket': ticket_id})])

    def _contacts(self, r, user, ticket):
        s = r.session(user)
        if s['draft_id'] and r.get_draft(s['draft_id'], user)['state'] == 'editing':
            self._screen(r, user, 'Сначала завершите или отмените текущий черновик.', [('Продолжить', 'resume', {}), ('Отменить', 'cancel', {})])
            return
        draft = r.create_draft(user, 'registration')
        r.edit_draft(draft, user, email=ticket['email'], nickname=ticket['nickname'], step='preview')
        r._run('INSERT INTO contact_updates VALUES (?,?)', (draft, ticket['ticket_id']))
        r.update_session(user, draft_id=draft, reply_ticket_id=None)
        self._draft(r, user, draft)

    def _cancel(self, r, user):
        s = r.session(user)
        if s['draft_id'] and r.get_draft(s['draft_id'], user)['state'] == 'editing':
            r.cancel_draft(s['draft_id'], user)
        if s['reply_ticket_id']:
            r.get_ticket(s['reply_ticket_id'], user)
            r._run('DELETE FROM reply_files WHERE ticket_id=? AND user_id=? AND event_id IS NULL', (s['reply_ticket_id'], user))
        r.update_session(user, draft_id=None, reply_ticket_id=None, handoff_id=None)
        self._menu(r, user)

    def _back(self, r, user, target=None):
        s = r.session(user)
        if not target:
            row = r._one("SELECT b.arguments FROM client_buttons b JOIN outgoing_intents i USING(intent_id) WHERE b.user_id=? AND b.revision=? AND b.action='back' AND json_extract(i.payload,'$.business_connection_id') IS ? AND i.business_generation IS ? ORDER BY b.rowid DESC LIMIT 1",(user,s['revision'],r.scope,r.absence()[1] if r.scope else None))
            target = json.loads(row['arguments']) if row else {}
        if target.get('to') == 'conversation' and r.scope:
            r.update_session(user, draft_id=None)
            self._screen(r, user, 'Можно просто написать ваш вопрос здесь.', terminal=True)
        elif target.get('to') == 'menu':
            r.update_session(user,reply_ticket_id=None)
            self._menu(r,user)
        elif target.get('to') == 'materials' and target.get('kind') in {'technical','traffic'}:
            r.update_session(user,draft_id=None,reply_ticket_id=None)
            self._materials(r,user,target['kind'])
        elif target.get('to') == 'reply':
            self._reply_prompt(r,user,target['ticket'])
        elif target.get('to') == 'ticket':
            self._ticket(r,user,target['ticket'])
        elif target.get('to') == 'draft':
            d=r.get_draft(target['draft'],user)
            if d['state']=='editing':
                r.update_session(user,draft_id=d['draft_id'],reply_ticket_id=None)
                self._draft(r,user,d['draft_id'])
            else:
                self._menu(r,user)
        elif target.get('to') == 'form':
            d = r.get_draft(target['draft'],user)
            if d['state'] != 'editing':
                self._menu(r,user)
                return
            r.update_session(user,draft_id=d['draft_id'],reply_ticket_id=None)
            step = ('email' if d['kind']=='registration' else
                    'faq_question' if d['kind']=='anna' and not d['description'] and not d['step'].startswith('client_') else
                    'client_description' if d['kind']=='anna' else
                    'client_description' if d['step'].startswith('client_') else 'description')
            r.edit_draft(d['draft_id'],user,step=target.get('field',step))
            self._draft(r,user,d['draft_id'])
        elif s['draft_id']:
            d = r.get_draft(s['draft_id'],user)
            if d['step'] in {'preview','client_preview','faq_pending','unknown','answer'}:
                self._back(r,user,{'to':'form','draft':d['draft_id']})
            else:
                self._menu(r,user)
        else:
            r.update_session(user,reply_ticket_id=None)
            self._menu(r,user)

    def _membership(self, r, user, ticket=None):
        if ticket is None:
            active = r._one("SELECT ticket_id FROM tickets WHERE user_id=? AND kind='registration' AND status NOT IN ('completed','closed')",(user,))
            ticket = active['ticket_id'] if active else None
        if self.settings.private_chat_id:
            r.allow_membership_resource(self.settings.private_chat_id, 'registration_group')
            r.intent(user, 'membership', {'resource': self.settings.private_chat_id, 'revision': r.session(user)['revision'], 'registration_ticket': ticket}, self._id())
        else:
            self.registration_screen(r,user,ticket,result='error')

    def _callback(self, r, query):
        user = query.get('from', {}).get('id')
        if not self.audience.client(user) or query.get('from', {}).get('is_bot'):
            return
        button = r.button(query.get('data'), user, query.get('message', {}), self.me['id'])
        if not button:
            if r.bound_button(query.get('data'),user,query.get('message',{}),self.me['id']):
                r.intent(user,'answerCallbackQuery',{'callback_query_id':query['id'],'text':'Кнопка устарела. Напишите «меню».' if r.scope else 'Кнопка устарела. Откройте /start.'},self._id())
            return
        action, args = button
        s = r.session(user)
        if action=='saved' and (s['reply_ticket_id'] or s['draft_id'] is not None and s['draft_id']!=args['draft']):
            r.intent(user,'answerCallbackQuery',{'callback_query_id':query['id'],'text':'Эта заявка уже отправлена. Сейчас открыта другая форма.'},self._id())
            return
        r.intent(user, 'answerCallbackQuery', {'callback_query_id': query['id']}, self._id())
        try:
            if action == 'menu':
                r.update_session(user, reply_ticket_id=None)
                self._menu(r, user)
            elif action in {'new', 'greeting_topic'}:
                self._new(r, user, args['kind'])
            elif action == 'resume' and s['draft_id']:
                self._draft(r, user, s['draft_id'])
            elif action == 'intake':
                self._start_intake(r,user,args['kind'])
            elif action == 'materials':
                self._materials(r, user, args.get('branch', 'traffic'))
            elif action == 'membership_check':
                r.update_session(user,draft_id=None,reply_ticket_id=None)
                self._membership(r, user)
            elif action == 'cancel':
                self._cancel(r, user)
            elif action == 'back':
                self._back(r, user, args)
            elif action == 'tickets':
                self._tickets(r, user, args['after'])
            elif action in {'ticket', 'reply', 'membership', 'attachments', 'contacts'}:
                t = r.get_ticket(args['ticket'], user)
                if action == 'contacts' and t['kind'] == 'registration' and t['status'] not in {'closed', 'completed'}:
                    self._contacts(r, user, t)
                elif action == 'ticket':
                    self._ticket(r, user, t['ticket_id'])
                elif action == 'membership' and t['kind'] == 'registration':
                    r.update_session(user,draft_id=None,reply_ticket_id=None)
                    self._membership(r, user,t['ticket_id'])
                elif action == 'reply' and t['status'] != 'needs_data':
                    self._ticket(r,user,t['ticket_id'])
                elif action == 'reply' and t['status'] == 'needs_data':
                    self._reply_prompt(r,user,t['ticket_id'])
                elif action == 'attachments':
                    for a in [*r.ticket_attachments(t['ticket_id'], user), *r.reply_attachments(t['ticket_id'], user)]:
                        method = 'sendPhoto' if a['media_type'] == 'photo' else 'sendDocument'
                        r.intent(user, method, {'chat_id': user, a['media_type']: a['file_id']}, self._id())
            elif action in {'submit', 'saved'}:
                self._submit(r, user, args['draft'])
            elif action == 'edit' and s['draft_id']:
                d = r.get_draft(s['draft_id'], user)
                if args['field'] in self._steps(d['kind'])[:-1] or (d['kind'] == 'technical' and args['field'] in {'stage','error_text','attempts_text'}):
                    r.edit_draft(d['draft_id'], user, step='edit:' + args['field'])
                    self._draft(r, user, d['draft_id'])
            elif action == 'consent' and s['draft_id']:
                d = r.get_draft(s['draft_id'], user)
                if d['kind'] == 'traffic' or d['step'] == 'faq_pending':
                    pending = self.pending_questions.get(user)
                    if pending and pending[0] == d['draft_id']:
                        r.edit_draft(s['draft_id'], user, description=pending[1])
                    elif not d['description']:
                        self._traffic(r, user, d)
                        return
                r.edit_draft(s['draft_id'], user, step='preview')
                self._draft(r, user, s['draft_id'])
            elif action == 'faq_choice' and s['draft_id'] and isinstance(self.faq, Catalog):
                card = next((c for c in self.faq.available(r, user, self.settings)
                             if c.card_id == args['card'] and c.revision == args['revision']), None)
                if card and r.absence()[0]:
                    self._faq_answer(r, user, card)
                else:
                    self._faq_unknown(r, user)
            elif action == 'faq_access' and s['draft_id'] and r.absence()[0]:
                resource = self.settings.start_materials_chat_id
                if resource:
                    r.allow_membership_resource(resource, 'materials_group' if resource != self.settings.private_chat_id else 'registration_group')
                    r.intent(user, 'membership', {'resource': resource, 'revision': s['revision'], 'faq': True}, self._id())
            elif action == 'helped':
                self._cancel(r, user)
            elif action in {'handoff', 'transfer'}:
                self._menu(r, user)
        except OwnershipError:
            # Never fall back to an unscoped operator read.
            self._menu(r, user)

    @staticmethod
    def media(msg):
        if msg.get('photo'):
            return 'photo', msg['photo'][-1]['file_id']
        if msg.get('document'):
            return 'document', msg['document']['file_id']
        return None

    def _materials(self, r, user, branch, *, draft=None):
        # Reserve this navigation before the asynchronous access check. Other
        # buttons from the old menu must not also appear accepted while waiting.
        r.session(user)
        r.advance_revision(user)
        resource = self.settings.start_materials_chat_id
        if type(resource) is int and resource < 0 and resource != self.settings.channel_chat_id and r.absence()[0]:
            r.allow_membership_resource(resource, 'registration_group' if resource == self.settings.private_chat_id else 'materials_group')
            r.intent(user, 'membership', {'resource': resource, 'revision': r.session(user)['revision'],
                                         'materials_branch': branch, 'draft': draft}, self._id())
        else:
            self.materials_screen(r, user, branch, accessible=False, draft=draft)

    def materials_screen(self, r, user, branch, *, accessible, draft=None):
        if branch not in {'technical','traffic'}:
            return None
        r.update_session(user,draft_id=None,reply_ticket_id=None)
        url = self.settings.start_materials_url if accessible else None
        text = TECHNICAL_LANDING if branch == 'technical' else TRAFFIC_LANDING
        if not url:
            text += '\nМатериалы доступны после подтверждения доступа к закрытому чату.'
        title = 'Другой вопрос' if branch == 'technical' else 'Нет ответа'
        urls = [('Всё для старта' if branch == 'technical' else 'Смотреть',url)] if url else []
        intent = self._screen(r,user,text,[(title,'intake',{'kind':branch}),('Назад','back',{'to':'menu'})],urls,urls_first=True)
        if url:
            # Local resource guard accompanies the durable payload, never Telegram params.
            payload = json.loads(r._one('SELECT payload FROM outgoing_intents WHERE intent_id=?', (intent,))['payload'])
            payload['_materials_resource'] = self.settings.start_materials_chat_id
            payload['_materials_branch'] = branch
            payload['_materials_draft'] = draft
            payload['_materials_revision'] = r.session(user)['revision']
            r._run('UPDATE outgoing_intents SET payload=? WHERE intent_id=?', (json.dumps(payload, ensure_ascii=False), intent))
        return intent

    def _business(self, r, msg, connection):
        s = self.settings
        user = msg.get('chat', {}).get('id')
        sender = msg.get('from', {})
        scope = msg.get('business_connection_id')
        if (not self.audience.business(scope, user) or msg.get('chat', {}).get('type') != 'private'
                or msg.get('sender_business_bot') or sender.get('is_bot')
                or not valid_connection(connection, s) or connection.get('id') != scope):
            return
        previous = r._one('SELECT 1 FROM business_chats WHERE connection_id=? AND chat_id=?', (scope, user))
        inherited = None
        if not previous and s.business_audience == 'selected':
            inherited = r._one('SELECT * FROM business_chats WHERE chat_id=? AND user_id=? ORDER BY updated_at DESC,rowid DESC LIMIT 1', (user, user))
        if sender.get('id') == s.anna_telegram_id:
            # Telegram marks implicit greetings/away/scheduled messages this way.
            # They are not a human takeover and must not change any existing pause.
            if msg.get('is_from_offline') is True:
                return
            control = r._one('SELECT start_utc FROM runtime_control WHERE singleton=1')
            if not r.absence()[0] or msg.get('date', 0) < (control['start_utc'] or 0):
                return
            r.business_chat(scope, user, user)
            if inherited:
                r._run('UPDATE business_chats SET paused=?,pause_origin=?,pause_generation=? WHERE connection_id=? AND chat_id=?',
                       (inherited['paused'], inherited['pause_origin'], inherited['pause_generation'], scope, user))
            # Preserve a manual pause; a new period releases automatic takeover only.
            chat = r._one('SELECT paused,pause_origin FROM business_chats WHERE connection_id=? AND chat_id=?', (scope, user))
            if not (chat['paused'] and chat['pause_origin'] == 'manual' and (previous or inherited)):
                self.pause_business(r, scope, user, paused=True, origin='automatic')
            return
        if sender.get('id') != user:
            return
        r.business_chat(scope, user, user)
        r._run('UPDATE business_chats SET updated_at=? WHERE connection_id=? AND chat_id=?', (r.now, scope, user))
        if not previous:
            if inherited:
                # A fresh owner-validated connection must not release takeover
                # of the same real conversation. Keep automatic period as well.
                r._run('UPDATE business_chats SET paused=?,pause_origin=?,pause_generation=? WHERE connection_id=? AND chat_id=?',
                       (inherited['paused'], inherited['pause_origin'], inherited['pause_generation'], scope, user))
            else:
                r.pause_business(scope, user, paused=False)
        enabled, generation = r.absence()
        period = r._one('SELECT start_utc FROM runtime_control WHERE singleton=1')
        if (not enabled or r.is_business_paused(scope, user)
                or msg.get('date', 0) < (period['start_utc'] or 0)):
            return
        version = greeting_version(generation)
        greeted = r._one('SELECT 1 FROM business_greetings WHERE connection_id=? AND chat_id=? AND generation=?', (scope, user, version))
        initial = r._all("SELECT state,error_code,telegram_message_id FROM outgoing_intents WHERE user_id=? AND method='sendMessage' AND business_generation=? AND json_extract(payload,'$.business_connection_id')=? AND json_extract(payload,'$.text')=?",(user,generation,scope,BUSINESS_GREETING))
        # Retry the full introduction only on a NEW inbound after unambiguous
        # rejection. Pending/delivered/uncertain matching sends always block it.
        retry_initial = bool(initial) and all(j['state']=='failed' and j['telegram_message_id'] is None
                                             and type(j['error_code']) is int and 400<=j['error_code']<500 and j['error_code']!=429 for j in initial)
        greeted = bool(greeted or initial) and not retry_initial
        r = BusinessRepository(r.repo, scope)
        text = msg.get('text', msg.get('caption', '')).strip()
        if not greeted:
            r._run('INSERT OR IGNORE INTO business_greetings VALUES (?,?,?)', (scope, user, version))
            self._screen(r, user, BUSINESS_GREETING, self._topic_buttons('greeting_topic'), terminal=True)
        session = r.session(user)
        words = text.casefold().replace('ё', 'е')
        if words in {'меню', '/menu', '/start'}:
            self._menu(r, user)
        elif words in {'назад', '/back'}:
            self._back(r, user)
        elif session['draft_id']:
            self._input(r, user, session['draft_id'], text, msg)
        else:
            cards = (self.faq.select(text[:1600], self.faq.available(r, user, s))
                     if text and isinstance(self.faq, Catalog) else ())
            if len(cards) == 1:
                card = cards[0]
                if card.card_id == 'registration':
                    self._new(r, user, 'registration')
                    return
                answer = card.answer.removesuffix(' Вопрос Оператору можно передать через этого бота.')
                intent = self._screen(r, user, answer, [('Назад','back',{'to':'menu'})])
                self.faq.guard(r, intent, cards, s)
                return
            kind = self._business_topic(words)
            if kind:
                self._new(r, user, kind)
            elif greeted or "?" in words or "заказ" in words:
                self._finished(r, user, BUSINESS_AWAY_SENT)

    @staticmethod
    def _business_topic(text):
        if re.search(r'стать партнером|регистрац|зарегистрир', text):
            return 'registration'
        if re.search(r'технич|тех\.? проблем|ошибк|не работает|не могу войти', text):
            return 'technical'
        if 'трафик' in text:
            return 'traffic'
        if re.search(r'связаться с оператором|вопрос оператору|передать оператору', text):
            return 'anna'
        return None

    def pause_business(self, r, scope, user, *, paused, origin='manual'):
        # selected can observe a new scope for the same owner's conversation.
        # Pausing that peer must also stop its pending replies on older scopes.
        scopes = [scope]
        if self.settings.business_audience == 'selected':
            scopes = [c['connection_id'] for c in r._all('SELECT connection_id FROM business_chats WHERE chat_id=? AND user_id=?', (user, user))]
        for target in scopes:
            if self.audience.business(target, user):
                r.pause_business(target, user, paused=paused, origin=origin)
