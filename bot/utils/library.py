"""Read-only queries over the community board game library stored in Postgres."""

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

# Parameters: (players, players, max minutes or NULL, max minutes or NULL,
# max minutes or NULL, game limit).
# Rows: (bggid, name, minplayers, maxplayers, maxplaytime, owner, total games,
# games left out because their play time is unknown). BGG reports an unknown play time as 0.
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
      AND bg.minplayers <= %s::integer AND bg.maxplayers >= %s::integer
),
games AS (
    SELECT bggid, min(name) AS name, min(minplayers) AS minplayers,
           max(maxplayers) AS maxplayers, max(maxplaytime) AS maxplaytime,
           count(*) AS owners, max(rating) AS rating
    FROM owned
    GROUP BY bggid
),
fitting AS (
    SELECT g.*,
           row_number() OVER (
               ORDER BY g.owners DESC, g.rating DESC NULLS LAST, g.name, g.bggid
           ) AS pos,
           count(*) OVER () AS total
    FROM games g
    WHERE %s::integer IS NULL OR g.maxplaytime <= %s::integer
)
SELECT f.bggid, f.name, f.minplayers, f.maxplayers, f.maxplaytime, o.owner, f.total,
       (SELECT count(*) FROM games
        WHERE %s::integer IS NOT NULL AND maxplaytime IS NULL) AS unknown_playtime
FROM fitting f
JOIN owned o ON o.bggid = f.bggid
WHERE f.pos <= %s
ORDER BY f.pos, o.owner;
"""

# Parameters: (Discord user ids as a list). Rows: (discorduser, id, name, bgguser).
LINKED_MEMBERS_SQL = """
SELECT discorduser, id, name, bgguser
FROM users
WHERE discorduser = ANY(%s::bigint[]) AND bgguser IS NOT NULL AND isenabled = TRUE;
"""

# Parameters: (users.id values as a list, head count, head count, game limit).
# Rows: (bggid, name, minplayers, maxplayers, owner, total games).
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
    WHERE bg.own = TRUE AND bg.userid = ANY(%s::integer[])
      AND bg.maxplayers > 0
      AND bg.minplayers <= %s::integer AND bg.maxplayers >= %s::integer
),
games AS (
    SELECT bggid, min(name) AS name, min(minplayers) AS minplayers, max(maxplayers) AS maxplayers,
           row_number() OVER (
               ORDER BY count(*) DESC, max(rating) DESC NULLS LAST, min(name), bggid
           ) AS pos,
           count(*) OVER () AS total
    FROM owned
    GROUP BY bggid
)
SELECT g.bggid, g.name, g.minplayers, g.maxplayers, o.owner, g.total
FROM games g
JOIN owned o ON o.bggid = g.bggid
WHERE g.pos <= %s
ORDER BY g.pos, o.owner;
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


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _like_pattern(text: str) -> str:
    return f"%{_escape_like(text)}%"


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
    db_pool, players: int, max_minutes: int | None = None, limit: int = 25
) -> list[dict]:
    """Owned games that fit the player count (and play time, when given).

    Each entry also carries "total" (games that fit before the limit) and
    "unknown_playtime" (games left out because their play time is not known).
    """
    params = (players, players, max_minutes, max_minutes, max_minutes, limit)
    rows = await _fetch(db_pool, PLAYABLE_SQL, params)
    entries = _group(rows, 5, ("minplayers", "maxplayers", "maxplaytime"))
    return _add_trailing(entries, rows, 6, ("total", "unknown_playtime"))


async def linked_members(db_pool, discord_ids: list[int]) -> dict[int, dict]:
    """Linked, enabled members among the given Discord ids, keyed by Discord id."""
    rows = await _fetch(db_pool, LINKED_MEMBERS_SQL, (list(discord_ids),))
    return {row[0]: {"id": row[1], "name": row[2], "bgguser": row[3]} for row in rows}


async def find_event_games(
    db_pool, user_ids: list[int], head_count: int, limit: int = 25
) -> list[dict]:
    """Games owned by the given users that fit the head count, each with its owners.

    Each entry also carries "total": how many games fit before the limit.
    """
    params = (list(user_ids), head_count, head_count, limit)
    rows = await _fetch(db_pool, EVENT_GAMES_SQL, params)
    return _add_trailing(_group(rows, 4, ("minplayers", "maxplayers")), rows, 5, ("total",))


async def suggest_games(db_pool, text: str, limit: int = 25) -> list[dict]:
    """Owned games whose name contains the text.

    Names that start with the text come first, then the games most members own.
    """
    params = {"starts": f"{_escape_like(text)}%", "contains": _like_pattern(text), "limit": limit}
    rows = await _fetch(db_pool, SUGGEST_GAMES_SQL, params)
    return [{"name": row[1], "bggid": row[0]} for row in rows]
