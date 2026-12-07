CREATE TABLE faq_cards (
    card_id TEXT PRIMARY KEY,
    current_revision TEXT NOT NULL,
    current_resource_id INTEGER,
    active INTEGER NOT NULL CHECK(active IN (0,1)),
    approved_revision TEXT,
    approved_by INTEGER REFERENCES users(user_id),
    approved_at INTEGER,
    epoch INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE faq_revisions (
    card_id TEXT NOT NULL REFERENCES faq_cards(card_id),
    revision TEXT NOT NULL,
    content TEXT NOT NULL,
    loaded_at INTEGER NOT NULL,
    PRIMARY KEY(card_id,revision)
);
CREATE TABLE faq_audit (
    audit_id INTEGER PRIMARY KEY,
    card_id TEXT NOT NULL REFERENCES faq_cards(card_id),
    revision TEXT NOT NULL,
    actor_id INTEGER NOT NULL REFERENCES users(user_id),
    decision TEXT NOT NULL CHECK(decision IN ('approve','revoke')),
    resource_id INTEGER,
    epoch INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE faq_intent_guards (
    intent_id INTEGER NOT NULL REFERENCES outgoing_intents(intent_id),
    card_id TEXT NOT NULL REFERENCES faq_cards(card_id),
    revision TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    resource_id INTEGER,
    PRIMARY KEY(intent_id,card_id)
);
