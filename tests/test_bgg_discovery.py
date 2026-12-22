import logging
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import pytest
import pytest_asyncio
from discord.ext import commands
from utils.boardgames import API2_BASE_URL, BGG_CREDIT_FOOTER, fetch_hot_games, parse_hot_games
from utils.game_facts import FACT_COLUMNS
from utils.library import (
    OWNERS_BY_GAME_SQL,
    RESOLVE_GAME_SQL,
    SIMILAR_SQL,
    TRADES_SQL,
    find_similar,
    find_trades,
    owners_by_game,
    resolve_library_game,
)

LOGGER = logging.getLogger("tests.bgg_discovery")
HOT_URL = re.compile(rf"^{re.escape(API2_BASE_URL)}hot\?.*")
HTML = "<html><body>Just a moment...</body></html>"
LINKED = "u.bgguser IS NOT NULL AND u.isenabled = TRUE"


def _hot_xml(count):
    items = "".join(
        f'<item id="{100 + i}" rank="{i}"><thumbnail value="https://cf.geekdo-images.com/{i}.png"/>'
        f'<name value="Hot {i:02}"/><yearpublished value="2025"/></item>'
        for i in range(1, count + 1)
    )
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<items termsofuse="https://boardgamegeek.com/xmlapi/termsofuse">{items}</items>'
    )


def _facts_row(bggid, name):
    values = {"bggid": bggid, "name": name, "categories": [], "mechanics": []}
    return tuple(values.get(column) for column in FACT_COLUMNS)


@pytest.fixture
def send(monkeypatch):
    mock = AsyncMock()
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", mock)
    return mock


@pytest_asyncio.fixture
async def real_bot(bot):
    """A real, never logged in, commands.Bot carrying the cog."""
    from bot.cogs.BoardGames import BoardGames

    bot.config.services.bgg_api_token = "token"
    real = commands.Bot(command_prefix="!", intents=discord.Intents.default(), help_command=None)
    for name in ("config", "db_pool", "embed_color", "http_session", "logger", "redis_manager"):
        setattr(real, name, getattr(bot, name))
    real._connection.user = SimpleNamespace(id=999)
    cog = BoardGames(real)
    cog.daily_library_sync = MagicMock()
    await real.add_cog(cog)
    yield real
    await real.close()


@pytest.fixture
def run(real_bot):
    """Run a prefix command through the real bot; errors a command lets out fail the test."""

    async def _run(content):
        message = MagicMock(spec=discord.Message)
        message.content = content
        message.author.id = 4
        ctx = await real_bot.get_context(message)
        assert ctx.command is not None
        await ctx.command.invoke(ctx)

    return _run


@pytest.fixture
def rows(real_bot):
    """Set what each query answers, chosen by its SQL; an exception is raised instead."""
    from utils.game_facts import STORED_FACTS_SQL

    keys = {
        "trades": TRADES_SQL,
        "resolve": RESOLVE_GAME_SQL,
        "similar": SIMILAR_SQL,
        "owners": OWNERS_BY_GAME_SQL,
        "facts": STORED_FACTS_SQL,
    }
    cursor = real_bot.db_pool.cursor

    def _set(**answers):
        by_sql = {keys[key]: answer for key, answer in answers.items()}

        async def execute(sql, params=None):
            answer = by_sql[sql]
            if isinstance(answer, Exception):
                raise answer
            cursor.fetchall.return_value = answer

        cursor.execute.side_effect = execute

    return _set


def _text(send):
    """The one plain reply."""
    send.assert_awaited_once()
    assert "embed" not in send.await_args.kwargs
    return send.await_args.args[1]


def _embed(send):
    send.assert_awaited_once()
    embed = send.await_args.kwargs["embed"]
    assert embed.footer.text == BGG_CREDIT_FOOTER
    return embed


def _slash(real_bot, kind, command, options):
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
            "data": {"id": "5", "name": command, "type": 1, "options": options},
        },
        state=real_bot._connection,
    )
    interaction._cs_response = MagicMock(
        is_done=MagicMock(return_value=True), autocomplete=AsyncMock()
    )
    return interaction


# bgtrades


@pytest.mark.asyncio
async def test_find_trades_groups_wanting_members_by_offering_member(mock_db_pool):
    mock_db_pool.cursor.fetchall.return_value = [
        (13, "Catan", 1, "Ann", "Ben", 2),
        (13, "Catan", 1, "Ann", "Cal", 2),
        (13, "Catan", 4, "Dan", "Ben", 2),
        (20, "Dixit", 1, "Ann", "Ben", 2),
    ]

    assert await find_trades(mock_db_pool) == [
        {
            "name": "Catan",
            "bggid": 13,
            "total": 2,
            "trades": [("Ann", ["Ben", "Cal"]), ("Dan", ["Ben"])],
        },
        {"name": "Dixit", "bggid": 20, "total": 2, "trades": [("Ann", ["Ben"])]},
    ]
    mock_db_pool.cursor.execute.assert_awaited_once_with(TRADES_SQL, (25,))


@pytest.mark.asyncio
async def test_two_offering_members_with_one_name_stay_apart(mock_db_pool):
    mock_db_pool.cursor.fetchall.return_value = [
        (13, "Catan", 1, "Ann", "Ben", 1),
        (13, "Catan", 2, "Ann", "Ben", 1),
    ]

    (game,) = await find_trades(mock_db_pool)

    assert game["trades"] == [("Ann", ["Ben"]), ("Ann", ["Ben"])]


def test_trades_sql_matches_different_linked_members():
    """Someone who both offers and wants a game is no match for themselves."""
    sql = " ".join(TRADES_SQL.split())
    assert "w.bggid = o.bggid AND w.userid <> o.userid" in sql
    assert "WHERE o.offers AND w.wants" in sql
    assert "bg.fortrade AS offers" in sql
    assert "(bg.wishlist OR bg.want OR bg.wanttobuy) AS wants" in sql
    assert LINKED in sql


@pytest.mark.asyncio
async def test_bgtrades_names_everyone_who_wants_the_game_on_one_line(rows, run, send):
    rows(trades=[(13, "Catan", 1, "Ann", "Ben", 1), (13, "Catan", 1, "Ann", "Cal", 1)])

    await run("!bgtrades")

    embed = _embed(send)
    assert embed.description == "Catan: Ann → Ben, Cal"
    assert "showing" not in embed.title


@pytest.mark.asyncio
async def test_bgtrades_lists_only_the_valid_direction(rows, run, send):
    """Ann and Ben offer, Ben also wants: only Ann can trade, to Ben."""
    rows(trades=[(13, "Catan", 1, "Ann", "Ben", 1)])

    await run("!bgtrades")

    assert _embed(send).description == "Catan: Ann → Ben"


@pytest.mark.asyncio
async def test_bgtrades_reports_limit(rows, run, send):
    rows(trades=[(i, f"Game {i:02}", 1, "Ann", "Ben", 30) for i in range(25)])

    await run("!bgtrades")

    embed = _embed(send)
    assert "showing 25 of 30" in embed.title
    assert len(embed.description.split("\n")) == 25


@pytest.mark.asyncio
async def test_bgtrades_without_a_match(rows, run, send):
    rows(trades=[])
    await run("!bgtrades")
    assert "No linked member offers a game" in _text(send)


# bgsimilar


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "bggid"),
    [
        ("1846", 1846),
        (" 13 ", 13),
        ("Catan", None),
        ("7 Wonders", None),
        ("2147483647", 2147483647),
        ("2147483648", None),
        ("9" * 5000, None),
        ("²", None),
    ],
)
async def test_resolve_tries_digits_as_an_id_and_always_as_a_name(mock_db_pool, text, bggid):
    mock_db_pool.cursor.fetchall.return_value = [(17405, "A Game")]

    assert await resolve_library_game(mock_db_pool, text) == {"name": "A Game", "bggid": 17405}

    sql, params = mock_db_pool.cursor.execute.await_args.args
    name = text.strip()
    assert sql == RESOLVE_GAME_SQL
    assert params == {
        "bggid": bggid,
        "exact": name,
        "starts": f"{name}%",
        "contains": f"%{name}%",
    }


@pytest.mark.asyncio
async def test_resolve_matches_wildcards_literally(mock_db_pool):
    mock_db_pool.cursor.fetchall.return_value = []
    assert await resolve_library_game(mock_db_pool, "100%") is None
    params = mock_db_pool.cursor.execute.await_args.args[1]
    assert (params["exact"], params["contains"]) == ("100\\%", "%100\\%%")


@pytest.mark.asyncio
async def test_resolve_blank_text_is_no_game(mock_db_pool):
    assert await resolve_library_game(mock_db_pool, "  ") is None
    mock_db_pool.connection.assert_not_called()


def test_resolve_sql_prefers_the_id_then_the_exact_name():
    sql = " ".join(RESOLVE_GAME_SQL.split())
    assert f"bg.own = TRUE AND {LINKED}" in sql
    assert (
        "ORDER BY coalesce(bg.bggid = %(bggid)s::integer, FALSE) DESC, "
        "bool_or(bg.name ILIKE %(exact)s) DESC, bool_or(bg.name ILIKE %(starts)s) DESC"
    ) in sql


@pytest.mark.asyncio
async def test_find_similar_shape(mock_db_pool):
    mock_db_pool.cursor.fetchall.return_value = [
        (5, "Azul", ["Drafting", "Memory", "Memory"], "Ann", 3),
        (5, "Azul", ["Drafting", "Memory", "Memory"], "Ben", 3),
    ]

    assert await find_similar(mock_db_pool, 13) == [
        {
            "name": "Azul",
            "bggid": 5,
            "shared": ["Drafting", "Memory"],
            "owners": ["Ann", "Ben"],
            "unknown_facts": 3,
        }
    ]
    mock_db_pool.cursor.execute.assert_awaited_once_with(SIMILAR_SQL, {"bggid": 13, "limit": 10})


def test_similar_sql_keeps_unknown_games_apart_and_ranks_by_shared_then_rating():
    sql = " ".join(SIMILAR_SQL.split())
    assert f"bg.own = TRUE AND {LINKED} AND bg.bggid <> %(bggid)s::integer" in sql
    assert "NOT facts.isexpansion" in sql
    assert "LEFT JOIN bgg_games b ON b.bggid = g.bggid" in sql
    assert "b.bggid IS NULL AS unknown" in sql
    assert "FROM judged WHERE unknown) AS unknown_facts" in sql
    assert "ORDER BY cardinality(j.shared) DESC, j.rating DESC NULLS LAST" in sql
    assert "WHERE cardinality(j.shared) > 0" in sql


@pytest.mark.asyncio
async def test_bgsimilar_lists_shared_tags_owners_and_unknown_count(rows, run, send):
    rows(
        resolve=[(13, "Catan")],
        facts=[_facts_row(13, "Catan")],
        similar=[(5, "Azul", ["Drafting", "Dice"], "Ann", 3)],
    )

    await run("!bgsimilar settlers of cat")

    embed = _embed(send)
    assert "Games similar to Catan" in embed.title
    assert "**Azul** (ID 5): Ann\nShares Drafting, Dice" in embed.description
    assert "do not have their details: 3" in embed.description


@pytest.mark.asyncio
async def test_bgsimilar_says_nothing_about_details_when_all_are_known(rows, run, send):
    rows(
        resolve=[(13, "Catan")],
        facts=[_facts_row(13, "Catan")],
        similar=[(5, "Azul", ["Dice"], "Ann", 0)],
    )
    await run("!bgsimilar 13")
    assert "details" not in _embed(send).description


@pytest.mark.asyncio
async def test_bgsimilar_finds_a_title_made_of_digits(real_bot, rows, run, send):
    rows(
        resolve=[(17405, "1846")],
        facts=[_facts_row(17405, "1846")],
        similar=[(5, "Azul", ["Dice"], "Ann", 0)],
    )

    await run("!bgsimilar 1846")

    assert "Games similar to 1846" in _embed(send).title
    calls = [call.args for call in real_bot.db_pool.cursor.execute.await_args_list]
    assert calls[-1] == (SIMILAR_SQL, {"bggid": 17405, "limit": 10})


@pytest.mark.asyncio
async def test_bgsimilar_for_a_game_without_facts(rows, run, send):
    rows(resolve=[(13, "Catan")], facts=[])
    await run("!bgsimilar catan")
    assert "do not have the details of Catan yet" in _text(send)


@pytest.mark.asyncio
async def test_bgsimilar_for_a_game_not_in_the_library(rows, run, send):
    rows(resolve=[])

    await run("!bgsimilar @everyone " + "x" * 1980)

    assert "No game in the community library matches '@everyone" in _text(send)
    assert len(_text(send)) < 2000
    assert send.await_args.kwargs["allowed_mentions"].everyone is False


@pytest.mark.asyncio
async def test_bgsimilar_when_nothing_is_shared(rows, run, send):
    rows(resolve=[(13, "Catan")], facts=[_facts_row(13, "Catan")], similar=[])
    await run("!bgsimilar catan")
    text = _text(send)
    assert "shares a mechanic or category with Catan" in text
    assert "without stored details are not included" in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "failing"),
    [
        ("!bgtrades", {"trades": RuntimeError("db down")}),
        ("!bgsimilar catan", {"resolve": RuntimeError("db down")}),
        ("!bgsimilar catan", {"resolve": [(13, "Catan")], "facts": RuntimeError("db down")}),
        (
            "!bgsimilar catan",
            {
                "resolve": [(13, "Catan")],
                "facts": [_facts_row(13, "Catan")],
                "similar": RuntimeError("db down"),
            },
        ),
    ],
)
async def test_database_failure_is_reported_not_shown_as_no_result(
    rows, run, send, caplog, content, failing
):
    rows(**failing)
    with caplog.at_level(logging.ERROR):
        await run(content)
    assert "Failed to read the community library" in _text(send)
    assert "db down" in caplog.text


# bghot


def test_parse_hot_games_keeps_bggs_order():
    assert parse_hot_games(_hot_xml(2)) == [
        {"rank": 1, "bggid": 101, "name": "Hot 01"},
        {"rank": 2, "bggid": 102, "name": "Hot 02"},
    ]


@pytest.mark.parametrize(
    "body", [HTML, "<items><item", "", None, "<errors><error><message>x</message></error></errors>"]
)
def test_parse_hot_games_rejects_other_replies(body):
    assert parse_hot_games(body) is None


def test_parse_hot_games_skips_items_without_id_or_name():
    body = '<items><item rank="1"><name value="A"/></item><item id="2" rank="2"/></items>'
    assert parse_hot_games(body) == []


@pytest.mark.asyncio
async def test_fetch_hot_games_asks_for_board_games_with_the_token(mock_http_session):
    mock_http_session.mocked.get(HOT_URL, status=200, body=_hot_xml(1))

    games, status = await fetch_hot_games(mock_http_session.session, LOGGER, api_token="token")

    assert (len(games), status) == (1, 200)
    ((_, url), (request,)) = next(iter(mock_http_session.mocked.requests.items()))
    assert str(url) == f"{API2_BASE_URL}hot?type=boardgame"
    assert request.kwargs["headers"]["Authorization"] == "Bearer token"


@pytest.mark.asyncio
async def test_owners_by_game(mock_db_pool):
    mock_db_pool.cursor.fetchall.return_value = [(13, "Ann"), (13, "Ben"), (20, "Ann")]
    assert await owners_by_game(mock_db_pool, [13, 20, 30]) == {13: ["Ann", "Ben"], 20: ["Ann"]}
    mock_db_pool.cursor.execute.assert_awaited_once_with(OWNERS_BY_GAME_SQL, ([13, 20, 30],))
    assert f"bg.own = TRUE AND {LINKED}" in " ".join(OWNERS_BY_GAME_SQL.split())


@pytest.mark.asyncio
async def test_bghot_shows_50_games_on_two_pages_with_owners(
    real_bot, rows, run, send, mock_http_session
):
    mock_http_session.mocked.get(HOT_URL, status=200, body=_hot_xml(50))
    long_named = [
        (i, f"A Member With A Rather Long Display Name On This Server {i}") for i in range(102, 150)
    ]
    rows(owners=[(101, "Ann"), (101, "Ben"), *long_named, (150, "Cal")])

    await run("!bghot")

    first, second = (e.description.split("\n") for e in send.await_args.kwargs["view"].embeds)
    assert "Page 1 of 2" in _embed(send).title
    assert (len(first), len(second)) == (25, 25)
    assert first[0] == "**1.** Hot 01 (ID 101) - **owned by Ann, Ben**"
    assert first[1].startswith("**2.** Hot 02 (ID 102)")
    assert second[-1] == "**50.** Hot 50 (ID 150) - **owned by Cal**"
    assert real_bot.db_pool.cursor.execute.await_args.args[1] == (list(range(101, 151)),)


@pytest.mark.asyncio
async def test_bghot_marks_only_owned_games(rows, run, send, mock_http_session):
    mock_http_session.mocked.get(HOT_URL, status=200, body=_hot_xml(2))
    rows(owners=[(102, "Ann")])

    await run("!bghot")

    embed = _embed(send)
    assert embed.description == "**1.** Hot 01 (ID 101)\n**2.** Hot 02 (ID 102) - **owned by Ann**"
    assert "could not check" not in embed.title


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "hint"),
    [
        ({"status": 429}, "limiting requests"),
        ({"status": 401}, "token may be invalid"),
        ({"status": 500}, "Try again later"),
        ({"exception": aiohttp.ClientConnectionError("boom")}, "Try again later"),
        ({"exception": TimeoutError()}, "Try again later"),
        ({"status": 200, "body": HTML}, "Try again later"),
        ({"status": 200, "body": "<items/>"}, "Try again later"),
    ],
)
async def test_bghot_says_when_bgg_did_not_answer(
    real_bot, run, send, mock_http_session, reply, hint
):
    mock_http_session.mocked.get(HOT_URL, **reply)

    await run("!bghot")

    assert "BoardGameGeek did not answer" in _text(send)
    assert hint in _text(send)
    real_bot.db_pool.connection.assert_not_called()


@pytest.mark.asyncio
async def test_bghot_without_a_token_asks_nothing(real_bot, run, send, mock_http_session):
    real_bot.config.services.bgg_api_token = None

    await run("!bghot")

    assert "API token is not configured" in _text(send)
    assert not mock_http_session.mocked.requests


@pytest.mark.asyncio
async def test_bghot_with_a_failing_database_still_shows_the_list(
    rows, run, send, mock_http_session, caplog
):
    mock_http_session.mocked.get(HOT_URL, status=200, body=_hot_xml(2))
    rows(owners=RuntimeError("db down"))

    with caplog.at_level(logging.ERROR):
        await run("!bghot")

    embed = _embed(send)
    assert "could not check who owns them" in embed.title
    assert "Hot 01" in embed.description and "Hot 02" in embed.description
    assert "owned by" not in embed.description
    assert "db down" in caplog.text


# The slash side of the command tree


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "options", "expected"),
    [
        ("bgtrades", [], "Catan: Ann → Ben"),
        ("bgsimilar", [{"name": "game", "type": 3, "value": "13"}], "Shares Dice"),
        ("bghot", [], "Hot 01"),
    ],
)
async def test_commands_run_as_slash_commands(
    real_bot, rows, send, mock_http_session, command, options, expected
):
    mock_http_session.mocked.get(HOT_URL, status=200, body=_hot_xml(1))
    rows(
        trades=[(13, "Catan", 1, "Ann", "Ben", 1)],
        resolve=[(13, "Catan")],
        facts=[_facts_row(13, "Catan")],
        similar=[(5, "Azul", ["Dice"], "Ann", 0)],
        owners=[],
    )

    await real_bot.tree._call(
        _slash(real_bot, discord.InteractionType.application_command, command, options)
    )

    assert expected in _embed(send).description


@pytest.mark.asyncio
async def test_bgsimilar_suggests_library_games_and_submits_the_id(real_bot):
    real_bot.db_pool.cursor.fetchall.return_value = [(13, "Catan")]
    option = {"name": "game", "type": 3, "value": "cat", "focused": True}
    interaction = _slash(real_bot, discord.InteractionType.autocomplete, "bgsimilar", [option])
    interaction._cs_response.is_done.return_value = False

    await real_bot.tree._call(interaction)

    (choice,) = interaction.response.autocomplete.await_args.args[0]
    assert (choice.name, choice.value) == ("Catan", "13")
