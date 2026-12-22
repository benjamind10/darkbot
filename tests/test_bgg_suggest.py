import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
import pytest_asyncio
from discord.ext import commands
from utils.library import SUGGEST_GAMES_SQL, find_owners, suggest_games

LONG_NAME = "The " + "Very " * 27 + "End"


def _rows(count):
    return [(i, f"Game {i:02}") for i in range(1, count + 1)]


@pytest.fixture
def cog(bot):
    from bot.cogs.BoardGames import BoardGames

    return BoardGames(bot)


# suggest_games


@pytest.mark.asyncio
async def test_suggest_games_returns_names_and_ids(mock_db_pool):
    mock_db_pool.cursor.fetchall.return_value = [(13, "Catan")]

    result = await suggest_games(mock_db_pool, "cat")

    assert result == [{"name": "Catan", "bggid": 13}]
    sql, params = mock_db_pool.cursor.execute.await_args.args
    assert sql == SUGGEST_GAMES_SQL
    assert params == {"starts": "cat%", "contains": "%cat%", "limit": 25}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "literal"), [("100%", "100\\%"), ("a_b", "a\\_b"), ("c\\d", "c\\\\d")]
)
async def test_suggest_games_matches_wildcards_literally(mock_db_pool, text, literal):
    mock_db_pool.cursor.fetchall.return_value = []

    await suggest_games(mock_db_pool, text)

    params = mock_db_pool.cursor.execute.await_args.args[1]
    assert (params["starts"], params["contains"]) == (f"{literal}%", f"%{literal}%")


def test_suggest_sql_covers_linked_owners_and_orders_prefix_then_most_owned():
    sql = " ".join(SUGGEST_GAMES_SQL.split())
    assert "bg.own = TRUE AND u.bgguser IS NOT NULL AND u.isenabled = TRUE" in sql
    assert "ORDER BY bool_or(bg.name ILIKE %(starts)s) DESC, count(*) DESC" in sql


# Callbacks


async def _suggest(cog, callback, current="", guild=None):
    return await getattr(cog, callback)(SimpleNamespace(guild=guild), current)


@pytest.mark.asyncio
async def test_bgowners_suggests_names(bot, cog):
    bot.db_pool.cursor.fetchall.return_value = [(13, "Catan"), (14, "Catan"), (15, "Azul")]

    choices = await _suggest(cog, "suggest_owned_names", "a")

    assert [(c.name, c.value) for c in choices] == [("Catan", "Catan"), ("Azul", "Azul")]


@pytest.mark.asyncio
async def test_bginfo_suggests_names_and_submits_the_id(bot, cog):
    bot.db_pool.cursor.fetchall.return_value = [(13, "Catan")]

    choices = await _suggest(cog, "suggest_game_ids", "cat")

    assert [(c.name, c.value) for c in choices] == [("Catan", "13")]


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", ["suggest_owned_names", "suggest_game_ids"])
async def test_game_suggestions_stop_at_25(bot, cog, callback):
    async def _fetchall():
        limit = bot.db_pool.cursor.execute.await_args.args[1]["limit"]
        return _rows(30)[:limit]

    bot.db_pool.cursor.fetchall.side_effect = _fetchall

    assert len(await _suggest(cog, callback, "game")) == 25


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", ["suggest_owned_names", "suggest_game_ids"])
async def test_long_names_are_cut_to_100_characters(bot, cog, callback):
    bot.db_pool.cursor.fetchall.return_value = [(13, LONG_NAME)]

    (choice,) = await _suggest(cog, callback)

    assert 90 < len(choice.name) <= 100
    assert len(choice.value) <= 100


@pytest.mark.asyncio
async def test_cut_name_still_finds_the_game(bot, cog):
    """bgowners looks for the submitted text anywhere in the stored name."""
    bot.db_pool.cursor.fetchall.return_value = [(13, LONG_NAME)]
    (choice,) = await _suggest(cog, "suggest_owned_names")
    bot.db_pool.cursor.fetchall.return_value = []

    await find_owners(bot.db_pool, choice.value)

    pattern = bot.db_pool.cursor.execute.await_args.args[1][0]
    assert len(LONG_NAME) > 140
    assert pattern == f"%{choice.value}%"
    assert choice.value in LONG_NAME
    assert choice.value == choice.value.strip()


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", ["suggest_owned_names", "suggest_game_ids"])
async def test_database_error_suggests_nothing_and_warns(bot, cog, callback, caplog):
    bot.db_pool.cursor.execute.side_effect = RuntimeError("db down")

    with caplog.at_level(logging.WARNING):
        assert await _suggest(cog, callback, "cat") == []

    assert "db down" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", ["suggest_owned_names", "suggest_game_ids"])
async def test_slow_query_suggests_nothing_and_warns(bot, cog, callback, monkeypatch, caplog):
    """The query here is also slow to give up, as psycopg is when the server hangs."""
    release = asyncio.Event()

    async def _hang(*_args):
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()
            raise

    bot.db_pool.cursor.execute.side_effect = _hang
    assert cog.SUGGEST_TIMEOUT == 2.0
    monkeypatch.setattr(cog, "SUGGEST_TIMEOUT", 0.01)

    with caplog.at_level(logging.WARNING):
        async with asyncio.timeout(1):
            assert await _suggest(cog, callback, "cat") == []

    release.set()
    assert "no answer" in caplog.text


def _event(event_id, name, status=discord.EventStatus.scheduled, day=1):
    return SimpleNamespace(
        id=event_id,
        name=name,
        status=status,
        start_time=discord.utils.utcnow().replace(year=2030, month=1, day=day),
    )


@pytest.mark.asyncio
async def test_eventgames_suggests_open_events_soonest_first(cog):
    guild = SimpleNamespace(
        scheduled_events=[
            _event(1, "Later Night", day=9),
            _event(2, "Live Night", discord.EventStatus.active, day=2),
            _event(3, "Ended Night", discord.EventStatus.completed),
            _event(4, "Cancelled Night", discord.EventStatus.cancelled),
            _event(5, "Picnic", day=3),
        ]
    )

    everything = await _suggest(cog, "suggest_events", "", guild)
    nights = await _suggest(cog, "suggest_events", "NIGHT", guild)

    assert [(c.name, c.value) for c in everything] == [
        ("Live Night", "2"),
        ("Picnic", "5"),
        ("Later Night", "1"),
    ]
    assert [c.value for c in nights] == ["2", "1"]


@pytest.mark.asyncio
async def test_event_suggestions_keep_discords_limits(cog):
    guild = SimpleNamespace(scheduled_events=[_event(i, "N" * 140) for i in range(1, 31)])

    choices = await _suggest(cog, "suggest_events", "n", guild)

    assert len(choices) == 25
    assert {len(c.name) for c in choices} == {100}


@pytest.mark.asyncio
async def test_event_suggestions_are_empty_in_direct_messages(cog):
    assert await _suggest(cog, "suggest_events", "night", None) == []


# The real command tree


@pytest_asyncio.fixture
async def real_bot(bot, monkeypatch):
    """A real, never logged in, commands.Bot carrying the cog."""
    from bot.cogs.BoardGames import BoardGames

    real = commands.Bot(command_prefix="!", intents=discord.Intents.default(), help_command=None)
    for name in ("config", "db_pool", "embed_color", "http_session", "logger", "redis_manager"):
        setattr(real, name, getattr(bot, name))
    real._connection.user = SimpleNamespace(id=999)
    await real.add_cog(BoardGames(real))
    yield real
    await real.close()


@pytest.fixture
def send(monkeypatch):
    mock = AsyncMock()
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", mock)
    return mock


def _interaction(real_bot, kind, command, option, value):
    interaction = discord.Interaction(
        data={
            "id": "1",
            "application_id": "2",
            "token": "token",
            "version": 1,
            "type": kind.value,
            "channel": {"id": "3", "type": 1, "recipients": []},
            "user": {"id": "4", "username": "ann", "discriminator": "0", "avatar": None},
            "attachment_size_limit": 0,
            "data": {
                "id": "5",
                "name": command,
                "type": 1,
                "options": [
                    {
                        "name": option,
                        "type": 3,
                        "value": value,
                        "focused": kind is discord.InteractionType.autocomplete,
                    }
                ],
            },
        },
        state=real_bot._connection,
    )
    interaction._cs_response = MagicMock(
        is_done=MagicMock(return_value=True), autocomplete=AsyncMock()
    )
    return interaction


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "option"),
    [("bgowners", "game"), ("bginfo", "game_id"), ("eventgames", "event_id")],
)
async def test_command_tree_reports_autocomplete(real_bot, command, option):
    payload = real_bot.tree.get_command(command).to_dict(real_bot.tree)

    options = {o["name"]: o for o in payload["options"]}
    assert options[option]["autocomplete"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "option", "value"),
    [("bgowners", "game", "Catan"), ("bginfo", "game_id", "13")],
)
async def test_typing_in_a_slash_option_reaches_the_library(real_bot, command, option, value):
    real_bot.db_pool.cursor.fetchall.return_value = [(13, "Catan")]
    interaction = _interaction(
        real_bot, discord.InteractionType.autocomplete, command, option, "cat"
    )
    interaction._cs_response.is_done.return_value = False

    await real_bot.tree._call(interaction)

    (choice,) = interaction.response.autocomplete.await_args.args[0]
    assert (choice.name, choice.value) == ("Catan", value)


@pytest.mark.asyncio
async def test_typed_text_still_runs_the_slash_command(real_bot, send):
    real_bot.db_pool.cursor.fetchall.return_value = [(13, "Catan", "Alice", 1)]
    interaction = _interaction(
        real_bot, discord.InteractionType.application_command, "bgowners", "game", "cat"
    )

    await real_bot.tree._call(interaction)

    assert real_bot.db_pool.cursor.execute.await_args.args[1] == ("%cat%", 25)
    assert "Alice" in send.await_args.kwargs["embed"].description


@pytest.mark.asyncio
async def test_typed_text_still_runs_the_prefix_command(real_bot, send):
    real_bot.db_pool.cursor.fetchall.return_value = [(13, "Catan", "Alice", 1)]
    message = MagicMock(spec=discord.Message)
    message.content = "!bgowners settlers of cat"
    message.author.id = 4

    await real_bot.invoke(await real_bot.get_context(message))

    assert real_bot.db_pool.cursor.execute.await_args.args[1] == ("%settlers of cat%", 25)
    assert "Alice" in send.await_args.kwargs["embed"].description
