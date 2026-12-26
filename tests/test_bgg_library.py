import logging
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord.ext import commands
from utils.boardgames import BGG_CREDIT_FOOTER
from utils.library import (
    EVENT_GAMES_SQL,
    GAME_OWNERS_SQL,
    LINKED_MEMBERS_SQL,
    OWNERS_SQL,
    PLAYABLE_SQL,
    SUGGEST_TAGS_SQL,
    PickFilters,
    find_event_games,
    find_owners,
    find_playable,
    game_owners,
    linked_members,
    suggest_tags,
)

LOGGER = logging.getLogger("tests.bgg_library")
CHATGPT_COG = Path(__file__).resolve().parent.parent / "bot" / "cogs" / "Chatgpt.py"


NO_FILTERS = {"max_weight": None, "best": False, "category": None, "mechanic": None}
ALL_FILTERS = PickFilters(max_weight=2.5, best=True, category="100%", mechanic="dice")
ALL_FILTER_PARAMS = {
    "max_weight": 2.5,
    "best": True,
    "category": "%100\\%%",
    "mechanic": "%dice%",
}


def _executed(pool):
    return [call.args for call in pool.cursor.execute.await_args_list]


def _cog(bot):
    from bot.cogs.BoardGames import BoardGames

    return BoardGames(bot)


@pytest.fixture
def send(monkeypatch):
    mock = AsyncMock()
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", mock)
    return mock


def _ctx(guild=None):
    return SimpleNamespace(
        interaction=None,
        author=SimpleNamespace(id=1, display_name="Caller"),
        guild=guild,
        command="library",
    )


def _sent_text(send):
    parts = []
    for call in send.await_args_list:
        if len(call.args) > 1:
            parts.append(call.args[1])
        embed = call.kwargs.get("embed")
        if embed is not None:
            parts.append(embed.title or "")
            parts.append(embed.description or "")
    return "\n".join(parts)


def _embeds(send):
    return [c.kwargs["embed"] for c in send.await_args_list if "embed" in c.kwargs]


# find_owners


@pytest.mark.asyncio
async def test_find_owners_groups_owners_of_one_bggid(mock_db_pool):
    mock_db_pool.cursor.fetchall.return_value = [
        (13, "Catan", "Alice", 1),
        (13, "Catan", "Bob", 1),
    ]
    result = await find_owners(mock_db_pool, "catan")
    assert result == [{"name": "Catan", "bggid": 13, "owners": ["Alice", "Bob"], "total": 1}]
    assert _executed(mock_db_pool) == [(OWNERS_SQL, ("%catan%", 25))]


def test_owners_sql_only_counts_owned_games_of_linked_enabled_members():
    sql = " ".join(OWNERS_SQL.split())
    assert "bg.own = TRUE" in sql
    assert "u.bgguser IS NOT NULL" in sql
    assert "u.isenabled = TRUE" in sql
    assert "GROUP BY bggid" in sql
    assert "ILIKE %s" in sql


@pytest.mark.asyncio
async def test_game_owners_tells_the_given_users_from_the_others(mock_db_pool):
    mock_db_pool.cursor.fetchall.return_value = [
        ("Ana", True, True),
        ("Ben", False, True),
        ("Cy", True, True),
        ("dee_bgg", False, False),
    ]

    owners = await game_owners(mock_db_pool, 13, [1, 3])

    assert owners == (["Ana", "Cy"], ["Ben"], ["dee_bgg"])
    assert _executed(mock_db_pool) == [(GAME_OWNERS_SQL, ([1, 3], 13))]


def test_game_owners_sql_only_counts_owned_games_of_linked_enabled_members():
    sql = " ".join(GAME_OWNERS_SQL.split())
    assert "bg.own = TRUE AND u.bgguser IS NOT NULL AND u.isenabled = TRUE" in sql


def test_game_owners_sql_names_an_owner_without_a_name_by_their_bgg_name():
    assert "SELECT coalesce(u.name, u.bgguser)," in GAME_OWNERS_SQL


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "pattern"),
    [("100%", "%100\\%%"), ("a_b", "%a\\_b%"), ("c\\d", "%c\\\\d%")],
)
async def test_find_owners_escapes_like_wildcards(mock_db_pool, query, pattern):
    mock_db_pool.cursor.fetchall.return_value = []
    await find_owners(mock_db_pool, query)
    assert _executed(mock_db_pool)[0][1][0] == pattern


@pytest.mark.asyncio
async def test_bgowners_no_match(bot, send):
    cog = _cog(bot)
    bot.db_pool.cursor.fetchall.return_value = []
    await cog.bg_owners.callback(cog, _ctx(), game="Nonexistent")
    assert "Nobody in the community owns" in send.await_args.args[1]


@pytest.mark.asyncio
async def test_bgowners_lists_owners_with_credit(bot, send):
    cog = _cog(bot)
    bot.db_pool.cursor.fetchall.return_value = [
        (13, "Catan", "Alice", 1),
        (13, "Catan", "Bob", 1),
    ]
    await cog.bg_owners.callback(cog, _ctx(), game="catan")
    embeds = _embeds(send)
    assert embeds and all(e.footer.text == BGG_CREDIT_FOOTER for e in embeds)
    assert "Catan" in embeds[0].description
    assert "Alice, Bob" in embeds[0].description


@pytest.mark.asyncio
async def test_bgowners_reports_limit(bot, send):
    cog = _cog(bot)
    bot.db_pool.cursor.fetchall.return_value = [(i, f"Game {i:02}", "Alice", 30) for i in range(25)]
    await cog.bg_owners.callback(cog, _ctx(), game="game")
    assert _executed(bot.db_pool)[0][1][1] == 25
    assert "showing 25 of 30" in _sent_text(send)


# find_playable


@pytest.mark.asyncio
async def test_find_playable_params_and_shape(mock_db_pool):
    mock_db_pool.cursor.fetchall.return_value = [
        (5, "Azul", 2, 4, 45, "Alice", 1, 0, 0),
        (5, "Azul", 2, 4, 45, "Bob", 1, 0, 0),
    ]
    result = await find_playable(mock_db_pool, 4)
    assert result == [
        {
            "name": "Azul",
            "bggid": 5,
            "minplayers": 2,
            "maxplayers": 4,
            "maxplaytime": 45,
            "owners": ["Alice", "Bob"],
            "total": 1,
            "unknown_playtime": 0,
            "unknown_facts": 0,
        }
    ]
    assert _executed(mock_db_pool) == [
        (PLAYABLE_SQL, {"players": 4, "max_minutes": None, "limit": 25, **NO_FILTERS})
    ]


@pytest.mark.asyncio
async def test_find_playable_passes_minutes(mock_db_pool):
    mock_db_pool.cursor.fetchall.return_value = []
    await find_playable(mock_db_pool, 4, 60, limit=10)
    assert _executed(mock_db_pool) == [
        (PLAYABLE_SQL, {"players": 4, "max_minutes": 60, "limit": 10, **NO_FILTERS})
    ]


@pytest.mark.asyncio
async def test_find_playable_passes_filters_and_reports_both_unknown_counts(mock_db_pool):
    mock_db_pool.cursor.fetchall.return_value = [(5, "Azul", 2, 4, 45, "Alice", 1, 2, 3)]
    (game,) = await find_playable(mock_db_pool, 4, 60, filters=ALL_FILTERS)
    assert (game["unknown_playtime"], game["unknown_facts"]) == (2, 3)
    assert _executed(mock_db_pool) == [
        (PLAYABLE_SQL, {"players": 4, "max_minutes": 60, "limit": 25, **ALL_FILTER_PARAMS})
    ]


@pytest.mark.parametrize(
    ("sql", "count"), [(PLAYABLE_SQL, "players"), (EVENT_GAMES_SQL, "head_count")]
)
def test_filters_keep_games_without_a_facts_row_unknown(sql, count):
    """NULL must reach the final test: only then is a game counted instead of dropped."""
    sql = " ".join(sql.split())
    assert "LEFT JOIN bgg_games b ON b.bggid = g.bggid" in sql
    assert "%(max_weight)s::float8 IS NULL OR b.weight <= %(max_weight)s::float8" in sql
    assert (
        "%(category)s::text IS NULL OR CASE WHEN b.categories IS NOT NULL THEN EXISTS ( "
        "SELECT 1 FROM unnest(b.categories) tag WHERE tag ILIKE %(category)s::text ) END"
    ) in sql
    assert (
        "%(mechanic)s::text IS NULL OR CASE WHEN b.mechanics IS NOT NULL THEN EXISTS ( "
        "SELECT 1 FROM unnest(b.mechanics) tag WHERE tag ILIKE %(mechanic)s::text ) END"
    ) in sql
    assert (
        "NOT %(best)s::boolean OR CASE WHEN b.bestplayers LIKE '%%+' "
        f"THEN rtrim(b.bestplayers, '+')::integer < %({count})s::integer "
        f"ELSE b.bestplayers = %({count})s::text END"
    ) in sql
    assert "fits_facts IS NULL" in sql


def test_unknown_playtime_and_unknown_facts_never_count_the_same_game():
    sql = " ".join(PLAYABLE_SQL.split())
    assert "WHERE fits_time IS NULL AND fits_facts IS NOT FALSE) AS unknown_playtime" in sql
    assert "WHERE fits_time AND fits_facts IS NULL) AS unknown_facts" in sql


def test_playable_sql_filters_player_range_and_playtime():
    sql = " ".join(PLAYABLE_SQL.split())
    assert "bg.own = TRUE" in sql
    assert "u.bgguser IS NOT NULL" in sql
    assert "u.isenabled = TRUE" in sql
    assert "bg.maxplayers > 0" in sql
    assert "bg.minplayers <= %(players)s::integer" in sql
    assert "bg.maxplayers >= %(players)s::integer" in sql
    assert "g.maxplaytime <= %(max_minutes)s::integer" in sql
    assert "NULLIF(bg.maxplaytime, 0)" in sql


@pytest.mark.asyncio
async def test_bgplayable_notes_excluded_unknown_playtime(bot, send):
    cog = _cog(bot)
    bot.db_pool.cursor.fetchall.return_value = [(5, "Azul", 2, 4, 45, "Alice", 1, 2, 0)]
    await cog.bg_playable.callback(cog, _ctx(), 4, 60)
    text = _sent_text(send)
    assert "Azul" in text
    assert "2 games with no known play time" in text
    assert all(e.footer.text == BGG_CREDIT_FOOTER for e in _embeds(send))


@pytest.mark.asyncio
async def test_bgplayable_nothing_fits(bot, send):
    cog = _cog(bot)
    bot.db_pool.cursor.fetchall.return_value = []
    await cog.bg_playable.callback(cog, _ctx(), 4, 60)
    text = send.await_args.args[1]
    assert "No game in the community library fits 4 players within 60 minutes" in text
    assert "no known play time" in text


@pytest.mark.asyncio
async def test_bgplayable_reports_limit(bot, send):
    cog = _cog(bot)
    bot.db_pool.cursor.fetchall.return_value = [
        (i, f"Game {i:02}", 1, 4, 30, "Alice", 30, 0, 0) for i in range(25)
    ]
    await cog.bg_playable.callback(cog, _ctx(), 4, None)
    assert "showing 25 of 30" in _sent_text(send)


@pytest.mark.asyncio
async def test_bgplayable_refuses_non_positive_players(bot, send):
    cog = _cog(bot)
    await cog.bg_playable.callback(cog, _ctx(), 0, None)
    assert not _executed(bot.db_pool)
    assert "at least 1" in send.await_args.args[1]


# linked_members / find_event_games


@pytest.mark.asyncio
async def test_linked_members_maps_by_discord_id(mock_db_pool):
    mock_db_pool.cursor.fetchall.return_value = [(100, 7, "Alice", "alicebgg")]
    result = await linked_members(mock_db_pool, [100, 200])
    assert result == {100: {"id": 7, "name": "Alice", "bgguser": "alicebgg"}}
    assert _executed(mock_db_pool) == [(LINKED_MEMBERS_SQL, ([100, 200],))]
    sql = " ".join(LINKED_MEMBERS_SQL.split())
    assert "bgguser IS NOT NULL" in sql and "isenabled = TRUE" in sql


@pytest.mark.asyncio
async def test_find_event_games_groups_and_passes_params(mock_db_pool):
    mock_db_pool.cursor.fetchall.return_value = [
        (13, "Catan", 3, 4, "Alice", 2, 0),
        (13, "Catan", 3, 4, "Bob", 2, 0),
        (20, "Dixit", 3, 6, "Bob", 2, 0),
    ]
    result = await find_event_games(mock_db_pool, [7, 8], 4)
    assert result == [
        {
            "name": "Catan",
            "bggid": 13,
            "minplayers": 3,
            "maxplayers": 4,
            "owners": ["Alice", "Bob"],
            "total": 2,
            "unknown_facts": 0,
        },
        {
            "name": "Dixit",
            "bggid": 20,
            "minplayers": 3,
            "maxplayers": 6,
            "owners": ["Bob"],
            "total": 2,
            "unknown_facts": 0,
        },
    ]
    assert _executed(mock_db_pool) == [
        (EVENT_GAMES_SQL, {"user_ids": [7, 8], "head_count": 4, "limit": 25, **NO_FILTERS})
    ]


@pytest.mark.asyncio
async def test_find_event_games_passes_filters_and_reports_unknown_facts(mock_db_pool):
    mock_db_pool.cursor.fetchall.return_value = [(13, "Catan", 3, 4, "Alice", 2, 6)]
    (game,) = await find_event_games(mock_db_pool, [7], 4, filters=ALL_FILTERS)
    assert (game["total"], game["unknown_facts"]) == (2, 6)
    assert _executed(mock_db_pool) == [
        (EVENT_GAMES_SQL, {"user_ids": [7], "head_count": 4, "limit": 25, **ALL_FILTER_PARAMS})
    ]


@pytest.mark.asyncio
async def test_suggest_tags_returns_names(mock_db_pool):
    mock_db_pool.cursor.fetchall.return_value = [("Dice Rolling",), ("Dexterity",)]
    assert await suggest_tags(mock_db_pool, "mechanics", "d_") == ["Dice Rolling", "Dexterity"]
    assert _executed(mock_db_pool) == [
        (
            SUGGEST_TAGS_SQL,
            {"kind": "mechanics", "starts": "d\\_%", "contains": "%d\\_%", "limit": 25},
        )
    ]


def test_event_games_sql_restricts_to_given_owners():
    sql = " ".join(EVENT_GAMES_SQL.split())
    assert "bg.own = TRUE" in sql
    assert "bg.userid = ANY(%(user_ids)s::integer[])" in sql
    assert "bg.minplayers <= %(head_count)s::integer" in sql
    assert "bg.maxplayers >= %(head_count)s::integer" in sql


# /eventgames


def _user(uid, name, bot=False):
    return SimpleNamespace(id=uid, display_name=name, bot=bot)


class _Event:
    def __init__(self, users, name="Game Night"):
        self.name = name
        self._users = users
        self.users_calls = []

    def users(self, **kwargs):
        self.users_calls.append(kwargs)

        async def gen():
            after = getattr(kwargs.get("after"), "id", 0)
            later = sorted((u for u in self._users if u.id > after), key=lambda u: u.id)
            for user in later[: kwargs.get("limit")]:
                yield user

        return gen()


def _guild(event=None, exc=None):
    fetch = AsyncMock(side_effect=exc) if exc else AsyncMock(return_value=event)
    return SimpleNamespace(fetch_scheduled_event=fetch)


@pytest.mark.asyncio
async def test_eventgames_head_count_excludes_bots_and_names_unlinked(bot, send, monkeypatch):
    users = [_user(i, f"Linked{i}") for i in range(1, 5)]
    users += [_user(5, "RoboBot", bot=True), _user(6, "Nolink")]
    event = _Event(users)
    linked = {i: {"id": 100 + i, "name": f"Linked{i}", "bgguser": f"b{i}"} for i in range(1, 5)}
    linked_mock = AsyncMock(return_value=linked)
    games_mock = AsyncMock(
        return_value=[
            {
                "name": "Catan",
                "bggid": 13,
                "minplayers": 3,
                "maxplayers": 5,
                "owners": ["Linked1"],
                "total": 1,
                "unknown_facts": 0,
            }
        ]
    )
    monkeypatch.setattr("utils.event_picks.linked_members", linked_mock)
    monkeypatch.setattr("utils.event_picks.find_event_games", games_mock)
    cog = _cog(bot)

    await cog.event_games.callback(cog, _ctx(_guild(event)), "123")

    assert linked_mock.await_args.args[1] == [1, 2, 3, 4, 6]
    games_mock.assert_awaited_once_with(
        bot.db_pool, [101, 102, 103, 104], 5, limit=25, filters=PickFilters()
    )
    text = _sent_text(send)
    assert "5 interested" in text
    assert "Catan" in text and "Linked1" in text
    assert "Nolink" in text and "RoboBot" not in text
    assert "Use /bglink to add yours" in text
    assert all(e.footer.text == BGG_CREDIT_FOOTER for e in _embeds(send))


@pytest.mark.asyncio
async def test_eventgames_counts_all_interested_users(bot, send, monkeypatch):
    event = _Event([_user(i, f"U{i}") for i in range(1, 251)])
    linked_mock = AsyncMock(return_value={1: {"id": 9, "name": "U1", "bgguser": "u1"}})
    games_mock = AsyncMock(return_value=[])
    monkeypatch.setattr("utils.event_picks.linked_members", linked_mock)
    monkeypatch.setattr("utils.event_picks.find_event_games", games_mock)
    cog = _cog(bot)

    await cog.event_games.callback(cog, _ctx(_guild(event)), "123")

    assert linked_mock.await_args.args[1] == list(range(1, 251))
    games_mock.assert_awaited_once_with(bot.db_pool, [9], 250, limit=25, filters=PickFilters())
    assert "250 interested" in _sent_text(send)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event_id", "exc"),
    [
        ("not-a-number", None),
        ("999", discord.NotFound(MagicMock(status=404, reason="Not Found"), "Unknown Event")),
    ],
)
async def test_eventgames_event_not_found(bot, send, event_id, exc):
    cog = _cog(bot)
    await cog.event_games.callback(cog, _ctx(_guild(exc=exc)), event_id)
    assert send.await_args.args[1] == f"❌ Event with ID `{event_id}` not found."
    bot.db_pool.connection.assert_not_called()


@pytest.mark.asyncio
async def test_eventgames_explains_an_event_it_cannot_read(bot, send):
    exc = discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "Missing Access")
    cog = _cog(bot)
    await cog.event_games.callback(cog, _ctx(_guild(exc=exc)), "123")
    assert "couldn't read that event" in send.await_args.args[1]


@pytest.mark.asyncio
async def test_eventgames_nobody_interested(bot, send):
    cog = _cog(bot)
    event = _Event([_user(5, "RoboBot", bot=True)])
    await cog.event_games.callback(cog, _ctx(_guild(event)), "123")
    assert send.await_args.args[1] == "Nobody is interested in Game Night yet."
    bot.db_pool.connection.assert_not_called()


@pytest.mark.asyncio
async def test_eventgames_interested_but_none_linked(bot, send, monkeypatch):
    event = _Event([_user(1, "Ann"), _user(2, "Ben")])
    games_mock = AsyncMock()
    monkeypatch.setattr("utils.event_picks.linked_members", AsyncMock(return_value={}))
    monkeypatch.setattr("utils.event_picks.find_event_games", games_mock)
    cog = _cog(bot)

    await cog.event_games.callback(cog, _ctx(_guild(event)), "123")

    games_mock.assert_not_awaited()
    text = _sent_text(send)
    assert "2 interested" in text
    assert "no linked members yet" in text
    assert "Ann" in text and "Ben" in text


@pytest.mark.asyncio
async def test_eventgames_only_lists_games_of_interested_owners(bot, send):
    """Owners come from the interested users' rows only: the SQL is bound to their ids."""
    event = _Event([_user(1, "Ann"), _user(2, "Ben")])
    bot.db_pool.cursor.fetchall.side_effect = [
        [(1, 11, "Ann", "annbgg")],
        [(13, "Catan", 2, 4, "Ann", 1, 0)],
    ]
    cog = _cog(bot)

    await cog.event_games.callback(cog, _ctx(_guild(event)), "123")

    executed = _executed(bot.db_pool)
    assert executed[1] == (
        EVENT_GAMES_SQL,
        {"user_ids": [11], "head_count": 2, "limit": 25, **NO_FILTERS},
    )
    text = _sent_text(send)
    assert "Catan" in text and "Ann" in text
    assert "Ben" in text


@pytest.mark.asyncio
async def test_eventgames_db_failure_replies_error_without_embed(bot, send, caplog):
    event = _Event([_user(1, "Ann")])
    bot.db_pool.cursor.execute.side_effect = RuntimeError("db down")
    cog = _cog(bot)

    with caplog.at_level(logging.ERROR):
        await cog.event_games.callback(cog, _ctx(_guild(event)), "123")

    assert not _embeds(send)
    assert "Failed to read the community library" in send.await_args.args[1]
    assert "db down" in caplog.text


@pytest.mark.asyncio
async def test_bgowners_db_failure_replies_error_without_embed(bot, send, caplog):
    bot.db_pool.cursor.execute.side_effect = RuntimeError("db down")
    cog = _cog(bot)

    with caplog.at_level(logging.ERROR):
        await cog.bg_owners.callback(cog, _ctx(), game="catan")

    assert not _embeds(send)
    assert "Failed to read the community library" in send.await_args.args[1]
    assert "db down" in caplog.text


@pytest.mark.asyncio
async def test_eventgames_refuses_direct_messages():
    from bot.cogs.BoardGames import BoardGames

    ctx = SimpleNamespace(guild=None)
    with pytest.raises(commands.NoPrivateMessage):
        for check in BoardGames.event_games.checks:
            check(ctx)


@pytest.mark.asyncio
async def test_eventgames_busy_event_fits_one_message(bot, send, monkeypatch):
    """25 games of 900 and 40 unlinked members must not flood the channel."""
    users = [_user(i, f"Member{i:02}") for i in range(1, 51)]
    linked = {i: {"id": i, "name": f"Member{i:02}", "bgguser": "b"} for i in range(1, 11)}
    games = [
        {
            "name": f"A Fairly Long Board Game Title {i:02}",
            "bggid": 100000 + i,
            "minplayers": 1,
            "maxplayers": 99,
            "owners": ["Member01", "Member02", "Member03"],
            "total": 900,
            "unknown_facts": 0,
        }
        for i in range(25)
    ]
    monkeypatch.setattr("utils.event_picks.linked_members", AsyncMock(return_value=linked))
    monkeypatch.setattr("utils.event_picks.find_event_games", AsyncMock(return_value=games))
    cog = _cog(bot)

    await cog.event_games.callback(cog, _ctx(_guild(_Event(users))), "123")

    embeds = _embeds(send)
    assert len(embeds) == 1
    assert len(embeds[0].description) <= 4096
    assert "showing 25 of 900" in embeds[0].description
    assert "Member25 and 25 more" in embeds[0].description
    assert "Member26" not in embeds[0].description


@pytest.mark.asyncio
async def test_library_list_too_long_for_one_page_is_one_message(bot, send):
    owners = [f"A Member With A Long Name {i:02}" for i in range(12)]
    bot.db_pool.cursor.fetchall.return_value = [
        (i, f"Game {i:02}", owner, 25) for i in range(25) for owner in owners
    ]
    cog = _cog(bot)

    await cog.bg_owners.callback(cog, _ctx(), game="game")

    send.assert_awaited_once()
    view = send.await_args.kwargs["view"]
    assert len(view.embeds) > 1
    assert view.message is send.return_value


# Chatgpt isolation


def test_chatgpt_cog_imports_no_bgg_module():
    source = CHATGPT_COG.read_text()
    assert not re.search(
        r"utils\.(library|boardgames)|from utils import .*(library|boardgames)", source
    )
