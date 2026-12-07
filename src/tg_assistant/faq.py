"""Deterministic FAQ. Files contain drafts; only Operator's DB decision publishes.

Selection is deliberately conservative. Filtering precedes all scoring and labels.
No question text is persisted by this module; no AI or network calls are made.
"""
from dataclasses import dataclass
from datetime import date
import hashlib
from importlib.resources import files
import json
import re
import unicodedata

from tg_assistant.storage import OwnershipError, StateError

RESOURCE_KEYS = {'START_MATERIALS_CHAT_ID': 'start_materials_chat_id'}
STOP = {'как', 'где', 'что', 'это', 'мне', 'мой', 'моя', 'меня', 'вам', 'вы', 'вас',
        'для', 'или', 'при', 'на', 'по', 'в', 'и', 'а', 'у', 'с', 'из',
        'ли', 'к', 'то', 'бы', 'я', 'пожалуйста', 'подскажите', 'можно', 'нужно', 'хочу',
        'здравствуйте', 'привет', 'скажите', 'свой', 'свои', 'ваш', 'ваша',
        'компания', 'компании'}
# Whole-token synonyms only; no substring matching on arbitrary client text.
SYNONYMS = {'апи': 'api', 'апи-ключ': 'токен', 'ключ': 'токен', 'ключа': 'токен',
            'ключом': 'токен', 'токена': 'токен', 'профиля': 'профиль',
            'зарегистрироваться': 'регистрация', 'зарегистрировать': 'регистрация',
            'аккаунт': 'кабинет', 'аккаунта': 'кабинет', 'поддержку': 'поддержка',
            'поддержки': 'поддержка', 'подписаться': 'подписка', 'канала': 'канал'}


def normalize(text):
    value = unicodedata.normalize('NFKC', text).casefold().replace('ё', 'е')
    return ' '.join(re.findall(r'[a-zа-я0-9]+', value))


def tokens(text):
    value = re.sub(r'^(?:добрый день|доброе утро|добрый вечер)(?: |$)', '', normalize(text))
    return {SYNONYMS.get(t, t) for t in value.split() if t not in STOP}


@dataclass(frozen=True)
class Card:
    card_id: str
    title: str
    questions: tuple[str, ...]
    answer: str
    access: str
    source: str
    checked_on: str
    status: str = 'draft'

    def __post_init__(self):
        if (not re.fullmatch(r'[a-z][a-z0-9_-]{0,63}', self.card_id)
                or self.access not in {'public', *RESOURCE_KEYS}
                or self.status != 'draft' or not 1 <= len(self.questions) <= 30):
            raise ValueError('Некорректная карточка FAQ.')
        for value, limit in [(self.title, 100), (self.answer, 2000), (self.source, 500),
                             *[(q, 250) for q in self.questions]]:
            if not isinstance(value, str) or not value.strip() or len(value) > limit or any(ord(c) < 32 and c != '\n' for c in value):
                raise ValueError('Некорректное поле FAQ.')
        # Full review and decision fit in one Telegram message: a failed preview
        # cannot leave a separate, apparently valid approval button behind.
        if sum(map(len, (self.title, self.answer, self.source, *self.questions))) > 2600:
            raise ValueError('Сократите карточку FAQ для полного предпросмотра.')
        date.fromisoformat(self.checked_on)

    @property
    def content(self):
        return json.dumps(self.__dict__, ensure_ascii=False, sort_keys=True, separators=(',', ':'))

    @property
    def revision(self):
        return hashlib.sha256(self.content.encode()).hexdigest()

    def resource(self, settings):
        if self.access == 'public':
            return None
        value = getattr(settings, RESOURCE_KEYS[self.access])
        return value if type(value) is int and value < 0 and value != settings.channel_chat_id else None


class Catalog:
    def __init__(self, cards):
        self.cards = tuple(cards)
        self.by_id = {c.card_id: c for c in self.cards}
        if len(self.by_id) != len(self.cards):
            raise ValueError('Повтор ID FAQ.')

    @classmethod
    def bundled(cls):
        cards = []
        root = files('tg_assistant').joinpath('faq')
        for name in ('public.json', 'private.json'):
            for row in json.loads(root.joinpath(name).read_text(encoding='utf-8')):
                row['questions'] = tuple(row['questions'])
                cards.append(Card(**row))
        return cls(cards)

    def sync(self, r, settings):
        # Reverting to an old content hash still needs a new human decision.
        for card in self.cards:
            resource = card.resource(settings)
            row = r._one('SELECT * FROM faq_cards WHERE card_id=?', (card.card_id,))
            if not row:
                r._run('INSERT INTO faq_cards(card_id,current_revision,current_resource_id,active) VALUES (?,?,?,1)', (card.card_id, card.revision, resource))
            elif row['current_revision'] != card.revision or row['current_resource_id'] != resource or not row['active']:
                r._run('UPDATE faq_cards SET current_revision=?,current_resource_id=?,active=1,approved_revision=NULL,approved_by=NULL,approved_at=NULL,epoch=epoch+1 WHERE card_id=?', (card.revision, resource, card.card_id))
            r._run('INSERT INTO faq_revisions VALUES (?,?,?,?) ON CONFLICT DO NOTHING', (card.card_id, card.revision, card.content, r.now))
        for row in r._all('SELECT card_id FROM faq_cards WHERE active=1'):
            if row['card_id'] not in self.by_id:
                r._run('UPDATE faq_cards SET active=0,approved_revision=NULL,approved_by=NULL,approved_at=NULL,epoch=epoch+1 WHERE card_id=?', (row['card_id'],))

    def published(self, r, card, settings):
        row = r._one('SELECT * FROM faq_cards WHERE card_id=?', (card.card_id,))
        current = bool(row and row['active'] and row['current_revision'] == card.revision
                    and row['current_resource_id'] == card.resource(settings)
                    and row['approved_revision'] == card.revision)
        if not current:
            return False
        if row['approval_source'] == 'telegram':
            return type(settings.anna_telegram_id) is int and row['approved_by'] == settings.anna_telegram_id
        # Administrative publication has its own provenance; never manufacture
        # a Telegram identity, button action or human decision by Operator.
        return bool(row['approval_source'] == 'codex_user_chat' and row['approved_by'] is None
                    and card.access == 'public' and r._one(
                        "SELECT 1 FROM faq_admin_approvals WHERE card_id=? AND revision=? AND epoch=? AND resource_id IS NULL AND approval_source='codex_user_chat' AND performed_by='Codex local administrator'",
                        (card.card_id, card.revision, row['epoch'])))

    def available(self, r, user, settings):
        return [c for c in self.cards if self.published(r, c, settings)
                and (c.access == 'public' or (c.resource(settings) is not None and r.has_access(user, c.resource(settings))))]

    def select(self, question, allowed):
        q = tokens(question)
        if not q or len(question) > 1600:
            return ()
        ranked = []
        for card in allowed:
            # Every substantive query token must be accounted for. Answering a
            # matching fragment would ignore "бота", payments or another topic.
            # Negation is not filler: "профиль" != "нет профиля".
            score = max((len(q & t) / len(q | t) if q <= t
                         and (q & {'не', 'нет'}) == (t & {'не', 'нет'}) else 0)
                        for t in map(tokens, card.questions))
            if normalize(question) in {normalize(t) for t in card.questions}:
                score = 1.0
            if score >= .55:
                ranked.append((score, card))
        ranked.sort(key=lambda p: (-p[0], p[1].card_id))
        if not ranked:
            return ()
        # At most one clarification round; only close candidates become buttons.
        return tuple(c for score, c in ranked if ranked[0][0] - score <= .15)[:3]

    def decide(self, r, settings, card_id, revision, epoch, *, approve):
        if type(r.operator_id) is not int or r.operator_id != settings.anna_telegram_id:
            raise OwnershipError()
        if type(approve) is not bool or type(epoch) is not int:
            raise StateError()
        card = self.by_id.get(card_id)
        row = r._one('SELECT * FROM faq_cards WHERE card_id=?', (card_id,))
        if (not card or not row or not row['active'] or revision != card.revision or row['current_revision'] != revision or row['epoch'] != epoch
                or row['current_resource_id'] != card.resource(settings)
                or (approve and card.access != 'public' and card.resource(settings) is None)):
            raise StateError()
        r._run("UPDATE faq_cards SET approval_source='telegram',approved_revision=?,approved_by=?,approved_at=?,epoch=epoch+1 WHERE card_id=?",
               (revision if approve else None, r.operator_id if approve else None, r.now if approve else None, card_id))
        r._run('INSERT INTO faq_audit(card_id,revision,actor_id,decision,resource_id,epoch,created_at) VALUES (?,?,?,?,?,?,?)',
               (card_id, revision, r.operator_id, 'approve' if approve else 'revoke', card.resource(settings), epoch + 1, r.now))

    def review_snapshot(self, r, settings):
        """The exact pending public set. Private cards never enter bulk review."""
        return [{'card': c.card_id, 'revision': c.revision, 'epoch': row['epoch'], 'resource': row['current_resource_id']}
                for c in self.cards if c.access == 'public' and not self.published(r, c, settings)
                for row in [r._one('SELECT epoch,current_resource_id FROM faq_cards WHERE card_id=?', (c.card_id,))]]

    def decide_review(self, r, settings, snapshot):
        if type(r.operator_id) is not int or r.operator_id != settings.anna_telegram_id:
            raise OwnershipError()
        if not snapshot or snapshot != self.review_snapshot(r, settings):
            raise StateError()
        # Operator.callback catches StateError for a friendly screen. An inner
        # savepoint makes *any* failure atomic even when caught by that caller.
        r._run('SAVEPOINT faq_review')
        try:
            for item in snapshot:
                self.decide(r, settings, item['card'], item['revision'], item['epoch'], approve=True)
        except BaseException:
            r._run('ROLLBACK TO faq_review')
            r._run('RELEASE faq_review')
            raise
        r._run('RELEASE faq_review')

    def guard(self, r, intent, cards, settings):
        for card in cards:
            row = r._one('SELECT epoch FROM faq_cards WHERE card_id=?', (card.card_id,))
            r._run('INSERT INTO faq_intent_guards VALUES (?,?,?,?,?)', (intent, card.card_id, card.revision, row['epoch'], card.resource(settings)))

    def valid_guards(self, r, job, settings):
        for guard in r._all('SELECT * FROM faq_intent_guards WHERE intent_id=?', (job['intent_id'],)):
            card = self.by_id.get(guard['card_id'])
            row = r._one('SELECT epoch FROM faq_cards WHERE card_id=?', (guard['card_id'],))
            if (not card or card.revision != guard['revision'] or not self.published(r, card, settings)
                    or row['epoch'] != guard['epoch'] or card.resource(settings) != guard['resource_id']
                    or not r.absence()[0]
                    or (card.access != 'public' and (guard['resource_id'] is None or not r.has_access(job['user_id'], guard['resource_id'])))):
                return False
        return True
