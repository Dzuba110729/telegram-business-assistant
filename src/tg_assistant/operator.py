"""Operator's private, transactional interface. No network and no username authority."""
from datetime import datetime, timezone
import json
import hashlib
from functools import wraps
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from tg_assistant.router import KINDS, STATUS
from tg_assistant.storage import OwnershipError, StateError
from tg_assistant.faq import Catalog

QUEUES = {'Новые': ('accepted', None), 'Партнёрские': (None, 'registration'),
          'Технические': (None, 'technical'), 'Для Оператора': (None, 'anna'),
          'Ожидают клиента': ('needs_data', None), 'Готовые к регистрации': ('ready_registration', None),
          'В работе': ('in_progress', None), 'Трафик': (None, 'traffic')}
AUDIENCE_LABELS = {'pilot': 'только проверочный аккаунт', 'allowlist': 'выбранные клиенты',
                   'open': 'все клиенты прямого чата', 'selected': 'все разрешённые в Telegram переписки'}


def stamp(value, zone=None):
    if value is None:
        return 'не задано'
    tz = ZoneInfo(zone) if zone else timezone.utc
    return datetime.fromtimestamp(value, tz).strftime('%d.%m.%Y %H:%M') + ' (' + (zone or 'UTC') + ')'



def parse_instant(text, zone):
    tz = ZoneInfo(zone)
    try:
        local = datetime.strptime(text, '%d.%m.%Y %H:%M')
    except ValueError:
        value = datetime.fromisoformat(text)
        if value.utcoffset() is None or value.astimezone(tz).utcoffset() != value.utcoffset():
            raise ValueError()
        return int(value.timestamp())
    valid = []
    for fold in (0, 1):
        candidate = local.replace(tzinfo=tz, fold=fold)
        if candidate.astimezone(timezone.utc).astimezone(tz).replace(tzinfo=None) == local:
            valid.append(candidate.timestamp())
    if len(set(valid)) != 1:
        raise ValueError()
    return int(valid[0])


def authorized(method):
    @wraps(method)
    def checked(self, r, *args, **kwargs):
        self.require(r)
        return method(self, r, *args, **kwargs)
    return checked


def delivery_label(row):
    if row['state'] == 'delivered':
        return f"доставлено, message_id={row['telegram_message_id']}"
    if row['state'] == 'uncertain':
        return 'результат неизвестен; автоматического повтора нет'
    if row['state'] == 'failed':
        return f"отказ API/запрет доставки, код {row['error_code']}; блокировка пользователем не подтверждена"
    labels = {'pending': 'ожидает отправки', 'retry': 'повтор после отказа API',
              'claimed': 'готовится к отправке', 'sending': 'отправляется'}
    return f"{labels.get(row['state'], 'неизвестное состояние')}, код {row['error_code']}"


class Operator:
    def __init__(self, router):
        self.router = router
        self.s = router.settings
        self.user = self.s.anna_telegram_id
        self.audience = router.audience

    def authorize(self, r, user):
        if type(user) is not int or user != self.s.anna_telegram_id:
            raise OwnershipError()
        r.operator_id = user

    def require(self, r):
        if type(r.operator_id) is not int or r.operator_id != self.s.anna_telegram_id:
            raise OwnershipError()

    @authorized
    def get_ticket(self, r, number):
        ticket = r.get_ticket(number)
        if not self.audience.client(ticket['user_id']):
            raise OwnershipError()
        return ticket

    @authorized
    def screen(self, r, text, buttons=()):
        self.router._screen(r, self.user, text, [*buttons, ('Меню Оператора', 'op_menu', {})])

    @authorized
    def menu(self, r):
        r.operator_state(self.user, {})
        r.ticket_id = None
        self.screen(r, 'Очередь Оператора. Выберите раздел.',
                    [(name, 'op_queue', {'name': name, 'after': 0}) for name in QUEUES] +
                    [('Поиск по номеру', 'op_search', {}), ('Отсутствие и переписка', 'op_settings', {}),
                     ('Доставка сообщений', 'op_deliveries', {'after': 0}),
                     ('Материалы FAQ', 'op_faq', {}), ('Состояние сервиса', 'op_health', {})])

    @authorized
    def health(self, r):
        from tg_assistant.operations import diagnostics
        d = diagnostics(r)
        queues = d['queues']
        text = ('Локальная диагностика. Доступность Telegram отдельно не проверяется.\n'
                f"Последний успешный polling: {stamp(d['last_poll_at'])}\n"
                f"Обработано последнее обновление: {stamp(d['last_processed_at'])}\n"
                f"Проверенная копия: {stamp(d['last_backup_verified_at'])}\n"
                f"Ошибок polling с начала учёта: {d['poll_errors']}\n")
        for table, label in [('outbox', 'Уведомления'), ('outgoing_intents', 'Ответы')]:
            q = queues[table]
            pending = sum(q.get(k, 0) for k in ('pending', 'claimed', 'sending', 'retry'))
            text += f"{label}: в очереди {pending}, отказов {q.get('failed', 0)}, неизвестный результат {q.get('uncertain', 0)}.\n"
        self.screen(r, text)

    @authorized
    def faq_list(self, r, published=False, after=0):
        catalog = self.router.faq
        if not isinstance(catalog, Catalog):
            self.screen(r, 'Каталог FAQ не подключён.')
            return
        cards = [c for c in catalog.cards if catalog.published(r, c, self.s) == published]
        page = cards[after:after + 8]
        self.screen(r, ('Опубликованные FAQ.' if published else 'Черновики FAQ. Клиентам доступны только явно утверждённые ревизии.'),
                    [(c.title, 'op_faq_card', {'card': c.card_id}) for c in page] +
                    ([('Далее', 'op_faq_list', {'published': published, 'after': after + 8})] if len(cards) > after + 8 else []) +
                    ([('Просмотреть публичный FAQ целиком', 'op_faq_review', {})] if not published else []) +
                    [('Черновики FAQ' if published else 'Опубликованные FAQ', 'op_faq_list', {'published': not published, 'after': 0})])

    @authorized
    def faq_text(self, r, ident):
        catalog = self.router.faq
        card = catalog.by_id.get(ident) if isinstance(catalog, Catalog) else None
        if not card:
            raise StateError()
        published = catalog.published(r, card, self.s)
        resource = card.resource(self.s)
        row = r._one('SELECT approval_source FROM faq_cards WHERE card_id=?', (ident,))
        publication = ('согласована через Codex, опубликована локальным администратором'
                       if row['approval_source'] == 'codex_user_chat' else 'утверждена Оператором')
        return (f"FAQ {ident} · {card.title}\nРевизия: {card.revision}\n"
                f"Публикация: {publication if published else 'черновик / отозвана'}\n"
                f"Доступ: {card.access}; ресурс: {resource if resource is not None else 'публично' if card.access == 'public' else 'не настроен'}\n"
                f"Источник: {card.source}\nПроверено: {card.checked_on}\n"
                f"Варианты вопроса:\n" + '\n'.join(card.questions) + '\nПолный ответ:\n' + card.answer)

    @authorized
    def faq_card(self, r, ident):
        text = self.faq_text(r, ident)
        card = self.router.faq.by_id[ident]
        row = r._one('SELECT * FROM faq_cards WHERE card_id=?', (ident,))
        published = self.router.faq.published(r, card, self.s)
        resource = card.resource(self.s)
        history = r._all('SELECT decision,actor_id,created_at,revision FROM faq_audit WHERE card_id=? ORDER BY audit_id DESC LIMIT 5', (ident,))
        note = '\n'.join(f"{h['decision']} · ID {h['actor_id']} · {stamp(h['created_at'])} · {h['revision'][:12]}" for h in history)
        decision = [('Отозвать публикацию' if published else 'Утвердить эту ревизию', 'op_faq_decide',
                     {'card': ident, 'revision': card.revision, 'epoch': row['epoch'], 'approve': not published})]
        if card.access != 'public' and resource is None:
            decision = []
            note += '\nДля публикации настройте ресурс ' + card.access + '.'
        self.screen(r, text + '\nИзменение текста, источника или доступа потребует нового утверждения.\n' + note,
                    [*decision,
                     ('Черновики FAQ', 'op_faq_list', {'published': False, 'after': 0}),
                     ('Опубликованные FAQ', 'op_faq_list', {'published': True, 'after': 0})])

    @authorized
    def faq_review(self, r):
        catalog = self.router.faq
        if not isinstance(catalog, Catalog):
            raise StateError()
        snapshot = catalog.review_snapshot(r, self.s)
        if not snapshot:
            self.screen(r, 'Новых публичных черновиков нет.', [('Опубликованные FAQ', 'op_faq_list', {'published': True, 'after': 0})])
            return
        review_digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
        pages = []
        for index, item in enumerate(snapshot, 1):
            card = catalog.by_id[item['card']]
            text = (f"Публичный FAQ · {index}/{len(snapshot)}\n{card.title}\n\nОтвет клиенту:\n{card.answer}\n\n"
                    'Варианты вопроса:\n' + '\n'.join(card.questions) +
                    f"\n\nКому доступен: всем клиентам.\nИсточник: {card.source}\nПроверено: {card.checked_on}")
            intent = r.intent(self.user, 'sendMessage', {'chat_id': self.user, 'text': text}, self.router._id())
            pages.append({'intent': intent, 'hash': hashlib.sha256(text.encode()).hexdigest()})
        r.operator_state(self.user, {'mode': 'faq_review', 'snapshot': snapshot, 'pages': pages, 'digest': review_digest})
        self.screen(r, f"Выше отправлены полные тексты {len(snapshot)} публичных черновиков, вопросы и источники.\n"
                    'Проверьте каждый ответ. Кнопка ниже утверждает весь показанный набор. Закрытые материалы в него не входят.\n'
                    'Если хотя бы один текст не доставлен или изменился, публикации не будет.',
                    [(f"Утвердить {len(snapshot)} публичных ответов", 'op_faq_review_confirm', {'digest': review_digest}),
                     ('Вернуться без утверждения', 'op_faq', {})])

    @authorized
    def faq_review_confirm(self, r, digest):
        state = r.operator_state(self.user)
        if (not isinstance(self.router.faq, Catalog) or state.get('mode') != 'faq_review' or state.get('digest') != digest
                or not state.get('snapshot') or len(state.get('pages', [])) != len(state['snapshot'])):
            raise StateError()
        for page in state['pages']:
            job = r._one('SELECT * FROM outgoing_intents WHERE intent_id=?', (page['intent'],))
            if (not job or job['state'] != 'delivered' or type(job['telegram_message_id']) is not int
                    or job['telegram_message_id'] <= 0 or job['operator_id'] != self.user
                    or job['user_id'] != self.user or job['method'] != 'sendMessage'):
                raise StateError()
            payload = json.loads(job['payload'])
            if payload.get('chat_id') != self.user or hashlib.sha256(payload.get('text', '').encode()).hexdigest() != page['hash']:
                raise StateError()
        r._run('SAVEPOINT faq_review_confirmation')
        try:
            self.router.faq.decide_review(r, self.s, state['snapshot'])
            r.audit(self.user, 'faq_public_review_approved', target_type='faq_review',
                    previous={'digest': digest, 'snapshot': state['snapshot'], 'pages': state['pages']})
            r.operator_state(self.user, {})
        except BaseException:
            r._run('ROLLBACK TO faq_review_confirmation')
            r._run('RELEASE faq_review_confirmation')
            raise
        r._run('RELEASE faq_review_confirmation')
        self.screen(r, f"Утверждены {len(state['snapshot'])} публичных ответов. Они доступны клиентам при включённом отсутствии.",
                    [('Опубликованные FAQ', 'op_faq_list', {'published': True, 'after': 0})])

    def message(self, r, user, text):
        self.authorize(r, user)
        if text.split(' ', 1)[0] in {'/start', '/menu', '/cancel', '/help'}:
            self.menu(r)
            return
        state = r.operator_state(user)
        mode = state.get('mode')
        if mode == 'search':
            if len(text) <= 19 and text.isascii() and text.isdigit() and 0 < int(text) < 2**63 - 1:
                try:
                    self.ticket(r, int(text))
                    return
                except OwnershipError:
                    pass
            self.screen(r, 'Заявка не найдена. Введите числовой номер.')
        elif mode in {'question', 'complete', 'close'}:
            try:
                t = self.get_ticket(r, state['ticket'])
            except OwnershipError:
                self.menu(r)
                return
            if t['status'] != state['status'] or t['updated_at'] != state['updated_at'] or t['status'] in {'completed', 'closed'}:
                self.ticket(r, t['ticket_id'])
                return
            if not text or len(text) > 2000 or any(ord(c) < 32 and c not in '\n\t' for c in text):
                self.screen(r, 'Введите текст от 1 до 2000 символов.')
                return
            state['text'] = text
            r.operator_state(user, state)
            self.screen(r, f"Заявка №{t['ticket_id']}. Подтвердите текст клиенту:\n{text}",
                        [('Подтвердить текст', 'op_text_confirm', {'mode': mode, 'ticket': t['ticket_id']})])
        elif mode == 'schedule':
            self.schedule_input(r, state, text)
        else:
            self.menu(r)

    @authorized
    def queue(self, r, name, after):
        status, kind = QUEUES[name]
        rows = r.list_tickets(status=status, kind=kind, after=after, limit=10)
        self.screen(r, name + (': выберите заявку.' if rows else ': заявок нет.'),
                    [(f"№{t['ticket_id']} · {STATUS[t['status']]}", 'op_ticket', {'ticket': t['ticket_id']}) for t in rows if self.audience.client(t['user_id'])] +
                    ([('Далее', 'op_queue', {'name': name, 'after': rows[-1]['ticket_id']})] if len(rows) == 10 else []))

    @authorized
    def ticket(self, r, number):
        t = self.get_ticket(r, number)
        r.operator_state(self.user, {})
        r.ticket_id = number
        text = (f"Заявка №{number}\nТип: {KINDS[t['kind']]}\nСтатус: {STATUS[t['status']]}\n"
                f"Создана: {stamp(t['created_at'])}\nИсточник: {('прямой чат бота' if t['source'] == 'direct' else 'переписка Оператора')}\nКлиент ID: {t['user_id']}\n"
                f"Email: {t['email'] or '—'}\nНик: {t['nickname'] or '—'}\nОписание: {t['description'] or '—'}")
        d = r._one('SELECT * FROM draft_details WHERE draft_id=?', (t['draft_id'],))
        if d:
            text += f"\nЭтап: {d['stage']}\nОшибка: {d['error_text']}\nПробовали: {d['attempts_text']}"
        m = r.membership(t['user_id'], self.s.private_chat_id) if self.s.private_chat_id else None
        text += ('\nПоследняя проверка группы: ' +
                 (f"{ {'member': 'участие подтверждено', 'not_member': 'участие не подтверждено', 'error': 'проверка недоступна', 'unknown': 'результат неизвестен'}[m['result']] }, {stamp(m['checked_at'])}, действует до {stamp(m['valid_until'])}, код {m['error_code']}" if m else 'не проводилась'))
        files = self.files(r, t)
        text += f"\nВложений (исходные и ответы): {len(files)}"
        same_chat = r._one('SELECT 1 FROM business_dialog_drafts WHERE draft_id=?', (t['draft_id'],))
        deliveries = r.outbox_for_ticket(number)
        client = [o for o in deliveries if o['recipient_id'] == t['user_id']]
        text += '\nПоследняя доставка клиенту: ' + (delivery_label(client[-1]) if client else 'ещё нет')
        access = r._one('SELECT * FROM direct_chat_access WHERE user_id=?', (t['user_id'],))
        if access and access['blocked']:
            text += '\nБлокировка бота подтверждена событием Telegram: ' + stamp(access['checked_at'])
        text += '\nПодписаться на канал просим по ссылке https://t.me/example_channel.'
        # Full fields are split, never silently truncated by Telegram's message limit.
        for pos in range(0, len(text), 3500):
            r.intent(self.user, 'sendMessage', {'chat_id': self.user, 'text': text[pos:pos + 3500]}, self.router._id())
        buttons = [('История', 'op_history', {'ticket': number, 'after': 0}),
                   ('Вложения', 'op_files', {'ticket': number, 'after': 0}),
                   ('Доставка заявки', 'op_deliveries', {'ticket': number, 'after': 0})]
        if t['status'] not in {'completed', 'closed'}:
            if t['kind'] == 'registration':
                if t['status'] in {'waiting_membership', 'ready_registration', 'needs_data'}:
                    buttons += [('Проверить и начать', 'op_start_registration', {'ticket': number, 'status': t['status']})]
                if t['status'] == 'in_progress':
                    buttons += [('Аккаунт создан', 'op_account', {'ticket': number})]
            elif t['status'] != 'in_progress':
                buttons += [('Взять в работу', 'op_take', {'ticket': number, 'status': t['status']})]
            if t['status'] != 'needs_data' and not same_chat:
                buttons += [('Запросить уточнение', 'op_question', {'ticket': number})]
            buttons += [('Закрыть с итогом', 'op_close', {'ticket': number})]
            if t['kind'] != 'registration':
                buttons += [('Завершить с итогом', 'op_complete', {'ticket': number})]
        note = ' Ответ клиента виден в истории. Чтобы задать новый вопрос, сначала возьмите заявку в работу.' if t['status'] == 'needs_data' else ''
        if same_chat:
            note = ' Уточнения, итог и данные для входа напишите клиенту в вашей личной переписке.'
        self.screen(r, f'Действия по заявке №{number}.' + note, buttons)

    @authorized
    def files(self, r, t):
        self.get_ticket(r, t['ticket_id'])
        return [*r.ticket_attachments(t['ticket_id']), *r.reply_attachments(t['ticket_id'], t['user_id'])]

    @authorized
    def history(self, r, number, after):
        self.get_ticket(r, number)
        events = r._all('SELECT * FROM ticket_events WHERE ticket_id=? AND event_id>? ORDER BY event_id LIMIT 5', (number, after))
        for e in events:
            text = f"№{number} · {stamp(e['created_at'])} · { {'created': 'сохранение заявки', 'status_changed': 'смена статуса', 'client_reply': 'ответ клиента'}[e['event_type']] } · {STATUS[e['status']]}\n{e['detail'] or '—'}"
            for pos in range(0, len(text), 3500):
                r.intent(self.user, 'sendMessage', {'chat_id': self.user, 'text': text[pos:pos + 3500]}, self.router._id())
        self.screen(r, f'История заявки №{number}.',
                    ([('Далее', 'op_history', {'ticket': number, 'after': events[-1]['event_id']})] if len(events) == 5 else []) +
                    [('К заявке', 'op_ticket', {'ticket': number})])

    @authorized
    def notify_status(self, r, t, status, *, detail=None, key=None):
        self.get_ticket(r, t['ticket_id'])
        eid = r.change_status(t['ticket_id'], status, actor_id=self.user,
                              event_key=key or self.router._id(), detail=detail,
                              notifications=self.router._notifications(r, t['user_id'], 'client_status', include_client=not r._one(
                                  'SELECT 1 FROM business_dialog_drafts WHERE draft_id=?', (t['draft_id'],))))
        r._run('UPDATE outbox SET operator_id=? WHERE event_id=?', (self.user, eid))
        r.audit(self.user, 'status:' + status, ticket=t['ticket_id'])

    @authorized
    def business_target(self, r, scope, client):
        row = r._one('SELECT * FROM business_chats WHERE connection_id=? AND chat_id=?', (scope, client))
        if not self.audience.handoff(row, client):
            # business_chats has the same owner/scope/chat columns as handoffs.
            raise OwnershipError()
        return row

    @authorized
    def settings(self, r, scope=None, client=None, after=0):
        control = r._one('SELECT * FROM runtime_control WHERE singleton=1')
        chats = [c for c in r._all('SELECT * FROM business_chats ORDER BY chat_id')
                 if self.audience.handoff(c, c['chat_id'])]
        if self.s.business_audience == 'selected':
            seen = set()
            chats = []
            for c in r._all('SELECT * FROM business_chats ORDER BY updated_at DESC,rowid DESC'):
                if c['chat_id'] not in seen and self.audience.handoff(c, c['chat_id']):
                    chats.append(c)
                    seen.add(c['chat_id'])
            chats.sort(key=lambda c: c['chat_id'])
        if client is None and len(chats) == 1:
            scope, client = chats[0]['connection_id'], chats[0]['chat_id']
        buttons = [('Включить сейчас', 'op_on_preview', {'generation': control['generation']}),
                   ('Выключить', 'op_off', {'generation': control['generation']}),
                   ('Задать расписание', 'op_schedule', {'generation': control['generation']})]
        text = (f"Отсутствие: {'включено' if r.absence()[0] else 'выключено'}, управление: { {'off': 'ручное выключение', 'on': 'ручное включение', 'schedule': 'по расписанию'}[control['mode']] }.\n"
                f"Начало: {stamp(control['start_utc'], control['timezone'])}; конец: {stamp(control['end_utc'], control['timezone'])}.\n"
                f"Часовой пояс: {control['timezone'] or 'не задан'}.\nНачало разбора: {stamp(control['response_after_utc'], control['timezone'])}.\n"
                f"Прямой чат: {AUDIENCE_LABELS[self.s.direct_audience]}.\n"
                f"Переписки Оператора: {AUDIENCE_LABELS[self.s.business_audience]}; также требуется разрешение в Telegram.\n")
        if client is not None:
            self.business_target(r, scope, client)
            paused = r.is_business_paused(scope, client)
            text += f"Выбранная переписка Оператора, клиент ID {client}: {'пауза' if paused else 'ответы разрешены при активном отсутствии'}."
            buttons += [('Возобновить чат' if paused else 'Пауза чата', 'op_pause',
                         {'scope': scope, 'client': client, 'paused': not paused})]
        else:
            text += 'Выберите фактическую переписку для паузы.' if chats else 'Разрешённых наблюдавшихся Business-переписок пока нет.'
        buttons += [(f"Переписка ID {c['chat_id']}", 'op_chat', {'scope': c['connection_id'], 'client': c['chat_id']})
                    for c in chats[after:after + 10]]
        if len(chats) > after + 10:
            buttons += [('Другие переписки', 'op_chats', {'after': after + 10})]
        self.screen(r, text, buttons)

    @authorized
    def schedule_input(self, r, state, text):
        fields = ['timezone', 'start', 'end', 'response']
        field = fields[len(state['values'])]
        try:
            if field == 'timezone':
                ZoneInfo(text)
                value = text
            elif field == 'response' and text.casefold() == 'нет':
                value = None
            else:
                value = parse_instant(text, state['values']['timezone'])
            state['values'][field] = value
            if field == 'end' and value <= state['values']['start']:
                del state['values'][field]
                raise ValueError()
        except (ValueError, ZoneInfoNotFoundError, OverflowError):
            self.screen(r, 'Не удалось принять значение. Укажите пояс или дату ДД.ММ.ГГГГ ЧЧ:ММ. Конец должен быть позже начала. При переводе часов укажите ISO дату с явным смещением; несуществующее время недоступно.')
            return
        r.operator_state(self.user, state)
        prompts = {'start': 'Введите начало: ДД.ММ.ГГГГ ЧЧ:ММ в выбранном поясе. Также можно ISO дату с явным смещением.',
                   'end': 'Введите конец: ДД.ММ.ГГГГ ЧЧ:ММ в выбранном поясе.',
                   'response': 'Введите начало разбора: ДД.ММ.ГГГГ ЧЧ:ММ в выбранном поясе или «нет».'}
        if len(state['values']) < 4:
            self.screen(r, prompts[fields[len(state['values'])]])
        else:
            v = state['values']
            self.screen(r, f"Подтвердите расписание.\nПояс: {v['timezone']}\nНачало: {stamp(v['start'], v['timezone'])}\nКонец: {stamp(v['end'], v['timezone'])}\n"
                        f"Начало разбора: {stamp(v['response'], v['timezone'])}\nПриветствие: " +
                        (f"Начало разбора обращений: {stamp(v['response'], v['timezone'])}." if v['response'] else 'Обращение будет сохранено для Оператора. Об изменениях сообщим здесь.'),
                        [('Сохранить расписание', 'op_schedule_confirm', {'generation': state['generation']})])

    @authorized
    def delivery(self, r, source, ident, ticket=None):
        if source not in {'outbox', 'intent'}:
            raise StateError()
        table, column = ('outbox', 'outbox_id') if source == 'outbox' else ('outgoing_intents', 'intent_id')
        row = r._one(f'SELECT * FROM {table} WHERE {column}=?', (ident,))
        if not row:
            raise OwnershipError()
        if source == 'outbox':
            event = r._one('SELECT * FROM ticket_events WHERE event_id=?', (row['event_id'],))
            number = event['ticket_id']
            from tg_assistant.runtime import render_notification
            preview = render_notification(row, event, self.get_ticket(r, number))
            recipient = row['recipient_id']
        else:
            number = row['ticket_id']
            payload = json.loads(row['payload'])
            preview = payload.get('text') or ('Вложение: ' + {'sendPhoto': 'фото', 'sendDocument': 'документ'}.get(row['method'], 'сообщение'))
            recipient = row['user_id']
        if number is not None:
            self.get_ticket(r, number)
        if not self.audience.direct(recipient):
            raise OwnershipError()
        if source == 'intent' and payload.get('business_connection_id') and not self.audience.business(payload['business_connection_id'], recipient):
            raise OwnershipError()
        if ticket is not None and ticket != number:
            raise OwnershipError()
        return row, number, recipient, preview

    @authorized
    def deliveries(self, r, after=0, ticket=None):
        rows = []
        if ticket is not None:
            self.get_ticket(r, ticket)
            rows += [('outbox', o['outbox_id']) for o in r.outbox_for_ticket(ticket)]
            rows += [('intent', o['intent_id']) for o in r._all("SELECT intent_id FROM outgoing_intents WHERE ticket_id=? AND method IN ('sendMessage','sendPhoto','sendDocument') ORDER BY intent_id", (ticket,))]
        else:
            rows += [('outbox', o['outbox_id']) for o in r._all("SELECT outbox_id FROM outbox WHERE state IN ('failed','uncertain','retry') ORDER BY outbox_id")]
            rows += [('intent', o['intent_id']) for o in r._all("SELECT intent_id FROM outgoing_intents WHERE state IN ('failed','uncertain','retry') AND method IN ('sendMessage','sendPhoto','sendDocument') ORDER BY intent_id")]
        selected = rows[after:after + 8]
        buttons = []
        for source, ident in selected:
            try:
                row, number, recipient, _ = self.delivery(r, source, ident, ticket)
            except OwnershipError:
                continue
            buttons += [(f"Сообщение {ident} ({'уведомление' if source == 'outbox' else 'ответ бота'}) · №{number or '—'} · {delivery_label(row)}"[:140], 'op_delivery',
                         {'source': source, 'id': ident, 'ticket': number})]
        if len(rows) > after + 8:
            buttons += [('Далее', 'op_deliveries', {'after': after + 8, 'ticket': ticket})]
        self.screen(r, 'Доставка: подтверждённый message_id, отказ API и неизвестный результат показаны отдельно.\n'
                    'Подтверждённая блокировка пользователем: только по событию my_chat_member в прямом чате.', buttons)

    def callback(self, r, query):
        user = query.get('from', {}).get('id')
        if query.get('from', {}).get('is_bot'):
            return
        self.authorize(r, user)
        button = r.button(query.get('data'), user, query.get('message', {}), self.router.me['id'])
        if not button or not button[0].startswith('op_'):
            if r.bound_button(query.get('data'),user,query.get('message',{}),self.router.me['id']):
                r.intent(user,'answerCallbackQuery',{'callback_query_id':query['id'],'text':'Кнопка устарела. Откройте /start.'},self.router._id())
            return
        r.intent(user, 'answerCallbackQuery', {'callback_query_id': query['id']}, self.router._id())
        action, a = button
        try:
            self.action(r, action, a)
        except (OwnershipError, StateError):
            self.screen(r, 'Действие недоступно: состояние изменилось или объект отсутствует. Откройте карточку заново.')

    @authorized
    def action(self, r, action, a):
        if a.get('ticket') is not None:
            t = self.get_ticket(r, a['ticket'])
            r.ticket_id = t['ticket_id']
        if action == 'op_menu':
            self.menu(r)
        elif action == 'op_health':
            self.health(r)
        elif action == 'op_faq':
            self.faq_list(r)
        elif action == 'op_faq_list':
            self.faq_list(r, a['published'], a['after'])
        elif action == 'op_faq_card':
            self.faq_card(r, a['card'])
        elif action == 'op_faq_review':
            self.faq_review(r)
        elif action == 'op_faq_review_confirm':
            self.faq_review_confirm(r, a['digest'])
        elif action == 'op_faq_decide':
            self.router.faq.decide(r, self.s, a['card'], a['revision'], a['epoch'], approve=a['approve'])
            self.faq_card(r, a['card'])
        elif action == 'op_queue':
            self.queue(r, a['name'], a['after'])
        elif action == 'op_ticket':
            self.ticket(r, t['ticket_id'])
        elif action == 'op_search':
            r.operator_state(self.user, {'mode': 'search'})
            self.screen(r, 'Введите номер заявки.')
        elif action == 'op_history':
            self.history(r, t['ticket_id'], a['after'])
        elif action == 'op_files':
            files = self.files(r, t)
            rows = files[a['after']:a['after'] + 8]
            self.screen(r, f"Вложения заявки №{t['ticket_id']}. При ошибке file_id попросите клиента приложить файл снова в прямом чате.",
                        [(f"Файл {a['after'] + i + 1} · { {'photo': 'фото', 'document': 'документ'}[f['media_type']] }" + (f" · ответ {f['event_id']}" if 'event_id' in f else ' · исходный'),
                          'op_file', {'ticket': t['ticket_id'], 'index': a['after'] + i}) for i, f in enumerate(rows)] +
                        ([('Далее', 'op_files', {'ticket': t['ticket_id'], 'after': a['after'] + 8})] if len(files) > a['after'] + 8 else []))
        elif action == 'op_file':
            files = self.files(r, t)
            if not 0 <= a['index'] < len(files):
                raise StateError()
            f = files[a['index']]
            r.intent(self.user, 'sendPhoto' if f['media_type'] == 'photo' else 'sendDocument',
                     {'chat_id': self.user, f['media_type']: f['file_id'], 'caption': f"Заявка №{t['ticket_id']}"}, self.router._id())
            self.screen(r, 'Файл поставлен в очередь доставки. Результат доступен в доставке заявки.', [('К заявке', 'op_ticket', {'ticket': t['ticket_id']})])
        elif action == 'op_take':
            if t['kind'] == 'registration' or t['status'] != a['status']:
                raise StateError()
            self.notify_status(r, t, 'in_progress')
            self.ticket(r, t['ticket_id'])
        elif action == 'op_start_registration':
            if t['kind'] != 'registration' or t['status'] != a['status'] or t['status'] not in {'waiting_membership', 'ready_registration', 'needs_data'} or not self.s.private_chat_id:
                raise StateError()
            r.allow_membership_resource(self.s.private_chat_id, 'registration_group')
            r.intent(self.user, 'membership', {'resource': self.s.private_chat_id, 'ticket': t['ticket_id'],
                     'expected_event': r.ticket_events(t['ticket_id'])[-1]['event_id'], 'operator': self.user}, self.router._id())
            self.screen(r, f"№{t['ticket_id']}: поставлена свежая проверка закрытой группы и прав бота. Начало работы только после подтверждения.", [('К заявке', 'op_ticket', {'ticket': t['ticket_id']})])
        elif action in {'op_question', 'op_complete', 'op_close'}:
            if t['status'] in {'closed', 'completed'} or (action == 'op_complete' and t['kind'] == 'registration'):
                raise StateError()
            mode = action[3:]
            r.operator_state(self.user, {'mode': mode, 'ticket': t['ticket_id'], 'status': t['status'], 'updated_at': t['updated_at'],
                                         'event': r.ticket_events(t['ticket_id'])[-1]['event_id']})
            self.screen(r, f"№{t['ticket_id']}: введите " + ('вопрос клиенту.' if mode == 'question' else 'итог для клиента.'))
        elif action == 'op_text_confirm':
            state = r.operator_state(self.user)
            if (state.get('ticket') != t['ticket_id'] or state.get('mode') != a['mode'] or not state.get('text')
                    or t['status'] != state['status'] or r.ticket_events(t['ticket_id'])[-1]['event_id'] != state['event']):
                raise StateError()
            self.notify_status(r, t, {'question': 'needs_data', 'complete': 'completed', 'close': 'closed'}[a['mode']], detail=state['text'])
            self.ticket(r, t['ticket_id'])
        elif action == 'op_account':
            if t['kind'] != 'registration' or t['status'] != 'in_progress':
                raise StateError()
            self.screen(r, f"№{t['ticket_id']}: подтвердите, что вы вручную создали аккаунт. Данные для входа передайте лично.\nEmail: {t['email']}\nНик: {t['nickname']}",
                        [('Подтверждаю: аккаунт создан вручную', 'op_account_confirm', {'ticket': t['ticket_id'], 'event': r.ticket_events(t['ticket_id'])[-1]['event_id']})])
        elif action == 'op_account_confirm':
            if (t['kind'] != 'registration' or t['status'] != 'in_progress'
                    or r.ticket_events(t['ticket_id'])[-1]['event_id'] != a['event']):
                raise StateError()
            self.notify_status(r, t, 'completed', detail='Оператор создала аккаунт вручную.')
            self.ticket(r, t['ticket_id'])
        elif action == 'op_settings':
            r.operator_state(self.user, {})
            self.settings(r)
        elif action in {'op_on_preview', 'op_on', 'op_off', 'op_schedule', 'op_schedule_confirm'}:
            control = r._one('SELECT * FROM runtime_control WHERE singleton=1')
            if control['generation'] != a['generation']:
                raise StateError()
            if action == 'op_on_preview':
                self.screen(r, 'Включить отсутствие сейчас без даты окончания. Срок начала разбора не задан.\n'
                            'Приветствие: Я помощник Оператора. Обращение будет сохранено для Оператора. Об изменениях сообщим здесь.',
                            [('Подтвердить включение', 'op_on', a)])
            elif action in {'op_on', 'op_off'}:
                r.set_absence(action == 'op_on')
                r.audit(self.user, action)
                self.settings(r)
            elif action == 'op_schedule':
                r.operator_state(self.user, {'mode': 'schedule', 'generation': control['generation'], 'values': {}})
                self.screen(r, 'Выберите часовой пояс расписания. Пояс заранее не выбран.',
                            [('Москва', 'op_zone', {'zone': 'Europe/Moscow'}), ('UTC', 'op_zone', {'zone': 'UTC'}),
                             ('Другой пояс', 'op_zone_other', {})])
            else:
                state = r.operator_state(self.user)
                if state.get('mode') != 'schedule' or state.get('generation') != a['generation'] or len(state['values']) != 4:
                    raise StateError()
                v = state['values']
                r.schedule_absence(datetime.fromtimestamp(v['start'], timezone.utc), datetime.fromtimestamp(v['end'], timezone.utc), v['timezone'])
                r._run('UPDATE runtime_control SET response_after_utc=? WHERE singleton=1', (v['response'],))
                r.operator_state(self.user, {})
                r.audit(self.user, action)
                self.settings(r)
        elif action == 'op_zone':
            state = r.operator_state(self.user)
            if state.get('mode') != 'schedule' or state['values']:
                raise StateError()
            self.schedule_input(r, state, a['zone'])
        elif action == 'op_zone_other':
            self.screen(r, 'Введите IANA название пояса, например Europe/Moscow. Пояс не выбран автоматически.')
        elif action == 'op_chat':
            self.settings(r, a['scope'], a['client'])
        elif action == 'op_chats':
            self.settings(r, after=a['after'])
        elif action == 'op_pause':
            scope, client = a.get('scope'), a.get('client')
            self.business_target(r, scope, client)
            if type(a.get('paused')) is not bool or r.is_business_paused(scope, client) == a['paused']:
                raise StateError()
            self.router.pause_business(r, scope, client, paused=a['paused'])
            r.audit(self.user, 'business_pause' if a['paused'] else 'business_resume',
                    target_type='business_chat', target_id=client)
            self.settings(r, scope, client)
        elif action == 'op_deliveries':
            self.deliveries(r, a['after'], a.get('ticket'))
        elif action in {'op_delivery', 'op_retry'}:
            row, number, recipient, preview = self.delivery(r, a['source'], a['id'], a.get('ticket'))
            if action == 'op_delivery':
                audits = r._all('SELECT * FROM operator_audit WHERE target_type=? AND target_id=? ORDER BY audit_id DESC LIMIT 3', (a['source'], a['id']))
                audit_text = ''.join('\nРучной повтор с риском копии подтверждён: ' + stamp(x['created_at']) for x in audits)
                self.screen(r, f"Сообщение {a['id']} ({'уведомление' if a['source'] == 'outbox' else 'ответ бота'}), заявка №{number or '—'}, получатель ID {recipient}.\n"
                            f"{delivery_label(row)}\n{(preview or 'Неизвестный шаблон')[:2800]}\n"
                            'Ручной повтор может создать копию ранее принятого Telegram сообщения. Подтвердите только после проверки.' + audit_text,
                            [('Подтвердить повтор с риском копии', 'op_retry', {**a, 'attempts': row['attempts'], 'state': row['state']})]
                            if row['state'] in {'uncertain', 'failed'} else [])
            else:
                if row['state'] not in {'uncertain', 'failed'} or row['state'] != a['state'] or row['attempts'] != a['attempts']:
                    raise StateError()
                if not self.audience.direct(recipient):
                    raise OwnershipError()
                if a['source'] == 'intent' and row['method'] not in {'sendMessage', 'sendPhoto', 'sendDocument'}:
                    raise StateError()
                table, column = ('outbox', 'outbox_id') if a['source'] == 'outbox' else ('outgoing_intents', 'intent_id')
                r.audit(self.user, 'manual_retry_possible_duplicate', ticket=number, target_type=a['source'], target_id=a['id'],
                        previous={k: row[k] for k in ('state', 'attempts', 'telegram_message_id', 'error_kind', 'error_code')})
                r._run(f"UPDATE {table} SET state='retry',available_at=?,operator_id=?,telegram_message_id=NULL,error_kind=NULL,error_code=NULL WHERE {column}=?",
                       (r.now, self.user, a['id']))
                self.screen(r, f"Ручной повтор сообщения {a['id']} для заявки №{number or '—'} поставлен в очередь. Доставка ещё не подтверждена.")
