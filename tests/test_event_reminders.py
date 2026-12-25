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
from utils.event_reminders import due_reminder, mention_batches, reminder_embed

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
    """The event_reminders table and the servers' channels, in memory."""

    def __init__(self):
        self.channels = {GUILD: CHANNEL}
        self.rows = {}
        self.next_id = 1

    async def events_channels(self, _db_pool):
        return dict(self.channels)

    async def sent_reminders(self, _db_pool, event_ids):
        return {row["key"] for row in self.rows.values() if row["key"][0] in event_ids}

    async def claim_reminder(self, _db_pool, event, kind, channel_id):
        key = (event.id, event.start_time, kind)
        if any(row["key"] == key for row in self.rows.values()):
            return None
        reminder_id = self.next_id
        self.next_id += 1
        self.rows[reminder_id] = {"key": key, "channel_id": channel_id, "message_id": None}
        return reminder_id

    async def release_reminder(self, _db_pool, reminder_id):
        del self.rows[reminder_id]

    async def save_message(self, _db_pool, reminder_id, message_id):
        self.rows[reminder_id]["message_id"] = message_id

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
    ):
        monkeypatch.setattr(f"bot.cogs.Events.{name}", getattr(fake, name))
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
