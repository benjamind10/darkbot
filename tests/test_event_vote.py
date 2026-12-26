import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
import pytest_asyncio
from discord.components import _component_factory
from discord.ext import commands
from utils.event_vote import (
    EventVoteButton,
    Vote,
    cast_ballot,
    close_vote,
    edit_reminder_message,
    load_vote,
    refresh_vote_message,
    vote_view,
    winner,
)

VOTE = 7
CHANNEL = 20
MESSAGE = 1001
CATAN = 13
AZUL = 230802
ANN = 1
BEN = 2
CLOSED = "This vote is closed."
NOT_SAVED = "I could not save your vote. Try again in a moment."


def _http_error(cls=discord.HTTPException, status=500):
    return cls(MagicMock(status=status, reason="Error"), "Discord said no")


class _Store:
    """One stored vote on Catan and Azul, in memory."""

    def __init__(self):
        self.stored = True
        self.closed = False
        self.ballots = {}
        self.message_id = MESSAGE

    async def cast_ballot(self, _db_pool, vote_id, user_id, bggid):
        if vote_id != VOTE or not self.stored or self.closed:
            return False
        self.ballots[user_id] = bggid
        return True

    async def load_vote(self, _db_pool, vote_id):
        if vote_id != VOTE or not self.stored:
            return None
        chosen = list(self.ballots.values())
        games = [
            {"bggid": bggid, "name": name, "votes": chosen.count(bggid)}
            for bggid, name in ((CATAN, "Catan"), (AZUL, "Azul"))
        ]
        return Vote(VOTE, CHANNEL, self.message_id, self.closed, games)


@pytest.fixture
def store(monkeypatch):
    fake = _Store()
    monkeypatch.setattr("utils.event_vote.cast_ballot", fake.cast_ballot)
    monkeypatch.setattr("utils.event_vote.load_vote", fake.load_vote)
    return fake


class _Message:
    """The posted message: every edit that arrived, as (label, disabled) per button."""

    def __init__(self):
        self.edits = []
        self.error = None
        self.gates = []

    async def edit(self, *, view, embed=None):
        shown = [(button.item.label, button.item.disabled) for button in view.children]
        if self.gates:
            await self.gates.pop(0).wait()
        if self.error is not None:
            raise self.error
        self.edits.append(shown)


@pytest.fixture
def message(bot):
    fake = _Message()
    bot.get_partial_messageable = lambda channel_id: SimpleNamespace(
        get_partial_message=lambda message_id: {(CHANNEL, MESSAGE): fake}[channel_id, message_id]
    )
    return fake


class _Click:
    """A component interaction that records what was sent, in order."""

    def __init__(self, bot, message, user_id=ANN):
        self.client = bot
        self.user = SimpleNamespace(id=user_id)
        self.log = []
        self.replies = []
        self.replied = asyncio.Event()
        self.posted = message
        self.response = SimpleNamespace(defer=self._defer)
        self.followup = SimpleNamespace(send=self._send)

    async def _defer(self):
        self.log.append("defer")

    async def edit_original_response(self, *, view):
        self.log.append("edit")
        await self.posted.edit(view=view)

    async def _send(self, content, *, ephemeral):
        assert ephemeral is True
        self.log.append("reply")
        self.replies.append(content)
        self.replied.set()


@pytest.fixture
def press(bot, message):
    async def _press(bggid=CATAN, user_id=ANN):
        click = _Click(bot, message, user_id)
        await EventVoteButton(VOTE, bggid).callback(click)
        return click

    return _press


def _open(catan, azul):
    return [(f"Catan ({catan})", False), (f"Azul ({azul})", False)]


def _disabled(catan, azul):
    return [(label, True) for label, _ in _open(catan, azul)]


async def _settle():
    """Let every waiting task run until it blocks."""
    for _ in range(20):
        await asyncio.sleep(0)


# Clicks


@pytest.mark.asyncio
async def test_click_is_acknowledged_then_counted_then_answered(press, store, message):
    click = await press()

    assert click.log == ["defer", "edit", "reply"]
    assert click.replies == ["You voted for **Catan**. You can change your vote until it closes."]
    assert message.edits == [_open(1, 0)]


@pytest.mark.asyncio
async def test_changed_repeated_and_second_votes_are_counted_once_per_member(press, store, message):
    await press(CATAN, ANN)
    await press(AZUL, ANN)
    await press(AZUL, ANN)
    await press(AZUL, BEN)

    assert message.edits == [_open(1, 0), _open(0, 1), _open(0, 1), _open(0, 2)]


@pytest.mark.asyncio
async def test_click_on_a_closed_vote_disables_the_buttons(press, store, message):
    store.closed = True

    click = await press()

    assert click.replies == [CLOSED]
    assert store.ballots == {}
    assert message.edits == [_disabled(0, 0)]


@pytest.mark.asyncio
async def test_click_on_a_vote_no_longer_stored(press, store, message):
    store.stored = False

    click = await press()

    assert click.replies == [CLOSED]
    assert message.edits == []


@pytest.mark.asyncio
async def test_click_during_a_database_error(press, store, message, monkeypatch, caplog):
    monkeypatch.setattr(
        "utils.event_vote.cast_ballot", AsyncMock(side_effect=RuntimeError("db down"))
    )

    click = await press()

    assert click.log == ["defer", "reply"]
    assert click.replies == [NOT_SAVED]
    assert "db down" in caplog.text


@pytest.mark.asyncio
async def test_failed_edit_is_logged_and_the_counted_vote_is_confirmed(
    press, store, message, caplog
):
    message.error = _http_error()

    click = await press()

    assert store.ballots == {ANN: CATAN}
    assert click.replies[0].startswith("You voted for **Catan**.")
    assert "Discord said no" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("closed", "reply"),
    [(False, "Your vote is saved. You can change it until the vote closes."), (True, CLOSED)],
)
async def test_vote_that_cannot_be_read_after_the_ballot(
    press, store, message, monkeypatch, caplog, closed, reply
):
    store.closed = closed
    monkeypatch.setattr(
        "utils.event_vote.load_vote", AsyncMock(side_effect=RuntimeError("db down"))
    )

    click = await press()

    assert store.ballots == ({} if closed else {ANN: CATAN})
    assert click.replies == [reply]
    assert "db down" in caplog.text


# Clicks and closing at the same time


@pytest.mark.asyncio
async def test_slow_first_edit_does_not_hide_the_second_ballot(press, store, message):
    gate = asyncio.Event()
    message.gates = [gate]
    clicks = [asyncio.create_task(press(CATAN, user_id)) for user_id in (ANN, BEN)]
    await _settle()

    gate.set()
    await asyncio.gather(*clicks)

    assert message.edits[-1] == _open(2, 0)


@pytest.mark.asyncio
async def test_click_waiting_while_the_vote_closes_does_not_reopen_it(bot, press, store, message):
    gate = asyncio.Event()
    message.gates = [gate]
    clicks = [asyncio.create_task(press(CATAN, user_id)) for user_id in (ANN, BEN)]
    await _settle()
    store.closed = True
    closing = asyncio.create_task(refresh_vote_message(bot, VOTE))
    await _settle()

    gate.set()
    await asyncio.gather(*clicks, closing)

    assert message.edits == [_open(1, 0), _disabled(2, 0), _disabled(2, 0)]


@pytest.mark.asyncio
async def test_reminder_edit_waits_for_a_click_and_shows_the_state_after_it(
    bot, press, store, message
):
    gate = asyncio.Event()
    message.gates = [gate]
    click = asyncio.create_task(press())
    await _settle()
    editing = asyncio.create_task(
        edit_reminder_message(bot, VOTE, CHANNEL, MESSAGE, discord.Embed(title="Game Night"))
    )
    await _settle()
    store.closed = True

    gate.set()
    await asyncio.gather(click, editing)

    assert message.edits == [_open(1, 0), _disabled(1, 0)]


# The winner


@pytest.mark.parametrize(
    ("votes", "expected"),
    [
        ([(CATAN, 1), (AZUL, 3)], AZUL),
        ([(CATAN, 2), (AZUL, 2)], CATAN),
        ([(AZUL, 2), (CATAN, 2)], AZUL),
        ([(7, 0), (AZUL, 1), (CATAN, 1)], AZUL),
        ([(CATAN, 1)], CATAN),
    ],
)
def test_winner_has_the_most_votes_and_was_offered_first_on_a_tie(votes, expected):
    games = [{"bggid": bggid, "name": "x", "votes": count} for bggid, count in votes]

    game = winner(Vote(VOTE, CHANNEL, MESSAGE, True, games))

    assert game is not None and game["bggid"] == expected


def test_vote_without_ballots_has_no_winner():
    games = [{"bggid": bggid, "name": "x", "votes": 0} for bggid in (CATAN, AZUL)]

    assert winner(Vote(VOTE, CHANNEL, MESSAGE, True, games)) is None


# Buttons


def test_long_name_keeps_its_count_within_discords_label_limit():
    vote = Vote(VOTE, CHANNEL, MESSAGE, False, [{"bggid": CATAN, "name": "x" * 200, "votes": 123}])

    async def _label():
        return vote_view(vote).children[0].item.label

    label = asyncio.run(_label())

    assert len(label) == 80
    assert label.endswith("x (123)")


# Redrawing without a click


@pytest.mark.asyncio
async def test_refresh_redraws_the_posted_message(bot, store, message):
    store.ballots = {ANN: AZUL}
    store.closed = True

    await refresh_vote_message(bot, VOTE)

    assert message.edits == [_disabled(0, 1)]


@pytest.mark.asyncio
async def test_refresh_that_cannot_read_the_vote_only_logs(bot, message, monkeypatch, caplog):
    monkeypatch.setattr(
        "utils.event_vote.load_vote", AsyncMock(side_effect=RuntimeError("db down"))
    )

    await refresh_vote_message(bot, VOTE)

    assert "db down" in caplog.text


# Storing


@pytest.mark.asyncio
async def test_load_vote_reads_one_row_per_game(mock_db_pool):
    mock_db_pool.cursor.fetchall.return_value = [
        (CHANNEL, MESSAGE, True, AZUL, "Azul", 2),
        (CHANNEL, MESSAGE, True, CATAN, "Catan", 0),
    ]

    assert await load_vote(mock_db_pool, VOTE) == Vote(
        VOTE,
        CHANNEL,
        MESSAGE,
        True,
        [
            {"bggid": AZUL, "name": "Azul", "votes": 2},
            {"bggid": CATAN, "name": "Catan", "votes": 0},
        ],
    )


@pytest.mark.asyncio
async def test_vote_without_rows_is_not_stored(mock_db_pool):
    mock_db_pool.cursor.fetchall.return_value = []

    assert await load_vote(mock_db_pool, VOTE) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("row", "expected"), [((VOTE,), True), (None, False)])
async def test_ballot_and_close_say_whether_the_vote_was_open(mock_db_pool, row, expected):
    mock_db_pool.cursor.fetchone.return_value = row

    assert await cast_ballot(mock_db_pool, VOTE, ANN, CATAN) is expected
    assert await close_vote(mock_db_pool, VOTE) is expected


# After a restart


@pytest_asyncio.fixture
async def real_bot(bot):
    """A real, never logged in, commands.Bot that has only loaded the cog."""
    from bot.cogs.Events import Events

    real = commands.Bot(command_prefix="!", intents=discord.Intents.default(), help_command=None)
    for name in ("config", "db_pool", "embed_color", "http_session", "logger", "redis_manager"):
        setattr(real, name, getattr(bot, name))
    await real._async_setup_hook()
    await real.add_cog(Events(real))
    yield real
    await real.close()


async def _payload_click(real_bot, message, bggid):
    """Send a click on an already posted vote through discord.py's own dispatch."""
    rows = vote_view(
        Vote(VOTE, CHANNEL, MESSAGE, False, [{"bggid": bggid, "name": "Azul", "votes": 0}])
    ).to_components()
    custom_id = f"eventvote:{VOTE}:{bggid}"
    click = _Click(real_bot, message, BEN)
    click.data = {"component_type": 2, "custom_id": custom_id}
    click.message = SimpleNamespace(
        id=MESSAGE,
        flags=discord.MessageFlags(),
        interaction_metadata=None,
        components=[_component_factory(row) for row in rows],
    )
    real_bot._connection._view_store.dispatch_view(2, custom_id, click)
    await _settle()
    return click


@pytest.mark.asyncio
async def test_click_on_an_old_message_reaches_the_vote_after_a_restart(real_bot, store, message):
    cast = AsyncMock(side_effect=store.cast_ballot)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("utils.event_vote.cast_ballot", cast)
        click = await _payload_click(real_bot, message, AZUL)

    cast.assert_awaited_once_with(real_bot.db_pool, VOTE, BEN, AZUL)
    assert click.replies[0].startswith("You voted for **Azul**.")


@pytest.mark.asyncio
async def test_unloaded_cog_no_longer_takes_clicks(real_bot, store, message):
    await real_bot.remove_cog("Events")

    click = await _payload_click(real_bot, message, AZUL)

    assert click.log == []


# Listeners


def _event(status="scheduled"):
    return SimpleNamespace(
        id=5,
        name="Game Night",
        status=discord.EventStatus[status],
        guild=SimpleNamespace(name="Guild", id=10),
    )


@pytest.fixture
def listeners(bot, store, message, monkeypatch):
    from bot.cogs.Events import Events

    async def _end_posts(_db_pool, event_id):
        assert event_id == 5
        store.closed = True
        return [VOTE]

    monkeypatch.setattr("bot.cogs.Events.end_posts", _end_posts)
    return Events(bot)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["canceled", "active", "completed"])
async def test_event_update_that_ends_the_event_closes_the_vote(listeners, store, message, status):
    await listeners.on_scheduled_event_update(_event(), _event(status))

    assert store.closed is True
    assert message.edits == [_disabled(0, 0)]


@pytest.mark.asyncio
async def test_event_delete_closes_the_vote(listeners, store, message):
    await listeners.on_scheduled_event_delete(_event())

    assert store.closed is True
    assert message.edits == [_disabled(0, 0)]


@pytest.mark.asyncio
async def test_changed_description_closes_nothing(listeners, store, message):
    await listeners.on_scheduled_event_update(_event(), _event())

    assert store.closed is False
    assert message.edits == []


@pytest.mark.asyncio
async def test_listener_with_a_database_error_still_logs_the_event(listeners, monkeypatch, caplog):
    monkeypatch.setattr("bot.cogs.Events.end_posts", AsyncMock(side_effect=RuntimeError("db down")))

    with caplog.at_level(logging.INFO):
        await listeners.on_scheduled_event_update(_event(), _event("canceled"))
        await listeners.on_scheduled_event_delete(_event())

    assert "Event updated" in caplog.text and "Event deleted" in caplog.text
    assert caplog.text.count("RuntimeError: db down") == 2
