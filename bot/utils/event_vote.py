"""The game vote on a 24-hour event reminder: its buttons, ballots, counts and closing."""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from weakref import WeakValueDictionary

import discord

VOTE_GAMES = 5
MAX_BUTTON_LABEL = 80

VOTE_CLOSED = "This vote is closed."
VOTE_SAVED = "Your vote is saved. You can change it until the vote closes."
VOTE_NOT_SAVED = "I could not save your vote. Try again in a moment."

# Parameters: (vote id). Rows: (channel id, message id, closed, BGG id, name, votes).
LOAD_VOTE_SQL = """
SELECT r.channel_id, r.message_id, v.closed_at IS NOT NULL, g.bggid, g.name, count(b.user_id)
FROM event_votes v
JOIN event_reminders r ON r.id = v.reminder_id
JOIN event_vote_games g ON g.reminder_id = v.reminder_id
LEFT JOIN event_vote_ballots b ON b.reminder_id = g.reminder_id AND b.bggid = g.bggid
WHERE v.reminder_id = %s
GROUP BY r.id, v.reminder_id, g.reminder_id, g.bggid
ORDER BY g.position;
"""

# FOR SHARE makes a ballot wait for a close that is under way, and a close wait for a ballot.
# Parameters: (vote id, Discord user id, BGG id). No row: the vote is closed or gone.
CAST_BALLOT_SQL = """
WITH open_vote AS (
    SELECT reminder_id FROM event_votes
    WHERE reminder_id = %s AND closed_at IS NULL
    FOR SHARE
)
INSERT INTO event_vote_ballots (reminder_id, user_id, bggid)
SELECT reminder_id, %s::bigint, %s::integer FROM open_vote
ON CONFLICT (reminder_id, user_id) DO UPDATE SET bggid = EXCLUDED.bggid
RETURNING reminder_id;
"""

# Parameters: (vote id). No row: there is no open vote.
CLOSE_VOTE_SQL = """
UPDATE event_votes SET closed_at = CURRENT_TIMESTAMP
WHERE reminder_id = %s AND closed_at IS NULL
RETURNING reminder_id;
"""

_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()


@dataclass(frozen=True)
class Vote:
    """A stored vote. Its id is its reminder's; each game has "bggid", "name" and "votes"."""

    id: int
    channel_id: int
    message_id: int | None
    closed: bool
    games: list[dict]


def new_vote(vote_id: int, channel_id: int, games: Sequence[dict]) -> Vote:
    """An open vote without ballots, on games in the order they are offered."""
    offered = [{"bggid": game["bggid"], "name": game["name"], "votes": 0} for game in games]
    return Vote(vote_id, channel_id, None, False, offered)


async def load_vote(db_pool, vote_id: int) -> Vote | None:
    """The vote with its games in the order they were offered; None when it is not stored."""
    async with db_pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(LOAD_VOTE_SQL, (vote_id,))
            rows = await cursor.fetchall()
    if not rows:
        return None
    channel_id, message_id, closed = rows[0][:3]
    games = [{"bggid": bggid, "name": name, "votes": votes} for *_, bggid, name, votes in rows]
    return Vote(vote_id, channel_id, message_id, closed, games)


async def cast_ballot(db_pool, vote_id: int, user_id: int, bggid: int) -> bool:
    """Store or change a member's vote; False when the vote is closed or gone."""
    async with db_pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(CAST_BALLOT_SQL, (vote_id, user_id, bggid))
            return await cursor.fetchone() is not None


async def close_vote(db_pool, vote_id: int) -> bool:
    """Stop a vote from taking ballots; False when there is no open vote."""
    async with db_pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(CLOSE_VOTE_SQL, (vote_id,))
            return await cursor.fetchone() is not None


def winner(vote: Vote) -> dict | None:
    """The game with the most votes, the one offered first on a tie; None without votes."""
    leader = max(vote.games, key=lambda game: game["votes"])
    return leader if leader["votes"] else None


def _button_label(game: dict) -> str:
    count = f" ({game['votes']})"
    return game["name"][: MAX_BUTTON_LABEL - len(count)] + count


class EventVoteButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"eventvote:(?P<vote>\d+):(?P<game>\d+)",
):
    """Votes for one game. Its ids are in its custom id, so it works after a restart."""

    def __init__(self, vote_id: int, bggid: int, label: str | None = None, disabled: bool = False):
        self.vote_id = vote_id
        self.bggid = bggid
        super().__init__(
            discord.ui.Button(
                style=discord.ButtonStyle.primary,
                label=label,
                disabled=disabled,
                custom_id=f"eventvote:{vote_id}:{bggid}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(int(match["vote"]), int(match["game"]), item.label)

    async def callback(self, interaction: discord.Interaction) -> None:
        bot = interaction.client
        await interaction.response.defer()
        try:
            counted = await cast_ballot(bot.db_pool, self.vote_id, interaction.user.id, self.bggid)
        except Exception as e:
            bot.logger.exception(f"Events | Could not save a ballot in vote {self.vote_id}: {e}")
            await interaction.followup.send(VOTE_NOT_SAVED, ephemeral=True)
            return

        try:
            vote = await _redraw(
                bot,
                self.vote_id,
                lambda vote: interaction.edit_original_response(view=vote_view(vote)),
            )
        except Exception as e:
            bot.logger.exception(f"Events | Could not read vote {self.vote_id}: {e}")
            await interaction.followup.send(VOTE_SAVED if counted else VOTE_CLOSED, ephemeral=True)
            return

        reply = VOTE_CLOSED
        if counted and vote is not None:
            name = next(game["name"] for game in vote.games if game["bggid"] == self.bggid)
            reply = f"You voted for **{name}**. You can change your vote until it closes."
        await interaction.followup.send(reply, ephemeral=True)


def vote_view(vote: Vote) -> discord.ui.View:
    """One button per game with its current count, disabled once the vote is closed."""
    view = discord.ui.View(timeout=None)
    for game in vote.games:
        view.add_item(EventVoteButton(vote.id, game["bggid"], _button_label(game), vote.closed))
    return view


def _lock(vote_id: int) -> asyncio.Lock:
    """Held while a vote is read and its message edited, so that the newest state wins."""
    return _locks.setdefault(vote_id, asyncio.Lock())


async def _redraw(bot, vote_id: int, edit: Callable[[Vote], Awaitable]) -> Vote | None:
    """Read the vote and edit its message; a failed edit is logged, not raised."""
    async with _lock(vote_id):
        vote = await load_vote(bot.db_pool, vote_id)
        if vote is not None:
            try:
                await edit(vote)
            except Exception as e:
                bot.logger.exception(f"Events | Could not redraw vote {vote_id}: {e}")
        return vote


async def refresh_vote_message(bot, vote_id: int) -> None:
    """Redraw a vote's buttons from the database; a failure is logged, not raised."""

    async def edit(vote: Vote) -> None:
        if vote.message_id is None:
            bot.logger.warning(f"Events | The message of vote {vote_id} is unknown, not redrawn")
            return
        channel = bot.get_partial_messageable(vote.channel_id)
        await channel.get_partial_message(vote.message_id).edit(view=vote_view(vote))

    try:
        await _redraw(bot, vote_id, edit)
    except Exception as e:
        bot.logger.exception(f"Events | Could not read vote {vote_id}: {e}")


async def edit_reminder_message(
    bot, reminder_id: int, channel_id: int, message_id: int, embed: discord.Embed
) -> None:
    """Replace a 24-hour reminder's embed and redraw its buttons, if it has a vote."""
    message = bot.get_partial_messageable(channel_id).get_partial_message(message_id)
    async with _lock(reminder_id):
        vote = await load_vote(bot.db_pool, reminder_id)
        if vote is None:
            await message.edit(embed=embed)
        else:
            await message.edit(embed=embed, view=vote_view(vote))
