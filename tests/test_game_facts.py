import logging
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
from aioresponses import CallbackResult
from utils.boardgames import API2_BASE_URL, SYNC_BACKOFF, SYNC_REQUEST_DELAY, parse_bgg_things
from utils.game_facts import (
    FACTS_MAX_AGE_DAYS,
    NEEDS_FACTS_SQL,
    STORE_FACTS_SQL,
    STORED_FACTS_SQL,
    refresh_game_facts,
    stored_game_facts,
)

LOG = logging.getLogger("tests.game_facts")
TOKEN = "test-token"
THING_URL = re.compile(rf"^{re.escape(API2_BASE_URL)}thing\?.*")

CATAN = """
<item type="boardgame" id="13">
  <thumbnail>https://cf.geekdo-images.com/thumb/catan.jpg</thumbnail>
  <image>https://cf.geekdo-images.com/original/catan.jpg</image>
  <name type="primary" sortindex="1" value="CATAN"/>
  <name type="alternate" sortindex="1" value="Settlers of Catan"/>
  <yearpublished value="1995"/>
  <minplayers value="3"/>
  <maxplayers value="4"/>
  <poll name="suggested_numplayers" title="User Suggested Number of Players" totalvotes="2000">
    <results numplayers="3"><result value="Best" numvotes="500"/></results>
    <results numplayers="4"><result value="Best" numvotes="1300"/></results>
    <results numplayers="4+"><result value="Best" numvotes="20"/></results>
  </poll>
  <playingtime value="120"/>
  <minplaytime value="60"/>
  <maxplaytime value="120"/>
  <minage value="10"/>
  <link type="boardgamecategory" id="1021" value="Economic"/>
  <link type="boardgamecategory" id="1026" value="Negotiation"/>
  <link type="boardgamemechanic" id="2072" value="Dice Rolling"/>
  <link type="boardgamedesigner" id="11" value="Klaus Teuber"/>
  <statistics page="1">
    <ratings>
      <usersrated value="130000"/>
      <average value="7.08912"/>
      <averageweight value="2.2811"/>
    </ratings>
  </statistics>
</item>
"""
BARE = '<item type="boardgame" id="99"><name type="primary" value="Bare"/></item>'


def _xml(*items):
    return f"<items>{''.join(items)}</items>"


def _item(bggid):
    return f'<item type="boardgame" id="{bggid}"><name type="primary" value="G{bggid}"/></item>'


@pytest.fixture
def sleep(monkeypatch):
    fake = AsyncMock()
    monkeypatch.setattr("utils.game_facts.asyncio.sleep", fake)
    return fake


@pytest.fixture
def bgg(mock_http_session):
    """Fake BGG: describes every id except ``missing``; ``statuses`` are used up first."""
    fake = SimpleNamespace(requests=[], statuses=[], missing=set())

    def _callback(url, **kwargs):
        ids = kwargs["params"]["id"].split(",")
        fake.requests.append(ids)
        status = fake.statuses.pop(0) if fake.statuses else 200
        if isinstance(status, Exception):
            raise status
        body = _xml(*(_item(i) for i in ids if i not in fake.missing))
        return CallbackResult(status=status, body=body if status == 200 else "")

    mock_http_session.mocked.get(THING_URL, callback=_callback, repeat=True)
    return fake


def _needs(pool, count):
    pool.cursor.fetchall.return_value = [(i,) for i in range(1, count + 1)]


def _stored_ids(pool):
    """The BGG ids of each stored batch."""
    batches = []
    for call in pool.cursor.executemany.await_args_list:
        assert call.args[0] == STORE_FACTS_SQL
        batches.append([row[0] for row in call.args[1]])
    return batches


def _sleeps(sleep):
    return [c.args[0] for c in sleep.await_args_list]


async def _refresh(pool, http):
    return await refresh_game_facts(pool, http.session, LOG, TOKEN)


@pytest.mark.asyncio
async def test_batches_of_twenty_with_a_delay_before_each(
    mock_db_pool, mock_http_session, bgg, sleep
):
    _needs(mock_db_pool, 41)

    result = await _refresh(mock_db_pool, mock_http_session)

    assert [len(ids) for ids in bgg.requests] == [20, 20, 1]
    assert [i for ids in bgg.requests for i in ids] == [str(i) for i in range(1, 42)]
    assert _sleeps(sleep) == [SYNC_REQUEST_DELAY] * 3
    assert result == {"needed": 41, "stored": 41, "unanswered": 0}
    assert [len(ids) for ids in _stored_ids(mock_db_pool)] == [20, 20, 1]


@pytest.mark.asyncio
async def test_no_game_needing_facts_makes_no_request(mock_db_pool, mock_http_session, bgg, sleep):
    _needs(mock_db_pool, 0)

    result = await _refresh(mock_db_pool, mock_http_session)

    assert result == {"needed": 0, "stored": 0, "unanswered": 0}
    assert bgg.requests == []
    sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_asks_for_missing_facts_first_then_the_oldest(
    mock_db_pool, mock_http_session, bgg, sleep
):
    _needs(mock_db_pool, 1)

    await _refresh(mock_db_pool, mock_http_session)

    mock_db_pool.cursor.execute.assert_awaited_once_with(NEEDS_FACTS_SQL, (FACTS_MAX_AGE_DAYS,))
    assert "ORDER BY g.fetchedat NULLS FIRST" in NEEDS_FACTS_SQL
    assert FACTS_MAX_AGE_DAYS == 30


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [429, 503, aiohttp.ClientConnectionError("down")])
async def test_failed_batch_is_stored_after_one_backoff(
    mock_db_pool, mock_http_session, bgg, sleep, failure
):
    _needs(mock_db_pool, 2)
    bgg.statuses = [failure]

    result = await _refresh(mock_db_pool, mock_http_session)

    assert bgg.requests == [["1", "2"]] * 2
    assert _sleeps(sleep) == [SYNC_REQUEST_DELAY, SYNC_BACKOFF, SYNC_REQUEST_DELAY]
    assert result == {"needed": 2, "stored": 2, "unanswered": 0}


@pytest.mark.asyncio
async def test_third_failure_ends_the_pass_and_keeps_stored_batches(
    mock_db_pool, mock_http_session, bgg, sleep
):
    _needs(mock_db_pool, 41)
    bgg.statuses = [200, 429, 429, 429]

    result = await _refresh(mock_db_pool, mock_http_session)

    assert len(bgg.requests) == 4
    assert _stored_ids(mock_db_pool) == [list(range(1, 21))]
    assert result == {"needed": 41, "stored": 20, "unanswered": 0}
    assert _sleeps(sleep)[-1] == SYNC_REQUEST_DELAY


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_rejected_token_ends_the_pass_at_once(
    mock_db_pool, mock_http_session, bgg, sleep, status
):
    _needs(mock_db_pool, 41)
    bgg.statuses = [status]

    result = await _refresh(mock_db_pool, mock_http_session)

    assert len(bgg.requests) == 1
    assert _sleeps(sleep) == [SYNC_REQUEST_DELAY]
    assert result == {"needed": 41, "stored": 0, "unanswered": 0}


@pytest.mark.asyncio
async def test_game_left_out_of_a_reply_is_unanswered_and_untouched(
    mock_db_pool, mock_http_session, bgg, sleep
):
    _needs(mock_db_pool, 20)
    bgg.missing = {"7"}

    result = await _refresh(mock_db_pool, mock_http_session)

    assert result == {"needed": 20, "stored": 19, "unanswered": 1}
    assert _stored_ids(mock_db_pool) == [[i for i in range(1, 21) if i != 7]]
    executed = [c.args[0] for c in mock_db_pool.cursor.execute.await_args_list]
    assert executed == [NEEDS_FACTS_SQL]


@pytest.mark.asyncio
async def test_reply_describing_no_game_stores_nothing(mock_db_pool, mock_http_session, bgg, sleep):
    _needs(mock_db_pool, 1)
    bgg.missing = {"1"}

    result = await _refresh(mock_db_pool, mock_http_session)

    assert result == {"needed": 1, "stored": 0, "unanswered": 1}
    mock_db_pool.cursor.executemany.assert_not_awaited()


def _columns(sql, pattern):
    return [c.strip() for c in re.search(pattern, sql, re.S).group(1).split(",")]


async def _round_trip(pool, http, sleep, xml, ids):
    """Store a BGG reply, then read the stored values back by column name."""
    pool.cursor.fetchall.return_value = [(i,) for i in ids]
    http.mocked.get(THING_URL, status=200, body=xml)
    await _refresh(pool, http)

    written = _columns(STORE_FACTS_SQL, r"INSERT INTO bgg_games \((.*?)\)")
    read = _columns(STORED_FACTS_SQL, r"SELECT (.*?)\s+FROM bgg_games")
    stored = pool.cursor.executemany.await_args.args[1]
    assert all(len(row) == STORE_FACTS_SQL.count("%s") for row in stored)
    by_name = [dict(zip(written, row, strict=False)) for row in stored]
    pool.cursor.fetchall.return_value = [tuple(row[c] for c in read) for row in by_name]
    return by_name, await stored_game_facts(pool, ids)


@pytest.mark.asyncio
async def test_stored_facts_read_back_the_same_as_parsed(mock_db_pool, mock_http_session, sleep):
    xml = _xml(CATAN, BARE)

    _, facts = await _round_trip(mock_db_pool, mock_http_session, sleep, xml, [13, 99])

    assert facts == parse_bgg_things(xml)
    assert facts["13"] == {
        "bggid": "13",
        "name": "CATAN",
        "yearpublished": "1995",
        "minage": "10",
        "users_rated": "130000",
        "avg_rating": "7.09",
        "best_count": "4",
        "minplayers": 3,
        "maxplayers": 4,
        "minplaytime": 60,
        "maxplaytime": 120,
        "weight": 2.2811,
        "categories": ["Economic", "Negotiation"],
        "mechanics": ["Dice Rolling"],
        "image": "https://cf.geekdo-images.com/original/catan.jpg",
        "thumbnail": "https://cf.geekdo-images.com/thumb/catan.jpg",
    }
    sql, params = mock_db_pool.cursor.execute.await_args.args
    assert (sql, params) == (STORED_FACTS_SQL, ([13, 99], False, 30))


@pytest.mark.asyncio
async def test_zero_from_bgg_is_stored_as_unknown(mock_db_pool, mock_http_session, sleep):
    item = """
    <item type="boardgame" id="5">
      <image/>
      <name type="primary" value="Unrated"/>
      <yearpublished value="0"/><minage value="0"/>
      <minplayers value="0"/><maxplayers value="0"/>
      <minplaytime value="0"/><maxplaytime value="0"/>
      <poll name="suggested_numplayers" totalvotes="0">
        <results numplayers="1"><result value="Best" numvotes="0"/></results>
        <results numplayers="2"><result value="Best" numvotes="0"/></results>
      </poll>
      <statistics><ratings>
        <usersrated value="0"/><average value="0"/><averageweight value="0"/>
      </ratings></statistics>
    </item>
    """

    rows, facts = await _round_trip(mock_db_pool, mock_http_session, sleep, _xml(item), [5])

    known = {"bggid": 5, "name": "Unrated", "usersrated": 0, "categories": [], "mechanics": []}
    assert {k: v for k, v in rows[0].items() if v is not None} == known
    assert facts == parse_bgg_things(_xml(item))
    assert facts["5"]["weight"] is None and facts["5"]["image"] is None
    assert facts["5"]["best_count"] == "N/A"


@pytest.mark.asyncio
async def test_best_count_above_the_box_maximum_is_kept(mock_db_pool, mock_http_session, sleep):
    item = """
    <item type="boardgame" id="6"><name type="primary" value="Party"/>
      <poll name="suggested_numplayers"><results numplayers="4+">
        <result value="Best" numvotes="3"/></results></poll></item>
    """

    rows, facts = await _round_trip(mock_db_pool, mock_http_session, sleep, _xml(item), [6])

    assert rows[0]["bestplayers"] == facts["6"]["best_count"] == "4+"


@pytest.mark.asyncio
async def test_storing_replaces_the_old_row_and_restarts_its_age():
    updated = STORE_FACTS_SQL.split("DO UPDATE SET")[1]
    columns = _columns(STORE_FACTS_SQL, r"INSERT INTO bgg_games \((.*?)\)")

    assert "ON CONFLICT (bggid)" in STORE_FACTS_SQL
    for column in set(columns) - {"bggid", "fetchedat"}:
        assert re.search(rf"\b{column}\s*= EXCLUDED\.{column}\b", updated), column
    assert re.search(r"fetchedat\s*= CURRENT_TIMESTAMP", updated)
