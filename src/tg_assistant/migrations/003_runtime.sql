CREATE TABLE runtime_control (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    mode TEXT NOT NULL DEFAULT 'off' CHECK(mode IN ('off','on','schedule')),
    generation INTEGER NOT NULL DEFAULT 0,
    start_utc INTEGER,
    end_utc INTEGER,
    timezone TEXT,
    CHECK(mode!='schedule' OR (start_utc < end_utc AND timezone IS NOT NULL))
);
INSERT INTO runtime_control(singleton) VALUES(1);
CREATE TABLE client_sessions (
    user_id INTEGER PRIMARY KEY REFERENCES users(user_id),
    draft_id INTEGER REFERENCES drafts(draft_id),
    reply_ticket_id INTEGER REFERENCES tickets(ticket_id),
    handoff_id INTEGER REFERENCES handoffs(handoff_id),
    revision INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE handoffs (
    handoff_id INTEGER PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE,
    user_id INTEGER NOT NULL REFERENCES users(user_id),
    connection_id TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    content TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    consumed_at INTEGER,
    FOREIGN KEY(connection_id,chat_id) REFERENCES business_chats(connection_id,chat_id)
);
CREATE TABLE business_greetings (
    connection_id TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    generation INTEGER NOT NULL,
    PRIMARY KEY(connection_id,chat_id,generation),
    FOREIGN KEY(connection_id,chat_id) REFERENCES business_chats(connection_id,chat_id)
);
CREATE TABLE draft_details (
    draft_id INTEGER PRIMARY KEY REFERENCES drafts(draft_id),
    stage TEXT,
    error_text TEXT,
    attempts_text TEXT
);
CREATE TABLE outgoing_intents (
    intent_id INTEGER PRIMARY KEY,
    intent_key TEXT NOT NULL UNIQUE,
    user_id INTEGER NOT NULL REFERENCES users(user_id),
    method TEXT NOT NULL CHECK(method IN ('sendMessage','sendPhoto','sendDocument','answerCallbackQuery','membership')),
    payload TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','claimed','sending','retry','delivered','failed','uncertain')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts>=0),
    available_at INTEGER NOT NULL,
    lease_token TEXT,
    lease_until INTEGER,
    telegram_message_id INTEGER,
    error_kind TEXT,
    error_code INTEGER,
    CHECK((state IN ('claimed','sending') AND lease_token IS NOT NULL AND lease_until IS NOT NULL)
        OR (state NOT IN ('claimed','sending') AND lease_token IS NULL AND lease_until IS NULL)),
    CHECK(state!='delivered' OR method IN ('membership','answerCallbackQuery')
        OR (telegram_message_id IS NOT NULL AND telegram_message_id>0))
);
CREATE INDEX intents_due ON outgoing_intents(state,available_at,intent_id);
CREATE TABLE client_buttons (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(user_id),
    intent_id INTEGER NOT NULL REFERENCES outgoing_intents(intent_id),
    revision INTEGER NOT NULL,
    action TEXT NOT NULL,
    arguments TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    consumed_at INTEGER
);
CREATE TABLE contact_updates (
    draft_id INTEGER PRIMARY KEY REFERENCES drafts(draft_id),
    ticket_id INTEGER NOT NULL REFERENCES tickets(ticket_id)
);
CREATE TABLE reply_files (
    reply_file_id INTEGER PRIMARY KEY,
    ticket_id INTEGER NOT NULL REFERENCES tickets(ticket_id),
    user_id INTEGER NOT NULL REFERENCES users(user_id),
    event_id INTEGER REFERENCES ticket_events(event_id),
    media_type TEXT NOT NULL CHECK(media_type IN ('photo','document')),
    file_id TEXT NOT NULL
);
CREATE UNIQUE INDEX pending_reply_file ON reply_files(ticket_id,user_id,media_type,file_id) WHERE event_id IS NULL;
