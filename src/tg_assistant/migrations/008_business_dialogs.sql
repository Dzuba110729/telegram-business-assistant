CREATE TABLE business_sessions (
    connection_id TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    generation INTEGER NOT NULL,
    draft_id INTEGER REFERENCES drafts(draft_id),
    revision INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(connection_id,user_id,generation),
    FOREIGN KEY(connection_id,user_id) REFERENCES business_chats(connection_id,chat_id)
);
CREATE TABLE business_dialog_drafts (
    draft_id INTEGER PRIMARY KEY REFERENCES drafts(draft_id),
    connection_id TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    generation INTEGER NOT NULL,
    FOREIGN KEY(connection_id,user_id,generation)
        REFERENCES business_sessions(connection_id,user_id,generation)
);
