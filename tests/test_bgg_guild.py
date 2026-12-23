import logging
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import pytest
import pytest_asyncio
from discord.ext import commands
from utils.bgg_guild import (
    GuildRoster,
    fetch_guild_roster,
    linked_bgg_names,
    parse_guild_page,
)
from utils.boardgames import API2_BASE_URL, BGG_CREDIT_FOOTER, SYNC_REQUEST_DELAY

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
    """Run bgguild as a prefix command; errors it lets out fail the test."""

    async def _run():
        message = MagicMock(spec=discord.Message)
        message.content = "!bgguild"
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
