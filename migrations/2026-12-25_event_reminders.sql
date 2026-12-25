-- Event reminders: each server's events channel, the reminders already posted, and their game votes.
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
    channel_id BIGINT,                           -- NULL: start covered by a post that moved to it
    message_id BIGINT,                           -- NULL until Discord confirms the post
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    current_start TIMESTAMPTZ,                   -- 'day' rows: the start this post serves now; NULL once it is over
    needs_edit BOOLEAN     NOT NULL DEFAULT FALSE,   -- the post still shows an old start or old buttons
    UNIQUE (event_id, start_time, kind)
);

-- One row per game vote; the vote is on a 'day' reminder.
CREATE TABLE IF NOT EXISTS event_votes (
    reminder_id INTEGER PRIMARY KEY REFERENCES event_reminders(id) ON DELETE CASCADE,
    closed_at   TIMESTAMPTZ                      -- NULL while members can vote
);

CREATE TABLE IF NOT EXISTS event_vote_games (
    reminder_id INTEGER REFERENCES event_votes(reminder_id) ON DELETE CASCADE,
    bggid       INTEGER,
    name        VARCHAR(1000) NOT NULL,
    position    SMALLINT      NOT NULL,          -- eventgames order, 1 first
    PRIMARY KEY (reminder_id, bggid)
);

-- One row per member and vote: the game they chose last.
CREATE TABLE IF NOT EXISTS event_vote_ballots (
    reminder_id INTEGER,
    user_id     BIGINT,
    bggid       INTEGER NOT NULL,
    PRIMARY KEY (reminder_id, user_id),
    FOREIGN KEY (reminder_id, bggid) REFERENCES event_vote_games ON DELETE CASCADE
);
