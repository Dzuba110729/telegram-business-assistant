CREATE TABLE operator_sessions (
    user_id INTEGER PRIMARY KEY REFERENCES users(user_id),
    state TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE operator_audit (
    audit_id INTEGER PRIMARY KEY,
    actor_id INTEGER NOT NULL REFERENCES users(user_id),
    action TEXT NOT NULL,
    ticket_id INTEGER REFERENCES tickets(ticket_id),
    target_type TEXT,
    target_id INTEGER,
    previous_state TEXT,
    created_at INTEGER NOT NULL
);
ALTER TABLE runtime_control ADD COLUMN response_after_utc INTEGER;
ALTER TABLE outgoing_intents ADD COLUMN operator_id INTEGER REFERENCES users(user_id);
ALTER TABLE outgoing_intents ADD COLUMN ticket_id INTEGER REFERENCES tickets(ticket_id);
ALTER TABLE outbox ADD COLUMN operator_id INTEGER REFERENCES users(user_id);
CREATE INDEX operator_deliveries ON outgoing_intents(ticket_id,state,intent_id);
CREATE TABLE notification_buttons (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(user_id),
    outbox_id INTEGER NOT NULL REFERENCES outbox(outbox_id),
    revision INTEGER NOT NULL,
    action TEXT NOT NULL,
    arguments TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    consumed_at INTEGER
);
CREATE TABLE direct_chat_access (
    user_id INTEGER PRIMARY KEY REFERENCES users(user_id),
    blocked INTEGER NOT NULL CHECK(blocked IN (0,1)),
    checked_at INTEGER NOT NULL
);
ALTER TABLE business_chats ADD COLUMN pause_origin TEXT NOT NULL DEFAULT 'manual' CHECK(pause_origin IN ('manual','automatic'));
ALTER TABLE business_chats ADD COLUMN pause_generation INTEGER;
ALTER TABLE outgoing_intents ADD COLUMN business_generation INTEGER;
