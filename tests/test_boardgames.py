import logging
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from aioresponses import CallbackResult
from utils.boardgames import (
    API2_BASE_URL,
    BGG_API_HEADERS,
    BGG_CREDIT_FOOTER,
    BGG_USER_AGENT,
    QUEUED_ATTEMPTS,
    SET_BGG_PRIVATE_SQL,
    BGGAuthError,
    build_bgg_lookup_headers,
    fetch_bgg_collection,
    fetch_bgg_thing,
    parse_bgg_collection,
    parse_bgg_error,
    parse_bgg_search,
    parse_bgg_thing,
    process_bgg_users,
    search_bgg_games,
    set_bgg_private,
)

TEST_TOKEN = "test-token"


@pytest.mark.asyncio
async def test_fetch_bgg_collection_sends_cookie_header(mock_http_session):
    username = "DadDialTone"
    url = re.compile(rf"^{re.escape(API2_BASE_URL)}collection\?.*username={username}.*")
    seen_headers = {}
    seen_params = {}

    def _callback(url_obj, **kwargs):
        seen_headers.update(kwargs.get("headers", {}))
        seen_params.update(kwargs.get("params", {}))
        return CallbackResult(status=200, body="<items></items>")

    mock_http_session.mocked.get(url, callback=_callback)

    res, status = await fetch_bgg_collection(
        username,
        logging.getLogger("test"),
        mock_http_session.session,
        cookie_value="bb=session-token; foo=bar",
        max_attempts=1,
    )

    assert status == 200
    assert res == "<items></items>"
    assert seen_headers.get("Cookie") == "bb=session-token; foo=bar"
    assert seen_headers.get("User-Agent") == BGG_USER_AGENT
    assert seen_params == {"username": username, "stats": 1, "subtype": "boardgame", "showprivate": 1}


@pytest.mark.asyncio
async def test_fetch_bgg_collection_401_logs_and_returns_none(caplog, mock_http_session):
    caplog.set_level(logging.DEBUG)
    username = "DadDialTone"
    url = re.compile(rf"^{re.escape(API2_BASE_URL)}collection\?.*username={username}.*")

    mock_http_session.mocked.get(url, status=401, body=b"Unauthorized")
    res, status = await fetch_bgg_collection(
        username, logging.getLogger("test"), mock_http_session.session, max_attempts=3
    )

    assert res is None and status == 401
    assert any("Authorization error fetching BGG" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_fetch_bgg_collection_202_returns_last_status(mock_http_session, monkeypatch):
    username = "QueuedUser"
    url = re.compile(rf"^{re.escape(API2_BASE_URL)}collection\?.*username={username}.*")

    mock_http_session.mocked.get(url, status=202, body=b"Queued")
    sleep = AsyncMock()
    monkeypatch.setattr("utils.boardgames.asyncio.sleep", sleep)

    res, status = await fetch_bgg_collection(
        username,
        logging.getLogger("test"),
        mock_http_session.session,
        max_attempts=1,
    )

    assert res is None and status == 202
    sleep.assert_awaited_once_with(5)


@pytest.mark.asyncio
async def test_fetch_bgg_collection_429_respects_retry_after(mock_http_session, monkeypatch):
    username = "RateLimitedUser"
    url = re.compile(rf"^{re.escape(API2_BASE_URL)}collection\?.*username={username}.*")

    mock_http_session.mocked.get(url, status=429, body=b"Too Many Requests", headers={"Retry-After": "7"})
    sleep = AsyncMock()
    monkeypatch.setattr("utils.boardgames.asyncio.sleep", sleep)

    res, status = await fetch_bgg_collection(
        username,
        logging.getLogger("test"),
        mock_http_session.session,
        max_attempts=1,
    )

    assert res is None and status == 429
    sleep.assert_awaited_once_with(7.0)


@pytest.mark.asyncio
async def test_fetch_bgg_collection_5xx_returns_last_status(mock_http_session, monkeypatch):
    username = "ServerErrorUser"
    url = re.compile(rf"^{re.escape(API2_BASE_URL)}collection\?.*username={username}.*")

    mock_http_session.mocked.get(url, status=503, body=b"Unavailable")
    sleep = AsyncMock()
    monkeypatch.setattr("utils.boardgames.asyncio.sleep", sleep)

    res, status = await fetch_bgg_collection(
        username,
        logging.getLogger("test"),
        mock_http_session.session,
        max_attempts=1,
    )

    assert res is None and status == 503
    sleep.assert_awaited_once_with(2.0)


@pytest.mark.asyncio
async def test_fetch_bgg_collection_client_error_returns_last_status(mock_http_session, monkeypatch):
    username = "ClientErrorUser"
    url = re.compile(rf"^{re.escape(API2_BASE_URL)}collection\?.*username={username}.*")

    mock_http_session.mocked.get(url, exception=aiohttp.ClientError("boom"))
    sleep = AsyncMock()
    monkeypatch.setattr("utils.boardgames.asyncio.sleep", sleep)

    res, status = await fetch_bgg_collection(
        username,
        logging.getLogger("test"),
        mock_http_session.session,
        max_attempts=1,
    )

    assert res is None and status is None
    sleep.assert_awaited_once_with(2.0)


@pytest.mark.asyncio
async def test_fetch_bgg_collection_unexpected_status_returns_status(mock_http_session):
    username = "UnexpectedUser"
    url = re.compile(rf"^{re.escape(API2_BASE_URL)}collection\?.*username={username}.*")

    mock_http_session.mocked.get(url, status=418, body=b"Teapot")

    res, status = await fetch_bgg_collection(
        username,
        logging.getLogger("test"),
        mock_http_session.session,
        max_attempts=3,
    )

    assert res is None and status == 418


def test_parse_bgg_collection_normal_item():
    xml_data = """
    <items>
      <item objectid="123">
        <name value="Terraforming Mars" />
        <status own="1" prevowned="0" fortrade="0" want="0" wanttoplay="1" wanttobuy="0" wishlist="0" preordered="0" />
        <stats minplayers="1" maxplayers="5" minplaytime="120" maxplaytime="120">
          <rating value="8.42" />
        </stats>
        <numplays>17</numplays>
      </item>
    </items>
    """

    items = parse_bgg_collection(xml_data)

    assert items == [
        {
            "name": "Terraforming Mars",
            "bggid": "123",
            "avgrating": 8.42,
            "own": True,
            "prevowned": False,
            "fortrade": False,
            "want": False,
            "wanttoplay": True,
            "wanttobuy": False,
            "wishlist": False,
            "preordered": False,
            "minplayers": 1,
            "maxplayers": 5,
            "minplaytime": 120,
            "maxplaytime": 120,
            "bggrating": None,
            "numplays": 17,
        }
    ]


def test_parse_bgg_collection_missing_optional_fields():
    xml_data = """
    <items>
      <item objectid="456">
        <name value="Unknown Horizons" />
      </item>
    </items>
    """

    items = parse_bgg_collection(xml_data)

    assert items == [
        {
            "name": "Unknown Horizons",
            "bggid": "456",
            "avgrating": 0.0,
            "own": False,
            "prevowned": False,
            "fortrade": False,
            "want": False,
            "wanttoplay": False,
            "wanttobuy": False,
            "wishlist": False,
            "preordered": False,
            "minplayers": 0,
            "maxplayers": 0,
            "minplaytime": 0,
            "maxplaytime": 0,
            "bggrating": None,
            "numplays": 0,
        }
    ]


@pytest.mark.asyncio
async def test_bgg_collection_command_uses_api2_collection_xml(bot, mock_http_session, monkeypatch):
    from bot.cogs.BoardGames import BoardGames

    cog = BoardGames(bot)
    ctx = SimpleNamespace(interaction=None, send=AsyncMock())
    bot.logger = logging.getLogger("test")
    bot.config = SimpleNamespace(services=SimpleNamespace(bgg_cookie=None, bgg_api_token=TEST_TOKEN))

    xml_data = """
    <items>
      <item objectid="123">
        <name value="Terraforming Mars" />
        <status own="1" prevowned="0" fortrade="0" want="0" wanttoplay="1" wanttobuy="0" wishlist="0" preordered="0" />
        <stats minplayers="1" maxplayers="5" minplaytime="120" maxplaytime="120">
          <rating value="8.42" />
        </stats>
        <numplays>17</numplays>
      </item>
    </items>
    """
    mock_http_session.mocked.get(
        re.compile(rf"^{re.escape(API2_BASE_URL)}collection\?.*username=Terraformer.*"),
        status=200,
        body=xml_data,
    )

    send = AsyncMock()
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", send)

    await cog.bgg_collection.callback(cog, ctx, "Terraformer")

    assert send.await_count == 1
    embed = send.await_args.kwargs["embed"]
    assert embed.title == "Terraformer's BGG Collection (Page 1 of 1)"
    assert "Terraforming Mars (ID: 123" in embed.description
    assert embed.footer.text == BGG_CREDIT_FOOTER


@pytest.mark.asyncio
async def test_bgg_collection_of_500_games_is_one_message(bot, mock_http_session, monkeypatch):
    from bot.cogs.BoardGames import BoardGames

    bot.config.services.bgg_api_token = TEST_TOKEN
    items = "".join(f"<item objectid='{i}'><name>G{i}</name></item>" for i in range(1, 501))
    mock_http_session.mocked.get(
        _collection_url("Collector"), status=200, body=f"<items>{items}</items>"
    )
    send = AsyncMock()
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", send)
    cog = BoardGames(bot)

    await cog.bgg_collection.callback(cog, SimpleNamespace(interaction=None), "Collector")

    send.assert_awaited_once()
    pages = send.await_args.kwargs["view"].embeds
    assert send.await_args.kwargs["embed"] is pages[0]
    assert pages[-1].title == f"Collector's BGG Collection (Page {len(pages)} of {len(pages)})"
    shown = [line for page in pages for line in page.description.split("\n")]
    assert len(shown) == 500


@pytest.mark.parametrize(
    ("status", "wishlisted"),
    [
        ('wishlist="1" wishlistpriority="1"', True),
        ('wishlist="1" wishlistpriority="4"', True),
        ('wishlist="1"', True),
        ('wishlist="1" wishlistpriority="5"', False),
        ('wishlist="0"', False),
    ],
)
def test_parse_bgg_collection_leaves_dont_buy_this_off_the_wishlist(status, wishlisted):
    xml = f'<items><item objectid="13"><name>Catan</name><status own="0" {status}/></item></items>'

    assert parse_bgg_collection(xml)[0]["wishlist"] is wishlisted


def test_parse_bgg_collection_malformed_xml():
    assert parse_bgg_collection("<items><item></items>") == []


def test_parse_bgg_search_normalizes_api2_items():
    xml_data = """
    <items total='1'>
      <item type='boardgame' id='13'>
        <name type='primary' value='Catan' />
        <yearpublished value='1995' />
      </item>
    </items>
    """

    assert parse_bgg_search(xml_data) == [
        {"bggid": "13", "name": "Catan", "yearpublished": "1995"}
    ]


def test_parse_bgg_thing_normalizes_api2_details():
    xml_data = """
    <items termsofuse='...'>
      <item type='boardgame' id='13'>
        <name type='primary' value='Catan' />
        <yearpublished value='1995' />
        <minage value='10' />
        <statistics>
          <ratings>
            <usersrated value='12345' />
            <average value='7.1234' />
          </ratings>
        </statistics>
        <poll name='suggested_numplayers'>
          <results numplayers='3'>
            <result value='Best' numvotes='42' />
          </results>
        </poll>
      </item>
    </items>
    """

    assert parse_bgg_thing(xml_data) == {
        "bggid": "13",
        "name": "Catan",
        "yearpublished": "1995",
        "minage": "10",
        "users_rated": "12345",
        "avg_rating": "7.12",
        "best_count": "3",
        "minplayers": None,
        "maxplayers": None,
        "minplaytime": None,
        "maxplaytime": None,
        "weight": None,
        "categories": [],
        "mechanics": [],
        "image": None,
        "thumbnail": None,
    }


@pytest.mark.asyncio
async def test_search_boardgame_uses_api2_search(bot, mock_http_session, monkeypatch):
    from bot.cogs.BoardGames import BoardGames

    cog = BoardGames(bot)
    ctx = SimpleNamespace(interaction=None, send=AsyncMock())
    bot.logger = logging.getLogger("test")
    bot.config = SimpleNamespace(services=SimpleNamespace(bgg_cookie=None, bgg_api_token=TEST_TOKEN))

    search_params = {}
    search_headers = {}
    thing_params = {}
    thing_headers = {}

    def _callback(url_obj, **kwargs):
        search_params.update(kwargs.get("params", {}))
        search_headers.update(kwargs.get("headers", {}))
        return CallbackResult(
            status=200,
            body="""
            <items total='1'>
              <item type='boardgame' id='13'>
                <name type='primary' value='Catan' />
                <yearpublished value='1995' />
              </item>
            </items>
            """,
        )

    def _thing_callback(url_obj, **kwargs):
        thing_params.update(kwargs.get("params", {}))
        thing_headers.update(kwargs.get("headers", {}))
        return CallbackResult(
            status=200,
            body="""
            <items>
              <item type='boardgame' id='13'>
                <name type='primary' value='Catan' />
                <yearpublished value='1995' />
                <minage value='10' />
                <statistics>
                  <ratings>
                    <usersrated value='12345' />
                    <average value='7.1234' />
                  </ratings>
                </statistics>
                <poll name='suggested_numplayers'>
                  <results numplayers='3'>
                    <result value='Best' numvotes='42' />
                  </results>
                </poll>
              </item>
            </items>
            """,
        )

    mock_http_session.mocked.get(re.compile(rf"^{re.escape(API2_BASE_URL)}search\?.*"), callback=_callback)
    mock_http_session.mocked.get(re.compile(rf"^{re.escape(API2_BASE_URL)}thing\?.*"), callback=_thing_callback)
    send = AsyncMock()
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", send)

    await cog.search_boardgame.callback(cog, ctx, search_query="Catan")

    assert search_params == {"query": "Catan", "type": "boardgame,boardgameexpansion"}
    assert search_headers.get("User-Agent") == BGG_USER_AGENT
    assert thing_params == {"id": "13", "stats": 1}
    assert thing_headers["Accept"] == BGG_API_HEADERS["Accept"]
    embed = send.await_args.kwargs["embed"]
    assert embed.title == "**Catan**"
    assert "**Best Player Count:** 3" in embed.description
    assert embed.footer.text == BGG_CREDIT_FOOTER


def _recorded_requests(mocked):
    recorded = []
    for (method, url), calls in mocked.requests.items():
        recorded.extend((method, str(url), call) for call in calls)
    return recorded


@pytest.mark.asyncio
async def test_search_boardgame_makes_one_request_on_search_401(
    bot, mock_http_session, monkeypatch
):
    from bot.cogs.BoardGames import BoardGames

    cog = BoardGames(bot)
    ctx = SimpleNamespace(interaction=None, send=AsyncMock())
    bot.logger = logging.getLogger("test")
    bot.config = SimpleNamespace(
        services=SimpleNamespace(bgg_cookie=None, bgg_api_token=TEST_TOKEN)
    )

    mock_http_session.mocked.get(
        re.compile(r"^https://boardgamegeek\.com/.*"), status=401, repeat=True
    )
    send = AsyncMock()
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", send)

    await cog.search_boardgame.callback(cog, ctx, search_query="Monopoly")

    recorded = _recorded_requests(mock_http_session.mocked)
    assert len(recorded) == 1
    assert recorded[0][1].startswith(f"{API2_BASE_URL}search")
    send.assert_awaited_once_with(ctx, "Failed to retrieve search results from BGG.")


@pytest.mark.asyncio
async def test_search_bgg_games_returns_status_on_non_200(mock_http_session):
    mock_http_session.mocked.get(
        re.compile(r"^https://boardgamegeek\.com/.*"), status=401, repeat=True
    )

    result = await search_bgg_games(
        mock_http_session.session, "Monopoly", logging.getLogger("test")
    )

    assert result == ([], "xml", 401)
    assert len(_recorded_requests(mock_http_session.mocked)) == 1


@pytest.mark.asyncio
async def test_search_boardgame_preserves_results_when_top_detail_lookup_fails(
    bot, monkeypatch
):
    from bot.cogs.BoardGames import BoardGames

    cog = BoardGames(bot)
    ctx = SimpleNamespace(interaction=None, send=AsyncMock())
    bot.logger = logging.getLogger("test")
    bot.config = SimpleNamespace(services=SimpleNamespace(bgg_cookie=None, bgg_api_token=TEST_TOKEN))

    monkeypatch.setattr(
        "utils.bgg_search.bg_utils.search_bgg_games",
        AsyncMock(
            return_value=(
                [
                    {"bggid": "1406", "name": "Monopoly", "yearpublished": "1935"},
                    {"bggid": "13", "name": "Catan", "yearpublished": "1995"},
                ],
                "xml",
                200,
            )
        ),
    )
    monkeypatch.setattr(
        "utils.bgg_search.bg_utils.fetch_bgg_things",
        AsyncMock(return_value=({}, 403)),
    )
    send = AsyncMock()
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", send)

    await cog.search_boardgame.callback(cog, ctx, search_query="Monopoly")

    embed = send.await_args.kwargs["embed"]
    assert embed.title == "Top 5 search results for 'Monopoly'"
    assert embed.fields[0].name == "Monopoly (1935)"
    assert embed.description == "Could not fetch details for the top result."
    assert embed.footer.text == BGG_CREDIT_FOOTER


@pytest.mark.asyncio
async def test_boardgame_info_uses_api2_thing(bot, mock_http_session, monkeypatch):
    from bot.cogs.BoardGames import BoardGames

    cog = BoardGames(bot)
    ctx = SimpleNamespace(interaction=None, send=AsyncMock())
    bot.logger = logging.getLogger("test")
    bot.config = SimpleNamespace(services=SimpleNamespace(bgg_cookie=None, bgg_api_token=TEST_TOKEN))

    seen_params = {}
    seen_headers = {}

    def _callback(url_obj, **kwargs):
        seen_params.update(kwargs.get("params", {}))
        seen_headers.update(kwargs.get("headers", {}))
        return CallbackResult(
            status=200,
            body="""
            <items>
              <item type='boardgame' id='13'>
                <name type='primary' value='Catan' />
                <yearpublished value='1995' />
                <minage value='10' />
                <statistics>
                  <ratings>
                    <usersrated value='12345' />
                    <average value='7.1234' />
                  </ratings>
                </statistics>
                <poll name='suggested_numplayers'>
                  <results numplayers='3'>
                    <result value='Best' numvotes='42' />
                  </results>
                </poll>
              </item>
            </items>
            """,
        )

    mock_http_session.mocked.get(re.compile(rf"^{re.escape(API2_BASE_URL)}thing\?.*"), callback=_callback)
    send = AsyncMock()
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", send)

    await cog.boardgame_info.callback(cog, ctx, "13")

    assert seen_params == {"id": "13", "stats": 1}
    assert seen_headers == {**BGG_API_HEADERS, "Authorization": f"Bearer {TEST_TOKEN}"}
    embed = send.await_args.kwargs["embed"]
    assert embed.title == "**Catan**"
    assert "**Published:** 1995" in embed.description
    assert "**Best Player Count:** 3" in embed.description
    assert embed.footer.text == BGG_CREDIT_FOOTER


@pytest.mark.asyncio
async def test_boardgame_info_makes_one_request_on_401_with_cookie(
    bot, mock_http_session, monkeypatch
):
    from bot.cogs.BoardGames import BoardGames

    cog = BoardGames(bot)
    ctx = SimpleNamespace(interaction=None, send=AsyncMock())
    bot.logger = logging.getLogger("test")
    bot.config = SimpleNamespace(
        services=SimpleNamespace(bgg_cookie="bb=session-token", bgg_api_token=TEST_TOKEN)
    )

    mock_http_session.mocked.get(
        re.compile(rf"^{re.escape(API2_BASE_URL)}thing\?.*"),
        status=401,
        body="Unauthorized",
        repeat=True,
    )
    send = AsyncMock()
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", send)

    await cog.boardgame_info.callback(cog, ctx, "13")

    recorded = _recorded_requests(mock_http_session.mocked)
    assert len(recorded) == 1
    assert "Cookie" not in recorded[0][2].kwargs["headers"]
    assert "Failed to retrieve game info for 13" in send.await_args.args[1]


@pytest.mark.asyncio
async def test_boardgame_info_reports_friendly_failure_when_lookup_unavailable(bot, monkeypatch):
    from bot.cogs.BoardGames import BoardGames

    cog = BoardGames(bot)
    ctx = SimpleNamespace(interaction=None, send=AsyncMock())
    bot.logger = logging.getLogger("test")
    bot.config = SimpleNamespace(services=SimpleNamespace(bgg_cookie=None, bgg_api_token=TEST_TOKEN))

    monkeypatch.setattr(
        "bot.cogs.BoardGames.bg_utils.fetch_bgg_thing",
        AsyncMock(return_value=(None, 403)),
    )
    send = AsyncMock()
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", send)

    await cog.boardgame_info.callback(cog, ctx, "13")

    send.assert_awaited_once()
    assert "Failed to retrieve game info for 13" in send.await_args.args[1]


# bggid, name, year, age, players, play time, weight, best count, raters, rating, categories,
# mechanics, image, thumbnail
CATAN_ROW = (
    13, "CATAN", 1995, 10, 3, 4, 60, 120, 2.2811, "4", 130000, 7.09, ["Economic"],
    ["Dice Rolling"], "https://cf.geekdo-images.com/catan.jpg", None,
)
BARE_ROW = (13, "Bare", *([None] * 10), [], [], None, None)


@pytest.fixture
def bginfo(bot, mock_http_session, monkeypatch):
    """Run ``bginfo``; ``rows`` are the stored facts, and BGG answers with ``reply``."""
    from bot.cogs.BoardGames import BoardGames

    bot.config.services.bgg_api_token = TEST_TOKEN
    send = AsyncMock()
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", send)
    cog = BoardGames(bot)

    async def _run(game_id, rows=(), **reply):
        bot.db_pool.cursor.fetchall.return_value = list(rows)
        if reply:
            mock_http_session.mocked.get(
                re.compile(rf"^{re.escape(API2_BASE_URL)}thing\?.*"), repeat=True, **reply
            )
        await cog.boardgame_info.callback(
            cog, SimpleNamespace(interaction=None, command="bginfo"), game_id
        )
        send.assert_awaited_once()
        return SimpleNamespace(
            text=send.await_args.args[1] if len(send.await_args.args) > 1 else None,
            embed=send.await_args.kwargs.get("embed"),
            requests=_recorded_requests(mock_http_session.mocked),
        )

    return _run


CATAN_REPLY = {
    "status": 200,
    "body": "<items><item id='13'><name type='primary' value='Catan'/></item></items>",
}


@pytest.mark.asyncio
async def test_bginfo_answers_from_stored_facts_without_calling_bgg(bginfo):
    result = await bginfo("13", rows=[CATAN_ROW], **CATAN_REPLY)

    assert result.requests == []
    assert result.embed.title == "**CATAN**"
    assert result.embed.url == "https://boardgamegeek.com/boardgame/13"
    assert result.embed.image.url == "https://cf.geekdo-images.com/catan.jpg"
    assert result.embed.footer.text == BGG_CREDIT_FOOTER
    assert result.embed.description.split("\n") == [
        "**ID:** 13",
        "**Published:** 1995",
        "**Recommended Age:** 10+",
        "**Players:** 3-4",
        "**Best Player Count:** 4",
        "**Play Time:** 60-120 min",
        "**Complexity:** 2.28 / 5",
        "**Users Rated:** 130000",
        "**Average Rating:** 7.09",
    ]


@pytest.mark.asyncio
async def test_bginfo_card_drops_the_lines_of_missing_facts(bginfo):
    result = await bginfo("13", rows=[BARE_ROW])

    assert result.embed.description == "**ID:** 13"
    assert result.embed.image.url is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("low", "high", "shown"), [(60, 60, "60"), (None, 60, "60"), (60, None, "60"), (30, 60, "30-60")]
)
async def test_bginfo_card_shows_ranges(bginfo, low, high, shown):
    row = (*CATAN_ROW[:4], low, high, low, high, *CATAN_ROW[8:])

    result = await bginfo("13", rows=[row])

    assert f"**Players:** {shown}\n" in result.embed.description
    assert f"**Play Time:** {shown} min\n" in result.embed.description


@pytest.mark.asyncio
async def test_bginfo_asks_bgg_once_when_nothing_is_stored(bginfo):
    result = await bginfo("13", **CATAN_REPLY)

    assert len(result.requests) == 1
    assert result.embed.title == "**Catan**"


@pytest.mark.asyncio
async def test_bginfo_falls_back_to_bgg_when_the_database_read_fails(bot, bginfo):
    bot.db_pool.connection.side_effect = RuntimeError("database down")

    result = await bginfo("13", **CATAN_REPLY)

    assert len(result.requests) == 1
    assert result.embed.title == "**Catan**"


@pytest.fixture
def outdated_facts(bot):
    """The game's stored facts are old and no longer refreshed."""

    async def _execute(sql, params=()):
        current_only = len(params) > 1 and params[1]
        bot.db_pool.cursor.fetchall.return_value = [] if current_only else [CATAN_ROW]

    bot.db_pool.cursor.execute.side_effect = _execute


@pytest.mark.asyncio
async def test_bginfo_asks_bgg_when_the_stored_facts_are_outdated(bginfo, outdated_facts):
    result = await bginfo("13", **CATAN_REPLY)

    assert len(result.requests) == 1
    assert result.embed.title == "**Catan**"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply", [{"status": 500}, {"status": 200, "body": "<html/>"}, {"exception": TimeoutError()}]
)
async def test_bginfo_shows_outdated_facts_when_bgg_does_not_answer(bginfo, outdated_facts, reply):
    result = await bginfo("13", **reply)

    assert result.embed.title == "**CATAN**"


@pytest.mark.asyncio
@pytest.mark.parametrize("game_id", ["abc", "-5", "1,2", "\u00b2"])
async def test_bginfo_asks_for_a_numeric_id(bginfo, game_id):
    result = await bginfo(game_id, **CATAN_REPLY)

    assert "numeric" in result.text
    assert result.requests == []


@pytest.mark.asyncio
async def test_bginfo_id_too_big_to_exist_is_not_found(bginfo):
    result = await bginfo("99999999999", **CATAN_REPLY)

    assert result.text == "Game not found."
    assert result.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [aiohttp.ClientConnectionError("down"), TimeoutError()])
async def test_bginfo_reports_a_network_error_kindly(bginfo, error):
    result = await bginfo("13", exception=error)

    assert result.text == "Failed to retrieve game info for 13."


def test_build_bgg_lookup_headers_uses_public_api_headers():
    assert build_bgg_lookup_headers() == BGG_API_HEADERS


def test_build_bgg_lookup_headers_adds_cookie_when_present():
    headers = build_bgg_lookup_headers("bb=session-token")

    assert headers["Cookie"] == "bb=session-token"
    assert headers["User-Agent"] == BGG_API_HEADERS["User-Agent"]


@pytest.mark.asyncio
async def test_fetch_bgg_thing_uses_public_request_shape(mock_http_session):
    game_id = "13"
    seen_params = {}
    seen_headers = {}

    def _callback(url_obj, **kwargs):
        seen_params.update(kwargs.get("params", {}))
        seen_headers.update(kwargs.get("headers", {}))
        return CallbackResult(
            status=200,
            body="""
            <items>
              <item type='boardgame' id='13'>
                <name type='primary' value='Catan' />
              </item>
            </items>
            """,
        )

    mock_http_session.mocked.get(re.compile(rf"^{re.escape(API2_BASE_URL)}thing\?.*"), callback=_callback)

    game, status = await fetch_bgg_thing(
        mock_http_session.session,
        game_id,
        logging.getLogger("test"),
    )

    assert status == 200
    assert game is not None
    assert game["name"] == "Catan"
    assert seen_params == {"id": game_id, "stats": 1}
    assert seen_headers == BGG_API_HEADERS


@pytest.mark.asyncio
async def test_fetch_bgg_thing_does_not_retry_without_cookie(mock_http_session):
    game_id = "13"
    call_count = 0

    def _callback(url_obj, **kwargs):
        nonlocal call_count
        call_count += 1
        return CallbackResult(status=403, body="Forbidden")

    mock_http_session.mocked.get(re.compile(rf"^{re.escape(API2_BASE_URL)}thing\?.*"), callback=_callback)

    game, status = await fetch_bgg_thing(
        mock_http_session.session,
        game_id,
        logging.getLogger("test"),
    )

    assert game is None
    assert status == 403
    assert call_count == 1


@pytest.mark.asyncio
async def test_fetch_bgg_thing_returns_none_on_parse_failure_200(mock_http_session):
    game_id = "13"

    mock_http_session.mocked.get(
        re.compile(rf"^{re.escape(API2_BASE_URL)}thing\?.*"),
        status=200,
        body="<items><item></items>",
    )

    game, status = await fetch_bgg_thing(
        mock_http_session.session,
        game_id,
        logging.getLogger("test"),
    )

    assert game is None
    assert status == 200


@pytest.mark.asyncio
async def test_bgg_collection_command_private_message(bot, mock_http_session, monkeypatch):
    from bot.cogs.BoardGames import BoardGames

    cog = BoardGames(bot)
    ctx = SimpleNamespace(interaction=None, send=AsyncMock())
    bot.logger = logging.getLogger("test")
    bot.config = SimpleNamespace(services=SimpleNamespace(bgg_cookie=None, bgg_api_token=TEST_TOKEN))

    monkeypatch.setattr(
        "bot.cogs.BoardGames.bg_utils.fetch_bgg_collection",
        AsyncMock(return_value=(None, 403)),
    )
    send = AsyncMock()
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", send)

    await cog.bgg_collection.callback(cog, ctx, "PrivateUser")

    send.assert_awaited_once()
    assert "denied access" in send.await_args.args[1]


@pytest.mark.asyncio
async def test_bgg_collection_command_queued_message(bot, monkeypatch):
    from bot.cogs.BoardGames import BoardGames

    cog = BoardGames(bot)
    ctx = SimpleNamespace(interaction=None, send=AsyncMock())
    bot.logger = logging.getLogger("test")
    bot.config = SimpleNamespace(services=SimpleNamespace(bgg_cookie=None, bgg_api_token=TEST_TOKEN))

    monkeypatch.setattr(
        "bot.cogs.BoardGames.bg_utils.fetch_bgg_collection",
        AsyncMock(return_value=(None, 202)),
    )
    send = AsyncMock()
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", send)

    await cog.bgg_collection.callback(cog, ctx, "QueuedUser")

    send.assert_awaited_once()
    assert "being prepared" in send.await_args.args[1]


@pytest.mark.asyncio
async def test_bgg_collection_command_malformed_response_message(bot, monkeypatch):
    from bot.cogs.BoardGames import BoardGames

    cog = BoardGames(bot)
    ctx = SimpleNamespace(interaction=None, send=AsyncMock())
    bot.logger = logging.getLogger("test")
    bot.config = SimpleNamespace(services=SimpleNamespace(bgg_cookie=None, bgg_api_token=TEST_TOKEN))

    monkeypatch.setattr(
        "bot.cogs.BoardGames.bg_utils.fetch_bgg_collection",
        AsyncMock(return_value=(None, 500)),
    )
    send = AsyncMock()
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", send)

    await cog.bgg_collection.callback(cog, ctx, "BrokenUser")

    send.assert_awaited_once_with(ctx, "Failed to fetch collection.")


@pytest.mark.asyncio
async def test_set_bgg_private_updates_user_flag(mock_db_pool):
    await set_bgg_private(mock_db_pool, logging.getLogger("test"), 42)

    mock_db_pool.connection.assert_called_once()
    mock_db_pool.connection_obj.cursor.assert_called_once()
    mock_db_pool.connection_obj.commit.assert_not_called()
    mock_db_pool.connection_obj.cursor.return_value.__aenter__.return_value.execute.assert_awaited_once_with(
        SET_BGG_PRIVATE_SQL,
        (True, 42),
    )


def _collection_url(username):
    return re.compile(rf"^{re.escape(API2_BASE_URL)}collection\?.*username={username}(&.*)?$")


def _capture_private_marks(monkeypatch):
    called = []

    async def _fake_set_bgg_private(db_pool, logger, user_id, is_private=True):
        called.append((user_id, is_private))

    monkeypatch.setattr("utils.boardgames.set_bgg_private", _fake_set_bgg_private)
    return called


@pytest.mark.asyncio
async def test_process_bgg_users_marks_only_individually_denied_users(
    mock_db_pool, mock_http_session, monkeypatch
):
    mock_http_session.mocked.get(_collection_url("PrivateUser"), status=401, body=b"Unauthorized")
    mock_http_session.mocked.get(_collection_url("PublicUser"), status=200, body="<items></items>")
    cursor = mock_db_pool.connection_obj.cursor.return_value.__aenter__.return_value
    cursor.fetchall.return_value = [(7, "PrivateUser"), (8, "PublicUser")]
    called = _capture_private_marks(monkeypatch)

    summary = await process_bgg_users(
        mock_db_pool,
        mock_http_session.session,
        logging.getLogger("test"),
        api_token=TEST_TOKEN,
        request_delay=0,
    )

    assert called == [(7, True)]
    assert summary["denied"] == 1 and summary["marked_private"] == 1
    cursor.execute.assert_any_await("SELECT id, bgguser FROM get_all_bggusers();")


@pytest.mark.asyncio
async def test_process_bgg_users_aborts_without_token_and_touches_nothing(
    mock_db_pool, mock_http_session, monkeypatch
):
    cursor = mock_db_pool.connection_obj.cursor.return_value.__aenter__.return_value
    called = _capture_private_marks(monkeypatch)

    with pytest.raises(BGGAuthError):
        await process_bgg_users(mock_db_pool, mock_http_session.session, logging.getLogger("test"))

    assert called == []
    cursor.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_bgg_users_does_not_mark_anyone_when_all_requests_denied(
    mock_db_pool, mock_http_session, monkeypatch
):
    mock_http_session.mocked.get(_collection_url("UserA"), status=401, body=b"Unauthorized")
    mock_http_session.mocked.get(_collection_url("UserB"), status=403, body=b"Forbidden")
    cursor = mock_db_pool.connection_obj.cursor.return_value.__aenter__.return_value
    cursor.fetchall.return_value = [(1, "UserA"), (2, "UserB")]
    called = _capture_private_marks(monkeypatch)

    with pytest.raises(BGGAuthError):
        await process_bgg_users(
            mock_db_pool,
            mock_http_session.session,
            logging.getLogger("test"),
            api_token="revoked-token",
            request_delay=0,
        )

    assert called == []


@pytest.mark.asyncio
async def test_process_bgg_users_does_not_mark_private_when_cookie_is_configured(
    mock_db_pool, mock_http_session, monkeypatch
):
    mock_http_session.mocked.get(_collection_url("PrivateUser"), status=403, body=b"Forbidden")
    mock_http_session.mocked.get(_collection_url("PublicUser"), status=200, body="<items></items>")
    cursor = mock_db_pool.connection_obj.cursor.return_value.__aenter__.return_value
    cursor.fetchall.return_value = [(7, "PrivateUser"), (8, "PublicUser")]
    called = _capture_private_marks(monkeypatch)

    summary = await process_bgg_users(
        mock_db_pool,
        mock_http_session.session,
        logging.getLogger("test"),
        cookie_value="bb=session-token",
        api_token=TEST_TOKEN,
        request_delay=0,
    )

    assert called == []
    assert summary["marked_private"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["search_boardgame", "boardgame_info", "bgg_collection"])
async def test_bgg_commands_refuse_without_token(bot, mock_http_session, monkeypatch, command):
    from bot.cogs.BoardGames import BoardGames

    cog = BoardGames(bot)
    ctx = SimpleNamespace(interaction=None, command=command)
    send = AsyncMock()
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", send)

    callback = getattr(cog, command).callback
    if command == "search_boardgame":
        await callback(cog, ctx, search_query="Catan")
    else:
        await callback(cog, ctx, "Catan")

    assert send.await_args.args[1] == BoardGames.MISSING_TOKEN_MESSAGE
    assert mock_http_session.mocked.requests == {}


@pytest.mark.asyncio
async def test_manual_bgg_update_reports_abort_and_changes_nothing(bot, monkeypatch):
    from bot.cogs.BoardGames import BoardGames

    bot.config = SimpleNamespace(services=SimpleNamespace(bgg_cookie=None, bgg_api_token=TEST_TOKEN))
    cog = BoardGames(bot)
    ctx = SimpleNamespace(interaction=None, command="manualbggupdate")
    send = AsyncMock()
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", send)
    monkeypatch.setattr(
        "bot.cogs.BoardGames.bg_utils.process_bgg_users",
        AsyncMock(side_effect=BGGAuthError("BGG rejected every request; check BGG_API_TOKEN.")),
    )
    refresh = AsyncMock()
    monkeypatch.setattr("bot.cogs.BoardGames.refresh_game_facts", refresh, raising=False)

    await cog.manual_bgg_update.callback(cog, ctx)

    assert "aborted, no linked members were changed" in send.await_args.args[1]
    refresh.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "guild", "sentence"),
    [
        (False, None, ""),
        (
            True,
            {"members": 22, "imported": 14, "removed": 2, "failed": 1},
            " Guild import: 14 imported, 2 removed, 1 failed.",
        ),
        (True, None, " Guild import skipped: BGG did not send a complete roster."),
        (True, RuntimeError("boom"), " Guild import failed; the log has the details."),
    ],
)
async def test_manual_bgg_update_reports_the_guild_import(
    bot, monkeypatch, enabled, guild, sentence
):
    from bot.cogs.BoardGames import BoardGames

    bot.config.services.bgg_api_token = TEST_TOKEN
    bot.config.services.bgg_guild_id = 77
    bot.config.services.bgg_guild_import_enabled = enabled
    summary = {"users": 3, "synced": 2, "denied": 0, "marked_private": 0, "failed": 1}
    send = AsyncMock()
    imported = AsyncMock(side_effect=[guild])
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", send)
    monkeypatch.setattr(
        "bot.cogs.BoardGames.bg_utils.process_bgg_users", AsyncMock(return_value=summary)
    )
    monkeypatch.setattr("bot.cogs.BoardGames.import_guild_members", imported)
    monkeypatch.setattr("bot.cogs.BoardGames.remove_imported_except", AsyncMock(return_value=0))
    monkeypatch.setattr("bot.cogs.BoardGames.refresh_game_facts", AsyncMock(return_value={}))
    cog = BoardGames(bot)

    await cog.manual_bgg_update.callback(
        cog, SimpleNamespace(interaction=None, command="manualbggupdate")
    )

    assert send.await_args.args[1] == (
        f"BGG collections updated: 2/3 synced, 0 marked private, 1 failed.{sentence}"
    )
    assert imported.await_count == int(enabled)


def test_manual_bgg_update_is_owner_only():
    from bot.cogs.BoardGames import BoardGames

    checks = BoardGames.manual_bgg_update.checks
    assert any("is_owner" in getattr(check, "__qualname__", "") for check in checks)


@pytest.mark.asyncio
async def test_backfill_skips_marking_private_when_cookie_is_configured(
    mock_db_pool, mock_http_session, monkeypatch
):
    from bot.scripts.backfill_bgg_private import _check_user_and_mark

    username = "PrivateUser"
    url = re.compile(rf"^{re.escape(API2_BASE_URL)}collection\?.*username={username}.*")

    mock_http_session.mocked.get(url, status=401, body=b"Unauthorized")

    called = []

    async def _fake_set_bgg_private(db_conn, logger, user_id, is_private=True):
        called.append((db_conn, user_id, is_private))

    monkeypatch.setattr("bot.scripts.backfill_bgg_private.set_bgg_private", _fake_set_bgg_private)

    result = await _check_user_and_mark(
        mock_db_pool.connection_obj,
        mock_http_session.session,
        7,
        username,
        cookie_value="bb=session-token",
        dry_run=False,
    )

    assert result == (7, username, 401, False)
    assert called == []


def test_build_bgg_lookup_headers_adds_bearer_token():
    headers = build_bgg_lookup_headers(api_token=" tok-123 ")

    assert headers["Authorization"] == "Bearer tok-123"
    assert "Authorization" not in BGG_API_HEADERS


def test_build_bgg_lookup_headers_ignores_blank_token():
    assert build_bgg_lookup_headers(api_token="   ") == BGG_API_HEADERS


@pytest.mark.asyncio
async def test_search_and_thing_send_bearer_token(mock_http_session):
    seen = []

    def _callback(url_obj, **kwargs):
        seen.append(kwargs.get("headers", {}))
        return CallbackResult(status=200, body="<items><item id='13'><name type='primary' value='Catan'/></item></items>")

    mock_http_session.mocked.get(re.compile(rf"^{re.escape(API2_BASE_URL)}search\?.*"), callback=_callback)
    mock_http_session.mocked.get(re.compile(rf"^{re.escape(API2_BASE_URL)}thing\?.*"), callback=_callback)
    logger = logging.getLogger("test")

    games, source, status = await search_bgg_games(mock_http_session.session, "Catan", logger, api_token="tok")
    game, thing_status = await fetch_bgg_thing(mock_http_session.session, "13", logger, api_token="tok")

    assert (source, status, thing_status) == ("xml", 200, 200)
    assert games[0]["name"] == "Catan" and game["name"] == "Catan"
    assert [h.get("Authorization") for h in seen] == ["Bearer tok", "Bearer tok"]


@pytest.mark.asyncio
async def test_fetch_bgg_collection_sends_bearer_token(mock_http_session):
    seen_headers = {}

    def _callback(url_obj, **kwargs):
        seen_headers.update(kwargs.get("headers", {}))
        return CallbackResult(status=200, body="<items></items>")

    mock_http_session.mocked.get(re.compile(rf"^{re.escape(API2_BASE_URL)}collection\?.*"), callback=_callback)

    body, status = await fetch_bgg_collection(
        "someone", logging.getLogger("test"), mock_http_session.session, api_token="tok"
    )

    assert status == 200
    assert seen_headers["Authorization"] == "Bearer tok"
    assert "Cookie" not in seen_headers


INVALID_USER_BODY = (
    "<?xml version='1.0' encoding='utf-8' standalone='yes'?>"
    "<errors><error><message>Invalid username specified</message></error></errors>"
)


def _status_sequence(statuses, body="<items></items>"):
    remaining = list(statuses)
    calls = []

    def _callback(url_obj, **kwargs):
        calls.append(url_obj)
        status = remaining.pop(0) if remaining else statuses[-1]
        return CallbackResult(status=status, body=body if status == 200 else "Queued")

    return _callback, calls


def test_parse_bgg_error_reads_first_message():
    assert parse_bgg_error(INVALID_USER_BODY) == "Invalid username specified"


def test_parse_bgg_error_returns_none_without_errors_or_on_bad_xml():
    assert parse_bgg_error("<items totalitems='0'/>") is None
    assert parse_bgg_error("<errors><error>") is None


@pytest.mark.asyncio
async def test_fetch_bgg_collection_waits_out_queued_202s(mock_http_session, monkeypatch):
    callback, calls = _status_sequence([202] * 6 + [200])
    mock_http_session.mocked.get(_collection_url("Queued"), callback=callback, repeat=True)
    sleep = AsyncMock()
    monkeypatch.setattr("utils.boardgames.asyncio.sleep", sleep)

    body, status = await fetch_bgg_collection(
        "Queued",
        logging.getLogger("test"),
        mock_http_session.session,
        queued_attempts=QUEUED_ATTEMPTS,
    )

    assert (body, status) == ("<items></items>", 200)
    assert len(calls) == 7
    assert [c.args[0] for c in sleep.await_args_list] == [5] * 6


@pytest.mark.asyncio
async def test_fetch_bgg_collection_gives_up_after_queued_budget(mock_http_session, monkeypatch):
    callback, calls = _status_sequence([202])
    mock_http_session.mocked.get(_collection_url("Queued"), callback=callback, repeat=True)
    sleep = AsyncMock()
    monkeypatch.setattr("utils.boardgames.asyncio.sleep", sleep)

    result = await fetch_bgg_collection(
        "Queued",
        logging.getLogger("test"),
        mock_http_session.session,
        queued_attempts=QUEUED_ATTEMPTS,
    )

    assert result == (None, 202)
    assert len(calls) == QUEUED_ATTEMPTS == 7
    assert [c.args[0] for c in sleep.await_args_list] == [5] * 6


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "delay"), [(429, 2.0), (503, 2.0)])
async def test_fetch_bgg_collection_retryable_errors_ignore_queued_budget(
    mock_http_session, monkeypatch, status, delay
):
    callback, calls = _status_sequence([status])
    mock_http_session.mocked.get(_collection_url("Busy"), callback=callback, repeat=True)
    sleep = AsyncMock()
    monkeypatch.setattr("utils.boardgames.asyncio.sleep", sleep)

    result = await fetch_bgg_collection(
        "Busy",
        logging.getLogger("test"),
        mock_http_session.session,
        max_attempts=2,
        queued_attempts=QUEUED_ATTEMPTS,
    )

    assert result == (None, status)
    assert len(calls) == 2
    assert [c.args[0] for c in sleep.await_args_list] == [delay, delay**2]


@pytest.mark.asyncio
async def test_bgg_collection_command_reports_unknown_user(bot, mock_http_session, monkeypatch):
    from bot.cogs.BoardGames import BoardGames

    bot.config = SimpleNamespace(
        services=SimpleNamespace(bgg_cookie=None, bgg_api_token=TEST_TOKEN)
    )
    cog = BoardGames(bot)
    ctx = SimpleNamespace(interaction=None)
    mock_http_session.mocked.get(_collection_url("NoSuchUser"), status=200, body=INVALID_USER_BODY)
    send = AsyncMock()
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", send)

    await cog.bgg_collection.callback(cog, ctx, "NoSuchUser")

    send.assert_awaited_once_with(ctx, "BGG has no user named NoSuchUser.")


@pytest.mark.asyncio
async def test_bgg_collection_command_reports_other_bgg_error(bot, mock_http_session, monkeypatch):
    from bot.cogs.BoardGames import BoardGames

    bot.config = SimpleNamespace(
        services=SimpleNamespace(bgg_cookie=None, bgg_api_token=TEST_TOKEN)
    )
    cog = BoardGames(bot)
    ctx = SimpleNamespace(interaction=None)
    mock_http_session.mocked.get(
        _collection_url("Someone"),
        status=200,
        body="<errors><error><message>Rate limit exceeded</message></error></errors>",
    )
    send = AsyncMock()
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", send)

    await cog.bgg_collection.callback(cog, ctx, "Someone")

    send.assert_awaited_once_with(ctx, "BGG returned an error: Rate limit exceeded")


@pytest.mark.asyncio
async def test_bgg_collection_command_reports_empty_collection(bot, mock_http_session, monkeypatch):
    from bot.cogs.BoardGames import BoardGames

    bot.config = SimpleNamespace(
        services=SimpleNamespace(bgg_cookie=None, bgg_api_token=TEST_TOKEN)
    )
    cog = BoardGames(bot)
    ctx = SimpleNamespace(interaction=None)
    mock_http_session.mocked.get(
        _collection_url("EmptyShelf"), status=200, body='<items totalitems="0"/>'
    )
    send = AsyncMock()
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", send)

    await cog.bgg_collection.callback(cog, ctx, "EmptyShelf")

    send.assert_awaited_once_with(ctx, "EmptyShelf's collection has no board games.")


@pytest.mark.asyncio
async def test_bgg_collection_command_uses_queued_budget(bot, monkeypatch):
    from bot.cogs.BoardGames import BoardGames

    bot.config = SimpleNamespace(
        services=SimpleNamespace(bgg_cookie=None, bgg_api_token=TEST_TOKEN)
    )
    cog = BoardGames(bot)
    fetch = AsyncMock(return_value=(None, 202))
    monkeypatch.setattr("bot.cogs.BoardGames.bg_utils.fetch_bgg_collection", fetch)
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", AsyncMock())

    await cog.bgg_collection.callback(cog, SimpleNamespace(interaction=None), "Queued")

    assert fetch.await_args.kwargs["queued_attempts"] == QUEUED_ATTEMPTS


@pytest.mark.asyncio
async def test_process_bgg_users_counts_unknown_user_failed_with_queued_budget(
    mock_db_pool, mock_http_session, monkeypatch
):
    mock_http_session.mocked.get(_collection_url("NoSuchUser"), status=200, body=INVALID_USER_BODY)
    cursor = mock_db_pool.connection_obj.cursor.return_value.__aenter__.return_value
    cursor.fetchall.return_value = [(3, "NoSuchUser")]
    called = _capture_private_marks(monkeypatch)
    fetch_kwargs = {}
    real_fetch = fetch_bgg_collection

    async def _spy(*args, **kwargs):
        fetch_kwargs.update(kwargs)
        return await real_fetch(*args, **kwargs)

    monkeypatch.setattr("utils.boardgames.fetch_bgg_collection", _spy)

    summary = await process_bgg_users(
        mock_db_pool,
        mock_http_session.session,
        logging.getLogger("test"),
        api_token=TEST_TOKEN,
        request_delay=0,
    )

    assert summary["failed"] == 1 and summary["synced"] == 0
    assert called == []
    assert fetch_kwargs["queued_attempts"] == QUEUED_ATTEMPTS


@pytest.mark.asyncio
async def test_backfill_leaves_imported_members_out(monkeypatch):
    from bot.scripts import backfill_bgg_private as backfill

    connection = MagicMock()
    connection.cursor.return_value.fetchall.return_value = []
    monkeypatch.setattr(backfill, "_get_db_conn", lambda config: connection)
    monkeypatch.setattr(
        backfill,
        "Config",
        lambda: SimpleNamespace(services=SimpleNamespace(bgg_api_token=TEST_TOKEN, bgg_cookie=None)),
    )

    await backfill.main(dry_run=True)

    (sql,) = connection.cursor.return_value.execute.call_args.args
    assert "NOT isimported" in sql


@pytest.mark.asyncio
async def test_backfill_keeps_one_queued_attempt(mock_db_pool, monkeypatch):
    from bot.scripts.backfill_bgg_private import _check_user_and_mark

    fetch = AsyncMock(return_value=(None, 202))
    monkeypatch.setattr("bot.scripts.backfill_bgg_private.fetch_bgg_collection", fetch)

    result = await _check_user_and_mark(
        mock_db_pool.connection_obj, AsyncMock(), 7, "Queued", api_token=TEST_TOKEN
    )

    assert result == (7, "Queued", 202, False)
    assert fetch.await_args.kwargs["queued_attempts"] == 1


@pytest.mark.asyncio
async def test_listboardgames_embed_credits_bgg(bot, monkeypatch):
    from bot.cogs.Database import Database

    cog = Database(bot)
    row = (1, 2, "Ben", "Catan", 13, 7.1, *([None] * 9), 3, 4, 90, 12)
    cursor = bot.db_pool.connection_obj.cursor.return_value.__aenter__.return_value
    cursor.fetchall.return_value = [row]
    send = AsyncMock()
    monkeypatch.setattr("bot.cogs.Database.send_for_context", send)

    await cog.list_board_games.callback(cog, SimpleNamespace(interaction=None), "c")

    embed = send.await_args.kwargs["embed"]
    assert embed.footer.text == BGG_CREDIT_FOOTER
