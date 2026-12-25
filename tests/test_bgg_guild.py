import asyncio
import logging
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import pytest
import pytest_asyncio
from aioresponses import CallbackResult
from discord.ext import commands
from utils.bgg_guild import (
    ALLOW_BGG_NAME_SQL,
    EXCLUDE_BGG_NAME_SQL,
    EXCLUDE_HIDDEN_EXCEPT_SQL,
    EXCLUDE_HIDDEN_MEMBER_SQL,
    EXCLUDED_BGG_NAMES_SQL,
    IMPORT_MEMBER_SQL,
    LINKED_BGG_NAMES_SQL,
    REMOVE_IMPORTED_EXCEPT_SQL,
    GuildRoster,
    allow_import,
    exclude_from_import,
    excluded_bgg_names,
    fetch_guild_roster,
    import_guild_members,
    linked_bgg_names,
    owned_only,
    parse_guild_page,
    remove_imported_except,
    remove_imported_member,
)
from utils.boardgames import (
    API2_BASE_URL,
    BGG_CREDIT_FOOTER,
    QUEUED_ATTEMPTS,
    SYNC_REQUEST_DELAY,
    TAKE_OVER_IMPORTED_SQL,
    UNLINK_BGG_USER_SQL,
)

LOGGER = logging.getLogger("tests.bgg_guild")
GUILD_ID = 77
HTML = "<html><body>Just a moment...</body></html>"
NOT_FOUND = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<guild id="0" termsofuse="https://boardgamegeek.com/xmlapi/termsofuse">'
    "<error>Guild not found.</error></guild>"
)
PROMPT = "Run bglink with your BGG name to add your games."
NETWORK_ERROR = {"exception": aiohttp.ClientConnectionError("boom")}


def _names(count, start=1):
    return [f"Meeple{i:03}" for i in range(start, start + count)]


def _guild_xml(names, count=None, page=1, name="Test Guild"):
    members = "".join(f'<member name="{n}" date="Mon, 01 Jan 2024 10:00:00 +0000"/>' for n in names)
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<guild id="{GUILD_ID}" name="{name}" created="Mon, 01 Jan 2024 09:00:00 +0000"'
        ' termsofuse="https://boardgamegeek.com/xmlapi/termsofuse">'
        "<category>interest</category><website></website><manager>Meeple001</manager>"
        "<description>A test guild</description><location></location>"
        f'<members count="{len(names) if count is None else count}" page="{page}">{members}</members>'
        "</guild>"
    )


def _page_url(page):
    return f"{API2_BASE_URL}guild?id={GUILD_ID}&members=1&page={page}"


@pytest.fixture
def pages(mock_http_session):
    """Set BGG's reply to each page, in order. A page that was not set fails the request."""

    def _set(*replies):
        for number, reply in enumerate(replies, start=1):
            if isinstance(reply, str):
                reply = {"status": 200, "body": reply}
            mock_http_session.mocked.get(_page_url(number), **reply)

    return _set


@pytest.fixture
def requested(mock_http_session):
    """The addresses asked for so far, in order."""

    def _requested():
        return [str(url) for (_, url) in mock_http_session.mocked.requests]

    return _requested


@pytest.fixture
def sleep(monkeypatch):
    mock = AsyncMock()
    monkeypatch.setattr("utils.bgg_guild.asyncio.sleep", mock)
    return mock


@pytest.fixture
def fetch(mock_http_session, sleep):
    async def _fetch(**kwargs):
        return await fetch_guild_roster(
            mock_http_session.session, LOGGER, GUILD_ID, "token", **kwargs
        )

    return _fetch


# Reading one page


def test_parse_guild_page_keeps_names_in_order():
    assert parse_guild_page(_guild_xml(["Zed", "Ann"], count=30)) == (
        "Test Guild",
        30,
        ["Zed", "Ann"],
    )


@pytest.mark.parametrize(
    "reply",
    [
        None,
        "",
        HTML,
        NOT_FOUND,
        "<guild id='77' name='X'",
        '<guild id="77" name="X"/>',
        '<guild id="77" name="X"><members page="1"/></guild>',
        '<items id="77"><members count="0" page="1"/></items>',
    ],
)
def test_parse_guild_page_refuses_other_replies(reply):
    assert parse_guild_page(reply) is None


# Fetching the roster


@pytest.mark.asyncio
async def test_roster_on_one_page_takes_one_request(
    fetch, pages, requested, sleep, mock_http_session
):
    pages(_guild_xml(_names(22)))

    roster, status = await fetch()

    assert (roster, status) == (GuildRoster("Test Guild", _names(22), 22), 200)
    assert roster.complete
    assert requested() == [_page_url(1)]
    sleep.assert_not_awaited()
    ((request,),) = mock_http_session.mocked.requests.values()
    assert request.kwargs["headers"]["Authorization"] == "Bearer token"
    assert "Cookie" not in request.kwargs["headers"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("kwargs", "delay"), [({}, SYNC_REQUEST_DELAY), ({"request_delay": 2}, 2)])
async def test_roster_on_two_pages_waits_between_them(
    fetch, pages, requested, sleep, kwargs, delay
):
    pages(_guild_xml(_names(25), count=31), _guild_xml(_names(6, start=26), count=31, page=2))

    roster, status = await fetch(**kwargs)

    assert status == 200
    assert roster.members == _names(31)
    assert roster.complete
    assert requested() == [_page_url(1), _page_url(2)]
    sleep.assert_awaited_once_with(delay)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ({"status": 429}, 429),
        ({"status": 500}, 500),
        (NETWORK_ERROR, None),
        ({"exception": TimeoutError()}, None),
        (HTML, 200),
        ("", 200),
        (NOT_FOUND, 200),
    ],
)
@pytest.mark.parametrize("failing_page", [1, 2])
async def test_a_failed_page_gives_no_roster(fetch, pages, failing_page, reply, expected):
    good = [_guild_xml(_names(25), count=31)]
    pages(*good[: failing_page - 1], reply)

    assert await fetch() == (None, expected)


@pytest.mark.asyncio
async def test_only_a_reply_that_is_not_a_guild_is_logged(fetch, pages, caplog):
    pages(_guild_xml(_names(25), count=31), HTML)

    with caplog.at_level(logging.DEBUG):
        await fetch()

    assert "Just a moment" in caplog.text
    assert "Meeple" not in caplog.text


@pytest.mark.asyncio
async def test_paging_ends_at_a_page_that_adds_nobody(fetch, pages, requested):
    page = _guild_xml(_names(22), count=24)
    pages(page, page)

    roster, status = await fetch()

    assert (roster, status) == (GuildRoster("Test Guild", _names(22), 24), 200)
    assert not roster.complete
    assert requested() == [_page_url(1), _page_url(2)]


@pytest.mark.asyncio
@pytest.mark.parametrize(("first", "second"), [(31, 30), (30, 31)])
async def test_a_count_that_changes_between_pages_is_not_complete(fetch, pages, first, second):
    pages(
        _guild_xml(_names(25), count=first),
        _guild_xml(_names(5, start=26), count=second, page=2),
        _guild_xml([], count=second, page=3),
    )

    roster, _ = await fetch()

    assert len(roster.members) == 30
    assert not roster.complete


@pytest.mark.asyncio
async def test_a_guild_without_members_is_not_complete(fetch, pages, requested):
    pages(_guild_xml([]))

    roster, _ = await fetch()

    assert (roster.members, roster.count, roster.complete) == ([], 0, False)
    assert len(requested()) == 1


@pytest.mark.asyncio
async def test_a_name_repeated_in_another_case_counts_once(fetch, pages):
    pages(
        _guild_xml(["MeepleFan", "Zed", "zed"], count=3),
        _guild_xml(["meeplefan", "Ann"], count=3, page=2),
    )

    roster, _ = await fetch()

    assert roster.members == ["MeepleFan", "Zed", "Ann"]
    assert roster.complete


@pytest.mark.asyncio
async def test_linked_bgg_names_ignore_case_and_member_state(mock_db_pool):
    mock_db_pool.cursor.fetchall.return_value = [("MeepleFan",), ("zed",)]

    assert await linked_bgg_names(mock_db_pool) == {"meeplefan", "zed"}

    (sql,) = mock_db_pool.cursor.execute.await_args.args
    assert "bgguser IS NOT NULL" in sql
    assert "isenabled" not in sql and "bggprivate" not in sql
    assert "NOT isimported" in sql


# The command


@pytest.fixture
def send(monkeypatch):
    mock = AsyncMock()
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", mock)
    return mock


@pytest_asyncio.fixture
async def real_bot(bot, sleep):
    """A real, never logged in, commands.Bot carrying the cog, set up for the test guild."""
    from bot.cogs.BoardGames import BoardGames

    bot.config.services.bgg_api_token = "token"
    bot.config.services.bgg_guild_id = GUILD_ID
    bot.db_pool.cursor.fetchall.return_value = []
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
    """Run a prefix command, bgguild by default; errors it lets out fail the test."""

    async def _run(content="!bgguild"):
        message = MagicMock(spec=discord.Message)
        message.content = content
        message.author.id = 4
        ctx = await real_bot.get_context(message)
        assert ctx.command is not None
        await ctx.command.invoke(ctx)

    return _run


def _link(real_bot, *names):
    real_bot.db_pool.cursor.fetchall.return_value = [(name,) for name in names]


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


@pytest.mark.asyncio
async def test_bgguild_shows_who_is_linked(real_bot, run, send, pages):
    pages(_guild_xml(["Zed", "MeepleFan", "Ann"]))
    _link(real_bot, "meeplefan", "someone_else")

    await run()

    embed = _embed(send)
    assert embed.title == "BGG guild: Test Guild (Page 1 of 1)"
    assert embed.description.split("\n") == [
        "3 members, 1 linked",
        "",
        "**Linked:** MeepleFan",
        "**Not linked:** Zed, Ann",
        PROMPT,
    ]


@pytest.mark.asyncio
async def test_bgguild_with_everyone_linked_asks_nobody_to_link(real_bot, run, send, pages):
    pages(_guild_xml(["Zed", "Ann"]))
    _link(real_bot, "Ann", "Zed")

    await run()

    assert _embed(send).description == "2 members, 2 linked\n\n**Linked:** Zed, Ann"


@pytest.mark.asyncio
async def test_bgguild_with_nobody_linked_has_no_linked_line(run, send, pages):
    pages(_guild_xml(["Zed", "Ann"]))

    await run()

    assert _embed(send).description == (
        f"2 members, 0 linked\n\n**Not linked:** Zed, Ann\n{PROMPT}"
    )


@pytest.mark.asyncio
async def test_bgguild_says_when_the_list_is_incomplete(run, send, pages):
    page = _guild_xml(_names(22), count=24)
    pages(page, page)

    await run()

    lines = _embed(send).description.split("\n")
    assert lines[0] == "BGG reports 24 members but listed 22, so this list is incomplete."
    assert lines[1] == "22 members, 0 linked"
    assert "Meeple022" in lines[3]


@pytest.mark.asyncio
async def test_bgguild_with_an_empty_guild(run, send, pages):
    pages(_guild_xml([]))

    await run()

    assert _embed(send).description == "0 members, 0 linked"


@pytest.mark.asyncio
async def test_bgguild_shows_every_name_of_a_large_guild(real_bot, run, send, pages):
    names = [f"a_long_member_name_{i:03}" for i in range(483)]
    pages(
        *(
            _guild_xml(names[start : start + 25], count=483, page=start // 25 + 1)
            for start in range(0, 483, 25)
        )
    )
    _link(real_bot, *names[::2])

    await run()

    _embed(send)
    embeds = send.await_args.kwargs["view"].embeds
    assert len(embeds) > 1
    assert all(len(embed.description) <= 4096 for embed in embeds)
    lines = "\n".join(embed.description for embed in embeds).split("\n")
    assert all(len(line) <= 1000 for line in lines)
    shown = re.findall(r"a_long_member_name_\d{3}", "\n".join(lines).replace("\\", ""))
    assert sorted(shown) == names


@pytest.mark.asyncio
async def test_bgguild_keeps_underscores_in_names(run, send, pages):
    pages(_guild_xml(["a_b_c"]))

    await run()

    assert r"a\_b\_c" in _embed(send).description


@pytest.mark.asyncio
async def test_bgguild_fits_a_long_guild_name_in_the_title(run, send, pages):
    pages(_guild_xml(["Ann"], name="G" * 300))

    await run()

    assert len(_embed(send).title) <= 256


@pytest.mark.asyncio
@pytest.mark.parametrize("guild_id", [None, 0])
async def test_bgguild_without_a_guild_asks_nothing(real_bot, run, send, requested, guild_id):
    real_bot.config.services.bgg_guild_id = guild_id

    await run()

    assert _text(send) == "The BGG guild is not configured: BGG_GUILD_ID is not set."
    assert not requested()


@pytest.mark.asyncio
async def test_bgguild_without_the_setting_asks_nothing(real_bot, run, send, requested):
    del real_bot.config.services.bgg_guild_id

    await run()

    assert "BGG_GUILD_ID is not set" in _text(send)
    assert not requested()


@pytest.mark.asyncio
async def test_bgguild_without_a_token_asks_nothing(real_bot, run, send, requested):
    real_bot.config.services.bgg_api_token = None

    await run()

    assert "API token is not configured" in _text(send)
    assert not requested()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "hint"),
    [
        ({"status": 429}, "limiting requests"),
        ({"status": 401}, "token may be invalid"),
        ({"status": 500}, "with the guild roster. Try again later"),
        (NETWORK_ERROR, "with the guild roster. Try again later"),
        (NOT_FOUND, "with the guild roster. Try again later"),
    ],
)
@pytest.mark.parametrize("failing_page", [1, 2])
async def test_bgguild_says_when_bgg_did_not_answer(run, send, pages, failing_page, reply, hint):
    good = [_guild_xml(_names(25), count=31)]
    pages(*good[: failing_page - 1], reply)

    await run()

    assert "BoardGameGeek did not answer" in _text(send)
    assert hint in _text(send)


@pytest.mark.asyncio
async def test_bgguild_with_a_failing_database_shows_no_roster(real_bot, run, send, pages, caplog):
    pages(_guild_xml(["Ann"]))
    real_bot.db_pool.cursor.execute.side_effect = RuntimeError("db down")

    with caplog.at_level(logging.ERROR):
        await run()

    assert _text(send) == "Failed to read the community library. Try again later."
    assert "db down" in caplog.text


@pytest.mark.asyncio
async def test_bgguild_only_reads_the_database(real_bot, run, send, pages):
    pages(_guild_xml(["Ann"]))

    await run()

    pool = real_bot.db_pool
    statements = [call.args[0] for call in pool.cursor.execute.await_args_list]
    assert statements
    assert all(sql.split()[0] == "SELECT" and sql.count(";") <= 1 for sql in statements)
    pool.cursor.executemany.assert_not_called()
    pool.connection_obj.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_bgguild_runs_as_a_slash_command(real_bot, send, pages):
    pages(_guild_xml(["Ann"]))
    interaction = discord.Interaction(
        data={
            "id": 1,
            "application_id": 2,
            "type": discord.InteractionType.application_command.value,
            "token": "t",
            "version": 1,
            "channel": {"id": 3, "type": 1},
            "channel_id": 3,
            "user": {"id": 4, "username": "ann", "discriminator": "0", "avatar": None},
            "entitlements": [],
            "attachment_size_limit": 0,
            "data": {"id": 5, "name": "bgguild", "type": 1, "options": []},
        },
        state=real_bot._connection,
    )
    interaction._cs_response = MagicMock(is_done=MagicMock(return_value=True))

    await real_bot.tree._call(interaction)

    assert "**Not linked:** Ann" in _embed(send).description


# The import

EMPTY = '<items totalitems="0"></items>'
ERROR_BODY = "<errors><error><message>Invalid username specified</message></error></errors>"
FLAGS = ("prevowned", "fortrade", "want", "wanttoplay", "wanttobuy", "wishlist", "preordered")


def _item(bggid, own=1, rating="N/A", plays=0, **status):
    flags = "".join(f' {name}="{value}"' for name, value in {"own": own, **status}.items())
    return (
        f'<item objectid="{bggid}"><name>Game {bggid}</name><status{flags}/>'
        '<stats minplayers="2" maxplayers="4" minplaytime="30" maxplaytime="60">'
        f'<rating value="{rating}"><bayesaverage value="7.1"/></rating></stats>'
        f"<numplays>{plays}</numplays></item>"
    )


def _items(*items):
    return f'<items totalitems="{len(items)}">{"".join(items)}</items>'


def _collection_url(name, subtype="boardgame"):
    return f"{API2_BASE_URL}collection?stats=1&subtype={subtype}&username={name}"


@pytest.fixture
def collection(mock_http_session):
    """Set BGG's reply to one member's collection, and to the expansions among it."""

    def _set(name, reply, expansions=EMPTY):
        for subtype, answer in (("boardgame", reply), ("boardgameexpansion", expansions)):
            if isinstance(answer, str):
                answer = {"status": 200, "body": answer}
            mock_http_session.mocked.get(_collection_url(name, subtype), repeat=True, **answer)

    return _set


@pytest.fixture
def library(mock_db_pool, monkeypatch):
    """The database: who is linked or excluded, each import row's id, and what it stored."""
    linked = []
    excluded = set()
    stored = {}
    ids = {}

    async def _execute(sql, params=None):
        mock_db_pool.cursor.rowcount = 1
        name = str(params[0]).lower() if params else ""
        if sql == IMPORT_MEMBER_SQL:
            mock_db_pool.cursor.fetchone.return_value = None
            kept_out = {name.lower() for name in linked}
            if "bgg_import_exclusions" in sql:
                kept_out |= excluded
            if params and params[1].lower() not in kept_out:
                user_id = len(ids) + 1
                ids[user_id] = params[1]
                mock_db_pool.cursor.fetchone.return_value = (user_id,)
        elif sql == LINKED_BGG_NAMES_SQL:
            mock_db_pool.cursor.fetchall.return_value = [(name,) for name in linked]
        elif sql == EXCLUDED_BGG_NAMES_SQL:
            mock_db_pool.cursor.fetchall.return_value = [(name,) for name in excluded]
        elif sql == EXCLUDE_BGG_NAME_SQL:
            excluded.add(name)
        elif sql == ALLOW_BGG_NAME_SQL:
            mock_db_pool.cursor.rowcount = int(name in excluded)
            excluded.discard(name)
        elif sql in UNLINK_BGG_USER_SQL:
            if "bgg_import_exclusions" in sql:
                excluded.update(name.lower() for name in linked)
            elif "bgguser = NULL" in sql:
                mock_db_pool.cursor.fetchone.return_value = (1,)
                linked.clear()
        else:
            mock_db_pool.cursor.fetchall.return_value = []

    async def _store(db_pool, logger, user_id, games):
        stored[ids[user_id]] = games
        return {"upserted": len(games), "failed": 0, "pruned": 0}

    mock_db_pool.cursor.execute.side_effect = _execute
    monkeypatch.setattr("utils.bgg_guild.store_collection", _store, raising=False)

    def _executed(sql):
        return [c.args[1] for c in mock_db_pool.cursor.execute.await_args_list if c.args[0] == sql]

    def _deleted():
        games, rows = (_executed(sql) for sql in TAKE_OVER_IMPORTED_SQL)
        assert games == rows
        return [name for (name,) in rows]

    return SimpleNamespace(
        linked=linked, excluded=excluded, stored=stored, executed=_executed, deleted=_deleted
    )


@pytest.fixture
def run_import(mock_http_session, mock_db_pool, library, sleep):
    async def _run(bgg_answered=True, write_lock=None, **kwargs):
        return await import_guild_members(
            mock_db_pool,
            mock_http_session.session,
            LOGGER,
            GUILD_ID,
            "token",
            write_lock or asyncio.Lock(),
            bgg_answered,
            **kwargs,
        )

    return _run


def test_owned_only_keeps_nothing_but_what_is_owned():
    kept = {"name": "Catan", "bggid": "13", "own": True, "bggrating": 7.1, "minplayers": 3}
    private = {"avgrating": 9.0, "numplays": 17, **dict.fromkeys(FLAGS, True)}
    games = [{**kept, **private}, {**kept, **private, "bggid": "14", "own": False}]

    assert owned_only(games) == [
        {**kept, "avgrating": 0.0, "numplays": None, **dict.fromkeys(FLAGS, False)}
    ]
    assert games[0]["numplays"] == 17 and games[0]["wishlist"] is True


@pytest.mark.asyncio
async def test_import_stores_members_who_are_not_linked(
    run_import, library, pages, collection, requested, sleep
):
    pages(_guild_xml(["Ann", "MeepleFan", "Zed"]))
    library.linked.append("meeplefan")
    collection("Ann", _items(_item(1), _item(2)), _items(_item(2)))
    collection("Zed", _items(_item(3)))

    result = await run_import()

    assert result == {"members": 3, "imported": 2, "removed": 1, "failed": 0}
    assert {name: [g["bggid"] for g in games] for name, games in library.stored.items()} == {
        "Ann": ["1", "2"],
        "Zed": ["3"],
    }
    assert [g["isexpansion"] for g in library.stored["Ann"]] == [False, True]
    assert library.executed(IMPORT_MEMBER_SQL) == [("Ann",) * 4, ("Zed",) * 4]
    assert requested() == [
        _page_url(1),
        _collection_url("Ann"),
        _collection_url("Ann", "boardgameexpansion"),
        _collection_url("Zed"),
        _collection_url("Zed", "boardgameexpansion"),
    ]
    assert [c.args[0] for c in sleep.await_args_list] == [SYNC_REQUEST_DELAY] * 5


@pytest.mark.asyncio
async def test_import_stores_no_wishes_trades_ratings_or_plays(
    run_import, library, pages, collection
):
    pages(_guild_xml(["Ann"]))
    collection(
        "Ann",
        _items(
            _item(1, rating="9", plays=17, wishlist=1, fortrade=1, want=1, preordered=1),
            _item(2, own=0, wishlist=1, wanttobuy=1),
        ),
    )

    await run_import()

    (game,) = library.stored["Ann"]
    assert game["bggid"] == "1" and game["own"] is True and game["bggrating"] == 7.1
    assert (game["avgrating"], game["numplays"]) == (0.0, None)
    assert not any(game[flag] for flag in FLAGS)


@pytest.mark.asyncio
async def test_import_waits_for_a_queued_collection_like_the_linked_sync(
    run_import, library, pages, mock_http_session
):
    pages(_guild_xml(["Ann"]))
    for _ in range(QUEUED_ATTEMPTS - 1):
        mock_http_session.mocked.get(_collection_url("Ann"), status=202, body="")
    mock_http_session.mocked.get(_collection_url("Ann"), status=200, body=_items(_item(1)))
    mock_http_session.mocked.get(_collection_url("Ann", "boardgameexpansion"), body=EMPTY)

    result = await run_import()

    assert result["imported"] == 1
    assert "Ann" in library.stored


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "replies",
    [
        [{"status": 500}],
        [NETWORK_ERROR],
        [HTML],
        [NOT_FOUND],
        [_guild_xml([])],
        [_guild_xml(_names(22), count=24)] * 2,
    ],
)
async def test_without_a_complete_roster_nothing_is_deleted_or_requested(
    run_import, pages, requested, mock_db_pool, replies
):
    pages(*replies)

    assert await run_import() is None

    mock_db_pool.cursor.execute.assert_not_awaited()
    assert all("/guild?" in url for url in requested())
    assert len(requested()) == len(replies)


@pytest.mark.asyncio
async def test_import_keeps_only_guild_members_who_are_not_linked(
    run_import, library, pages, collection
):
    pages(_guild_xml(["Ann", "MeepleFan"]))
    library.linked += ["meeplefan", "linked_and_not_in_the_guild"]
    collection("Ann", _items(_item(1)))

    await run_import()

    for sql in REMOVE_IMPORTED_EXCEPT_SQL:
        assert library.executed(sql) == [(["ann"],)]
    assert library.deleted() == []


@pytest.mark.asyncio
async def test_removals_delete_games_before_rows_in_one_transaction(mock_db_pool):
    mock_db_pool.cursor.rowcount = 3

    assert await remove_imported_except(mock_db_pool, LOGGER, ["Ann", "zed"]) == 3
    assert await remove_imported_member(mock_db_pool, LOGGER, "Ann") == 3

    calls = [call.args for call in mock_db_pool.cursor.execute.await_args_list]
    assert calls == [
        (EXCLUDE_HIDDEN_EXCEPT_SQL, (["ann", "zed"],)),
        (REMOVE_IMPORTED_EXCEPT_SQL[0], (["ann", "zed"],)),
        (REMOVE_IMPORTED_EXCEPT_SQL[1], (["ann", "zed"],)),
        (EXCLUDE_HIDDEN_MEMBER_SQL, ("Ann",)),
        (TAKE_OVER_IMPORTED_SQL[0], ("Ann",)),
        (TAKE_OVER_IMPORTED_SQL[1], ("Ann",)),
    ]
    assert mock_db_pool.connection.call_count == 2


@pytest.mark.asyncio
async def test_removals_count_members_and_games(mock_db_pool):
    async def _execute(sql, params):
        mock_db_pool.cursor.rowcount = 40 if "DELETE FROM boardgames" in sql else 2

    mock_db_pool.cursor.execute.side_effect = _execute

    assert await remove_imported_except(mock_db_pool, LOGGER, []) == 2
    assert await remove_imported_member(mock_db_pool, LOGGER, "Ann") == 40


@pytest.mark.parametrize("sql", [*REMOVE_IMPORTED_EXCEPT_SQL, *TAKE_OVER_IMPORTED_SQL])
def test_every_removal_is_limited_to_imported_rows(sql):
    assert "WHERE isimported AND" in sql


@pytest.mark.parametrize("sql", [EXCLUDE_HIDDEN_EXCEPT_SQL, EXCLUDE_HIDDEN_MEMBER_SQL])
def test_a_removal_excludes_only_hidden_imported_members(sql):
    assert "INSERT INTO bgg_import_exclusions" in sql
    assert "WHERE isimported AND isenabled = FALSE AND" in sql


def test_import_leaves_the_enabled_state_alone():
    assert "isenabled" not in IMPORT_MEMBER_SQL


@pytest.mark.asyncio
@pytest.mark.parametrize("bgg_answered", [True, False])
@pytest.mark.parametrize(
    "reply",
    [EMPTY, ERROR_BODY, HTML, {"status": 404}, {"status": 202}, {"status": 500}, NETWORK_ERROR],
)
async def test_an_answer_without_games_keeps_the_entry(
    run_import, library, pages, collection, reply, bgg_answered
):
    pages(_guild_xml(["Ann", "Zed"]))
    collection("Ann", reply)
    collection("Zed", _items(_item(3)))

    result = await run_import(bgg_answered)

    assert (result["imported"], result["failed"]) == (1, 1)
    assert library.deleted() == []
    assert list(library.stored) == ["Zed"]


@pytest.mark.asyncio
async def test_a_member_who_owns_nothing_any_more_is_removed(
    run_import, library, pages, collection, requested
):
    pages(_guild_xml(["Ann"]))
    collection("Ann", _items(_item(1, own=0, prevowned=1)))

    result = await run_import()

    assert library.deleted() == ["Ann"]
    assert library.stored == {}
    assert result == {"members": 1, "imported": 0, "removed": 2, "failed": 0}
    assert _collection_url("Ann", "boardgameexpansion") not in requested()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize(
    ("bgg_answered", "other", "removed"),
    [
        (True, None, True),
        (False, None, False),
        (False, _items(_item(3)), True),
        (False, EMPTY, True),
        (False, HTML, False),
        (False, {"status": 500}, False),
        (False, {"status": 403}, False),
    ],
)
async def test_a_refused_collection_is_removed_only_when_bgg_answered_another(
    run_import, library, pages, collection, status, bgg_answered, other, removed
):
    pages(_guild_xml(["Ann", "Zed"] if other else ["Ann"]))
    collection("Ann", {"status": status})
    if other:
        collection("Zed", other)

    result = await run_import(bgg_answered)

    assert library.deleted() == (["Ann"] if removed else [])
    assert "Ann" not in library.stored
    if not other:
        assert result["failed"] == (0 if removed else 1)
        assert result["removed"] == (2 if removed else 1)


@pytest.mark.asyncio
async def test_removing_a_member_with_nothing_stored_is_not_counted(
    run_import, library, pages, collection, mock_db_pool
):
    pages(_guild_xml(["Ann"]))
    collection("Ann", {"status": 403})
    execute = mock_db_pool.cursor.execute.side_effect

    async def _nothing_stored(sql, params=None):
        await execute(sql, params)
        mock_db_pool.cursor.rowcount = 0

    mock_db_pool.cursor.execute.side_effect = _nothing_stored

    assert await run_import() == {"members": 1, "imported": 0, "removed": 0, "failed": 0}


@pytest.mark.asyncio
async def test_a_member_whose_games_cannot_be_written_does_not_stop_the_others(
    run_import, library, pages, collection, mock_db_pool
):
    pages(_guild_xml(["Bad", "Private", "Zed"]))
    collection("Bad", _items(_item(1)))
    collection("Private", {"status": 403})
    collection("Zed", _items(_item(3)))
    execute = mock_db_pool.cursor.execute.side_effect

    async def _failing(sql, params=None):
        if params in (("Bad",) * 4, ("Private",)):
            raise RuntimeError("db hiccup")
        await execute(sql, params)

    mock_db_pool.cursor.execute.side_effect = _failing

    result = await run_import()

    assert (result["imported"], result["failed"]) == (1, 2)
    assert list(library.stored) == ["Zed"]


@pytest.mark.asyncio
async def test_every_write_of_the_import_holds_the_write_lock(
    run_import, library, pages, collection, mock_db_pool
):
    pages(_guild_xml(["Ann", "Bob", "Zed"]))
    collection("Ann", _items(_item(1, own=0)))
    collection("Bob", {"status": 403})
    collection("Zed", _items(_item(3)))
    lock = asyncio.Lock()
    held = []
    execute = mock_db_pool.cursor.execute.side_effect

    async def _record(sql, params=None):
        if sql not in (LINKED_BGG_NAMES_SQL, EXCLUDED_BGG_NAMES_SQL):
            held.append(lock.locked())
        await execute(sql, params)

    mock_db_pool.cursor.execute.side_effect = _record

    await run_import(write_lock=lock)

    assert library.deleted() == ["Ann", "Bob"] and list(library.stored) == ["Zed"]
    assert held == [True] * 10


@pytest.mark.asyncio
async def test_a_member_who_links_during_the_import_is_left_alone(
    run_import, library, pages, mock_http_session
):
    lock = asyncio.Lock()
    linking = asyncio.Event()

    async def _start_linking(url, **kwargs):
        await lock.acquire()
        linking.set()
        return CallbackResult(status=200, body=EMPTY)

    pages(_guild_xml(["Ann"]))
    mock_http_session.mocked.get(_collection_url("Ann"), body=_items(_item(1)))
    mock_http_session.mocked.get(
        _collection_url("Ann", "boardgameexpansion"), callback=_start_linking
    )

    task = asyncio.create_task(run_import(write_lock=lock))
    await asyncio.wait_for(linking.wait(), 5)
    for _ in range(50):
        await asyncio.wait({task}, timeout=0)
    assert library.executed(IMPORT_MEMBER_SQL) == []
    library.linked.append("ann")
    lock.release()

    result = await task
    assert library.executed(IMPORT_MEMBER_SQL) == [("Ann",) * 4]
    assert library.stored == {}
    assert (result["imported"], result["failed"]) == (0, 0)
    assert not lock.locked()


# The import as part of the sync


@pytest.fixture
def sync(real_bot, library):
    real_bot.config.services.bgg_guild_import_enabled = True
    return real_bot.get_cog("BoardGames")._run_library_sync


@pytest.mark.asyncio
async def test_no_import_request_carries_the_session_cookie(
    real_bot, sync, library, pages, collection, mock_http_session
):
    real_bot.config.services.bgg_cookie = "bb=session"
    pages(_guild_xml(["Ann"]))
    collection("Ann", _items(_item(1)))

    summary = await sync()

    assert summary["guild"]["imported"] == 1
    requests = [r for made in mock_http_session.mocked.requests.values() for r in made]
    assert len(requests) == 3
    for request in requests:
        assert "Cookie" not in request.kwargs["headers"]
        assert "showprivate" not in request.kwargs["params"]
        assert request.kwargs["headers"]["Authorization"] == "Bearer token"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "guild_id"), [(False, GUILD_ID), (True, None), (True, 0), (False, None)]
)
async def test_with_the_import_off_the_sync_only_removes_imported_members(
    real_bot, sync, library, collection, requested, monkeypatch, mock_db_pool, enabled, guild_id
):
    monkeypatch.setattr("utils.boardgames.upsert_boardgame", AsyncMock())
    real_bot.config.services.bgg_guild_import_enabled = enabled
    real_bot.config.services.bgg_guild_id = guild_id
    collection("UserA", _items(_item(1)))
    execute = mock_db_pool.cursor.execute.side_effect

    async def _one_linked_member(sql, params=None):
        await execute(sql, params)
        if "get_all_bggusers" in sql:
            mock_db_pool.cursor.fetchall.return_value = [(7, "UserA")]
        elif "prune_user_boardgames" in sql:
            mock_db_pool.cursor.fetchone.return_value = (0,)

    mock_db_pool.cursor.execute.side_effect = _one_linked_member
    mock_db_pool.cursor.fetchone.return_value = (1,)

    summary = await sync()

    assert summary["synced"] == 1 and summary["guild"] is None
    assert requested() == [_collection_url("UserA"), _collection_url("UserA", "boardgameexpansion")]
    for sql in REMOVE_IMPORTED_EXCEPT_SQL:
        assert library.executed(sql) == [([],)]
    assert library.executed(IMPORT_MEMBER_SQL) == []


# Keeping names out of the import


def _said(send):
    """The one reply, which must not ping anybody."""
    text = _text(send)
    allowed = send.await_args.kwargs["allowed_mentions"]
    assert allowed.to_dict() == discord.AllowedMentions.none().to_dict()
    send.reset_mock()
    return text


@pytest.fixture
def owner(real_bot):
    """Make the author of the messages sent by ``run`` the bot's owner."""
    real_bot.owner_id = 4


@pytest.mark.asyncio
async def test_exclusion_deletes_the_entry_and_the_next_import_asks_nothing_about_it(
    run, send, owner, library, run_import, pages, collection, requested, mock_db_pool
):
    execute = mock_db_pool.cursor.execute.side_effect

    async def _twelve_games(sql, params=None):
        await execute(sql, params)
        if sql == TAKE_OVER_IMPORTED_SQL[0]:
            mock_db_pool.cursor.rowcount = 12

    mock_db_pool.cursor.execute.side_effect = _twelve_games
    pages(_guild_xml(["meeplefan", "Ann"]))
    collection("Ann", _items(_item(1)))

    await run("!bgexclude MeepleFan")
    assert _said(send) == "Excluded MeepleFan from the guild import and deleted 12 imported games."
    assert library.deleted() == ["MeepleFan"]

    result = await run_import()

    assert not any("meeplefan" in url.lower() for url in requested())
    assert list(library.stored) == ["Ann"]
    assert library.executed(REMOVE_IMPORTED_EXCEPT_SQL[1]) == [(["ann"],)]
    assert (result["imported"], result["failed"]) == (1, 0)


@pytest.mark.asyncio
async def test_exclusion_records_and_deletes_in_one_transaction(mock_db_pool):
    mock_db_pool.cursor.rowcount = 3

    for _ in range(2):
        assert await exclude_from_import(mock_db_pool, LOGGER, "MeepleFan") == 3

    calls = [call.args for call in mock_db_pool.cursor.execute.await_args_list]
    statements = (EXCLUDE_BGG_NAME_SQL, *TAKE_OVER_IMPORTED_SQL)
    assert calls == [(sql, ("MeepleFan",)) for sql in statements] * 2
    assert mock_db_pool.connection.call_count == 2
    assert "lower(%s)" in EXCLUDE_BGG_NAME_SQL
    assert "ON CONFLICT DO NOTHING" in EXCLUDE_BGG_NAME_SQL


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", [0, 1, 2])
async def test_a_failed_exclusion_rolls_back(mock_db_pool, failing):
    mock_db_pool.cursor.execute.side_effect = [*[None] * failing, RuntimeError("boom")]

    with pytest.raises(RuntimeError):
        await exclude_from_import(mock_db_pool, LOGGER, "MeepleFan")

    exc_type = mock_db_pool.connection.return_value.__aexit__.await_args.args[0]
    assert exc_type is RuntimeError


@pytest.mark.asyncio
async def test_allowing_a_name_ignores_case_and_says_if_it_was_excluded(mock_db_pool):
    mock_db_pool.cursor.rowcount = 1
    assert await allow_import(mock_db_pool, LOGGER, "MeepleFan") is True
    mock_db_pool.cursor.rowcount = 0
    assert await allow_import(mock_db_pool, LOGGER, "MeepleFan") is False

    assert "bgguser = lower(%s)" in ALLOW_BGG_NAME_SQL


@pytest.mark.asyncio
async def test_excluded_bgg_names(mock_db_pool):
    mock_db_pool.cursor.fetchall.return_value = [("meeplefan",), ("zed",)]

    assert await excluded_bgg_names(mock_db_pool) == {"meeplefan", "zed"}


@pytest.mark.asyncio
async def test_an_exclusion_made_during_the_import_stores_nothing(
    run, send, owner, library, run_import, pages, mock_http_session
):
    async def _exclude(url, **kwargs):
        await run("!bgexclude Ann")
        return CallbackResult(status=200, body=EMPTY)

    pages(_guild_xml(["Ann"]))
    mock_http_session.mocked.get(_collection_url("Ann"), body=_items(_item(1)))
    mock_http_session.mocked.get(_collection_url("Ann", "boardgameexpansion"), callback=_exclude)

    result = await run_import()

    assert library.excluded == {"ann"}
    assert library.stored == {}
    assert (result["imported"], result["failed"]) == (0, 0)


@pytest.mark.asyncio
async def test_excluding_a_linked_member_only_runs_deletes_for_imported_rows(
    run, send, owner, library, mock_db_pool
):
    library.linked.append("MeepleFan")

    await run("!bgexclude MeepleFan")

    statements = [call.args[0] for call in mock_db_pool.cursor.execute.await_args_list]
    assert statements == [EXCLUDE_BGG_NAME_SQL, *TAKE_OVER_IMPORTED_SQL]
    assert library.linked == ["MeepleFan"]


@pytest.mark.asyncio
async def test_undo_lets_the_next_import_include_the_name(
    run, send, owner, library, run_import, pages, collection
):
    library.excluded.add("ann")
    pages(_guild_xml(["Ann"]))
    collection("Ann", _items(_item(1)))

    await run("!bgexclude ANN undo")
    assert _said(send) == "ANN can be imported again, starting with the next sync."

    await run_import()
    assert list(library.stored) == ["Ann"]


@pytest.mark.asyncio
async def test_undo_of_a_name_that_is_not_excluded(run, send, owner, library):
    await run("!bgexclude Ann undo")

    assert _said(send) == "Ann is not excluded."


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", ["Ann Undo", "Ann remove", "Ann undo now"])
async def test_a_mistyped_undo_excludes_nobody(run, send, owner, library, mock_db_pool, arguments):
    with pytest.raises(commands.UserInputError):
        await run(f"!bgexclude {arguments}")

    mock_db_pool.cursor.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_unlinking_while_the_import_is_off_keeps_the_name_out_later(
    real_bot, run, send, sync, library, pages, requested
):
    real_bot.config.services.bgg_guild_import_enabled = False
    library.linked.append("MeepleFan")
    await run("!bgunlink")
    assert _text(send) == "Unlinked your BGG account and removed your stored games."
    assert library.linked == []

    real_bot.config.services.bgg_guild_import_enabled = True
    pages(_guild_xml(["meeplefan"]))
    summary = await sync()

    assert summary["guild"] == {"members": 1, "imported": 0, "removed": 1, "failed": 0}
    assert library.stored == {}
    assert requested() == [_page_url(1)]


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", ["Ann", "Ann undo"])
async def test_bgexclude_refuses_anyone_but_the_owner(
    real_bot, run, send, library, mock_db_pool, arguments
):
    real_bot.owner_id = 5

    with pytest.raises(commands.NotOwner):
        await run(f"!bgexclude {arguments}")

    mock_db_pool.cursor.execute.assert_not_awaited()
    send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["", " undo"])
async def test_bgexclude_pings_nobody(run, send, owner, library, action):
    await run(f"!bgexclude @everyone{action}")

    assert "@everyone" in _said(send)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["", " undo"])
async def test_bgexclude_with_a_failing_database(run, send, owner, mock_db_pool, caplog, action):
    mock_db_pool.cursor.execute.side_effect = RuntimeError("db down")

    with caplog.at_level(logging.ERROR):
        await run(f"!bgexclude Ann{action}")

    assert _said(send) == "Failed to update the guild import exclusions."
    assert "db down" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["", " undo"])
async def test_bgexclude_writes_under_the_library_write_lock(
    real_bot, run, send, owner, library, mock_db_pool, action
):
    lock = real_bot.get_cog("BoardGames")._library_write_lock
    held = []

    async def _record(sql, params=None):
        mock_db_pool.cursor.rowcount = 1
        held.append(lock.locked())

    mock_db_pool.cursor.execute.side_effect = _record

    await run(f"!bgexclude Ann{action}")

    assert held and all(held)
    assert not lock.locked()


@pytest.mark.asyncio
async def test_bgexclude_offers_only_undo_as_a_slash_command(real_bot):
    name, action = real_bot.tree.get_command("bgexclude").parameters

    assert (name.name, name.required) == ("bgg_username", True)
    assert (action.name, action.required) == ("action", False)
    assert [choice.value for choice in action.choices] == ["undo"]


@pytest.mark.asyncio
async def test_bgguild_still_lists_an_excluded_member(run, send, library, pages):
    library.excluded.add("ann")
    pages(_guild_xml(["Ann"]))

    await run()

    assert "**Not linked:** Ann" in _embed(send).description
