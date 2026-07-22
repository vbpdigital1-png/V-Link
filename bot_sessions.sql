-- bot_sessions.sql
-- Create the bot_sessions table to manage WhatsApp bot state.
--
-- TODO: this file is superseded by migrations/add_bot_sessions_and_dedup.sql and is
--       now out of date — it omits the `opted_out` column the app writes to (see
--       flow_engine.py STOP handling), so running THIS script alone produces a schema
--       the code will error against. Delete this duplicate and keep migrations/ as the
--       single source of truth, or regenerate it from the migration.

CREATE TABLE bot_sessions (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  guest_phone TEXT NOT NULL,
  manager_id UUID REFERENCES managers(id),
  reservation_id UUID REFERENCES reservations(id),
  property_id UUID REFERENCES properties(id),
  current_step TEXT NOT NULL DEFAULT 'start',
  is_verified BOOLEAN DEFAULT false,
  context JSONB DEFAULT '{}'::jsonb,
  last_active_at TIMESTAMPTZ DEFAULT now(),
  created_at TIMESTAMPTZ DEFAULT now()
);

CREATE INDEX idx_bot_sessions_phone ON bot_sessions(guest_phone);
CREATE INDEX idx_bot_sessions_last_active ON bot_sessions(last_active_at);

-- Add RLS deny-all by default (service role only accesses this, same pattern as purge_log and vendor_report_tokens)
ALTER TABLE bot_sessions ENABLE ROW LEVEL SECURITY;
-- No policies created, effectively denying all access except to the service_role key.
