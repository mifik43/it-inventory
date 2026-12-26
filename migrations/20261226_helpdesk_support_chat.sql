ALTER TABLE helpdesk_events ADD COLUMN IF NOT EXISTS chat_request_key VARCHAR(36);
CREATE UNIQUE INDEX IF NOT EXISTS uq_helpdesk_chat_request ON helpdesk_events (chat_request_key);
