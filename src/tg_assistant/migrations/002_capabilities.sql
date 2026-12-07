CREATE TABLE capabilities (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(user_id),
    action TEXT NOT NULL CHECK (action IN ('handoff','confirm_draft','transfer_attachment','pause_business')),
    draft_id INTEGER REFERENCES drafts(draft_id),
    attachment_id INTEGER REFERENCES attachments(attachment_id),
    connection_id TEXT,
    chat_id INTEGER,
    message_id INTEGER CHECK (message_id > 0),
    expires_at INTEGER NOT NULL,
    consumed_at INTEGER,
    created_at INTEGER NOT NULL,
    FOREIGN KEY (connection_id, chat_id) REFERENCES business_chats(connection_id, chat_id),
    CHECK ((connection_id IS NULL) = (chat_id IS NULL))
);
