"""Facts about each library game (complexity, best player count, cover), stored in Postgres."""

import asyncio

from utils import boardgames as bg_utils

FACTS_MAX_AGE_DAYS = 30
FETCH_ATTEMPTS = 3

# Parameters: (oldest allowed age in days). Rows: (bggid).
NEEDS_FACTS_SQL = """
SELECT library.bggid
FROM (SELECT DISTINCT bggid FROM boardgames) library
LEFT JOIN bgg_games g ON g.bggid = library.bggid
WHERE g.bggid IS NULL
   OR g.fetchedat < CURRENT_TIMESTAMP - make_interval(days => %s::integer)
ORDER BY g.fetchedat NULLS FIRST, library.bggid;
"""

# Both statements below list the columns in this order.
FACT_COLUMNS = (
    "bggid",
    "name",
    "yearpublished",
    "minage",
    "minplayers",
    "maxplayers",
    "minplaytime",
    "maxplaytime",
    "weight",
    "bestplayers",
    "usersrated",
    "avgrating",
    "categories",
    "mechanics",
    "image",
    "thumbnail",
)

STORE_FACTS_SQL = """
INSERT INTO bgg_games (bggid, name, yearpublished, minage, minplayers, maxplayers, minplaytime,
                       maxplaytime, weight, bestplayers, usersrated, avgrating, categories,
                       mechanics, image, thumbnail)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::text[], %s::text[], %s, %s)
ON CONFLICT (bggid) DO UPDATE SET
    name          = EXCLUDED.name,
    yearpublished = EXCLUDED.yearpublished,
    minage        = EXCLUDED.minage,
    minplayers    = EXCLUDED.minplayers,
    maxplayers    = EXCLUDED.maxplayers,
    minplaytime   = EXCLUDED.minplaytime,
    maxplaytime   = EXCLUDED.maxplaytime,
    weight        = EXCLUDED.weight,
    bestplayers   = EXCLUDED.bestplayers,
    usersrated    = EXCLUDED.usersrated,
    avgrating     = EXCLUDED.avgrating,
    categories    = EXCLUDED.categories,
    mechanics     = EXCLUDED.mechanics,
    image         = EXCLUDED.image,
    thumbnail     = EXCLUDED.thumbnail,
    fetchedat     = CURRENT_TIMESTAMP;
"""

# Facts are current while the sync still refreshes them, or until they reach the oldest allowed age.
# Parameters: (BGG ids as a list, whether to return only current facts, oldest allowed age in days).
STORED_FACTS_SQL = """
SELECT bggid, name, yearpublished, minage, minplayers, maxplayers, minplaytime, maxplaytime,
       weight, bestplayers, usersrated, avgrating, categories, mechanics, image, thumbnail
FROM bgg_games
WHERE bggid = ANY(%s::integer[])
  AND (NOT %s::boolean
       OR fetchedat >= CURRENT_TIMESTAMP - make_interval(days => %s::integer)
       OR EXISTS (SELECT 1 FROM boardgames bg WHERE bg.bggid = bgg_games.bggid));
"""


def _to_row(bggid: int, game: dict) -> tuple:
    """A parsed game as STORE_FACTS_SQL parameters; its "N/A" texts become NULL."""
    best_count = game["best_count"]
    return (
        bggid,
        game["name"],
        bg_utils.safe_convert(game["yearpublished"], None),
        bg_utils.safe_convert(game["minage"], None),
        game["minplayers"],
        game["maxplayers"],
        game["minplaytime"],
        game["maxplaytime"],
        game["weight"],
        None if best_count == "N/A" else best_count,
        bg_utils.safe_convert(game["users_rated"], None),
        bg_utils.safe_convert(game["avg_rating"], None, float),
        game["categories"],
        game["mechanics"],
        game["image"],
        game["thumbnail"],
    )


async def _games_needing_facts(db_pool) -> list[int]:
    async with db_pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(NEEDS_FACTS_SQL, (FACTS_MAX_AGE_DAYS,))
            return [row[0] for row in await cursor.fetchall()]


async def _store_game_facts(db_pool, games: dict[int, dict]) -> None:
    async with db_pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.executemany(
                STORE_FACTS_SQL, [_to_row(bggid, game) for bggid, game in games.items()]
            )


async def _fetch_batch(session, logger, api_token, bggids: list[int], request_delay: float):
    """Details keyed by BGG id, or None when BGG refused the token or failed every attempt."""
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        await asyncio.sleep(request_delay)
        details, status = await bg_utils.fetch_bgg_things(
            session, [str(bggid) for bggid in bggids], logger, api_token=api_token
        )
        if status == 200:
            return details
        if status in (401, 403):
            return None
        if attempt < FETCH_ATTEMPTS:
            await asyncio.sleep(bg_utils.SYNC_BACKOFF**attempt)
    return None


async def refresh_game_facts(
    db_pool, session, logger, api_token, request_delay=bg_utils.SYNC_REQUEST_DELAY
) -> dict[str, int]:
    """Fetch and store facts for library games that have none, or whose facts are too old.

    Each batch is stored as soon as it arrives, so a pass that ends early keeps its progress.
    A game BGG leaves out of its reply keeps its stored row and is asked for again next time.
    """
    needed = await _games_needing_facts(db_pool)
    result = {"needed": len(needed), "stored": 0, "unanswered": 0}

    for start in range(0, len(needed), bg_utils.MAX_THING_IDS):
        batch = needed[start : start + bg_utils.MAX_THING_IDS]
        details = await _fetch_batch(session, logger, api_token, batch, request_delay)
        if details is None:
            logger.warning("BGG game facts pass ended early: %s", result)
            break

        games = {bggid: details[str(bggid)] for bggid in batch if str(bggid) in details}
        if games:
            await _store_game_facts(db_pool, games)
        result["stored"] += len(games)
        result["unanswered"] += len(batch) - len(games)

    return result


async def stored_game_facts(
    db_pool, bggids: list[int], current_only: bool = False
) -> dict[str, dict]:
    """Stored details keyed by BGG id, in the shape ``parse_bgg_things`` returns.

    ``current_only`` leaves out old facts of games that are no longer in anyone's collection,
    because the sync does not refresh those.
    """
    async with db_pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(STORED_FACTS_SQL, (list(bggids), current_only, FACTS_MAX_AGE_DAYS))
            rows = await cursor.fetchall()
    return {
        str(row[0]): bg_utils.build_game_details(**dict(zip(FACT_COLUMNS, row, strict=True)))
        for row in rows
    }
