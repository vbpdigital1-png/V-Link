-- Migration: add_bot_sessions_and_dedup
-- Apply via: Supabase Dashboard > SQL Editor, or `supabase db push`
-- Project: xigwnttkdiavuwxcixgc (eu-west-1)

-- ============================================================
-- 1. Session state machine table
-- ============================================================
CREATE TABLE IF NOT EXISTS bot_sessions (
  id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  guest_phone       TEXT NOT NULL,
  manager_id        UUID REFERENCES managers(id),
  reservation_id    UUID REFERENCES reservations(id),
  property_id       UUID REFERENCES properties(id),
  current_step      TEXT NOT NULL DEFAULT 'start',
  is_verified       BOOLEAN DEFAULT false,
  context           JSONB DEFAULT '{}'::jsonb,
  last_active_at    TIMESTAMPTZ DEFAULT now(),
  created_at        TIMESTAMPTZ DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_bot_sessions_phone
  ON bot_sessions(guest_phone);

CREATE INDEX IF NOT EXISTS idx_bot_sessions_last_active
  ON bot_sessions(last_active_at);

ALTER TABLE bot_sessions ENABLE ROW LEVEL SECURITY;

-- Deny all access by default; only service role (bypasses RLS) can touch this
CREATE POLICY "deny_all_bot_sessions" ON bot_sessions
  AS RESTRICTIVE FOR ALL TO PUBLIC USING (false);

-- ============================================================
-- 2. WhatsApp message-ID deduplication table
-- Rows older than 48 h are safe to purge (Meta stops retrying long before then).
--
-- Automated purge is handled in-app by routers/maintenance.py (a periodic asyncio
-- task started from the FastAPI lifespan), which also purges long-inactive
-- bot_sessions rows. If you'd rather run it in the database, enable pg_cron and
-- schedule the equivalent deletes instead (then the in-app loop is redundant):
--
--   SELECT cron.schedule('purge-dedup', '0 * * * *', $$
--     DELETE FROM whatsapp_message_dedup WHERE received_at < now() - interval '48 hours';
--   $$);
--   SELECT cron.schedule('purge-sessions', '30 3 * * *', $$
--     DELETE FROM bot_sessions WHERE last_active_at < now() - interval '30 days';
--   $$);
-- ============================================================
CREATE TABLE IF NOT EXISTS whatsapp_message_dedup (
  message_id   TEXT PRIMARY KEY,
  received_at  TIMESTAMPTZ DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_dedup_received
  ON whatsapp_message_dedup(received_at);

ALTER TABLE whatsapp_message_dedup ENABLE ROW LEVEL SECURITY;

CREATE POLICY "deny_all_dedup" ON whatsapp_message_dedup
  AS RESTRICTIVE FOR ALL TO PUBLIC USING (false);

-- ============================================================
-- 3. WhatsApp opt-out flag (STOP / unsubscribe compliance)
-- Applied separately as add_opted_out_to_bot_sessions; included here so
-- a fresh deploy of this file produces the full current schema.
-- ============================================================
ALTER TABLE bot_sessions ADD COLUMN IF NOT EXISTS opted_out BOOLEAN NOT NULL DEFAULT false;
