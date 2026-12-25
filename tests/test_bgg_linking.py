import inspect
import logging
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest
from discord.ext import commands
from utils import boardgames as bg
from utils.boardgames import (
    API2_BASE_URL,
    CLEAR_OTHER_BGG_GAMES_SQL,
    LINK_BGG_USER_SQL,
    TAKE_OVER_IMPORTED_SQL,
    UNLINK_BGG_USER_SQL,
    link_bgg_user,
    unlink_bgg_user,
    verify_bgg_username,
)

LOGGER = logging.getLogger("tests.bgg_linking")
COLLECTION_URL = re.compile(rf"^{re.escape(API2_BASE_URL)}collection\?.*")
ITEMS_XML = """
<items>
  <item objectid="123">
    <name value="Terraforming Mars" />
    <status own="1" />
    <stats minplayers="1" maxplayers="5" minplaytime="120" maxplaytime="120">
      <rating value="8.4" />
    </stats>
    <numplays>3</numplays>
  </item>
</items>
"""
ERROR_XML = "<errors><error><message>Invalid username specified</message></error></errors>"


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr("utils.boardgames.asyncio.sleep", sleep)
    return sleep


def _ctx(author_id=42, name="Alice"):
    return SimpleNamespace(
        interaction=None,
        author=SimpleNamespace(id=author_id, display_name=name),
        command="bglink",
    )


def _cog(bot):
    from bot.cogs.BoardGames import BoardGames

    bot.config.services.bgg_api_token = "token"
    return BoardGames(bot)


@pytest.fixture
def send(monkeypatch):
    mock = AsyncMock()
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", mock)
    return mock


def _executed(pool):
    return [call.args for call in pool.cursor.execute.await_args_list]


@pytest.mark.asyncio
async def test_verify_unknown_name(mock_http_session):
    mock_http_session.mocked.get(COLLECTION_URL, status=200, body=ERROR_XML)
    outcome, games = await verify_bgg_username(mock_http_session.session, LOGGER, "nobody")
    assert (outcome, games) == ("unknown", None)


@pytest.mark.asyncio
async def test_verify_denied(mock_http_session):
    mock_http_session.mocked.get(COLLECTION_URL, status=401, body="")
    outcome, games = await verify_bgg_username(mock_http_session.session, LOGGER, "priv")
    assert (outcome, games) == ("denied", None)


@pytest.mark.asyncio
async def test_verify_pending_after_queue_budget(mock_http_session):
    for _ in range(bg.QUEUED_ATTEMPTS):
        mock_http_session.mocked.get(COLLECTION_URL, status=202, body="")
    outcome, games = await verify_bgg_username(mock_http_session.session, LOGGER, "slow")
    assert (outcome, games) == ("pending", None)


@pytest.mark.asyncio
async def test_verify_ok_with_games(mock_http_session):
    mock_http_session.mocked.get(COLLECTION_URL, status=200, body=ITEMS_XML)
    outcome, games = await verify_bgg_username(mock_http_session.session, LOGGER, "alice")
    assert outcome == "ok"
    assert games and games[0]["bggid"] == "123"


@pytest.mark.asyncio
async def test_verify_ok_with_zero_items(mock_http_session):
    mock_http_session.mocked.get(COLLECTION_URL, status=200, body='<items totalitems="0"></items>')
    outcome, games = await verify_bgg_username(mock_http_session.session, LOGGER, "empty")
    assert (outcome, games) == ("ok", [])


@pytest.mark.asyncio
async def test_verify_server_error(mock_http_session):
    for _ in range(3):
        mock_http_session.mocked.get(COLLECTION_URL, status=500, body="")
    outcome, games = await verify_bgg_username(mock_http_session.session, LOGGER, "boom")
    assert outcome == "error"
    assert games is None


@pytest.mark.asyncio
async def test_link_writes_only_author(bot, mock_http_session, send):
    cog = _cog(bot)
    bot.db_pool.cursor.fetchone.side_effect = [None, (7,)]
    mock_http_session.mocked.get(COLLECTION_URL, status=200, body=ITEMS_XML)
    store = AsyncMock(return_value={"upserted": 1, "failed": 0, "pruned": 0})
    bg.store_collection, original = store, bg.store_collection
    try:
        await cog.bgg_link.callback(cog, _ctx(42, "Alice"), "AliceBgg")
    finally:
        bg.store_collection = original

    link_calls = [a for a in _executed(bot.db_pool) if a[0] == LINK_BGG_USER_SQL]
    assert link_calls == [(LINK_BGG_USER_SQL, ("Alice", 42, "AliceBgg"))]
    store.assert_awaited_once()
    assert store.await_args.args[2] == 7
    reply = send.await_args.args[1]
    assert "1 games synced" in reply
    assert (
        "games, wishlist, trade list and logged plays are visible to everyone in this server"
    ) in reply
    assert "bgunlink" in reply


@pytest.mark.asyncio
async def test_link_neither_asks_about_nor_lifts_an_exclusion_and_stores_everything(
    bot, mock_http_session, send, monkeypatch
):
    cog = _cog(bot)
    bot.db_pool.cursor.fetchone.side_effect = [None, (7,)]
    body = ITEMS_XML.replace('own="1"', 'own="0" wishlist="1" wishlistpriority="1"')
    mock_http_session.mocked.get(COLLECTION_URL, status=200, body=body, repeat=True)
    store = AsyncMock(return_value={"upserted": 1, "failed": 0, "pruned": 0})
    monkeypatch.setattr(bg, "store_collection", store)

    await cog.bgg_link.callback(cog, _ctx(), "ExcludedFan")

    assert not any("bgg_import_exclusions" in sql for sql, _ in _executed(bot.db_pool))
    (game,) = store.await_args.args[3]
    assert game["wishlist"] is True and game["numplays"] == 3
    assert "Linked ExcludedFan - 1 games synced" in send.await_args.args[1]


@pytest.mark.asyncio
async def test_link_tells_what_is_visible_even_when_the_first_sync_fails(
    bot, mock_http_session, send, monkeypatch
):
    cog = _cog(bot)
    bot.db_pool.cursor.fetchone.side_effect = [None, (7,)]
    mock_http_session.mocked.get(COLLECTION_URL, status=200, body=ITEMS_XML)
    monkeypatch.setattr(bg, "store_collection", AsyncMock(side_effect=RuntimeError("db down")))

    await cog.bgg_link.callback(cog, _ctx(), "AliceBgg")

    reply = send.await_args.args[1]
    assert "syncing the collection failed" in reply
    assert "visible to everyone in this server" in reply


@pytest.mark.asyncio
async def test_link_refused_when_name_linked_to_other_user(bot, mock_http_session, send):
    cog = _cog(bot)
    bot.db_pool.cursor.fetchone.return_value = (1,)

    await cog.bgg_link.callback(cog, _ctx(42), "ALICEbgg")

    executed = _executed(bot.db_pool)
    assert len(executed) == 1
    assert "lower(bgguser) = lower(%s)" in executed[0][0]
    assert executed[0][1] == ("ALICEbgg", 42)
    assert not mock_http_session.mocked.requests
    assert "already linked" in send.await_args.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [(200, ERROR_XML, "no user named"), (401, "", "denied access")],
)
async def test_link_writes_nothing_on_refused_verify(
    bot, mock_http_session, send, status, body, expected
):
    cog = _cog(bot)
    bot.db_pool.cursor.fetchone.return_value = None
    mock_http_session.mocked.get(COLLECTION_URL, status=status, body=body)

    await cog.bgg_link.callback(cog, _ctx(), "x")

    assert all(a[0] != LINK_BGG_USER_SQL for a in _executed(bot.db_pool))
    assert expected in send.await_args.args[1]


@pytest.mark.asyncio
async def test_link_pending_writes_nothing(bot, mock_http_session, send):
    cog = _cog(bot)
    bot.db_pool.cursor.fetchone.return_value = None
    for _ in range(bg.QUEUED_ATTEMPTS):
        mock_http_session.mocked.get(COLLECTION_URL, status=202, body="")

    await cog.bgg_link.callback(cog, _ctx(), "slow")

    assert all(a[0] != LINK_BGG_USER_SQL for a in _executed(bot.db_pool))
    assert "Try again in a minute" in send.await_args.args[1]


@pytest.mark.asyncio
async def test_link_db_error_skips_store_collection(bot, mock_http_session, send):
    cog = _cog(bot)
    mock_http_session.mocked.get(COLLECTION_URL, status=200, body=ITEMS_XML)

    async def execute(sql, params=None):
        if sql == LINK_BGG_USER_SQL:
            raise RuntimeError("db down")

    bot.db_pool.cursor.execute.side_effect = execute
    bot.db_pool.cursor.fetchone.return_value = None
    store = AsyncMock()
    bg.store_collection, original = store, bg.store_collection
    try:
        await cog.bgg_link.callback(cog, _ctx(), "AliceBgg")
    finally:
        bg.store_collection = original

    store.assert_not_awaited()
    assert "Failed to link" in send.await_args.args[1]


def test_link_sql_replaces_name_and_keeps_isenabled():
    sql = " ".join(LINK_BGG_USER_SQL.split())
    assert "ON CONFLICT (discorduser) DO UPDATE" in sql
    assert "bgguser = EXCLUDED.bgguser" in sql
    assert "bggprivate = FALSE" in sql
    assert "isenabled" not in sql


@pytest.mark.asyncio
async def test_link_bgg_user_passes_params_and_returns_id(mock_db_pool):
    mock_db_pool.cursor.fetchone.return_value = (9,)
    assert await link_bgg_user(mock_db_pool, LOGGER, 5, "Bob", "NewName") == 9
    assert _executed(mock_db_pool) == [
        (TAKE_OVER_IMPORTED_SQL[0], ("NewName",)),
        (TAKE_OVER_IMPORTED_SQL[1], ("NewName",)),
        (CLEAR_OTHER_BGG_GAMES_SQL, (5, "NewName")),
        (LINK_BGG_USER_SQL, ("Bob", 5, "NewName")),
    ]
    assert mock_db_pool.connection.call_count == 1
    assert "lower(bgguser) IS DISTINCT FROM lower(%s)" in CLEAR_OTHER_BGG_GAMES_SQL


def test_linking_takes_over_an_imported_entry_whatever_its_letter_case():
    games, row = TAKE_OVER_IMPORTED_SQL
    assert "DELETE FROM boardgames" in games and "DELETE FROM users" in row
    for sql in TAKE_OVER_IMPORTED_SQL:
        assert "isimported AND lower(bgguser) = lower(%s)" in sql


@pytest.mark.asyncio
async def test_failed_link_rolls_the_takeover_back(mock_db_pool):
    async def execute(sql, params=None):
        if sql == LINK_BGG_USER_SQL:
            raise RuntimeError("boom")

    mock_db_pool.cursor.execute.side_effect = execute
    with pytest.raises(RuntimeError):
        await link_bgg_user(mock_db_pool, LOGGER, 5, "Bob", "NewName")

    assert _executed(mock_db_pool)[0][0] == TAKE_OVER_IMPORTED_SQL[0]
    assert mock_db_pool.connection.call_count == 1
    exc_type = mock_db_pool.connection.return_value.__aexit__.await_args.args[0]
    assert exc_type is RuntimeError


@pytest.mark.asyncio
async def test_unlink_records_the_name_before_clearing_it_on_one_connection(mock_db_pool):
    mock_db_pool.cursor.fetchone.return_value = (9,)
    assert await unlink_bgg_user(mock_db_pool, LOGGER, 5) is True
    assert _executed(mock_db_pool) == [
        (UNLINK_BGG_USER_SQL[0], (5,)),
        (UNLINK_BGG_USER_SQL[1], (5,)),
        (UNLINK_BGG_USER_SQL[2], (5,)),
    ]
    assert mock_db_pool.connection.call_count == 1
    assert "INSERT INTO bgg_import_exclusions" in UNLINK_BGG_USER_SQL[0]
    assert "DELETE FROM boardgames" in UNLINK_BGG_USER_SQL[1]
    assert "bgguser = NULL" in UNLINK_BGG_USER_SQL[2]


def test_unlink_records_no_name_for_a_member_without_one():
    sql = " ".join(UNLINK_BGG_USER_SQL[0].split())
    assert "SELECT lower(bgguser) FROM users WHERE discorduser = %s AND bgguser <> ''" in sql
    assert "ON CONFLICT DO NOTHING" in sql


@pytest.mark.asyncio
async def test_unlink_without_link_replies_no_link(bot, send):
    cog = _cog(bot)
    bot.db_pool.cursor.fetchone.return_value = None

    await cog.bgg_unlink.callback(cog, _ctx())

    assert send.await_args.args[1] == "You have no BGG account linked."


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", [0, 1, 2])
async def test_unlink_failure_propagates_so_the_connection_rolls_back(mock_db_pool, failing):
    mock_db_pool.cursor.execute.side_effect = [*[None] * failing, RuntimeError("boom")]
    with pytest.raises(RuntimeError):
        await unlink_bgg_user(mock_db_pool, LOGGER, 5)
    exc_type = mock_db_pool.connection.return_value.__aexit__.await_args.args[0]
    assert exc_type is RuntimeError


async def _run_checks(command, ctx):
    for check in command.checks:
        result = check(ctx)
        if inspect.isawaitable(result):
            await result


def _admin_ctx(administrator, guild=True):
    return SimpleNamespace(
        guild=object() if guild else None,
        permissions=discord.Permissions(administrator=administrator),
        author=SimpleNamespace(id=1),
        bot=SimpleNamespace(owner_id=None, is_owner=AsyncMock(return_value=False)),
    )


@pytest.mark.asyncio
async def test_adduser_refuses_non_administrator():
    from bot.cogs.Database import Database

    with pytest.raises(commands.MissingPermissions):
        await _run_checks(Database.add_user, _admin_ctx(False))


@pytest.mark.asyncio
async def test_adduser_allows_administrator():
    from bot.cogs.Database import Database

    await _run_checks(Database.add_user, _admin_ctx(True))


@pytest.mark.asyncio
async def test_adduser_refuses_direct_messages():
    from bot.cogs.Database import Database

    with pytest.raises(commands.NoPrivateMessage):
        await _run_checks(Database.add_user, _admin_ctx(True, guild=False))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body", ["<html><body>Just a moment...</body></html>", "<items><item", "<message>x</message>"]
)
async def test_verify_rejects_a_200_that_is_not_a_collection(mock_http_session, body):
    mock_http_session.mocked.get(COLLECTION_URL, status=200, body=body)
    outcome, games = await verify_bgg_username(mock_http_session.session, LOGGER, "typo")
    assert (outcome, games) == ("error", None)
