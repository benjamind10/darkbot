import logging
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import pytest
import pytest_asyncio
from discord.ext import commands
from utils.boardgames import API2_BASE_URL, BGG_CREDIT_FOOTER, fetch_plays, parse_plays
from utils.library import LINKED_MEMBERS_SQL, PLAY_STATS_SQL, member_play_stats

LOGGER = logging.getLogger("tests.bgg_plays")
PLAYS_URL = re.compile(rf"^{re.escape(API2_BASE_URL)}plays\?.*")
HTML = "<html><body>Just a moment...</body></html>"
ERROR_XML = "<errors><error><message>Rate limit exceeded</message></error></errors>"
ANN_ID = 100000000000000004
BEN_ID = 100000000000000005
ANN = (ANN_ID, 7, "Ann", "AnnBgg")
BEN = (BEN_ID, 8, "Ben", "BenBgg")
PRIVATE_PLAY = """
<play id="1" date="2026-12-20" quantity="2" length="90" incomplete="0" nowinstats="0"
      location="Zoe's house">
  <item name="Catan" objecttype="thing" objectid="13">
    <subtypes><subtype value="boardgame"/></subtypes>
  </item>
  <comments>Yann cheated</comments>
  <players>
    <player username="zoe99" userid="5" name="Zoe" score="10" win="1"/>
    <player username="" userid="0" name="Yann" score="8" win="0"/>
  </players>
</play>
"""
PRIVATE_WORDS = ("Zoe", "zoe99", "Yann", "house", "cheated")


def _plays_xml(body, total):
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<plays username="AnnBgg" userid="1" total="{total}" page="1" '
        f'termsofuse="https://boardgamegeek.com/xmlapi/termsofuse">{body}</plays>'
    )


def _play(i, date="2026-12-01", quantity=1):
    return (
        f'<play id="{i}" date="{date}" quantity="{quantity}" length="0" location="">'
        f'<item name="Game {i:03}" objecttype="thing" objectid="{i}"/></play>'
    )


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
    """Run a prefix command as Ann, in a server that also has Ben."""

    async def _run(content, in_server=True):
        members = {}
        for member_id, name in ((ANN_ID, "Ann"), (BEN_ID, "Ben")):
            members[member_id] = MagicMock(spec=discord.Member, id=member_id, display_name=name)
        message = MagicMock(spec=discord.Message, content=content, mentions=[])
        message.author = members[ANN_ID]
        message.guild = None
        if in_server:
            message.guild = MagicMock(spec=discord.Guild)
            message.guild.get_member.side_effect = members.get
            message.guild.get_member_named.return_value = None
            message.guild.query_members = AsyncMock(return_value=[])
            message.guild._state._get_websocket.return_value.is_ratelimited.return_value = False
        ctx = await real_bot.get_context(message)
        assert ctx.command is not None
        await ctx.command.invoke(ctx)

    return _run


@pytest.fixture
def rows(real_bot):
    """Set what the two queries answer; an exception is raised instead."""
    cursor = real_bot.db_pool.cursor

    def _set(linked, stats=()):
        async def execute(sql, params=None):
            answer = {LINKED_MEMBERS_SQL: linked, PLAY_STATS_SQL: stats}[sql]
            if isinstance(answer, Exception):
                raise answer
            cursor.fetchall.return_value = answer

        cursor.execute.side_effect = execute

    return _set


def _params(real_bot, sql):
    calls = [call.args for call in real_bot.db_pool.cursor.execute.await_args_list]
    return [params for called, params in calls if called == sql]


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


# The stored play counts


@pytest.mark.asyncio
async def test_member_play_stats_splits_played_and_no_logged_plays(mock_db_pool):
    mock_db_pool.cursor.fetchall.return_value = [
        ("Catan", 9, 2),
        ("Azul", 1, 2),
        ("Dixit", 0, 30),
    ]

    assert await member_play_stats(mock_db_pool, 7) == {
        "most_played": [("Catan", 9), ("Azul", 1)],
        "unplayed": ["Dixit"],
        "unplayed_total": 30,
    }
    mock_db_pool.cursor.execute.assert_awaited_once_with(
        PLAY_STATS_SQL, {"user_id": 7, "limit": 10}
    )


@pytest.mark.asyncio
async def test_member_play_stats_without_games(mock_db_pool):
    mock_db_pool.cursor.fetchall.return_value = []
    assert await member_play_stats(mock_db_pool, 7) == {
        "most_played": [],
        "unplayed": [],
        "unplayed_total": 0,
    }


def test_play_stats_sql_leaves_out_unknown_counts_and_expansions():
    """A played game counts without being owned; a game with no plays must be owned."""
    sql = " ".join(PLAY_STATS_SQL.split())
    assert "bg.numplays IS NOT NULL" in sql
    assert "(bg.numplays > 0 OR bg.own = TRUE)" in sql
    assert (
        "NOT EXISTS ( SELECT 1 FROM boardgames e WHERE e.bggid = bg.bggid AND e.isexpansion )"
        in sql
    )
    assert "WHERE pos <= %(limit)s" in sql


# bgstats


@pytest.mark.asyncio
async def test_bgstats_shows_both_lists_and_the_full_count(
    real_bot, rows, run, send, mock_http_session
):
    played = [(f"Played {i}", 50 - i, 12) for i in range(10)]
    unplayed = [(f"Shelf {i}", 0, 30) for i in range(10)]
    rows([ANN], [*played, *unplayed])

    await run("!bgstats")

    embed = _embed(send)
    assert "Ann" in embed.title
    lines = embed.description.split("\n")
    assert lines.index("**Most played**") == 0
    assert lines[1] == "Played 0: 50 plays"
    assert "Owned with no logged plays" in lines[11]
    assert "showing 10 of 30" in lines[11]
    assert lines[12:] == [f"Shelf {i}" for i in range(10)]
    assert "unplayed" not in f"{embed.title}{embed.description}".lower()
    assert _params(real_bot, LINKED_MEMBERS_SQL) == [([ANN_ID],)]
    assert _params(real_bot, PLAY_STATS_SQL) == [{"user_id": 7, "limit": 10}]
    assert not mock_http_session.mocked.requests


@pytest.mark.asyncio
async def test_bgstats_with_only_one_kind_of_game(rows, run, send):
    rows([ANN], [("Catan", 1, 1)])

    await run("!bgstats")

    assert _embed(send).description == "**Most played**\nCatan: 1 play"


@pytest.mark.asyncio
async def test_bgstats_for_a_member_with_no_games(rows, run, send):
    rows([ANN], [])
    await run("!bgstats")
    assert "no stored games with a known play count for Ann" in _text(send)


@pytest.mark.asyncio
async def test_bgstats_database_failure_is_not_shown_as_no_games(rows, run, send):
    rows([ANN], RuntimeError("db down"))
    await run("!bgstats")
    assert "Failed to read the community library" in _text(send)


# The plays parser and request


def test_parse_plays_keeps_only_the_game_date_and_quantity():
    assert parse_plays(_plays_xml(PRIVATE_PLAY, 1)) == (
        [{"date": "2026-12-20", "quantity": 2, "bggid": 13, "name": "Catan"}],
        1,
    )


@pytest.mark.parametrize("date", ["0000-00-00", "", "2026-00-00"])
def test_parse_plays_without_a_real_date(date):
    plays, _ = parse_plays(_plays_xml(_play(1, date=date), 1))
    assert plays[0]["date"] is None


def test_parse_plays_with_no_plays():
    assert parse_plays(_plays_xml("", 0)) == ([], 0)


@pytest.mark.parametrize(
    "body",
    [
        HTML,
        ERROR_XML,
        "<div class='messagebox error'>Invalid object or user</div>",
        "<plays><play",
        "<plays/>",
        "",
        None,
    ],
)
def test_parse_plays_rejects_other_replies(body):
    assert parse_plays(body) is None


@pytest.mark.asyncio
async def test_fetch_plays_asks_for_the_member_with_the_token(mock_http_session):
    mock_http_session.mocked.get(PLAYS_URL, status=200, body=_plays_xml(_play(1), 1))

    result, status = await fetch_plays(
        mock_http_session.session, "AnnBgg", LOGGER, api_token="token"
    )

    assert (result[1], status) == (1, 200)
    ((_, url), (request,)) = next(iter(mock_http_session.mocked.requests.items()))
    assert str(url) == f"{API2_BASE_URL}plays?username=AnnBgg"
    assert request.kwargs["headers"]["Authorization"] == "Bearer token"


@pytest.mark.asyncio
async def test_a_broken_reply_does_not_put_other_peoples_names_in_the_log(
    mock_http_session, caplog
):
    mock_http_session.mocked.get(PLAYS_URL, status=200, body=PRIVATE_PLAY)

    with caplog.at_level(logging.DEBUG):
        assert await fetch_plays(mock_http_session.session, "AnnBgg", LOGGER) == (None, 200)

    assert "no plays list for AnnBgg" in caplog.text
    assert not any(word in caplog.text for word in PRIVATE_WORDS)


# bgplays


@pytest.mark.asyncio
async def test_bgplays_shows_the_newest_25_and_the_total(
    real_bot, rows, run, send, mock_http_session
):
    body = "".join(_play(i) for i in range(1, 101))
    mock_http_session.mocked.get(PLAYS_URL, status=200, body=_plays_xml(body, 250))
    rows([ANN])

    await run("!bgplays")

    embed = _embed(send)
    assert "Ann" in embed.title
    assert "showing 25 of 250" in embed.title
    lines = embed.description.split("\n")
    assert len(lines) == 25
    assert lines[0] == "2026-12-01: **Game 001** (ID 1)"
    assert lines[-1] == "2026-12-01: **Game 025** (ID 25)"
    assert len(mock_http_session.mocked.requests) == 1
    executed = [call.args[0] for call in real_bot.db_pool.cursor.execute.await_args_list]
    assert executed == [LINKED_MEMBERS_SQL]


@pytest.mark.asyncio
async def test_bgplays_states_the_total_when_everything_is_shown(
    rows, run, send, mock_http_session
):
    body = _play(1, quantity=3) + _play(2, date="0000-00-00")
    mock_http_session.mocked.get(PLAYS_URL, status=200, body=_plays_xml(body, 2))
    rows([ANN])

    await run("!bgplays")

    embed = _embed(send)
    assert "showing 2 of 2" in embed.title
    assert embed.description == (
        "2026-12-01: **Game 001** (ID 1), 3 times\nDate unknown: **Game 002** (ID 2)"
    )


@pytest.mark.asyncio
async def test_bgplays_reply_has_no_location_comment_or_player(rows, run, send, mock_http_session):
    mock_http_session.mocked.get(PLAYS_URL, status=200, body=_plays_xml(PRIVATE_PLAY, 1))
    rows([ANN])

    await run("!bgplays")

    shown = str(_embed(send).to_dict())
    assert "Catan" in shown
    assert not any(word in shown for word in PRIVATE_WORDS)


@pytest.mark.asyncio
async def test_bgplays_with_no_logged_plays(rows, run, send, mock_http_session):
    mock_http_session.mocked.get(PLAYS_URL, status=200, body=_plays_xml("", 0))
    rows([ANN])
    await run("!bgplays")
    assert _text(send) == "Ann has no logged plays on BGG."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "hint"),
    [
        ({"status": 429}, "limiting requests"),
        ({"status": 401}, "token may be invalid"),
        ({"status": 500}, "Try again later"),
        ({"exception": aiohttp.ClientConnectionError("boom")}, "Try again later"),
        ({"exception": TimeoutError()}, "Try again later"),
        ({"status": 200, "body": ERROR_XML}, "Try again later"),
        ({"status": 200, "body": HTML}, "Try again later"),
        ({"status": 200, "body": _plays_xml("<play id='1'/>", 1)}, "Try again later"),
    ],
)
async def test_bgplays_says_when_bgg_did_not_answer(
    rows, run, send, mock_http_session, reply, hint
):
    mock_http_session.mocked.get(PLAYS_URL, **reply)
    rows([ANN])

    await run("!bgplays")

    assert "BoardGameGeek did not answer" in _text(send)
    assert hint in _text(send)
    assert "no logged plays" not in _text(send)


@pytest.mark.asyncio
async def test_bgplays_without_a_token_asks_nothing(real_bot, run, send, mock_http_session):
    real_bot.config.services.bgg_api_token = None

    await run("!bgplays")

    assert "API token is not configured" in _text(send)
    assert not mock_http_session.mocked.requests


# Both commands


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["bgstats", "bgplays"])
async def test_unlinked_member_is_told_so(rows, run, send, mock_http_session, command):
    rows([])

    await run(f"!{command}")

    assert "Ann has no BGG account linked" in _text(send)
    assert send.await_args.kwargs["allowed_mentions"].everyone is False
    assert not mock_http_session.mocked.requests


@pytest.mark.asyncio
async def test_bgstats_for_another_member(real_bot, rows, run, send):
    rows([BEN], [("Catan", 3, 1)])

    await run(f"!bgstats <@{BEN_ID}>")

    assert "Ben" in _embed(send).title
    assert _params(real_bot, LINKED_MEMBERS_SQL) == [([BEN_ID],)]
    assert _params(real_bot, PLAY_STATS_SQL) == [{"user_id": 8, "limit": 10}]


@pytest.mark.asyncio
async def test_bgplays_for_another_member(real_bot, rows, run, send, mock_http_session):
    mock_http_session.mocked.get(PLAYS_URL, status=200, body=_plays_xml(_play(1), 1))
    rows([BEN])

    await run(f"!bgplays <@{BEN_ID}>")

    assert "Ben" in _embed(send).title
    ((_, url),) = mock_http_session.mocked.requests
    assert url.query["username"] == "BenBgg"


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["bgstats", "bgplays"])
async def test_an_unknown_name_does_not_show_the_callers_own_plays(run, send, command):
    with pytest.raises(commands.TooManyArguments):
        await run(f"!{command} Nobody")
    send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["bgstats", "bgplays"])
async def test_member_lookup_failure_is_not_shown_as_unlinked(
    rows, run, send, mock_http_session, command
):
    rows(RuntimeError("db down"))

    await run(f"!{command}")

    assert "Failed to read the community library" in _text(send)
    assert not mock_http_session.mocked.requests


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["bgstats", "bgplays"])
async def test_refused_in_a_direct_message(real_bot, run, send, mock_http_session, command):
    with pytest.raises(commands.NoPrivateMessage):
        await run(f"!{command}", in_server=False)

    assert real_bot.tree.get_command(command).guild_only
    send.assert_not_awaited()
    assert not mock_http_session.mocked.requests
