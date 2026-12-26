"""Reminders before a scheduled event: when one is due, what it says, and which were sent."""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import batched
from typing import Literal

import discord
from discord.utils import escape_markdown, format_dt
from utils.event_vote import Vote, winner

Kind = Literal["day", "hour"]

DAY_BEFORE = timedelta(hours=24)
HOUR_BEFORE = timedelta(hours=1)

# Discord allows 100 mentioned users and 2,000 characters per message.
MENTIONS_PER_MESSAGE = 80

# An embed's description holds 4,096 characters; the rest is for the line with the start.
MAX_RESULT = 4000
MAX_OWNER_NAME = 100

EVENTS_CHANNELS_SQL = """
SELECT guild_id, events_channel_id FROM guild_config WHERE events_channel_id IS NOT NULL;
"""

# Parameters: (guild id, channel id or NULL).
SET_EVENTS_CHANNEL_SQL = """
INSERT INTO guild_config (guild_id, events_channel_id) VALUES (%s, %s)
ON CONFLICT (guild_id) DO UPDATE SET events_channel_id = EXCLUDED.events_channel_id;
"""

# Parameters: (Discord event ids as a list).
SENT_REMINDERS_SQL = """
SELECT event_id, start_time, kind FROM event_reminders WHERE event_id = ANY(%s::bigint[]);
"""

# Parameters: (guild id, Discord event id, start time, kind, channel id, current start or NULL).
# No row: already claimed.
CLAIM_REMINDER_SQL = """
INSERT INTO event_reminders (guild_id, event_id, start_time, kind, channel_id, current_start)
VALUES (%s, %s, %s, %s, %s, %s)
ON CONFLICT (event_id, start_time, kind) DO NOTHING
RETURNING id;
"""

# Parameters: (reminder id, BGG id, name, position).
ADD_VOTE_GAME_SQL = """
INSERT INTO event_vote_games (reminder_id, bggid, name, position) VALUES (%s, %s, %s, %s);
"""

LIVE_POSTS_SQL = """
SELECT id, guild_id, event_id, current_start, channel_id, message_id, needs_edit
FROM event_reminders
WHERE kind = 'day' AND current_start IS NOT NULL
ORDER BY id;
"""

# Parameters: (Discord event id). A record without a channel is not a post.
LAST_POST_SQL = """
SELECT id, guild_id, event_id, current_start, channel_id, message_id, needs_edit
FROM event_reminders
WHERE event_id = %s AND kind = 'day' AND channel_id IS NOT NULL
ORDER BY id DESC
LIMIT 1;
"""

# Parameters: (new start, reminder id).
COVER_START_SQL = """
INSERT INTO event_reminders (guild_id, event_id, start_time, kind)
SELECT guild_id, event_id, %s::timestamptz, 'day' FROM event_reminders WHERE id = %s
ON CONFLICT (event_id, start_time, kind) DO NOTHING;
"""

# Parameters: (new start, reminder id).
MOVE_POST_SQL = """
UPDATE event_reminders SET current_start = %s, needs_edit = TRUE WHERE id = %s;
"""

# Parameters: (Discord event id). Rows: (id) of each post ended.
END_POSTS_SQL = """
WITH ended AS (
    UPDATE event_reminders SET current_start = NULL
    WHERE event_id = %s AND kind = 'day' AND current_start IS NOT NULL
    RETURNING id
),
closed AS (
    UPDATE event_votes v SET closed_at = CURRENT_TIMESTAMP
    FROM ended
    WHERE v.reminder_id = ended.id AND v.closed_at IS NULL
)
SELECT id FROM ended ORDER BY id;
"""


@dataclass(frozen=True)
class LivePost:
    """A posted 24-hour reminder and the start it serves; `last_post` gives None once it is over."""

    id: int
    guild_id: int
    event_id: int
    current_start: datetime | None
    channel_id: int
    message_id: int | None
    needs_edit: bool


def due_reminder(now: datetime, start: datetime, created: datetime) -> Kind | None:
    """The reminder an event should have by now, or None.

    An event created less than 24 hours before its start gets only the 1-hour reminder.
    """
    if start - HOUR_BEFORE <= now < start:
        return "hour"
    if start - DAY_BEFORE <= now < start - HOUR_BEFORE and created <= start - DAY_BEFORE:
        return "day"
    return None


async def events_channels(db_pool) -> dict[int, int]:
    """Each server's events channel, keyed by guild id; servers without one are left out."""
    async with db_pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(EVENTS_CHANNELS_SQL)
            return {guild_id: channel_id for guild_id, channel_id in await cursor.fetchall()}


async def set_events_channel(db_pool, guild_id: int, channel_id: int | None) -> None:
    """Store a server's events channel; None turns its reminders off."""
    async with db_pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(SET_EVENTS_CHANNEL_SQL, (guild_id, channel_id))


async def sent_reminders(db_pool, event_ids: list[int]) -> set[tuple[int, datetime, Kind]]:
    """The (event id, start time, kind) of every reminder claimed for the given events."""
    async with db_pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(SENT_REMINDERS_SQL, (event_ids,))
            return {(event_id, start, kind) for event_id, start, kind in await cursor.fetchall()}


async def claim_reminder(
    db_pool, event, kind: Kind, channel_id: int, games: Sequence[dict] = ()
) -> int | None:
    """Record a reminder before it is posted and return its id; None when already recorded.

    With games, an open vote on them is stored along with it.
    """
    current_start = event.start_time if kind == "day" else None
    async with db_pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                CLAIM_REMINDER_SQL,
                (event.guild_id, event.id, event.start_time, kind, channel_id, current_start),
            )
            row = await cursor.fetchone()
            if row is None:
                return None
            reminder_id = row[0]
            if games:
                await cursor.execute(
                    "INSERT INTO event_votes (reminder_id) VALUES (%s)", (reminder_id,)
                )
                await cursor.executemany(
                    ADD_VOTE_GAME_SQL,
                    [
                        (reminder_id, game["bggid"], game["name"], position)
                        for position, game in enumerate(games, start=1)
                    ],
                )
            return reminder_id


async def live_posts(db_pool) -> dict[int, list[LivePost]]:
    """Every 24-hour reminder that is not over yet, keyed by guild id."""
    async with db_pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(LIVE_POSTS_SQL)
            posts = defaultdict(list)
            for row in await cursor.fetchall():
                post = LivePost(*row)
                posts[post.guild_id].append(post)
            return dict(posts)


async def last_post(db_pool, event_id: int) -> LivePost | None:
    """The event's newest 24-hour reminder that was posted, live or over."""
    async with db_pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(LAST_POST_SQL, (event_id,))
            row = await cursor.fetchone()
            return LivePost(*row) if row is not None else None


async def move_post(db_pool, post_id: int, new_start: datetime, reopen: bool) -> None:
    """Have a 24-hour reminder serve another start, which then counts as reminded.

    Its ballots stay. With reopen, a closed vote takes ballots again.
    """
    async with db_pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(COVER_START_SQL, (new_start, post_id))
            await cursor.execute(MOVE_POST_SQL, (new_start, post_id))
            if reopen:
                await cursor.execute(
                    "UPDATE event_votes SET closed_at = NULL WHERE reminder_id = %s", (post_id,)
                )


async def mark_edited(db_pool, post_id: int) -> None:
    """Record that a moved reminder's message needs no further edit."""
    async with db_pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                "UPDATE event_reminders SET needs_edit = FALSE WHERE id = %s", (post_id,)
            )


async def end_posts(db_pool, event_id: int) -> list[int]:
    """End an event's 24-hour reminders, close their votes, and return the reminders' ids."""
    async with db_pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(END_POSTS_SQL, (event_id,))
            return [row[0] for row in await cursor.fetchall()]


async def release_reminder(db_pool, reminder_id: int) -> None:
    """Remove the record and vote of a reminder that was not posted; the next run retries it."""
    async with db_pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute("DELETE FROM event_reminders WHERE id = %s", (reminder_id,))


async def save_message(db_pool, reminder_id: int, message_id: int) -> None:
    """Record the message a reminder was posted as."""
    async with db_pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                "UPDATE event_reminders SET message_id = %s WHERE id = %s",
                (message_id, reminder_id),
            )


def _name_list(names: Sequence[str], limit: int) -> str:
    """The names, cut to the limit with a count of those left out."""
    shown = [escape_markdown(name[:MAX_OWNER_NAME]) for name in names]
    text = ", ".join(shown)
    while len(text) > limit:
        shown.pop()
        text = f"{', '.join(shown)} and {len(names) - len(shown)} more"
    return text


def result_text(
    vote: Vote | None,
    interested: Sequence[str] = (),
    others: Sequence[str] = (),
    no_account: Sequence[str] = (),
) -> str:
    """How the vote ended, and who owns the winner: interested members, or else everyone else.

    Whether an owner without a Discord account is interested is unknown, and said to be so.
    """
    if vote is None:
        return "No game vote was held."
    game = winner(vote)
    if game is None:
        return "No votes were cast, so there is no winner."

    votes = f"{game['votes']} vote{'' if game['votes'] == 1 else 's'}"
    text = f"Winner: **{escape_markdown(game['name'])}** ({votes})\n"
    groups = [(interested, "")]
    if not interested:
        groups = [
            (others, " (not marked Interested)"),
            (no_account, " (no linked Discord account)"),
        ]
    groups = [(names, note) for names, note in groups if names]
    if not groups:
        return f"{text}Nobody in the library owns it any more."
    label = "Owned by: "
    separator = "; "
    notes = sum(len(note) + len(separator) for _, note in groups)
    room = (MAX_RESULT - len(text) - len(label) - notes) // len(groups)
    return text + label + separator.join(_name_list(names, room) + note for names, note in groups)


def reminder_embed(event, result: str | None = None) -> discord.Embed:
    """The event's name, link and start in each reader's own time zone, then the vote's result."""
    start = event.start_time
    description = f"Starts {format_dt(start, 'R')} ({format_dt(start, 'F')})"
    if result is not None:
        description += f"\n\n{result}"
    return discord.Embed(
        title=event.name,
        url=event.url,
        description=description,
        color=discord.Color.blue(),
    )


def mention_batches(members: list) -> list[str]:
    """Message texts that together mention every member once, within Discord's limits."""
    return [
        " ".join(member.mention for member in batch)
        for batch in batched(members, MENTIONS_PER_MESSAGE)
    ]
