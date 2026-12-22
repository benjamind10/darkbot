import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from utils.bgg_search import fallback_queries, find_bgg_games, normalize_title
from utils.boardgames import (
    BGG_CREDIT_FOOTER,
    fetch_bgg_things,
    parse_bgg_things,
    search_bgg_games,
)

LOGGER = logging.getLogger("tests.bgg_search")


def _game(bggid, name):
    return {"bggid": bggid, "name": name, "yearpublished": "2000"}


def _detail(bggid, name, rated):
    return {
        "bggid": bggid,
        "name": name,
        "yearpublished": "2000",
        "minage": "8",
        "users_rated": str(rated),
        "avg_rating": "7.00",
        "best_count": "4",
        "minplayers": 2,
        "maxplayers": 4,
        "minplaytime": 30,
        "maxplaytime": 60,
        "weight": 2.5,
        "categories": [],
        "mechanics": [],
        "image": "https://cf.geekdo-images.com/cover.jpg",
        "thumbnail": None,
    }


@pytest.fixture
def bgg(monkeypatch):
    """Fake BGG: ``results`` maps a query to its games, ``ratings`` a BGG id to its rating count."""
    fake = SimpleNamespace(results={}, ratings={}, queries=[], thing_calls=[], thing_status=200)

    async def search(session, query, logger, api_token=None):
        fake.queries.append(query)
        result = fake.results.get(query, [])
        return ([], "xml", result) if isinstance(result, int) else (result, "xml", 200)

    async def things(session, ids, logger, api_token=None):
        fake.thing_calls.append(ids)
        if fake.thing_status != 200:
            return {}, fake.thing_status
        names = {g["bggid"]: g["name"] for r in fake.results.values() if r != 429 for g in r}
        return {i: _detail(i, names[i], fake.ratings.get(i, 0)) for i in ids}, 200

    monkeypatch.setattr("utils.bgg_search.FALLBACK_DELAY", 0)
    monkeypatch.setattr("utils.bgg_search.bg_utils.search_bgg_games", search)
    monkeypatch.setattr("utils.bgg_search.bg_utils.fetch_bgg_things", things)
    return fake


async def _find(query):
    games, details, status = await find_bgg_games(object(), query, LOGGER)
    return [g["bggid"] for g in games], details, status


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("The King's Dilemma", "kings dilemma"),
        ("Kin'gs  Dilemma", "kings dilemma"),
        ("Brass: Birmingham", "brass birmingham"),
        ("Orléans", "orleans"),
        ("The", "the"),
    ],
)
def test_normalize_title(raw, expected):
    assert normalize_title(raw) == expected


@pytest.mark.asyncio
async def test_exact_title_beats_alphabetical_and_popular(bgg):
    bgg.results["monopoly"] = [
        _game("2740", "Aero Monopoly"),
        _game("17250", "Monopoly"),
        _game("1406", "Monopoly"),
        _game("5", "Monopoly Deal"),
    ]
    bgg.ratings = {"2740": 5, "17250": 40, "1406": 40000, "5": 90000}
    ids, _, status = await _find("monopoly")
    assert (ids, status) == (["1406", "17250", "5", "2740"], 200)
    assert bgg.queries == ["monopoly"]


@pytest.mark.asyncio
async def test_exact_title_survives_the_twenty_game_shortlist(bgg):
    bgg.results["catan"] = [_game(str(i), f"A{i} Catan") for i in range(100, 150)]
    bgg.results["catan"].append(_game("13", "CATAN"))
    ids, _, _ = await _find("catan")
    assert ids[0] == "13"
    assert len(bgg.thing_calls) == 1 and len(bgg.thing_calls[0]) == 20


@pytest.mark.asyncio
async def test_game_listed_under_two_names_appears_once(bgg):
    bgg.results["catan"] = [_game("13", "Settlers of Catan"), _game("13", "Catan")]
    ids, _, _ = await _find("catan")
    assert ids == ["13"]


@pytest.mark.asyncio
async def test_misplaced_apostrophe_falls_back_to_closest_title(bgg):
    bgg.results["dilemma"] = [_game("1", "Auto Dilemma"), _game("245655", "The King's Dilemma")]
    bgg.ratings = {"1": 99999}
    ids, _, status = await _find("Kin'gs Dilemma")
    assert ids[0] == "245655" and status == 200


@pytest.mark.asyncio
async def test_fallback_keeps_looking_past_a_weak_match(bgg):
    bgg.results["glomhav"] = [_game("1", "Glomha")]
    bgg.results["glo"] = [_game("174430", "Gloomhaven")]
    bgg.ratings = {"1": 99999}
    ids, _, _ = await _find("glomhaven")
    assert ids[0] == "174430"


@pytest.mark.asyncio
async def test_unrelated_fallback_hits_are_dropped(bgg):
    bgg.results["zzyz"] = [_game("1", "Zzyzx Road Trip Extravaganza")]
    ids, details, status = await _find("zzyzwobble")
    assert (ids, details, status) == ([], {}, 200)
    assert bgg.thing_calls == []


@pytest.mark.asyncio
async def test_rate_limit_during_fallback_is_reported_not_called_empty(bgg):
    bgg.results["wings"] = 429
    ids, _, status = await _find("Wingspn")
    assert (ids, status) == ([], 429)


@pytest.mark.asyncio
async def test_rate_limit_after_a_usable_match_keeps_it(bgg):
    bgg.results["wings"] = [_game("1", "Wingspan Asia")]
    bgg.results["wing"] = 429
    ids, _, status = await _find("Wingspn")
    assert (ids, status) == (["1"], 200)


@pytest.mark.asyncio
async def test_bgsearch_explains_a_rate_limit(bot, bgg, monkeypatch):
    from bot.cogs.BoardGames import BoardGames

    bot.config.services.bgg_api_token = "token"
    send = AsyncMock()
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", send)
    bgg.results["catan"] = 429
    cog = BoardGames(bot)
    ctx = SimpleNamespace(interaction=None, command="bgsearch")
    await cog.search_boardgame.callback(cog, ctx, search_query="catan")
    assert "limiting requests" in send.await_args.args[1]


@pytest.mark.asyncio
async def test_failed_detail_lookup_keeps_title_order(bgg):
    bgg.results["monopoly"] = [_game("2740", "Aero Monopoly"), _game("1406", "Monopoly")]
    bgg.thing_status = 429
    ids, details, status = await _find("monopoly")
    assert (ids, details, status) == (["1406", "2740"], {}, 200)


def test_fallback_queries_are_bounded_and_skip_the_original():
    assert fallback_queries("wingspn") == ["wings", "wing", "win"]
    assert "dilemma" in fallback_queries("Kin'gs Dilemma")
    assert len(fallback_queries("one very long mistyped boardgame title")) <= 5
    assert fallback_queries("!!!") == []


def test_parse_bgg_things_keys_by_id():
    xml = "<items><item id='1'><name type='primary' value='A'/></item><item id='2'><name type='primary' value='B'/></item></items>"
    assert {k: v["name"] for k, v in parse_bgg_things(xml).items()} == {"1": "A", "2": "B"}
    assert parse_bgg_things("<broken") == {}


@pytest.mark.asyncio
async def test_bgsearch_shows_best_match_and_others(bot, bgg, monkeypatch):
    from bot.cogs.BoardGames import BoardGames

    bot.config.services.bgg_api_token = "token"
    send = AsyncMock()
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", send)
    bgg.results["monopoly"] = [_game("2740", "Aero Monopoly"), _game("1406", "Monopoly")]
    cog = BoardGames(bot)
    ctx = SimpleNamespace(interaction=None, command="bgsearch")
    await cog.search_boardgame.callback(cog, ctx, search_query="monopoly")

    embed = send.await_args.kwargs["embed"]
    assert embed.title == "**Monopoly**"
    assert embed.url == "https://boardgamegeek.com/boardgame/1406"
    assert embed.image.url == "https://cf.geekdo-images.com/cover.jpg"
    assert "**Complexity:** 2.50 / 5" in embed.description
    assert embed.fields[0].value == "Aero Monopoly (2000) - ID 2740"
    assert embed.footer.text == BGG_CREDIT_FOOTER


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [aiohttp.ServerDisconnectedError(), TimeoutError()])
async def test_network_errors_return_empty_results(error):
    session = SimpleNamespace(get=MagicMock(side_effect=error))
    assert await fetch_bgg_things(session, ["1"], LOGGER) == ({}, None)
    assert await search_bgg_games(session, "catan", LOGGER) == ([], "xml", None)
