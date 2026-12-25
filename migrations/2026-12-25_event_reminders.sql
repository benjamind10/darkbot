-- Event reminders: each server's events channel, and the reminders already posted.
-- Idempotent: safe to apply more than once.
-- Apply: docker compose exec -T db psql -U postgres -d darkbot < migrations/2026-12-25_event_reminders.sql

ALTER TABLE guild_config ADD COLUMN IF NOT EXISTS events_channel_id BIGINT;

-- One row per reminder, written before it is posted so that it is never posted twice.
CREATE TABLE IF NOT EXISTS event_reminders (
    id         SERIAL      PRIMARY KEY,
    guild_id   BIGINT      NOT NULL,
    event_id   BIGINT      NOT NULL,             -- Discord's id, not events.id
    start_time TIMESTAMPTZ NOT NULL,
    kind       VARCHAR(10) NOT NULL CHECK (kind IN ('day', 'hour')),
    channel_id BIGINT      NOT NULL,
    message_id BIGINT,                           -- NULL until Discord confirms the post
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (event_id, start_time, kind)
);
