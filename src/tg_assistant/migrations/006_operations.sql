CREATE TABLE operational_state (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    bot_id INTEGER CHECK(bot_id>0),
    last_poll_at INTEGER,
    last_processed_at INTEGER,
    last_poll_error_at INTEGER,
    last_poll_error_code INTEGER,
    poll_errors INTEGER NOT NULL DEFAULT 0,
    notified_poll_errors INTEGER NOT NULL DEFAULT 0,
    last_queue_alert_count INTEGER NOT NULL DEFAULT 0,
    queue_alert_sequence INTEGER NOT NULL DEFAULT 0,
    last_backup_verified_at INTEGER
);
INSERT INTO operational_state(singleton,last_processed_at)
    SELECT 1,max(processed_at) FROM telegram_updates;
