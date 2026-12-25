import asyncio
import contextlib
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from utils.boardgames import (
    SYNC_BACKOFF,
    SYNC_REQUEST_DELAY,
    BGGAuthError,
    flag_expansions,
    parse_bgg_collection,
    process_bgg_users,
    prune_user_boardgames,
    store_collection,
    upsert_boardgame,
)

TOKEN = "test-token"
LOG = logging.getLogger("test")


def _items(*ids):
    body = "".join(
        f'<item objectid="{i}"><name>Game {i}</name><status own="1"/>'
        f'<stats minplayers="2" maxplayers="4" minplaytime="30" maxplaytime="60"/>'
        f"<numplays>0</numplays></item>"
        for i in ids
    )
    return f'<items totalitems="{len(ids)}">{body}</items>'


def _game(bggid, name="Game"):
    return {
        "name": name,
        "bggid": bggid,
        "avgrating": 7.0,
        "own": True,
        "prevowned": False,
        "fortrade": False,
        "want": False,
        "wanttoplay": False,
        "wanttobuy": False,
        "wishlist": False,
        "preordered": False,
        "minplayers": 2,
        "maxplayers": 4,
        "minplaytime": 30,
        "maxplaytime": 60,
        "numplays": 0,
    }


@pytest.fixture
def spies(monkeypatch):
    upsert = AsyncMock()
    prune = AsyncMock(return_value=1)
    monkeypatch.setattr("utils.boardgames.upsert_boardgame", upsert)
    monkeypatch.setattr("utils.boardgames.prune_user_boardgames", prune)
    return SimpleNamespace(upsert=upsert, prune=prune)


def _users(mock_db_pool, *users):
    cursor = mock_db_pool.connection_obj.cursor.return_value.__aenter__.return_value
    cursor.fetchall.return_value = list(users)


async def _sync(mock_db_pool):
    return await process_bgg_users(mock_db_pool, MagicMock(), LOG, api_token=TOKEN, request_delay=0)


@pytest.mark.asyncio
async def test_store_collection_prunes_with_every_fetched_id(mock_db_pool, spies):
    result = await store_collection(mock_db_pool, LOG, 7, [_game("1"), _game("2"), _game("3")])

    spies.prune.assert_awaited_once_with(mock_db_pool, LOG, 7, [1, 2, 3])
    assert result == {"upserted": 3, "failed": 0, "pruned": 1}


@pytest.mark.asyncio
async def test_store_collection_keeps_a_game_whose_upsert_failed(mock_db_pool, spies):
    async def _upsert(db_pool, logger, game_data):
        if game_data["bggid"] == "2":
            raise RuntimeError("db hiccup")

    spies.upsert.side_effect = _upsert

    result = await store_collection(mock_db_pool, LOG, 7, [_game("1"), _game("2"), _game("3")])

    assert spies.prune.await_args.args[3] == [1, 2, 3]
    assert result["failed"] == 1 and result["upserted"] == 2


@pytest.mark.asyncio
async def test_store_collection_leaves_unparsable_id_out_of_keep_list(mock_db_pool, spies):
    result = await store_collection(mock_db_pool, LOG, 7, [_game("N/A"), _game("5")])

    assert spies.prune.await_args.args[3] == [5]
    assert result["upserted"] == 2


@pytest.mark.asyncio
async def test_store_collection_with_no_games_prunes_nothing(mock_db_pool, spies):
    result = await store_collection(mock_db_pool, LOG, 7, [])

    spies.prune.assert_not_awaited()
    assert result == {"upserted": 0, "failed": 0, "pruned": 0}


@pytest.mark.asyncio
async def test_prune_with_empty_keep_list_issues_no_sql(mock_db_pool):
    assert await prune_user_boardgames(mock_db_pool, LOG, 7, []) == 0

    mock_db_pool.connection.assert_not_called()
    mock_db_pool.cursor.execute.assert_not_called()


@pytest.mark.asyncio
async def test_prune_calls_the_sql_function_and_returns_the_count(mock_db_pool):
    mock_db_pool.cursor.fetchone.return_value = (2,)

    assert await prune_user_boardgames(mock_db_pool, LOG, 7, [1, 2, 3]) == 2

    sql, params = mock_db_pool.cursor.execute.await_args.args
    assert "prune_user_boardgames" in sql
    assert params == (7, [1, 2, 3])


@pytest.mark.asyncio
async def test_upsert_passes_playtime_rating_and_expansion_last(mock_db_pool):
    await upsert_boardgame(
        mock_db_pool, LOG, {"userid": 7, **_game("1"), "bggrating": 7.5, "isexpansion": True}
    )

    sql, params = mock_db_pool.cursor.execute.await_args.args
    assert params[15:] == (0, 60, 7.5, True)
    assert len(params) == sql.count("%s") == 19


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fetched",
    [
        (None, 202),
        (None, 429),
        (None, 503),
        (None, 401),
        (None, 403),
        ("<errors><error><message>Invalid username specified</message></error></errors>", 200),
        ('<items totalitems="0"/>', 200),
        ("not xml at all", 200),
        RuntimeError("boom"),
    ],
)
async def test_failed_or_empty_fetch_never_prunes(mock_db_pool, spies, monkeypatch, fetched):
    _users(mock_db_pool, (1, "UserA"), (2, "UserB"))
    if isinstance(fetched, Exception):
        fetch = AsyncMock(side_effect=fetched)
    else:
        fetch = AsyncMock(return_value=fetched)
    monkeypatch.setattr("utils.boardgames.fetch_bgg_collection", fetch)
    monkeypatch.setattr("utils.boardgames.set_bgg_private", AsyncMock())

    with contextlib.suppress(BGGAuthError):
        await _sync(mock_db_pool)

    spies.prune.assert_not_awaited()


@pytest.mark.asyncio
async def test_one_users_5xx_does_not_stop_the_next_user_being_pruned(
    mock_db_pool, spies, monkeypatch
):
    _users(mock_db_pool, (1, "UserA"), (2, "UserB"))
    fetch = AsyncMock(side_effect=[(None, 503), (_items(1, 2, 3), 200), (_items(3), 200)])
    monkeypatch.setattr("utils.boardgames.fetch_bgg_collection", fetch)

    summary = await _sync(mock_db_pool)

    spies.prune.assert_awaited_once_with(mock_db_pool, LOG, 2, [1, 2, 3])
    assert summary["synced"] == 1 and summary["failed"] == 1


@pytest.mark.asyncio
async def test_sync_prunes_games_missing_from_a_good_fetch(mock_db_pool, monkeypatch):
    _users(mock_db_pool, (1, "UserA"))
    monkeypatch.setattr(
        "utils.boardgames.fetch_bgg_collection", AsyncMock(return_value=(_items(1, 2, 3), 200))
    )
    monkeypatch.setattr("utils.boardgames.upsert_boardgame", AsyncMock())
    prune = AsyncMock(return_value=1)
    monkeypatch.setattr("utils.boardgames.prune_user_boardgames", prune)

    await _sync(mock_db_pool)

    assert prune.await_args.args[2:] == (1, [1, 2, 3])


def _cog(bot, token=TOKEN, **services):
    from bot.cogs.BoardGames import BoardGames

    bot.config = SimpleNamespace(
        services=SimpleNamespace(bgg_cookie=None, bgg_api_token=token, **services)
    )
    return BoardGames(bot)


@pytest.fixture
def refresh_facts(monkeypatch):
    refresh = AsyncMock(return_value={"needed": 0, "stored": 0, "unanswered": 0})
    monkeypatch.setattr("bot.cogs.BoardGames.refresh_game_facts", refresh, raising=False)
    return refresh


SUMMARY = {"users": 2, "synced": 2, "denied": 0, "marked_private": 0, "failed": 0}


@pytest.mark.asyncio
async def test_daily_sync_refreshes_facts_after_the_collections_under_the_lock(
    bot, monkeypatch, refresh_facts
):
    cog = _cog(bot)
    order = []

    async def _process(*args, **kwargs):
        order.append("collections")
        return SUMMARY

    async def _refresh(*args, **kwargs):
        order.append("facts")
        assert cog._sync_lock.locked()
        return {}

    monkeypatch.setattr("bot.cogs.BoardGames.bg_utils.process_bgg_users", _process)
    refresh_facts.side_effect = _refresh

    await cog.daily_library_sync.coro(cog)

    assert order == ["collections", "facts"]
    refresh_facts.assert_awaited_once_with(bot.db_pool, bot.http_session, bot.logger, TOKEN)
    assert not cog._sync_lock.locked()


@pytest.mark.asyncio
async def test_daily_loop_survives_a_failed_facts_pass(bot, monkeypatch, refresh_facts, caplog):
    cog = _cog(bot)
    monkeypatch.setattr(
        "bot.cogs.BoardGames.bg_utils.process_bgg_users", AsyncMock(return_value=SUMMARY)
    )
    refresh_facts.side_effect = RuntimeError("no bgg_games table")
    caplog.set_level(logging.INFO)

    await cog.daily_library_sync.coro(cog)

    refresh_facts.assert_awaited_once()
    assert not cog._sync_lock.locked()
    assert "Daily BGG library sync completed" in caplog.text
    assert "Daily BGG library sync failed" not in caplog.text
    assert "no bgg_games table" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [None, RuntimeError("boom")])
async def test_manual_update_sends_its_summary_before_the_facts_pass(
    bot, monkeypatch, refresh_facts, error
):
    cog = _cog(bot)
    send = AsyncMock()
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", send)
    monkeypatch.setattr(
        "bot.cogs.BoardGames.bg_utils.process_bgg_users", AsyncMock(return_value=SUMMARY)
    )
    sent_before_facts = []

    async def _refresh(*args, **kwargs):
        sent_before_facts.extend(c.args[1] for c in send.await_args_list)
        assert cog._sync_lock.locked()
        if error:
            raise error
        return {}

    refresh_facts.side_effect = _refresh
    ctx = SimpleNamespace(interaction=None, command="manualbggupdate")

    await cog.manual_bgg_update.callback(cog, ctx)

    refresh_facts.assert_awaited_once()
    assert "2/2 synced" in sent_before_facts[-1]
    assert send.await_count == len(sent_before_facts)


@pytest.mark.asyncio
async def test_manual_update_outlasting_the_slash_token_still_refreshes_facts(
    bot, monkeypatch, refresh_facts
):
    cog = _cog(bot)
    monkeypatch.setattr(
        "bot.cogs.BoardGames.bg_utils.process_bgg_users", AsyncMock(return_value=SUMMARY)
    )
    expired = discord.HTTPException(
        response=SimpleNamespace(status=401, reason="Unauthorized"),
        message={"code": 50027, "message": "Invalid Webhook Token"},
    )
    ctx = SimpleNamespace(
        interaction=SimpleNamespace(
            response=SimpleNamespace(is_done=lambda: True),
            followup=SimpleNamespace(send=AsyncMock(side_effect=expired)),
        ),
        channel=SimpleNamespace(send=AsyncMock()),
        bot=bot,
        command="manualbggupdate",
    )

    await cog.manual_bgg_update.callback(cog, ctx)

    refresh_facts.assert_awaited_once()
    assert "2/2 synced" in ctx.channel.send.await_args.args[0]


@pytest.mark.asyncio
async def test_rejected_token_skips_the_facts_pass(bot, monkeypatch, refresh_facts):
    cog = _cog(bot)
    monkeypatch.setattr(
        "bot.cogs.BoardGames.bg_utils.process_bgg_users",
        AsyncMock(side_effect=BGGAuthError("bad token")),
    )

    await cog.daily_library_sync.coro(cog)

    refresh_facts.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [BGGAuthError("bad token"), RuntimeError("boom")])
async def test_daily_body_swallows_errors(bot, monkeypatch, refresh_facts, error):
    cog = _cog(bot)
    process = AsyncMock(side_effect=error)
    monkeypatch.setattr("bot.cogs.BoardGames.bg_utils.process_bgg_users", process)

    await cog.daily_library_sync.coro(cog)

    process.assert_awaited_once()
    assert not cog.daily_library_sync.is_being_cancelled()
    assert not cog._sync_lock.locked()


@pytest.mark.asyncio
async def test_daily_sync_waits_for_a_manual_sync_holding_the_lock(bot, monkeypatch, refresh_facts):
    cog = _cog(bot)
    release = asyncio.Event()
    started = []

    async def _process(*args, **kwargs):
        started.append(1)
        await release.wait()
        return {}

    monkeypatch.setattr("bot.cogs.BoardGames.bg_utils.process_bgg_users", _process)
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", AsyncMock())
    ctx = SimpleNamespace(interaction=None, command="manualbggupdate")

    manual = asyncio.create_task(cog.manual_bgg_update.callback(cog, ctx))
    await asyncio.sleep(0)
    daily = asyncio.create_task(cog.daily_library_sync.coro(cog))
    await asyncio.sleep(0)

    assert started == [1]

    release.set()
    await asyncio.gather(manual, daily)
    assert started == [1, 1]


@pytest.mark.asyncio
async def test_lock_waiter_proceeds_after_holder_raises(bot, monkeypatch, refresh_facts):
    cog = _cog(bot)
    calls = []

    async def _process(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            await asyncio.sleep(0)
            raise RuntimeError("holder failed")
        return {}

    monkeypatch.setattr("bot.cogs.BoardGames.bg_utils.process_bgg_users", _process)

    first = asyncio.create_task(cog.daily_library_sync.coro(cog))
    await asyncio.sleep(0)
    second = asyncio.create_task(cog.daily_library_sync.coro(cog))
    await asyncio.gather(first, second)

    assert calls == [1, 1]
    assert not cog._sync_lock.locked()


@pytest.mark.asyncio
async def test_manual_update_when_locked_replies_already_running(bot, monkeypatch, refresh_facts):
    cog = _cog(bot)
    process = AsyncMock()
    send = AsyncMock()
    monkeypatch.setattr("bot.cogs.BoardGames.bg_utils.process_bgg_users", process)
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", send)
    ctx = SimpleNamespace(interaction=None, command="manualbggupdate")

    async with cog._sync_lock:
        await cog.manual_bgg_update.callback(cog, ctx)

    process.assert_not_awaited()
    send.assert_awaited_once()
    assert send.await_args.args[1] == "A BGG sync is already running."


@pytest.mark.asyncio
async def test_cog_load_starts_loop_only_with_a_token(bot, monkeypatch):
    with_token = _cog(bot)
    start = MagicMock()
    monkeypatch.setattr(with_token.daily_library_sync, "start", start)
    bot.logger = MagicMock()
    await with_token.cog_load()
    start.assert_called_once()

    without_token = _cog(bot, token=None)
    start = MagicMock()
    monkeypatch.setattr(without_token.daily_library_sync, "start", start)
    await without_token.cog_load()
    start.assert_not_called()


@pytest.mark.asyncio
async def test_cog_unload_cancels_the_loop(bot, monkeypatch):
    cog = _cog(bot)
    cancel = MagicMock()
    monkeypatch.setattr(cog.daily_library_sync, "cancel", cancel)

    await cog.cog_unload()

    cancel.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fetched", "expected"),
    [
        ((_items(2), 200), [False, True]),
        (('<items totalitems="0"/>', 200), [False, False]),
        ((None, 202), [None, None]),
        ((None, 429), [None, None]),
        (("<errors><error><message>x</message></error></errors>", 200), [None, None]),
        (("not xml", 200), [None, None]),
    ],
)
async def test_flag_expansions_marks_unknown_unless_bgg_answered(monkeypatch, fetched, expected):
    fetch = AsyncMock(return_value=fetched)
    monkeypatch.setattr("utils.boardgames.fetch_bgg_collection", fetch)
    games = [_game("1"), _game("2")]

    await flag_expansions(MagicMock(), LOG, "UserA", games, api_token=TOKEN)

    assert [g["isexpansion"] for g in games] == expected
    assert fetch.await_args.kwargs["subtype"] == "boardgameexpansion"


@pytest.mark.asyncio
async def test_sync_still_stores_games_when_the_expansion_lookup_fails(
    mock_db_pool, spies, monkeypatch
):
    _users(mock_db_pool, (1, "UserA"))
    fetch = AsyncMock(side_effect=[(_items(1, 2), 200), (None, 503)])
    monkeypatch.setattr("utils.boardgames.fetch_bgg_collection", fetch)

    summary = await _sync(mock_db_pool)

    assert summary["synced"] == 1
    assert [c.args[2]["isexpansion"] for c in spies.upsert.await_args_list] == [None, None]
    spies.prune.assert_awaited_once_with(mock_db_pool, LOG, 1, [1, 2])


@pytest.mark.asyncio
async def test_sync_spaces_every_request_and_waits_longer_on_rate_limits(
    mock_db_pool, spies, monkeypatch
):
    """Two members mean four BGG requests, so three gaps between them."""
    _users(mock_db_pool, (1, "UserA"), (2, "UserB"))
    fetch = AsyncMock(return_value=(_items(1), 200))
    sleep = AsyncMock()
    monkeypatch.setattr("utils.boardgames.fetch_bgg_collection", fetch)
    monkeypatch.setattr("utils.boardgames.asyncio.sleep", sleep)

    await process_bgg_users(mock_db_pool, MagicMock(), LOG, api_token=TOKEN)

    assert fetch.await_count == 4
    assert [c.args[0] for c in sleep.await_args_list] == [SYNC_REQUEST_DELAY] * 3
    assert all(c.kwargs["backoff"] == SYNC_BACKOFF for c in fetch.await_args_list)


@pytest.mark.asyncio
async def test_sync_leaves_a_member_who_relinked_meanwhile_alone(mock_db_pool, spies, monkeypatch):
    _users(mock_db_pool, (1, "OldName"), (2, "UserB"))
    monkeypatch.setattr(
        "utils.boardgames.fetch_bgg_collection", AsyncMock(return_value=(_items(1), 200))
    )
    unchanged = AsyncMock(side_effect=lambda pool, user_id, name: user_id == 2)
    monkeypatch.setattr("utils.boardgames.bgg_name_unchanged", unchanged)

    summary = await _sync(mock_db_pool)

    assert summary["synced"] == 1
    spies.prune.assert_awaited_once_with(mock_db_pool, LOG, 2, [1])


@pytest.mark.asyncio
async def test_relinked_member_is_not_marked_private_for_the_old_account(
    mock_db_pool, spies, monkeypatch
):
    _users(mock_db_pool, (1, "OldName"), (2, "UserB"))
    fetch = AsyncMock(side_effect=[(None, 403), (_items(1), 200), (_items(), 200)])
    monkeypatch.setattr("utils.boardgames.fetch_bgg_collection", fetch)
    unchanged = AsyncMock(side_effect=lambda pool, user_id, name: user_id == 2)
    monkeypatch.setattr("utils.boardgames.bgg_name_unchanged", unchanged)
    private = AsyncMock()
    monkeypatch.setattr("utils.boardgames.set_bgg_private", private)

    await _sync(mock_db_pool)

    private.assert_not_awaited()


@pytest.mark.asyncio
async def test_bad_token_plus_an_outage_marks_nobody_private(mock_db_pool, spies, monkeypatch):
    _users(mock_db_pool, (1, "UserA"), (2, "UserB"))
    fetch = AsyncMock(side_effect=[(None, 401), (None, 503)])
    monkeypatch.setattr("utils.boardgames.fetch_bgg_collection", fetch)
    private = AsyncMock()
    monkeypatch.setattr("utils.boardgames.set_bgg_private", private)

    with pytest.raises(BGGAuthError):
        await _sync(mock_db_pool)

    private.assert_not_awaited()


@pytest.mark.asyncio
async def test_sync_writes_wait_for_a_link_in_progress(mock_db_pool, spies, monkeypatch):
    _users(mock_db_pool, (1, "UserA"))
    monkeypatch.setattr(
        "utils.boardgames.fetch_bgg_collection", AsyncMock(return_value=(_items(1), 200))
    )
    lock = asyncio.Lock()
    async with lock:
        sync = asyncio.create_task(
            process_bgg_users(
                mock_db_pool, MagicMock(), LOG, api_token=TOKEN, request_delay=0, write_lock=lock
            )
        )
        for _ in range(20):
            await asyncio.sleep(0)
        spies.upsert.assert_not_awaited()
    await sync
    spies.upsert.assert_awaited_once()


def test_copies_of_one_game_merge_and_stay_owned():
    xml = (
        '<items><item objectid="13"><name>Catan</name><status own="1"/><numplays>3</numplays></item>'
        '<item objectid="13"><name>Catan</name><status own="0" prevowned="1"/>'
        "<numplays>0</numplays></item></items>"
    )
    games = parse_bgg_collection(xml)
    assert len(games) == 1
    assert games[0]["own"] and games[0]["prevowned"] and games[0]["numplays"] == 3


IMPORT_ON = {"bgg_guild_id": 77, "bgg_guild_import_enabled": True}
IMPORTED = {"members": 22, "imported": 14, "removed": 2, "failed": 1}


@pytest.fixture
def steps(monkeypatch, refresh_facts):
    """The sync's steps as mocks, with the order they ran in."""
    order = []

    def _mock(name, result):
        async def _step(*args, **kwargs):
            order.append(name)
            return result

        return AsyncMock(side_effect=_step)

    mocks = SimpleNamespace(
        order=order,
        remove=_mock("remove", 3),
        linked=_mock("linked", SUMMARY),
        guild=_mock("guild", IMPORTED),
        facts=_mock("facts", {}),
    )
    monkeypatch.setattr("bot.cogs.BoardGames.remove_imported_except", mocks.remove)
    monkeypatch.setattr("bot.cogs.BoardGames.bg_utils.process_bgg_users", mocks.linked)
    monkeypatch.setattr("bot.cogs.BoardGames.import_guild_members", mocks.guild)
    monkeypatch.setattr("bot.cogs.BoardGames.refresh_game_facts", mocks.facts)
    return mocks


@pytest.mark.asyncio
async def test_import_runs_between_the_linked_members_and_the_facts(bot, steps):
    cog = _cog(bot, **IMPORT_ON)

    await cog.daily_library_sync.coro(cog)

    assert steps.order == ["linked", "guild", "facts"]
    steps.guild.assert_awaited_once_with(
        bot.db_pool, bot.http_session, bot.logger, 77, TOKEN, cog._library_write_lock, True
    )


@pytest.mark.asyncio
async def test_import_is_told_when_no_linked_member_was_answered(bot, steps):
    steps.linked.side_effect = None
    steps.linked.return_value = {**SUMMARY, "synced": 0}
    cog = _cog(bot, **IMPORT_ON)

    await cog._run_library_sync()

    assert steps.guild.await_args.args[-1] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "services",
    [{}, {**IMPORT_ON, "bgg_guild_import_enabled": False}, {**IMPORT_ON, "bgg_guild_id": None}],
)
async def test_imported_members_are_removed_first_with_the_import_off(bot, steps, services):
    cog = _cog(bot, **services)

    async def _remove(db_pool, logger, keep):
        steps.order.append("remove")
        assert cog._library_write_lock.locked()
        assert keep == []
        return 3

    steps.remove.side_effect = _remove

    await cog.daily_library_sync.coro(cog)

    assert steps.order == ["remove", "linked", "facts"]
    assert not cog._library_write_lock.locked()


@pytest.mark.asyncio
async def test_a_rejected_token_does_not_keep_imported_members(bot, steps):
    steps.linked.side_effect = BGGAuthError("bad token")
    cog = _cog(bot)

    with pytest.raises(BGGAuthError):
        await cog._run_library_sync()

    steps.remove.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("import_fails", [False, True])
async def test_import_still_runs_when_bgg_refuses_every_linked_member(bot, steps, import_fails):
    steps.linked.side_effect = BGGAuthError("BGG accepted no request")
    if import_fails:
        steps.guild.side_effect = RuntimeError("import broke")
    cog = _cog(bot, **IMPORT_ON)

    with pytest.raises(BGGAuthError, match="BGG accepted no request"):
        await cog._run_library_sync()

    steps.guild.assert_awaited_once()
    assert steps.guild.await_args.args[-1] is False
    steps.remove.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failed_removal_does_not_stop_the_sync(bot, steps, caplog):
    steps.remove.side_effect = RuntimeError("no isimported column")
    cog = _cog(bot)

    await cog.daily_library_sync.coro(cog)

    assert steps.order == ["linked", "facts"]
    assert "no isimported column" in caplog.text


@pytest.mark.asyncio
async def test_a_failed_import_does_not_stop_the_facts_pass(bot, steps, caplog):
    steps.guild.side_effect = RuntimeError("import broke")
    cog = _cog(bot, **IMPORT_ON)

    await cog.daily_library_sync.coro(cog)

    assert steps.order == ["linked", "facts"]
    assert "import broke" in caplog.text
