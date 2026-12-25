"""Read-only queries over the community board game library stored in Postgres."""

from dataclasses import dataclass
from typing import Literal

from utils.boardgames import MAX_GAME_ID

# Members can store different editions' titles for one game, so owners are matched by id.
# Parameters: (name pattern, game limit). Rows: (bggid, name, owner, total games).
OWNERS_SQL = """
WITH owned AS (
    SELECT bg.bggid, bg.name, u.name AS owner
    FROM boardgames bg
    JOIN users u ON u.id = bg.userid
    WHERE bg.own = TRUE AND u.bgguser IS NOT NULL AND u.isenabled = TRUE
),
games AS (
    SELECT bggid, min(name) AS name,
           row_number() OVER (ORDER BY min(name), bggid) AS pos,
           count(*) OVER () AS total
    FROM owned
    WHERE name ILIKE %s
    GROUP BY bggid
)
SELECT g.bggid, g.name, o.owner, g.total
FROM games g
JOIN owned o ON o.bggid = g.bggid
WHERE g.pos <= %s
ORDER BY g.pos, o.owner;
"""

# Members' rows can differ: a game is an expansion when any member's row says so, and
# lists put the games most members own first, then the best BGG rating.

# fits_facts and fits_time are TRUE, FALSE, or NULL when no known value rules the game out but
# a needed one is missing. A game with no bgg_games row has every fact NULL. The CASE around
# each unnest keeps such a game NULL: unnest(NULL) has no rows, so EXISTS alone would say FALSE.

# Parameters: players, max_minutes (or NULL), limit, and those of _filter_params.
# Rows: (bggid, name, minplayers, maxplayers, maxplaytime, owner, total games,
# games left out because their play time is unknown, games left out because a fact is unknown).
# BGG reports an unknown play time as 0.
PLAYABLE_SQL = """
WITH facts AS (
    SELECT bggid, coalesce(bool_or(isexpansion), FALSE) AS isexpansion, max(bggrating) AS rating
    FROM boardgames
    GROUP BY bggid
),
owned AS (
    SELECT bg.bggid, bg.name, bg.minplayers, bg.maxplayers,
           NULLIF(bg.maxplaytime, 0) AS maxplaytime, u.name AS owner, facts.rating
    FROM boardgames bg
    JOIN users u ON u.id = bg.userid
    JOIN facts ON facts.bggid = bg.bggid AND NOT facts.isexpansion
    WHERE bg.own = TRUE AND u.bgguser IS NOT NULL AND u.isenabled = TRUE
      AND bg.maxplayers > 0
      AND bg.minplayers <= %(players)s::integer AND bg.maxplayers >= %(players)s::integer
),
games AS (
    SELECT bggid, min(name) AS name, min(minplayers) AS minplayers,
           max(maxplayers) AS maxplayers, max(maxplaytime) AS maxplaytime,
           count(*) AS owners, max(rating) AS rating
    FROM owned
    GROUP BY bggid
),
judged AS (
    SELECT g.*,
           (%(max_minutes)s::integer IS NULL
            OR g.maxplaytime <= %(max_minutes)s::integer) AS fits_time,
           (%(max_weight)s::float8 IS NULL OR b.weight <= %(max_weight)s::float8)
           AND (NOT %(best)s::boolean OR CASE
               WHEN b.bestplayers LIKE '%%+'
               THEN rtrim(b.bestplayers, '+')::integer < %(players)s::integer
               ELSE b.bestplayers = %(players)s::text
           END)
           AND (%(category)s::text IS NULL OR CASE WHEN b.categories IS NOT NULL THEN EXISTS (
               SELECT 1 FROM unnest(b.categories) tag WHERE tag ILIKE %(category)s::text
           ) END)
           AND (%(mechanic)s::text IS NULL OR CASE WHEN b.mechanics IS NOT NULL THEN EXISTS (
               SELECT 1 FROM unnest(b.mechanics) tag WHERE tag ILIKE %(mechanic)s::text
           ) END) AS fits_facts
    FROM games g
    LEFT JOIN bgg_games b ON b.bggid = g.bggid
),
fitting AS (
    SELECT j.*,
           row_number() OVER (
               ORDER BY j.owners DESC, j.rating DESC NULLS LAST, j.name, j.bggid
           ) AS pos,
           count(*) OVER () AS total
    FROM judged j
    WHERE j.fits_time AND j.fits_facts
)
SELECT f.bggid, f.name, f.minplayers, f.maxplayers, f.maxplaytime, o.owner, f.total,
       (SELECT count(*) FROM judged
        WHERE fits_time IS NULL AND fits_facts IS NOT FALSE) AS unknown_playtime,
       (SELECT count(*) FROM judged
        WHERE fits_time AND fits_facts IS NULL) AS unknown_facts
FROM fitting f
JOIN owned o ON o.bggid = f.bggid
WHERE f.pos <= %(limit)s
ORDER BY f.pos, o.owner;
"""

# Parameters: (Discord user ids as a list). Rows: (discorduser, id, name, bgguser).
LINKED_MEMBERS_SQL = """
SELECT discorduser, id, name, bgguser
FROM users
WHERE discorduser = ANY(%s::bigint[]) AND bgguser IS NOT NULL AND isenabled = TRUE;
"""

# Parameters: user_ids (users.id values as a list), head_count, limit, and those of
# _filter_params.
# Rows: (bggid, name, minplayers, maxplayers, owner, total games, games left out because a
# fact is unknown).
EVENT_GAMES_SQL = """
WITH facts AS (
    SELECT bggid, coalesce(bool_or(isexpansion), FALSE) AS isexpansion, max(bggrating) AS rating
    FROM boardgames
    GROUP BY bggid
),
owned AS (
    SELECT bg.bggid, bg.name, bg.minplayers, bg.maxplayers, u.name AS owner, facts.rating
    FROM boardgames bg
    JOIN users u ON u.id = bg.userid
    JOIN facts ON facts.bggid = bg.bggid AND NOT facts.isexpansion
    WHERE bg.own = TRUE AND bg.userid = ANY(%(user_ids)s::integer[])
      AND bg.maxplayers > 0
      AND bg.minplayers <= %(head_count)s::integer
      AND bg.maxplayers >= %(head_count)s::integer
),
games AS (
    SELECT bggid, min(name) AS name, min(minplayers) AS minplayers, max(maxplayers) AS maxplayers,
           count(*) AS owners, max(rating) AS rating
    FROM owned
    GROUP BY bggid
),
judged AS (
    SELECT g.*,
           (%(max_weight)s::float8 IS NULL OR b.weight <= %(max_weight)s::float8)
           AND (NOT %(best)s::boolean OR CASE
               WHEN b.bestplayers LIKE '%%+'
               THEN rtrim(b.bestplayers, '+')::integer < %(head_count)s::integer
               ELSE b.bestplayers = %(head_count)s::text
           END)
           AND (%(category)s::text IS NULL OR CASE WHEN b.categories IS NOT NULL THEN EXISTS (
               SELECT 1 FROM unnest(b.categories) tag WHERE tag ILIKE %(category)s::text
           ) END)
           AND (%(mechanic)s::text IS NULL OR CASE WHEN b.mechanics IS NOT NULL THEN EXISTS (
               SELECT 1 FROM unnest(b.mechanics) tag WHERE tag ILIKE %(mechanic)s::text
           ) END) AS fits_facts
    FROM games g
    LEFT JOIN bgg_games b ON b.bggid = g.bggid
),
fitting AS (
    SELECT j.*,
           row_number() OVER (
               ORDER BY j.owners DESC, j.rating DESC NULLS LAST, j.name, j.bggid
           ) AS pos,
           count(*) OVER () AS total
    FROM judged j
    WHERE j.fits_facts
)
SELECT f.bggid, f.name, f.minplayers, f.maxplayers, o.owner, f.total,
       (SELECT count(*) FROM judged WHERE fits_facts IS NULL) AS unknown_facts
FROM fitting f
JOIN owned o ON o.bggid = f.bggid
WHERE f.pos <= %(limit)s
ORDER BY f.pos, o.owner;
"""

# The name shown is one that matched, because members can store different titles for one game.
# Parameters: starts (prefix pattern), contains (pattern), limit. Rows: (bggid, name).
SUGGEST_GAMES_SQL = """
SELECT bg.bggid,
       coalesce(min(bg.name) FILTER (WHERE bg.name ILIKE %(starts)s),
                min(bg.name) FILTER (WHERE bg.name ILIKE %(contains)s)) AS name
FROM boardgames bg
JOIN users u ON u.id = bg.userid
WHERE bg.own = TRUE AND u.bgguser IS NOT NULL AND u.isenabled = TRUE
GROUP BY bg.bggid
HAVING bool_or(bg.name ILIKE %(contains)s)
ORDER BY bool_or(bg.name ILIKE %(starts)s) DESC, count(*) DESC, 2, bg.bggid
LIMIT %(limit)s;
"""

# Parameters: kind ("categories" or "mechanics"), starts (prefix pattern), contains (pattern),
# limit. Rows: (name).
SUGGEST_TAGS_SQL = """
SELECT tag
FROM bgg_games b
CROSS JOIN LATERAL unnest(
    CASE %(kind)s::text WHEN 'categories' THEN b.categories ELSE b.mechanics END
) AS tag
WHERE tag ILIKE %(contains)s
  AND EXISTS (
      SELECT 1
      FROM boardgames bg
      JOIN users u ON u.id = bg.userid
      WHERE bg.bggid = b.bggid
        AND bg.own = TRUE AND u.bgguser IS NOT NULL AND u.isenabled = TRUE
  )
GROUP BY tag
ORDER BY (tag ILIKE %(starts)s) DESC, count(*) DESC, tag
LIMIT %(limit)s;
"""

# One row per game, member offering it and member wanting it. Members are told apart by id,
# because two can have the same name.
# Parameters: (game limit). Rows: (bggid, name, offering users.id, offering member,
# wanting member, total games).
TRADES_SQL = """
WITH linked AS (
    SELECT bg.bggid, bg.name, u.id AS userid, u.name AS member, bg.fortrade AS offers,
           (bg.wishlist OR bg.want OR bg.wanttobuy) AS wants
    FROM boardgames bg
    JOIN users u ON u.id = bg.userid
    WHERE u.bgguser IS NOT NULL AND u.isenabled = TRUE
),
matches AS (
    SELECT o.bggid, o.name, o.userid AS offererid, o.member AS offerer,
           w.userid AS wanterid, w.member AS wanter
    FROM linked o
    JOIN linked w ON w.bggid = o.bggid AND w.userid <> o.userid
    WHERE o.offers AND w.wants
),
games AS (
    SELECT bggid, min(name) AS name,
           row_number() OVER (ORDER BY min(name), bggid) AS pos,
           count(*) OVER () AS total
    FROM matches
    GROUP BY bggid
)
SELECT g.bggid, g.name, m.offererid, m.offerer, m.wanter, g.total
FROM games g
JOIN matches m ON m.bggid = g.bggid
WHERE g.pos <= %s
ORDER BY g.pos, m.offerer, m.offererid, m.wanter, m.wanterid;
"""

# Parameters: bggid (or NULL), exact, starts and contains (patterns). Rows: (bggid, name).
RESOLVE_GAME_SQL = """
SELECT bg.bggid,
       coalesce(min(bg.name) FILTER (WHERE bg.name ILIKE %(exact)s),
                min(bg.name) FILTER (WHERE bg.name ILIKE %(starts)s),
                min(bg.name) FILTER (WHERE bg.name ILIKE %(contains)s),
                min(bg.name)) AS name
FROM boardgames bg
JOIN users u ON u.id = bg.userid
WHERE bg.own = TRUE AND u.bgguser IS NOT NULL AND u.isenabled = TRUE
GROUP BY bg.bggid
HAVING bg.bggid = %(bggid)s::integer OR bool_or(bg.name ILIKE %(contains)s)
ORDER BY coalesce(bg.bggid = %(bggid)s::integer, FALSE) DESC,
         bool_or(bg.name ILIKE %(exact)s) DESC,
         bool_or(bg.name ILIKE %(starts)s) DESC,
         count(*) DESC, 2, bg.bggid
LIMIT 1;
"""

# A game with no bgg_games row shares nothing here, so it is counted apart as unknown.
# Parameters: bggid, limit.
# Rows: (bggid, name, shared mechanics and categories, owner, owned games with no facts).
SIMILAR_SQL = """
WITH target AS (
    SELECT mechanics, categories FROM bgg_games WHERE bggid = %(bggid)s::integer
),
facts AS (
    SELECT bggid, coalesce(bool_or(isexpansion), FALSE) AS isexpansion, max(bggrating) AS rating
    FROM boardgames
    GROUP BY bggid
),
owned AS (
    SELECT bg.bggid, bg.name, u.name AS owner, facts.rating
    FROM boardgames bg
    JOIN users u ON u.id = bg.userid
    JOIN facts ON facts.bggid = bg.bggid AND NOT facts.isexpansion
    WHERE bg.own = TRUE AND u.bgguser IS NOT NULL AND u.isenabled = TRUE
      AND bg.bggid <> %(bggid)s::integer
),
games AS (
    SELECT bggid, min(name) AS name, max(rating) AS rating
    FROM owned
    GROUP BY bggid
),
judged AS (
    SELECT g.*, b.bggid IS NULL AS unknown,
           ARRAY(SELECT unnest(b.mechanics) INTERSECT SELECT unnest(t.mechanics) ORDER BY 1)
           || ARRAY(SELECT unnest(b.categories) INTERSECT SELECT unnest(t.categories) ORDER BY 1)
           AS shared
    FROM games g
    CROSS JOIN target t
    LEFT JOIN bgg_games b ON b.bggid = g.bggid
),
ranked AS (
    SELECT j.*,
           row_number() OVER (
               ORDER BY cardinality(j.shared) DESC, j.rating DESC NULLS LAST, j.name, j.bggid
           ) AS pos
    FROM judged j
    WHERE cardinality(j.shared) > 0
)
SELECT r.bggid, r.name, r.shared, o.owner,
       (SELECT count(*) FROM judged WHERE unknown) AS unknown_facts
FROM ranked r
JOIN owned o ON o.bggid = r.bggid
WHERE r.pos <= %(limit)s
ORDER BY r.pos, o.owner;
"""

# Parameters: (BGG ids as a list). Rows: (bggid, owner).
OWNERS_BY_GAME_SQL = """
SELECT bg.bggid, u.name
FROM boardgames bg
JOIN users u ON u.id = bg.userid
WHERE bg.bggid = ANY(%s::integer[])
  AND bg.own = TRUE AND u.bgguser IS NOT NULL AND u.isenabled = TRUE
ORDER BY bg.bggid, u.name;
"""

# Parameters: (users.id values as a list, BGG id).
# Rows: (owner, whether they are in the list, whether a Discord account is known).
GAME_OWNERS_SQL = """
SELECT coalesce(u.name, u.bgguser), u.id = ANY(%s::integer[]), u.discorduser IS NOT NULL
FROM boardgames bg
JOIN users u ON u.id = bg.userid
WHERE bg.bggid = %s
  AND bg.own = TRUE AND u.bgguser IS NOT NULL AND u.isenabled = TRUE
ORDER BY 1;
"""

# A NULL play count is unknown, so the game is in neither list. Played games count even when the
# member no longer owns them.
# Parameters: user_id (users.id), limit (games per list). Rows: (name, plays, total games in the
# list), played games first.
PLAY_STATS_SQL = """
WITH ranked AS (
    SELECT bg.name, bg.numplays, bg.numplays > 0 AS played,
           row_number() OVER (
               PARTITION BY bg.numplays > 0 ORDER BY bg.numplays DESC, bg.name, bg.bggid
           ) AS pos,
           count(*) OVER (PARTITION BY bg.numplays > 0) AS total
    FROM boardgames bg
    WHERE bg.userid = %(user_id)s
      AND bg.numplays IS NOT NULL
      AND (bg.numplays > 0 OR bg.own = TRUE)
      AND NOT EXISTS (
          SELECT 1 FROM boardgames e WHERE e.bggid = bg.bggid AND e.isexpansion
      )
)
SELECT name, numplays, total
FROM ranked
WHERE pos <= %(limit)s
ORDER BY played DESC, pos;
"""


@dataclass(frozen=True)
class PickFilters:
    """Extra conditions on a list of games. The defaults let every game through."""

    max_weight: float | None = None
    best: bool = False
    category: str | None = None
    mechanic: str | None = None


NO_FILTERS = PickFilters()


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _like_pattern(text: str) -> str:
    return f"%{_escape_like(text)}%"


def _filter_params(filters: PickFilters) -> dict:
    return {
        "max_weight": filters.max_weight,
        "best": filters.best,
        "category": _like_pattern(filters.category) if filters.category else None,
        "mechanic": _like_pattern(filters.mechanic) if filters.mechanic else None,
    }


async def _fetch(db_pool, sql: str, params: tuple | dict) -> list:
    async with db_pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(sql, params)
            return list(await cursor.fetchall())


def _group(rows, owner_index: int, fields: tuple[str, ...]) -> list[dict]:
    games: dict[int, dict] = {}
    for row in rows:
        bggid = row[0]
        entry = games.get(bggid)
        if entry is None:
            entry = {"name": row[1], "bggid": bggid}
            for offset, field in enumerate(fields):
                entry[field] = row[2 + offset]
            entry["owners"] = []
            games[bggid] = entry
        entry["owners"].append(row[owner_index])
    return list(games.values())


def _add_trailing(entries: list[dict], rows, start: int, fields: tuple[str, ...]) -> list[dict]:
    if rows:
        for offset, field in enumerate(fields):
            value = int(rows[0][start + offset] or 0)
            for entry in entries:
                entry[field] = value
    return entries


async def find_owners(db_pool, game_query: str, limit: int = 25) -> list[dict]:
    """Owned games whose name matches, each with its linked, enabled owners.

    Each entry also carries "total": how many games matched before the limit.
    """
    rows = await _fetch(db_pool, OWNERS_SQL, (_like_pattern(game_query), limit))
    return _add_trailing(_group(rows, 2, ()), rows, 3, ("total",))


async def find_playable(
    db_pool,
    players: int,
    max_minutes: int | None = None,
    limit: int = 25,
    filters: PickFilters = NO_FILTERS,
) -> list[dict]:
    """Owned games that fit the player count (and the play time and filters, when given).

    Each entry also carries "total" (games that fit before the limit), "unknown_playtime"
    (games left out because their play time is not known) and "unknown_facts" (games left out
    because a fact the filters need is not known). No game is in both counts.
    """
    params = {
        "players": players,
        "max_minutes": max_minutes,
        "limit": limit,
        **_filter_params(filters),
    }
    rows = await _fetch(db_pool, PLAYABLE_SQL, params)
    entries = _group(rows, 5, ("minplayers", "maxplayers", "maxplaytime"))
    return _add_trailing(entries, rows, 6, ("total", "unknown_playtime", "unknown_facts"))


async def linked_members(db_pool, discord_ids: list[int]) -> dict[int, dict]:
    """Linked, enabled members among the given Discord ids, keyed by Discord id."""
    rows = await _fetch(db_pool, LINKED_MEMBERS_SQL, (list(discord_ids),))
    return {row[0]: {"id": row[1], "name": row[2], "bgguser": row[3]} for row in rows}


async def find_event_games(
    db_pool,
    user_ids: list[int],
    head_count: int,
    limit: int = 25,
    filters: PickFilters = NO_FILTERS,
) -> list[dict]:
    """Games owned by the given users that fit the head count and filters, with their owners.

    Each entry also carries "total" (games that fit before the limit) and "unknown_facts"
    (games left out because a fact the filters need is not known).
    """
    params = {
        "user_ids": list(user_ids),
        "head_count": head_count,
        "limit": limit,
        **_filter_params(filters),
    }
    rows = await _fetch(db_pool, EVENT_GAMES_SQL, params)
    entries = _group(rows, 4, ("minplayers", "maxplayers"))
    return _add_trailing(entries, rows, 5, ("total", "unknown_facts"))


async def suggest_games(db_pool, text: str, limit: int = 25) -> list[dict]:
    """Owned games whose name contains the text.

    Names that start with the text come first, then the games most members own.
    """
    params = {"starts": f"{_escape_like(text)}%", "contains": _like_pattern(text), "limit": limit}
    rows = await _fetch(db_pool, SUGGEST_GAMES_SQL, params)
    return [{"name": row[1], "bggid": row[0]} for row in rows]


async def suggest_tags(
    db_pool, kind: Literal["categories", "mechanics"], text: str, limit: int = 25
) -> list[str]:
    """Categories or mechanics of owned games whose name contains the text.

    Names that start with the text come first, then those most games have.
    """
    params = {
        "kind": kind,
        "starts": f"{_escape_like(text)}%",
        "contains": _like_pattern(text),
        "limit": limit,
    }
    return [row[0] for row in await _fetch(db_pool, SUGGEST_TAGS_SQL, params)]


async def find_trades(db_pool, limit: int = 25) -> list[dict]:
    """Games one linked member offers for trade and another wants.

    "trades" lists each offering member with the members who want the game: wishlist, want or
    want to buy. Each entry also carries "total": how many games matched before the limit.
    """
    rows = await _fetch(db_pool, TRADES_SQL, (limit,))
    games: dict[int, dict] = {}
    wanting: dict[tuple[int, int], list[str]] = {}
    for bggid, name, offerer_id, offerer, wanter, total in rows:
        game = games.setdefault(
            bggid, {"name": name, "bggid": bggid, "total": int(total), "trades": []}
        )
        if (bggid, offerer_id) not in wanting:
            wanting[bggid, offerer_id] = []
            game["trades"].append((offerer, wanting[bggid, offerer_id]))
        wanting[bggid, offerer_id].append(wanter)
    return list(games.values())


def _as_game_id(text: str) -> int | None:
    if not (text.isascii() and text.isdigit() and len(text) <= len(str(MAX_GAME_ID))):
        return None
    return int(text) if int(text) <= MAX_GAME_ID else None


async def resolve_library_game(db_pool, text: str) -> dict | None:
    """The owned game the text means: the one with that BGG id, else the best name match.

    An exact name comes first, then names that start with the text, then the most owned.
    """
    text = text.strip()
    if not text:
        return None
    params = {
        "bggid": _as_game_id(text),
        "exact": _escape_like(text),
        "starts": f"{_escape_like(text)}%",
        "contains": _like_pattern(text),
    }
    rows = await _fetch(db_pool, RESOLVE_GAME_SQL, params)
    return {"name": rows[0][1], "bggid": rows[0][0]} if rows else None


async def find_similar(db_pool, bggid: int, limit: int = 10) -> list[dict]:
    """Owned base games sharing the most mechanics and categories with a game.

    "shared" names what they have in common. Each entry also carries "unknown_facts": how many
    other owned base games have no stored facts to compare.
    """
    rows = await _fetch(db_pool, SIMILAR_SQL, {"bggid": bggid, "limit": limit})
    entries = _group(rows, 3, ("shared",))
    for entry in entries:
        # BGG uses some names, such as Memory, for both a mechanic and a category.
        entry["shared"] = list(dict.fromkeys(entry["shared"]))
    return _add_trailing(entries, rows, 4, ("unknown_facts",))


async def owners_by_game(db_pool, bggids: list[int]) -> dict[int, list[str]]:
    """Linked, enabled owners of the given games, keyed by BGG id. Unowned games are absent."""
    owners: dict[int, list[str]] = {}
    for bggid, owner in await _fetch(db_pool, OWNERS_BY_GAME_SQL, (list(bggids),)):
        owners.setdefault(bggid, []).append(owner)
    return owners


async def game_owners(
    db_pool, bggid: int, user_ids: list[int]
) -> tuple[list[str], list[str], list[str]]:
    """Enabled owners of a game: those among the given users.id values, the others with a Discord
    account, and those without one, such as imported BGG guild members."""
    given, others, no_account = [], [], []
    for name, is_given, has_account in await _fetch(
        db_pool, GAME_OWNERS_SQL, (list(user_ids), bggid)
    ):
        (given if is_given else others if has_account else no_account).append(name)
    return given, others, no_account


async def member_play_stats(db_pool, user_id: int, limit: int = 10) -> dict:
    """A member's most played base games, and the ones they own with no logged plays.

    "most_played" holds (name, plays) pairs and "unplayed" holds names, each up to the limit.
    "unplayed_total" counts the owned games with no logged plays before the limit.
    """
    rows = await _fetch(db_pool, PLAY_STATS_SQL, {"user_id": user_id, "limit": limit})
    unplayed = [(name, total) for name, plays, total in rows if not plays]
    return {
        "most_played": [(name, plays) for name, plays, _ in rows if plays],
        "unplayed": [name for name, _ in unplayed],
        "unplayed_total": int(unplayed[0][1]) if unplayed else 0,
    }
