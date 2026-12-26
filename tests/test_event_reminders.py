import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import pytest
import pytest_asyncio
from discord.ext import commands
from utils.event_reminders import (
    LivePost,
    claim_reminder,
    due_reminder,
    last_post,
    live_posts,
    mention_batches,
    move_post,
    reminder_embed,
    result_text,
)
from utils.event_vote import Vote

GUILD = 10
CHANNEL = 200000000000000020
START = datetime(2027, 1, 10, 19, 0, tzinfo=UTC)
LONG_AGO = START - timedelta(days=30)
SECOND = timedelta(seconds=1)
ALLOWED = discord.Permissions(view_channel=True, send_messages=True, embed_links=True)


IN_FIVE_HOURS = timedelta(hours=5)


def _hours(count):
    return timedelta(hours=count)


# When a reminder is due


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (START - _hours(24) - SECOND, None),
        (START - _hours(24), "day"),
        (START - _hours(24) + SECOND, "day"),
        (START - _hours(1) - SECOND, "day"),
        (START - _hours(1), "hour"),
        (START - _hours(1) + SECOND, "hour"),
        (START - SECOND, "hour"),
        (START, None),
        (START + SECOND, None),
    ],
)
def test_due_reminder_at_its_limits(now, expected):
    assert due_reminder(now, START, LONG_AGO) == expected


def test_event_created_less_than_a_day_ahead_gets_only_the_hour_reminder():
    created = START - timedelta(hours=23, minutes=59)

    assert due_reminder(created, START, created) is None
    assert due_reminder(START - _hours(2), START, created) is None
    assert due_reminder(START - _hours(1), START, created) == "hour"


def test_event_created_exactly_a_day_ahead_gets_the_day_reminder():
    created = START - _hours(24)

    assert due_reminder(created, START, created) == "day"


def test_old_event_moved_to_five_hours_ahead_gets_the_day_reminder():
    now = LONG_AGO + timedelta(days=3)

    assert due_reminder(now, now + _hours(5), LONG_AGO) == "day"


@pytest.mark.parametrize(
    ("back_up", "expected"),
    [(_hours(3), "day"), (timedelta(minutes=30), "hour"), (-timedelta(minutes=5), None)],
)
def test_reminder_after_the_bot_was_down(back_up, expected):
    assert due_reminder(START - back_up, START, LONG_AGO) == expected


# What a reminder says


def test_embed_names_links_and_times_the_event():
    event = SimpleNamespace(name="Game Night", url="https://discord.com/events/1/2")
    event.start_time = START

    embed = reminder_embed(event)

    stamp = int(START.timestamp())
    assert (embed.title, embed.url) == ("Game Night", event.url)
    assert embed.description == f"Starts <t:{stamp}:R> (<t:{stamp}:F>)"


def _vote(*votes, name="Catan"):
    games = [{"bggid": 13 + i, "name": name, "votes": count} for i, count in enumerate(votes)]
    return Vote(1, CHANNEL, 1001, True, games)


@pytest.mark.parametrize(
    ("vote", "interested", "others", "expected"),
    [
        (_vote(3), ["Ana", "Cy"], ["Dee"], "Winner: **Catan** (3 votes)\nOwned by: Ana, Cy"),
        (
            _vote(1),
            [],
            ["Dee"],
            "Winner: **Catan** (1 vote)\nOwned by: Dee (not marked Interested)",
        ),
        (
            _vote(3),
            [],
            [],
            "Winner: **Catan** (3 votes)\nNobody in the library owns it any more.",
        ),
        (_vote(0, 0), [], [], "No votes were cast, so there is no winner."),
        (None, [], [], "No game vote was held."),
        (
            _vote(2, name="*Azul*"),
            ["a_b_c"],
            [],
            "Winner: **\\*Azul\\*** (2 votes)\nOwned by: a\\_b\\_c",
        ),
    ],
)
def test_result_text(vote, interested, others, expected):
    assert result_text(vote, interested, others) == expected


@pytest.mark.parametrize(
    ("interested", "others", "owned_by"),
    [
        (["Ana"], ["Dee"], "Ana"),
        ([], [], "bob\\_bgg (no linked Discord account)"),
        ([], ["Dee"], "Dee (not marked Interested); bob\\_bgg (no linked Discord account)"),
    ],
)
def test_owner_without_a_discord_account_is_not_called_uninterested(interested, others, owned_by):
    result = result_text(_vote(3), interested, others, ["bob_bgg"])
    assert result == f"Winner: **Catan** (3 votes)\nOwned by: {owned_by}"


def test_two_long_owner_lists_fit_the_embed():
    owners = [f"Member_{i:03}" for i in range(500)]
    event = SimpleNamespace(name="Game Night", url="https://discord.com/events/1/2")
    event.start_time = START

    result = result_text(_vote(3, name="_" * 1000), [], owners, owners)

    assert len(reminder_embed(event, result).description or "") <= 4096
    assert "(not marked Interested); Member" in result
    assert result.endswith(" more (no linked Discord account)")


@pytest.mark.parametrize("name", ["Catan", "_" * 1000], ids=["short", "long"])
@pytest.mark.parametrize("interested", [True, False])
def test_long_owner_list_is_cut_between_names_to_fit_the_embed(name, interested):
    owners = [f"Member_{i:03}" for i in range(500)]
    event = SimpleNamespace(name="Game Night", url="https://discord.com/events/1/2")
    event.start_time = START

    result = result_text(_vote(3, name=name), *((owners, []) if interested else ([], owners)))

    assert len(reminder_embed(event, result).description or "") <= 4096
    listed = result.split("Owned by: ")[1].removesuffix(" (not marked Interested)")
    assert ("not marked Interested" in result) is not interested
    names, more = listed.rsplit(" and ", 1)
    shown = names.split(", ")
    assert shown == [owner.replace("_", "\\_") for owner in owners[: len(shown)]]
    assert more == f"{500 - len(shown)} more"
    assert len(shown) > 100


def _user(uid, bot=False):
    return SimpleNamespace(id=uid, bot=bot, mention=f"<@{uid}>")


@pytest.mark.parametrize(("count", "batches"), [(0, 0), (1, 1), (80, 1), (81, 2), (250, 4)])
def test_mention_batches_hold_everyone_once_within_discords_limits(count, batches):
    first_id = 10**18
    texts = mention_batches([_user(first_id + i) for i in range(count)])

    assert len(texts) == batches
    assert all(len(text) <= 2000 for text in texts)
    ids = [int(uid) for text in texts for uid in re.findall(r"<@(\d+)>", text)]
    assert ids == [first_id + i for i in range(count)]


# The loop


class _Records:
    """The servers' channels, the reminders with their votes, and the library, in memory."""

    def __init__(self):
        self.channels = {GUILD: CHANNEL}
        self.rows = {}
        self.next_id = 1
        self.live = {}
        self.unedited = set()
        self.owners = []
        self.votes = {}
        self.linked = set()
        self.games = []

    async def events_channels(self, _db_pool):
        return dict(self.channels)

    async def sent_reminders(self, _db_pool, event_ids):
        return {row["key"] for row in self.rows.values() if row["key"][0] in event_ids}

    async def claim_reminder(self, _db_pool, event, kind, channel_id, games=()):
        key = (event.id, event.start_time, kind)
        if any(row["key"] == key for row in self.rows.values()):
            return None
        reminder_id = self.next_id
        self.next_id += 1
        self.rows[reminder_id] = {"key": key, "channel_id": channel_id, "message_id": None}
        if kind == "day":
            self.live[reminder_id] = event.start_time
        if games:
            self.votes[reminder_id] = {
                "games": [{**game, "votes": 0} for game in games],
                "closed": False,
            }
        return reminder_id

    async def release_reminder(self, _db_pool, reminder_id):
        del self.rows[reminder_id]
        self.live.pop(reminder_id, None)
        self.votes.pop(reminder_id, None)

    async def save_message(self, _db_pool, reminder_id, message_id):
        self.rows[reminder_id]["message_id"] = message_id

    async def live_posts(self, _db_pool):
        posts = [self._post(reminder_id) for reminder_id in self.live]
        return {GUILD: posts} if posts else {}

    def _post(self, reminder_id):
        row = self.rows[reminder_id]
        return LivePost(
            reminder_id,
            GUILD,
            row["key"][0],
            self.live.get(reminder_id),
            row["channel_id"],
            row["message_id"],
            reminder_id in self.unedited,
        )

    async def last_post(self, _db_pool, event_id):
        posted = [
            reminder_id
            for reminder_id, row in self.rows.items()
            if row["key"][0] == event_id and row["key"][2] == "day" and row["channel_id"]
        ]
        return self._post(max(posted)) if posted else None

    async def move_post(self, _db_pool, post_id, new_start, reopen):
        key = (self.rows[post_id]["key"][0], new_start, "day")
        if all(row["key"] != key for row in self.rows.values()):
            self.rows[self.next_id] = {"key": key, "channel_id": None, "message_id": None}
        self.next_id += 1
        self.live[post_id] = new_start
        self.unedited.add(post_id)
        if reopen and post_id in self.votes:
            self.votes[post_id]["closed"] = False

    async def mark_edited(self, _db_pool, post_id):
        self.unedited.remove(post_id)

    async def end_posts(self, _db_pool, event_id):
        ended = [i for i in self.live if self.rows[i]["key"][0] == event_id]
        for reminder_id in ended:
            del self.live[reminder_id]
            await self.close_vote(None, reminder_id)
        return ended

    async def close_vote(self, _db_pool, vote_id):
        vote = self.votes.get(vote_id)
        if vote is None or vote["closed"]:
            return False
        vote["closed"] = True
        return True

    async def load_vote(self, _db_pool, vote_id):
        vote = self.votes.get(vote_id)
        if vote is None:
            return None
        row = self.rows[vote_id]
        return Vote(vote_id, row["channel_id"], row["message_id"], vote["closed"], vote["games"])

    async def linked_members(self, _db_pool, discord_ids):
        return {uid: {"id": uid} for uid in discord_ids if uid in self.linked}

    async def find_event_games(self, _db_pool, _user_ids, _head_count, *, limit, filters):
        return self.games[:limit]

    async def game_owners(self, _db_pool, bggid, user_ids):
        owners = [(name, uid) for game, name, uid in self.owners if game == bggid]
        return (
            [name for name, uid in owners if uid in user_ids],
            [name for name, uid in owners if uid is not None and uid not in user_ids],
            [name for name, uid in owners if uid is None],
        )

    def claimed_events(self):
        return [row["key"][0] for row in self.rows.values()]


@pytest.fixture
def records(monkeypatch):
    fake = _Records()
    for name in (
        "events_channels",
        "sent_reminders",
        "claim_reminder",
        "release_reminder",
        "save_message",
        "live_posts",
        "end_posts",
        "close_vote",
        "load_vote",
        "last_post",
        "move_post",
        "mark_edited",
        "linked_members",
        "game_owners",
    ):
        monkeypatch.setattr(f"bot.cogs.Events.{name}", getattr(fake, name))
    monkeypatch.setattr("utils.event_vote.load_vote", fake.load_vote)
    for name in ("linked_members", "find_event_games"):
        monkeypatch.setattr(f"utils.event_picks.{name}", getattr(fake, name))
    return fake


class _Channel:
    """A text channel that records its posts; each send takes `delay` seconds on the fake clock."""

    def __init__(self, clock, permissions=ALLOWED):
        self.id = CHANNEL
        self.name = "events"
        self.clock = clock
        self.permissions = permissions
        self.delay = 0.0
        self.errors = {}
        self.calls = 0
        self.posts = []

    def permissions_for(self, _member):
        return self.permissions

    async def send(self, content=None, **kwargs):
        self.calls += 1
        self.clock.now += self.delay
        if self.calls in self.errors:
            raise self.errors[self.calls]
        self.posts.append({"content": content, **kwargs})
        return SimpleNamespace(id=1000 + self.calls)


class _Event:
    def __init__(self, serial=0, starts_in=IN_FIVE_HOURS, users=(), name="Game Night", **options):
        now = datetime.now(UTC)
        created = options.get("created", now - timedelta(days=30))
        self.id = discord.utils.time_snowflake(created) + serial
        self.guild_id = GUILD
        self.name = name
        self.start_time = now + starts_in
        self.status = options.get("status", discord.EventStatus.scheduled)
        self.url = f"https://discord.com/events/{GUILD}/{self.id}"
        self.users_error = options.get("users_error")
        self._users = list(users)

    async def users(self, *, limit, after):
        if self.users_error is not None:
            raise self.users_error
        for user in [u for u in self._users if u.id > after.id][:limit]:
            yield user


def _guild(channel, *events, guild_id=GUILD):
    return SimpleNamespace(
        id=guild_id,
        name=f"Guild {guild_id}",
        me=SimpleNamespace(id=999),
        get_channel=lambda channel_id: channel if channel_id == CHANNEL else None,
        fetch_scheduled_events=AsyncMock(return_value=list(events)),
        fetch_scheduled_event=AsyncMock(side_effect=_http_error(discord.NotFound, 404)),
    )


@pytest.fixture
def clock(monkeypatch):
    fake = SimpleNamespace(now=100.0)
    monkeypatch.setattr("bot.cogs.Events.monotonic", lambda: fake.now)
    return fake


@pytest.fixture
def channel(clock):
    return _Channel(clock)


@pytest.fixture
def run_loop(bot, records):
    """Run the loop body once on a new cog, as after a restart."""
    from bot.cogs.Events import Events

    async def _run(*guilds):
        bot.get_guild = {guild.id: guild for guild in guilds}.get
        cog = Events(bot)
        await cog.event_reminder_loop.coro(cog)

    return _run


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("starts_in", "kind"), [(_hours(23), "day"), (timedelta(minutes=30), "hour")]
)
async def test_due_event_is_posted_and_recorded(run_loop, records, channel, starts_in, kind):
    event = _Event(starts_in=starts_in, users=[_user(1), _user(2)])

    await run_loop(_guild(channel, event))

    (post,) = channel.posts
    assert post["content"] == "<@1> <@2>"
    assert post["embed"].title == "Game Night"
    assert list(records.rows.values()) == [
        {"key": (event.id, event.start_time, kind), "channel_id": CHANNEL, "message_id": 1001}
    ]


@pytest.mark.asyncio
async def test_two_runs_on_one_cog_post_once(bot, records, channel):
    from bot.cogs.Events import Events

    guild = _guild(channel, _Event())
    bot.get_guild = {GUILD: guild}.get
    cog = Events(bot)

    await cog.event_reminder_loop.coro(cog)
    await cog.event_reminder_loop.coro(cog)

    assert len(channel.posts) == 1


@pytest.mark.asyncio
async def test_a_new_cog_on_the_same_records_posts_nothing(run_loop, channel):
    guild = _guild(channel, _Event())

    await run_loop(guild)
    await run_loop(guild)

    assert len(channel.posts) == 1


@pytest.mark.asyncio
async def test_event_moved_to_a_later_start_is_reminded_again(run_loop, channel):
    event = _Event(starts_in=_hours(5))
    guild = _guild(channel, event)
    await run_loop(guild)

    event.start_time += timedelta(days=7)
    await run_loop(guild)
    assert len(channel.posts) == 1

    event.start_time -= timedelta(days=6, hours=10)
    await run_loop(guild)
    assert len(channel.posts) == 2


@pytest.mark.asyncio
async def test_reminder_claimed_by_someone_else_is_not_posted(run_loop, channel, monkeypatch):
    monkeypatch.setattr("bot.cogs.Events.claim_reminder", AsyncMock(return_value=None))

    await run_loop(_guild(channel, _Event()))

    assert channel.calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["active", "completed", "canceled"])
async def test_only_scheduled_events_are_reminded(run_loop, records, channel, status):
    await run_loop(_guild(channel, _Event(status=discord.EventStatus[status])))

    assert channel.calls == 0
    assert records.rows == {}


@pytest.mark.asyncio
async def test_server_without_a_channel_costs_no_request(run_loop, records, channel):
    records.channels = {}
    guild = _guild(channel, _Event())

    await run_loop(guild)

    guild.fetch_scheduled_events.assert_not_awaited()
    assert channel.calls == 0


@pytest.mark.asyncio
async def test_server_the_bot_has_left_is_skipped(run_loop, records, channel):
    records.channels = {99: CHANNEL, GUILD: CHANNEL}

    await run_loop(_guild(channel, _Event()))

    assert len(channel.posts) == 1


@pytest.mark.asyncio
async def test_unreadable_settings_are_logged_and_do_not_end_the_loop(
    run_loop, channel, monkeypatch, caplog
):
    monkeypatch.setattr(
        "bot.cogs.Events.events_channels", AsyncMock(side_effect=RuntimeError("db down"))
    )

    with caplog.at_level(logging.ERROR):
        await run_loop(_guild(channel, _Event()))

    assert "db down" in caplog.text


@pytest.mark.asyncio
async def test_event_whose_users_cannot_be_read_does_not_stop_the_next(run_loop, records, channel):
    broken = _Event(serial=1, name="Broken", users_error=RuntimeError("no users"))
    fine = _Event(serial=2, name="Fine")

    await run_loop(_guild(channel, broken, fine))

    assert [post["embed"].title for post in channel.posts] == ["Fine"]
    assert records.claimed_events() == [fine.id]


@pytest.mark.asyncio
async def test_server_that_refuses_its_events_does_not_stop_the_next(run_loop, records, channel):
    records.channels = {11: CHANNEL, GUILD: CHANNEL}
    refusing = _guild(channel, guild_id=11)
    refusing.fetch_scheduled_events.side_effect = _http_error(discord.Forbidden, 403)

    await run_loop(refusing, _guild(channel, _Event()))

    assert len(channel.posts) == 1


# A post that fails


def _http_error(cls, status):
    return cls(MagicMock(status=status, reason="Error"), "Discord said no")


def _connect_error():
    return aiohttp.ClientConnectorError(MagicMock(), OSError("no route to host"))


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [_http_error(discord.Forbidden, 403), _connect_error()])
async def test_post_that_surely_failed_is_tried_again(run_loop, records, channel, error):
    guild = _guild(channel, _Event())
    channel.delay = 0.2
    channel.errors = {1: error}

    await run_loop(guild)
    assert records.rows == {}

    await run_loop(guild)
    assert len(channel.posts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "delay"),
    [
        (_http_error(discord.Forbidden, 403), 1.0),
        (_http_error(discord.Forbidden, 403), 3.0),
        (_connect_error(), 1.0),
        (_http_error(discord.DiscordServerError, 503), 0.2),
        (TimeoutError("no answer"), 0.2),
        (aiohttp.ServerDisconnectedError(), 0.2),
    ],
)
async def test_post_that_may_have_arrived_is_not_repeated(run_loop, records, channel, error, delay):
    event = _Event()
    guild = _guild(channel, event)
    channel.delay = delay
    channel.errors = {1: error}

    await run_loop(guild)
    await run_loop(guild)

    assert records.claimed_events() == [event.id]
    assert channel.calls == 1


@pytest.mark.asyncio
async def test_post_cut_off_by_a_shutdown_is_not_repeated(run_loop, records, channel):
    event = _Event()
    guild = _guild(channel, event)
    channel.errors = {1: asyncio.CancelledError()}

    with pytest.raises(asyncio.CancelledError):
        await run_loop(guild)
    await run_loop(guild)

    assert records.claimed_events() == [event.id]
    assert channel.calls == 1


@pytest.mark.asyncio
async def test_unsaved_message_id_keeps_the_claim_and_the_other_mentions(
    run_loop, records, channel, monkeypatch, caplog
):
    monkeypatch.setattr(
        "bot.cogs.Events.save_message", AsyncMock(side_effect=RuntimeError("db down"))
    )
    event = _Event(users=[_user(i) for i in range(1, 82)])
    guild = _guild(channel, event)

    with caplog.at_level(logging.ERROR):
        await run_loop(guild)
        await run_loop(guild)

    assert records.claimed_events() == [event.id]
    assert len(channel.posts) == 2
    assert "db down" in caplog.text


@pytest.mark.asyncio
async def test_failed_later_batch_is_logged_and_the_rest_still_go_out(
    run_loop, records, channel, caplog
):
    event = _Event(users=[_user(i) for i in range(1, 251)])
    guild = _guild(channel, event)
    channel.errors = {2: _http_error(discord.Forbidden, 403)}

    with caplog.at_level(logging.ERROR):
        await run_loop(guild)
        await run_loop(guild)

    assert records.claimed_events() == [event.id]
    assert channel.calls == 4
    assert "Discord said no" in caplog.text


@pytest.mark.asyncio
async def test_deleted_channel_is_a_warning_and_no_claim(run_loop, records, caplog):
    with caplog.at_level(logging.WARNING):
        await run_loop(_guild(None, _Event()))

    assert records.rows == {}
    assert [r.levelname for r in caplog.records] == ["WARNING"]
    assert str(CHANNEL) in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("missing", "name"),
    [
        ("view_channel", "View Channel"),
        ("send_messages", "Send Messages"),
        ("embed_links", "Embed Links"),
    ],
)
async def test_missing_permission_is_a_warning_and_no_claim(
    run_loop, records, channel, caplog, missing, name
):
    channel.permissions = discord.Permissions(ALLOWED.value)
    channel.permissions.update(**{missing: False})

    with caplog.at_level(logging.WARNING):
        await run_loop(_guild(channel, _Event()))

    assert channel.calls == 0
    assert records.rows == {}
    assert name in caplog.text


# The vote on the 24-hour reminder


def _library(count):
    return [{"bggid": 100 - i, "name": f"Game {i}"} for i in range(count)]


@pytest.fixture
def library(records):
    """Member 1 is linked and owns two games that fit."""
    records.linked = {1}
    records.games = _library(2)
    return records


@pytest.mark.asyncio
@pytest.mark.parametrize(("fitting", "buttons"), [(0, 0), (1, 1), (5, 5), (6, 5)])
async def test_day_reminder_offers_the_first_five_fitting_games(
    run_loop, library, channel, fitting, buttons
):
    library.games = _library(fitting)

    await run_loop(_guild(channel, _Event(users=[_user(1)])))

    (post,) = channel.posts
    shown = [(b.item.label, b.custom_id) for b in post["view"].children] if post["view"] else []
    assert shown == [(f"Game {i} (0)", f"eventvote:1:{100 - i}") for i in range(buttons)]
    assert len(library.votes) == (1 if buttons else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("users", [[], [_user(2)]])
async def test_day_reminder_for_nobody_linked_has_no_vote(run_loop, library, channel, users):
    await run_loop(_guild(channel, _Event(users=users)))

    (post,) = channel.posts
    assert post["view"] is None
    assert library.votes == {}


@pytest.mark.asyncio
async def test_hour_reminder_has_no_vote(run_loop, library, channel):
    await run_loop(_guild(channel, _Event(starts_in=timedelta(minutes=30), users=[_user(1)])))

    (post,) = channel.posts
    assert post["view"] is None
    assert library.votes == {}


@pytest.mark.asyncio
async def test_unreadable_games_leave_the_reminder_for_the_next_run(
    run_loop, library, channel, monkeypatch, caplog
):
    guild = _guild(channel, _Event(users=[_user(1)]))
    with monkeypatch.context() as patch:
        patch.setattr(
            "utils.event_picks.find_event_games", AsyncMock(side_effect=RuntimeError("db down"))
        )
        await run_loop(guild)
    assert library.rows == {}
    assert channel.calls == 0
    assert "db down" in caplog.text

    await run_loop(guild)
    assert channel.posts[0]["view"] is not None


@pytest.mark.asyncio
async def test_refused_day_reminder_starts_a_new_vote_next_time(run_loop, library, channel):
    guild = _guild(channel, _Event(users=[_user(1)]))
    channel.errors = {1: _http_error(discord.Forbidden, 403)}

    await run_loop(guild)
    assert (library.rows, library.live, library.votes) == ({}, {}, {})

    await run_loop(guild)
    assert list(library.votes) == [2]
    assert channel.posts[0]["view"].children[0].vote_id == 2


@pytest.mark.asyncio
async def test_database_failing_right_after_the_claim_does_not_lose_the_day_reminder(
    run_loop, library, channel, monkeypatch
):
    guild = _guild(channel, _Event(users=[_user(1)]))
    for query in ("load_vote", "release_reminder", "save_message"):
        monkeypatch.setattr(
            f"bot.cogs.Events.{query}", AsyncMock(side_effect=RuntimeError("db down"))
        )

    await run_loop(guild)

    (post,) = channel.posts
    assert [button.item.label for button in post["view"].children] == ["Game 0 (0)", "Game 1 (0)"]


@pytest.mark.asyncio
async def test_event_canceled_while_its_reminder_is_sent_gets_disabled_buttons(
    run_loop, library, channel, message_edits
):
    event = _Event(users=[_user(1)])
    send = channel.send

    async def _send_during_cancel(*args, **kwargs):
        await library.end_posts(None, event.id)
        return await send(*args, **kwargs)

    channel.send = _send_during_cancel
    await run_loop(_guild(channel, event))

    assert message_edits == [(CHANNEL, 1001, [True, True])]


# Closing the vote


class _Edits(list):
    """Each edit of a posted message: its channel, its id, and which buttons it disabled.

    `embeds` holds the new descriptions, and `errors` is raised first, one per edit.
    """

    def __init__(self):
        super().__init__()
        self.embeds = []
        self.errors = []
        self.calls = 0


@pytest.fixture
def message_edits(bot):
    edits = _Edits()

    def _messageable(channel_id):
        def _message(message_id):
            async def _edit(*, view=None, embed=None):
                edits.calls += 1
                if edits.errors:
                    raise edits.errors.pop(0)
                disabled = None if view is None else [b.item.disabled for b in view.children]
                edits.append((channel_id, message_id, disabled))
                if embed is not None:
                    edits.embeds.append(embed.description)

            return SimpleNamespace(edit=_edit)

        return SimpleNamespace(get_partial_message=_message)

    bot.get_partial_messageable = _messageable
    return edits


@pytest.fixture
def at(monkeypatch):
    """Set the time the loop sees."""

    def _at(moment):
        monkeypatch.setattr("discord.utils.utcnow", lambda: moment)

    return _at


@pytest_asyncio.fixture
async def voting(run_loop, library, channel, message_edits):
    """An event in 5 hours, posted with an open vote, and its server."""
    event = _Event(users=[_user(1)])
    guild = _guild(channel, event)
    await run_loop(guild)
    assert library.votes[1]["closed"] is False
    return SimpleNamespace(event=event, guild=guild, vote=library.votes[1], edits=message_edits)


BUTTONS_DISABLED = [(CHANNEL, 1001, [True, True])]


@pytest.mark.asyncio
async def test_vote_closes_at_the_one_hour_mark(run_loop, library, channel, voting, at):
    at(voting.event.start_time - _hours(1) - SECOND)
    await run_loop(voting.guild)
    assert voting.vote["closed"] is False
    assert voting.edits == []

    at(voting.event.start_time - _hours(1))
    await run_loop(voting.guild)
    await run_loop(voting.guild)
    assert voting.vote["closed"] is True
    assert voting.edits == BUTTONS_DISABLED
    assert list(library.live) == [1]
    assert len(channel.posts) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["active", "completed", "canceled"])
@pytest.mark.parametrize("listed", [True, False])
async def test_loop_ends_the_post_of_an_event_that_is_over(
    run_loop, library, voting, status, listed
):
    voting.event.status = discord.EventStatus[status]
    if not listed:
        voting.guild.fetch_scheduled_events.return_value = []
        voting.guild.fetch_scheduled_event = AsyncMock(return_value=voting.event)

    await run_loop(voting.guild)

    assert library.live == {}
    assert voting.vote["closed"] is True
    assert voting.edits == BUTTONS_DISABLED


@pytest.mark.asyncio
async def test_loop_ends_the_post_of_a_deleted_event(run_loop, library, voting):
    voting.guild.fetch_scheduled_events.return_value = []

    await run_loop(voting.guild)

    assert library.live == {}
    assert voting.edits == BUTTONS_DISABLED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cls", "status"), [(discord.Forbidden, 403), (discord.DiscordServerError, 500)]
)
async def test_unreadable_event_keeps_its_vote_open(run_loop, library, voting, caplog, cls, status):
    voting.guild.fetch_scheduled_events.return_value = []
    voting.guild.fetch_scheduled_event.side_effect = _http_error(cls, status)

    await run_loop(voting.guild)

    assert list(library.live) == [1]
    assert voting.vote["closed"] is False
    assert "Discord said no" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("obstacle", ["deleted channel", "missing permission", "unreadable users"])
async def test_vote_closes_when_the_hour_reminder_cannot_be_posted(
    run_loop, channel, voting, at, obstacle
):
    if obstacle == "deleted channel":
        voting.guild.get_channel = lambda _channel_id: None
    elif obstacle == "missing permission":
        channel.permissions = discord.Permissions.none()
    else:
        voting.event.users_error = RuntimeError("no users")
    at(voting.event.start_time - _hours(1))

    await run_loop(voting.guild)

    assert len(channel.posts) == 1
    assert voting.vote["closed"] is True


@pytest.mark.asyncio
async def test_vote_goes_on_and_closes_after_reminders_are_turned_off(
    run_loop, library, channel, voting, at
):
    library.channels = {}
    await run_loop(voting.guild)
    assert voting.vote["closed"] is False

    at(voting.event.start_time - _hours(1))
    await run_loop(voting.guild)

    assert voting.vote["closed"] is True
    assert voting.edits == BUTTONS_DISABLED
    assert len(channel.posts) == 1


@pytest.mark.asyncio
async def test_refused_hour_reminder_is_retried_with_the_vote_closed(run_loop, channel, voting, at):
    at(voting.event.start_time - _hours(1))
    channel.errors = {2: _http_error(discord.Forbidden, 403)}

    await run_loop(voting.guild)
    assert voting.vote["closed"] is True
    assert len(channel.posts) == 1

    await run_loop(voting.guild)
    assert voting.vote["closed"] is True
    assert len(channel.posts) == 2


@pytest.mark.asyncio
async def test_hour_reminder_waits_until_the_vote_could_be_closed(
    run_loop, channel, voting, at, monkeypatch, caplog
):
    at(voting.event.start_time - _hours(1))
    with monkeypatch.context() as patch:
        patch.setattr("bot.cogs.Events.close_vote", AsyncMock(side_effect=RuntimeError("db down")))
        await run_loop(voting.guild)
    assert len(channel.posts) == 1
    assert "db down" in caplog.text

    await run_loop(voting.guild)
    assert voting.vote["closed"] is True
    assert len(channel.posts) == 2


@pytest.mark.asyncio
async def test_failed_button_edit_does_not_hold_back_the_hour_reminder(
    bot, run_loop, channel, voting, at, caplog
):
    bot.get_partial_messageable = MagicMock(side_effect=_http_error(discord.NotFound, 404))
    at(voting.event.start_time - _hours(1))

    await run_loop(voting.guild)

    assert voting.vote["closed"] is True
    assert len(channel.posts) == 2
    assert "Discord said no" in caplog.text


@pytest.mark.asyncio
async def test_vote_without_a_saved_message_closes_and_logs_the_skipped_edit(
    run_loop, library, voting, at, caplog
):
    library.rows[1]["message_id"] = None
    at(voting.event.start_time - _hours(1))

    with caplog.at_level(logging.WARNING):
        await run_loop(voting.guild)

    assert voting.vote["closed"] is True
    assert voting.edits == []
    assert "message of vote 1 is unknown" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cls", "status"), [(discord.Forbidden, 403), (discord.DiscordServerError, 500)]
)
async def test_vote_of_an_unreadable_event_closes_by_its_stored_start(
    run_loop, library, voting, at, cls, status
):
    voting.guild.fetch_scheduled_events.return_value = []
    voting.guild.fetch_scheduled_event.side_effect = _http_error(cls, status)
    start = voting.event.start_time

    at(start - _hours(1) - SECOND)
    await run_loop(voting.guild)
    assert voting.vote["closed"] is False

    at(start - _hours(1))
    await run_loop(voting.guild)
    await run_loop(voting.guild)
    assert voting.vote["closed"] is True
    assert voting.edits == BUTTONS_DISABLED
    assert list(library.live) == [1]

    at(start + _hours(24))
    await run_loop(voting.guild)
    assert library.live == {}


@pytest.mark.asyncio
async def test_vote_closes_by_its_stored_start_when_the_event_list_is_unreadable(
    run_loop, library, voting, at
):
    voting.guild.fetch_scheduled_events.side_effect = _http_error(discord.DiscordServerError, 503)
    start = voting.event.start_time

    at(start - _hours(1) - SECOND)
    await run_loop(voting.guild)
    assert voting.vote["closed"] is False

    at(start - _hours(1))
    await run_loop(voting.guild)
    assert voting.vote["closed"] is True
    assert voting.edits == BUTTONS_DISABLED
    assert list(library.live) == [1]

    at(start + _hours(24))
    await run_loop(voting.guild)
    assert library.live == {}


@pytest.mark.asyncio
async def test_vote_that_cannot_be_closed_does_not_hold_back_the_next(
    run_loop, library, channel, message_edits, at, monkeypatch, caplog
):
    first, second = _Event(1, users=[_user(1)]), _Event(2, users=[_user(1)])
    guild = _guild(channel, first, second)
    await run_loop(guild)
    guild.fetch_scheduled_events.side_effect = _http_error(discord.DiscordServerError, 503)

    async def _close(db_pool, vote_id):
        if vote_id == 1:
            raise RuntimeError("db down")
        return await library.close_vote(db_pool, vote_id)

    monkeypatch.setattr("bot.cogs.Events.close_vote", _close)
    at(second.start_time - _hours(1))
    await run_loop(guild)

    assert [library.votes[i]["closed"] for i in (1, 2)] == [False, True]
    assert "db down" in caplog.text


@pytest.mark.asyncio
async def test_vote_closed_while_its_event_was_unreadable_reopens_after_a_move(
    run_loop, voting, at
):
    start = voting.event.start_time
    voting.guild.fetch_scheduled_events.return_value = []
    voting.guild.fetch_scheduled_event.side_effect = _http_error(discord.Forbidden, 403)
    at(start - _hours(1))
    await run_loop(voting.guild)
    assert voting.vote["closed"] is True

    voting.event.start_time = start + _hours(3)
    voting.guild.fetch_scheduled_events.return_value = [voting.event]
    await run_loop(voting.guild)
    assert voting.vote["closed"] is False


# Announcing the winner


def _result(post):
    return post["embed"].description.split("\n\n", 1)[1]


def _count(vote, *votes):
    for game, count in zip(vote["games"], votes, strict=True):
        game["votes"] = count


@pytest.mark.asyncio
async def test_hour_reminder_names_the_winner_and_its_interested_owners(
    run_loop, library, channel, voting, at
):
    library.owners = [(99, "Ana", 1), (99, "Dee", 4), (100, "Ben", 1)]
    _count(voting.vote, 1, 3)
    at(voting.event.start_time - _hours(1))

    await run_loop(voting.guild)

    assert channel.posts[1]["content"] == "<@1>"
    assert _result(channel.posts[1]) == "Winner: **Game 1** (3 votes)\nOwned by: Ana"


@pytest.mark.asyncio
async def test_owner_who_dropped_out_is_named_as_not_interested(
    run_loop, library, channel, voting, at
):
    library.owners = [(100, "Ana", 1)]
    _count(voting.vote, 1, 0)
    voting.event._users = []
    at(voting.event.start_time - _hours(1))

    await run_loop(voting.guild)

    assert _result(channel.posts[1]) == (
        "Winner: **Game 0** (1 vote)\nOwned by: Ana (not marked Interested)"
    )


@pytest.mark.asyncio
async def test_imported_owner_is_not_called_uninterested(run_loop, library, channel, voting, at):
    library.owners = [(100, "bob_bgg", None)]
    _count(voting.vote, 1, 0)
    at(voting.event.start_time - _hours(1))

    await run_loop(voting.guild)

    assert _result(channel.posts[1]) == (
        "Winner: **Game 0** (1 vote)\nOwned by: bob\\_bgg (no linked Discord account)"
    )


@pytest.mark.asyncio
async def test_hour_reminder_says_when_nobody_voted(run_loop, channel, voting, at):
    at(voting.event.start_time - _hours(1))

    await run_loop(voting.guild)

    assert _result(channel.posts[1]) == "No votes were cast, so there is no winner."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("votes", "expected"),
    [
        ((0, 0), "No game vote was held."),
        ((0, 2), "Winner: **Game 1** (2 votes)\nNobody in the library owns it any more."),
    ],
)
async def test_result_when_the_day_reminder_may_not_have_been_posted(
    run_loop, library, channel, message_edits, at, votes, expected
):
    event = _Event(users=[_user(1)])
    guild = _guild(channel, event)
    channel.errors = {1: TimeoutError("no answer")}
    await run_loop(guild)
    _count(library.votes[1], *votes)

    at(event.start_time - _hours(1))
    await run_loop(guild)

    assert _result(channel.posts[-1]) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("days_old", "posts"), [(30, 2), (0, 1)])
async def test_hour_reminder_says_when_no_vote_was_held(run_loop, channel, at, days_old, posts):
    event = _Event(users=[_user(2)], created=datetime.now(UTC) - timedelta(days=days_old))
    guild = _guild(channel, event)
    await run_loop(guild)

    at(event.start_time - _hours(1))
    await run_loop(guild)

    assert len(channel.posts) == posts
    assert _result(channel.posts[-1]) == "No game vote was held."


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["game_owners", "linked_members", "last_post", "load_vote"])
async def test_unreadable_result_claims_nothing_and_the_winner_stays(
    run_loop, library, channel, voting, at, monkeypatch, caplog, query
):
    library.owners = [(100, "Ana", 1)]
    _count(voting.vote, 2, 1)
    at(voting.event.start_time - _hours(1))
    with monkeypatch.context() as patch:
        for name in (query, "release_reminder"):
            patch.setattr(f"bot.cogs.Events.{name}", AsyncMock(side_effect=RuntimeError("db down")))
        await run_loop(voting.guild)
    assert len(channel.posts) == 1
    assert list(library.rows) == [1]
    assert voting.vote["closed"] is True
    assert "db down" in caplog.text

    await run_loop(voting.guild)
    assert _result(channel.posts[1]) == "Winner: **Game 0** (2 votes)\nOwned by: Ana"


# Rescheduled events


BUTTONS_ENABLED = [(CHANNEL, 1001, [False, False])]


def _votes(vote):
    return [game["votes"] for game in vote["games"]]


def _shown_start(moment):
    stamp = int(moment.timestamp())
    return f"Starts <t:{stamp}:R> (<t:{stamp}:F>)"


@pytest.mark.asyncio
async def test_small_move_keeps_the_vote_and_shows_the_new_time(
    run_loop, library, channel, voting, at
):
    _count(voting.vote, 1, 2)
    old_start = voting.event.start_time
    voting.event.start_time += timedelta(minutes=30)

    await run_loop(voting.guild)
    at(old_start - _hours(1))
    await run_loop(voting.guild)

    assert len(channel.posts) == 1
    assert voting.edits == BUTTONS_ENABLED
    assert voting.edits.embeds == [_shown_start(voting.event.start_time)]
    assert library.live == {1: voting.event.start_time}
    assert _votes(voting.vote) == [1, 2]
    assert voting.vote["closed"] is False

    at(voting.event.start_time - _hours(1))
    await run_loop(voting.guild)
    assert voting.vote["closed"] is True
    assert "Winner: **Game 1**" in _result(channel.posts[1])


@pytest.mark.asyncio
async def test_move_to_exactly_a_day_away_keeps_the_vote(run_loop, library, channel, voting, at):
    now = datetime.now(UTC)
    at(now)
    voting.event.start_time = now + _hours(24)

    await run_loop(voting.guild)

    assert library.live == {1: voting.event.start_time}
    assert voting.vote["closed"] is False
    assert len(channel.posts) == 1


@pytest.mark.asyncio
async def test_move_beyond_a_day_away_ends_the_vote_and_starts_an_empty_one_later(
    run_loop, library, channel, voting, at
):
    _count(voting.vote, 1, 2)
    now = datetime.now(UTC)
    at(now)
    voting.event.start_time = now + _hours(24) + SECOND

    await run_loop(voting.guild)
    assert library.live == {}
    assert voting.vote["closed"] is True
    assert voting.edits == BUTTONS_DISABLED
    assert len(channel.posts) == 1

    at(now + SECOND)
    await run_loop(voting.guild)
    assert library.live == {2: voting.event.start_time}
    assert _votes(library.votes[2]) == [0, 0]
    assert library.votes[2]["closed"] is False
    assert len(channel.posts) == 2


@pytest.mark.asyncio
async def test_move_into_the_last_hour_posts_only_the_result(run_loop, channel, voting, at):
    _count(voting.vote, 1, 2)
    now = datetime.now(UTC)
    at(now)
    voting.event.start_time = now + timedelta(minutes=40)

    await run_loop(voting.guild)
    await run_loop(voting.guild)

    assert voting.vote["closed"] is True
    assert voting.edits == BUTTONS_DISABLED
    assert voting.edits.embeds == [_shown_start(voting.event.start_time)]
    assert len(channel.posts) == 2
    assert "Winner: **Game 1** (2 votes)" in _result(channel.posts[1])


@pytest.mark.asyncio
@pytest.mark.parametrize("back_to", ["first", "second"])
async def test_move_near_then_far_then_back_serves_the_start_with_the_same_post(
    run_loop, library, channel, voting, back_to
):
    _count(voting.vote, 1, 2)
    first = voting.event.start_time
    second = first + _hours(2)
    for start in (second, first + timedelta(days=10)):
        voting.event.start_time = start
        await run_loop(voting.guild)
    assert library.live == {}
    assert voting.vote["closed"] is True

    voting.event.start_time = first if back_to == "first" else second
    await run_loop(voting.guild)
    await run_loop(voting.guild)

    assert len(channel.posts) == 1
    assert library.live == {1: voting.event.start_time}
    assert voting.vote["closed"] is False
    assert _votes(voting.vote) == [1, 2]
    assert voting.edits == [*BUTTONS_ENABLED, *BUTTONS_DISABLED, *BUTTONS_ENABLED]
    assert voting.edits.embeds[-1] == _shown_start(voting.event.start_time)


@pytest.mark.asyncio
async def test_move_back_in_the_last_hour_announces_the_closed_vote(run_loop, channel, voting, at):
    _count(voting.vote, 1, 2)
    first = voting.event.start_time
    voting.event.start_time += timedelta(days=10)
    await run_loop(voting.guild)

    voting.event.start_time = first
    at(first - timedelta(minutes=30))
    await run_loop(voting.guild)

    assert voting.vote["closed"] is True
    assert voting.edits[-1:] == BUTTONS_DISABLED
    assert len(channel.posts) == 2
    assert "Winner: **Game 1**" in _result(channel.posts[1])


@pytest.mark.asyncio
async def test_move_back_near_an_earlier_start_keeps_the_newer_vote(
    run_loop, library, channel, voting, at
):
    first = voting.event.start_time
    now = first - _hours(5)
    at(now)
    voting.event.start_time = now + _hours(25)
    await run_loop(voting.guild)
    at(now + _hours(1))
    await run_loop(voting.guild)
    assert len(channel.posts) == 2
    _count(library.votes[2], 0, 4)

    voting.event.start_time = first
    await run_loop(voting.guild)

    assert len(channel.posts) == 2
    assert library.live == {2: first}
    assert _votes(library.votes[2]) == [0, 4]
    assert library.votes[2]["closed"] is False
    assert voting.vote["closed"] is True


@pytest.mark.asyncio
async def test_move_after_the_hour_reminder_reopens_the_vote(run_loop, channel, voting, at):
    _count(voting.vote, 2, 1)
    now = voting.event.start_time - timedelta(minutes=30)
    at(now)
    await run_loop(voting.guild)
    assert "Winner: **Game 0**" in _result(channel.posts[1])

    voting.event.start_time = now + _hours(5)
    await run_loop(voting.guild)
    assert voting.vote["closed"] is False
    assert _votes(voting.vote) == [2, 1]
    assert voting.edits == [*BUTTONS_DISABLED, *BUTTONS_ENABLED]
    assert len(channel.posts) == 2

    _count(voting.vote, 1, 2)
    at(now + _hours(4))
    await run_loop(voting.guild)
    assert voting.vote["closed"] is True
    assert len(channel.posts) == 3
    assert "Winner: **Game 1**" in _result(channel.posts[2])


@pytest.mark.asyncio
async def test_move_far_after_the_hour_reminder_leads_to_an_empty_vote(
    run_loop, library, channel, voting, at
):
    _count(voting.vote, 2, 1)
    now = voting.event.start_time - timedelta(minutes=30)
    at(now)
    await run_loop(voting.guild)
    voting.event.start_time = now + timedelta(days=3)
    await run_loop(voting.guild)
    assert library.live == {}
    assert len(channel.posts) == 2

    at(now + timedelta(days=2))
    await run_loop(voting.guild)
    assert len(channel.posts) == 3
    ((post_id, start),) = library.live.items()
    assert start == voting.event.start_time
    assert _votes(library.votes[post_id]) == [0, 0]


@pytest.mark.asyncio
async def test_postponement_seen_after_the_old_start_keeps_the_vote(
    run_loop, library, channel, voting, at
):
    _count(voting.vote, 1, 2)
    at(voting.event.start_time + _hours(1))
    voting.event.start_time += _hours(3)

    await run_loop(voting.guild)

    assert len(channel.posts) == 1
    assert library.live == {1: voting.event.start_time}
    assert voting.vote["closed"] is False
    assert _votes(voting.vote) == [1, 2]


@pytest.mark.asyncio
@pytest.mark.parametrize("old_start_seen_again", [False, True])
async def test_next_occurrence_of_a_recurring_event_gets_an_empty_vote(
    run_loop, library, channel, voting, at, old_start_seen_again
):
    _count(voting.vote, 1, 2)
    now = voting.event.start_time + _hours(3)
    at(voting.event.start_time)
    voting.event.status = discord.EventStatus.active
    await run_loop(voting.guild)

    at(now)
    voting.event.status = discord.EventStatus.scheduled
    if old_start_seen_again:
        await run_loop(voting.guild)
        assert library.live == {}
    voting.event.start_time = now + _hours(21)
    await run_loop(voting.guild)

    assert len(channel.posts) == 2
    assert library.live == {2: voting.event.start_time}
    assert _votes(library.votes[2]) == [0, 0]
    assert voting.vote["closed"] is True


@pytest.mark.asyncio
async def test_next_occurrence_without_a_day_reminder_does_not_announce_the_last_vote(
    run_loop, channel, voting, at
):
    _count(voting.vote, 1, 2)
    voting.event.status = discord.EventStatus.active
    await run_loop(voting.guild)

    voting.event.status = discord.EventStatus.scheduled
    voting.event.start_time += timedelta(days=7)
    at(voting.event.start_time - timedelta(minutes=30))
    await run_loop(voting.guild)

    assert len(channel.posts) == 2
    assert _result(channel.posts[1]) == "No game vote was held."


@pytest.mark.asyncio
async def test_moved_post_without_a_vote_shows_the_new_time(
    run_loop, records, channel, message_edits
):
    event = _Event(users=[_user(1)])
    guild = _guild(channel, event)
    await run_loop(guild)
    event.start_time += _hours(2)

    await run_loop(guild)

    assert message_edits == [(CHANNEL, 1001, None)]
    assert message_edits.embeds == [_shown_start(event.start_time)]
    assert channel.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "calls", "edited"),
    [
        (_http_error(discord.DiscordServerError, 500), 2, BUTTONS_ENABLED),
        (_http_error(discord.NotFound, 404), 1, []),
    ],
)
async def test_failed_edit_of_a_moved_post_is_retried_unless_the_message_is_gone(
    run_loop, library, voting, error, calls, edited
):
    voting.edits.errors = [error]
    voting.event.start_time += _hours(2)

    for _ in range(3):
        await run_loop(voting.guild)

    assert voting.edits.calls == calls
    assert voting.edits == edited
    assert library.unedited == set()


@pytest.mark.asyncio
@pytest.mark.parametrize(("cls", "status"), [(discord.HTTPException, 500), (discord.NotFound, 404)])
async def test_failed_edit_does_not_hold_back_the_result_or_the_next_event(
    run_loop, channel, voting, at, cls, status
):
    now = datetime.now(UTC)
    at(now)
    voting.edits.errors = [_http_error(cls, status)]
    voting.event.start_time = now + timedelta(minutes=40)
    other = _Event(serial=1, name="Other")
    voting.guild.fetch_scheduled_events.return_value = [voting.event, other]

    await run_loop(voting.guild)

    assert [post["embed"].title for post in channel.posts[1:]] == ["Game Night", "Other"]


@pytest.mark.asyncio
async def test_moved_post_with_an_unknown_message_is_logged_once(run_loop, library, voting, caplog):
    library.rows[1]["message_id"] = None
    voting.event.start_time += _hours(2)

    with caplog.at_level(logging.WARNING):
        await run_loop(voting.guild)
        await run_loop(voting.guild)

    assert library.live == {1: voting.event.start_time}
    assert voting.edits.calls == 0
    assert caplog.text.count("message of reminder 1 is unknown") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("way", ["near", "back"])
async def test_failed_move_posts_nothing_until_it_succeeds(
    run_loop, library, channel, voting, at, monkeypatch, caplog, way
):
    _count(voting.vote, 1, 2)
    first = voting.event.start_time
    if way == "back":
        voting.event.start_time += timedelta(days=10)
        await run_loop(voting.guild)
        voting.event.start_time = first
    else:
        voting.event.start_time -= timedelta(minutes=10)
    at(voting.event.start_time - timedelta(minutes=30))
    with monkeypatch.context() as patch:
        patch.setattr("bot.cogs.Events.move_post", AsyncMock(side_effect=RuntimeError("db down")))
        await run_loop(voting.guild)
    assert len(channel.posts) == 1
    assert "db down" in caplog.text

    await run_loop(voting.guild)
    assert len(channel.posts) == 2
    assert "Winner: **Game 1**" in _result(channel.posts[1])


@pytest.mark.asyncio
async def test_post_moves_after_reminders_are_turned_off(run_loop, library, channel, voting):
    library.channels = {}
    voting.event.start_time += _hours(2)

    await run_loop(voting.guild)

    assert library.live == {1: voting.event.start_time}
    assert voting.edits.embeds == [_shown_start(voting.event.start_time)]
    assert len(channel.posts) == 1


# Storing


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "live"), [("day", True), ("hour", False)])
async def test_claim_stores_the_games_in_order_on_one_connection(mock_db_pool, kind, live):
    mock_db_pool.cursor.fetchone.return_value = (7,)
    event = _Event()

    assert await claim_reminder(mock_db_pool, event, kind, CHANNEL, _library(2)) == 7

    mock_db_pool.connection.assert_called_once_with()
    claimed = mock_db_pool.cursor.execute.await_args_list[0].args[1]
    assert claimed[-1] == (event.start_time if live else None)
    games = mock_db_pool.cursor.executemany.await_args.args[1]
    assert games == [(7, 100, "Game 0", 1), (7, 99, "Game 1", 2)]


@pytest.mark.asyncio
async def test_reminder_already_claimed_stores_no_vote(mock_db_pool):
    mock_db_pool.cursor.fetchone.return_value = None

    assert await claim_reminder(mock_db_pool, _Event(), "day", CHANNEL, _library(2)) is None

    assert mock_db_pool.cursor.execute.await_count == 1
    mock_db_pool.cursor.executemany.assert_not_awaited()


@pytest.mark.asyncio
async def test_live_posts_are_grouped_by_server(mock_db_pool):
    rows = [(1, 10, 5, START, CHANNEL, 1001, False), (2, 11, 6, START, CHANNEL, None, True)]
    mock_db_pool.cursor.fetchall.return_value = [*rows, (3, 10, 7, START, CHANNEL, 1003, False)]

    posts = await live_posts(mock_db_pool)

    assert {guild_id: [post.id for post in group] for guild_id, group in posts.items()} == {
        10: [1, 3],
        11: [2],
    }
    assert posts[11] == [LivePost(*rows[1])]


@pytest.mark.asyncio
async def test_last_post_is_never_a_record_without_a_channel(mock_db_pool):
    row = (1, 10, 5, None, CHANNEL, 1001, False)
    mock_db_pool.cursor.fetchone.side_effect = [row, None]

    assert await last_post(mock_db_pool, 5) == LivePost(*row)
    assert await last_post(mock_db_pool, 6) is None
    assert "channel_id IS NOT NULL" in mock_db_pool.cursor.execute.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("reopen", [True, False])
async def test_move_is_one_transaction_and_reopens_only_when_asked(mock_db_pool, reopen):
    await move_post(mock_db_pool, 1, START, reopen)

    mock_db_pool.connection.assert_called_once_with()
    statements = [call.args[0] for call in mock_db_pool.cursor.execute.await_args_list]
    assert any("ON CONFLICT (event_id, start_time, kind) DO NOTHING" in sql for sql in statements)
    assert any("closed_at = NULL" in sql for sql in statements) is reopen


# Who is mentioned


@pytest.mark.asyncio
@pytest.mark.parametrize(("count", "messages"), [(0, 1), (1, 1), (80, 1), (81, 2), (250, 4)])
async def test_everyone_interested_is_mentioned_once(run_loop, channel, count, messages):
    await run_loop(_guild(channel, _Event(users=[_user(i) for i in range(1, count + 1)])))

    assert len(channel.posts) == messages
    mentioned = []
    for post in channel.posts:
        ids = [int(uid) for uid in re.findall(r"<@(\d+)>", post["content"] or "")]
        allowed = post["allowed_mentions"].to_dict()
        assert allowed["parse"] == []
        assert allowed.get("users", []) == ids
        assert len(ids) <= 80
        mentioned += ids
    assert mentioned == list(range(1, count + 1))
    assert [post.get("embed") is not None for post in channel.posts] == [
        index == 0 for index in range(messages)
    ]


@pytest.mark.asyncio
async def test_interested_bot_is_not_mentioned(run_loop, channel):
    await run_loop(_guild(channel, _Event(users=[_user(1), _user(2, bot=True)])))

    assert channel.posts[0]["content"] == "<@1>"


@pytest.mark.asyncio
async def test_event_named_everyone_pings_nobody(run_loop, channel):
    await run_loop(_guild(channel, _Event(name="@everyone")))

    (post,) = channel.posts
    assert not post["content"]
    assert post["allowed_mentions"].to_dict()["parse"] == []


# eventschannel


@pytest.fixture
def send(monkeypatch):
    mock = AsyncMock()
    monkeypatch.setattr("bot.cogs.Events.send_for_context", mock)
    return mock


@pytest_asyncio.fixture
async def real_bot(bot):
    """A real, never logged in, commands.Bot carrying the cog."""
    from bot.cogs.Events import Events

    real = commands.Bot(command_prefix="!", intents=discord.Intents.default(), help_command=None)
    for name in ("config", "db_pool", "embed_color", "http_session", "logger", "redis_manager"):
        setattr(real, name, getattr(bot, name))
    real._connection.user = SimpleNamespace(id=999)
    await real._async_setup_hook()
    real.on_command_error = AsyncMock()
    await real.add_cog(Events(real))
    yield real
    await real.close()


@pytest.fixture
def run_command(real_bot):
    """Have a member type a command in a server with one text channel, #events."""

    async def _run(content, bot_permissions=ALLOWED, administrator=True):
        target = MagicMock(spec=discord.TextChannel)
        target.id = CHANNEL
        target.name = "events"
        target.mention = f"<#{CHANNEL}>"
        target.permissions_for.return_value = bot_permissions
        message = MagicMock(spec=discord.Message)
        message.content = content
        message.author.id = 1
        message.guild.id = GUILD
        message.guild.text_channels = [target]
        message.guild.get_channel = {CHANNEL: target}.get
        message.channel.permissions_for.return_value = discord.Permissions(
            administrator=administrator
        )
        await real_bot.invoke(await real_bot.get_context(message))
        await asyncio.sleep(0)
        return real_bot.on_command_error

    return _run


def _stored(bot):
    return bot.db_pool.cursor.execute.await_args.args[1]


@pytest.mark.asyncio
async def test_eventschannel_stores_the_channel(bot, run_command, send):
    await run_command(f"!eventschannel <#{CHANNEL}>")

    assert _stored(bot) == (GUILD, CHANNEL)
    embed = send.await_args.kwargs["embed"]
    assert embed.title == "✅ Events Channel Set"
    assert f"<#{CHANNEL}>" in embed.description
    assert "24 hours" in embed.description and "1 hour " in embed.description


@pytest.mark.asyncio
async def test_eventschannel_without_a_channel_turns_reminders_off(bot, run_command, send):
    await run_command("!eventschannel")

    assert _stored(bot) == (GUILD, None)
    assert send.await_args.kwargs["embed"].title == "✅ Event Reminders Off"


@pytest.mark.asyncio
async def test_eventschannel_with_an_unknown_channel_keeps_the_stored_one(bot, run_command, send):
    on_error = await run_command("!eventschannel #evnets")

    bot.db_pool.connection.assert_not_called()
    send.assert_not_awaited()
    assert isinstance(on_error.await_args.args[1], commands.TooManyArguments)


@pytest.mark.asyncio
async def test_eventschannel_refuses_a_channel_it_cannot_post_in(bot, run_command, send):
    await run_command(
        f"!eventschannel <#{CHANNEL}>",
        bot_permissions=discord.Permissions(view_channel=True, send_messages=True),
    )

    bot.db_pool.connection.assert_not_called()
    assert "Embed Links" in send.await_args.args[1]
    assert "Send Messages" not in send.await_args.args[1]


@pytest.mark.asyncio
async def test_eventschannel_refuses_a_non_administrator(bot, run_command, send):
    on_error = await run_command(f"!eventschannel <#{CHANNEL}>", administrator=False)

    assert isinstance(on_error.await_args.args[1], commands.MissingPermissions)
    bot.db_pool.connection.assert_not_called()
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_eventschannel_says_when_the_database_fails(bot, run_command, send):
    bot.db_pool.cursor.execute.side_effect = RuntimeError("db down")

    await run_command(f"!eventschannel <#{CHANNEL}>")

    assert send.await_args.args[1] == (
        "❌ Failed to save the events channel. Check database connection."
    )


# Loading


@pytest.mark.asyncio
async def test_loading_starts_the_loop_and_unloading_cancels_it(real_bot):
    loop = real_bot.get_cog("Events").event_reminder_loop
    assert loop.is_running()
    task = loop.get_task()

    await real_bot.remove_cog("Events")
    await asyncio.wait([task], timeout=1)

    assert task.cancelled()
