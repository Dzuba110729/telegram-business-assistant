CREATE TABLE users (
    user_id INTEGER PRIMARY KEY CHECK (user_id > 0),
    direct_chat_id INTEGER UNIQUE CHECK (direct_chat_id = user_id),
    created_at INTEGER NOT NULL
);
CREATE TABLE business_chats (
    connection_id TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL REFERENCES users(user_id),
    paused INTEGER NOT NULL DEFAULT 1 CHECK (paused IN (0,1)),
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (connection_id, chat_id)
);
CREATE TABLE drafts (
    draft_id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(user_id),
    kind TEXT NOT NULL CHECK (kind IN ('registration','traffic','technical','anna')),
    source TEXT NOT NULL CHECK (source IN ('direct','business')),
    state TEXT NOT NULL DEFAULT 'editing' CHECK (state IN ('editing','submitted','cancelled')),
    step TEXT NOT NULL DEFAULT 'start',
    email TEXT,
    nickname TEXT,
    description TEXT,
    submitted_ticket_id INTEGER REFERENCES tickets(ticket_id),
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    CHECK ((state = 'submitted') = (submitted_ticket_id IS NOT NULL))
);
CREATE TABLE tickets (
    ticket_id INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id INTEGER NOT NULL UNIQUE REFERENCES drafts(draft_id),
    user_id INTEGER NOT NULL REFERENCES users(user_id),
    kind TEXT NOT NULL CHECK (kind IN ('registration','traffic','technical','anna')),
    source TEXT NOT NULL CHECK (source IN ('direct','business')),
    status TEXT NOT NULL CHECK (status IN ('accepted','waiting_membership','ready_registration','in_progress','needs_data','completed','closed')),
    email TEXT,
    nickname TEXT,
    description TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    CHECK (kind = 'registration' OR status NOT IN ('waiting_membership','ready_registration')),
    CHECK (kind != 'registration' OR status != 'accepted')
);
CREATE UNIQUE INDEX one_active_registration ON tickets(user_id)
    WHERE kind = 'registration' AND status NOT IN ('completed','closed');
CREATE INDEX ticket_queue ON tickets(status, kind, ticket_id);
CREATE INDEX user_tickets ON tickets(user_id, ticket_id);
CREATE TABLE attachments (
    attachment_id INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id INTEGER NOT NULL REFERENCES drafts(draft_id),
    ticket_id INTEGER REFERENCES tickets(ticket_id),
    media_type TEXT NOT NULL CHECK (media_type IN ('photo','document')),
    file_id TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    UNIQUE (draft_id, media_type, file_id)
);
CREATE INDEX ticket_attachments ON attachments(ticket_id);
CREATE TABLE membership_resources (
    resource_id INTEGER PRIMARY KEY CHECK (resource_id < 0),
    purpose TEXT NOT NULL CHECK (purpose IN ('registration_group','materials_group')),
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1))
);
CREATE TABLE membership_checks (
    user_id INTEGER NOT NULL REFERENCES users(user_id),
    resource_id INTEGER NOT NULL REFERENCES membership_resources(resource_id),
    result TEXT NOT NULL CHECK (result IN ('member','not_member','error','unknown')),
    checked_at INTEGER NOT NULL,
    valid_until INTEGER NOT NULL CHECK (valid_until >= checked_at),
    error_code INTEGER,
    PRIMARY KEY (user_id, resource_id),
    CHECK (result = 'error' OR error_code IS NULL)
);
CREATE UNIQUE INDEX single_registration_group ON membership_resources(purpose)
    WHERE purpose = 'registration_group' AND enabled = 1;
CREATE TABLE ticket_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id INTEGER NOT NULL REFERENCES tickets(ticket_id),
    event_key TEXT NOT NULL UNIQUE,
    event_type TEXT NOT NULL CHECK (event_type IN ('created','status_changed','client_reply')),
    status TEXT NOT NULL,
    actor_id INTEGER NOT NULL REFERENCES users(user_id),
    detail TEXT,
    created_at INTEGER NOT NULL
);
CREATE INDEX ticket_history ON ticket_events(ticket_id, event_id);
CREATE TABLE telegram_updates (
    update_id INTEGER PRIMARY KEY CHECK (update_id >= 0),
    processed_at INTEGER NOT NULL
);
CREATE TABLE polling_state (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    next_offset INTEGER NOT NULL DEFAULT 0 CHECK (next_offset >= 0)
);
INSERT INTO polling_state(singleton) VALUES (1);
CREATE TABLE outbox (
    outbox_id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id INTEGER NOT NULL REFERENCES ticket_events(event_id),
    recipient_id INTEGER NOT NULL REFERENCES users(user_id),
    template_key TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','claimed','sending','retry','delivered','failed','uncertain')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    available_at INTEGER NOT NULL,
    lease_token TEXT,
    lease_until INTEGER,
    telegram_message_id INTEGER CHECK (telegram_message_id > 0),
    error_kind TEXT CHECK (error_kind IN ('rate_limit','temporary_rejection','blocked','permanent_rejection','transport_unknown','worker_lost')),
    error_code INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE (event_id, recipient_id),
    CHECK ((state IN ('claimed','sending') AND lease_token IS NOT NULL AND lease_until IS NOT NULL)
        OR (state NOT IN ('claimed','sending') AND lease_token IS NULL AND lease_until IS NULL)),
    CHECK (state != 'delivered' OR telegram_message_id IS NOT NULL)
);
CREATE INDEX outbox_due ON outbox(state, available_at, outbox_id);
CREATE TABLE settings (
    key TEXT PRIMARY KEY CHECK (key IN ('absence_enabled','absence_start_utc','absence_end_utc','response_after_utc','app_timezone','business_paused')),
    value TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
INSERT INTO settings VALUES ('absence_enabled','false',0), ('business_paused','true',0);
