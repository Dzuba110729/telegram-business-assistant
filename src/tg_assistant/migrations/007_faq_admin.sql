ALTER TABLE faq_cards ADD COLUMN approval_source TEXT NOT NULL DEFAULT 'telegram'
    CHECK(approval_source IN ('telegram','codex_user_chat'));
CREATE TABLE faq_admin_approvals (
    audit_id INTEGER PRIMARY KEY,
    card_id TEXT NOT NULL REFERENCES faq_cards(card_id),
    revision TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    resource_id INTEGER CHECK(resource_id IS NULL),
    approval_source TEXT NOT NULL CHECK(approval_source='codex_user_chat'),
    performed_by TEXT NOT NULL CHECK(performed_by='Codex local administrator'),
    receipt_sha256 TEXT NOT NULL CHECK(length(receipt_sha256)=64),
    approval_text_sha256 TEXT NOT NULL CHECK(length(approval_text_sha256)=64),
    reviewed_release TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    UNIQUE(card_id,epoch)
);
