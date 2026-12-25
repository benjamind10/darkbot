"""The members of the community's BGG guild, and the import of their owned games."""

import asyncio
import xml.etree.ElementTree as ET
from dataclasses import dataclass

import aiohttp
from utils.boardgames import (
    API2_BASE_URL,
    COPY_FIELDS,
    QUEUED_ATTEMPTS,
    SYNC_BACKOFF,
    SYNC_REQUEST_DELAY,
    TAKE_OVER_IMPORTED_SQL,
    build_bgg_lookup_headers,
    fetch_bgg_collection,
    flag_expansions,
    is_bgg_collection,
    parse_bgg_collection,
    safe_convert,
    store_collection,
)

# Disabled members and those with a private collection count as linked.
LINKED_BGG_NAMES_SQL = "SELECT bgguser FROM users WHERE bgguser IS NOT NULL AND NOT isimported;"

# Parameters: name, then the BGG name three times. No row comes back when a member linked this name
# or it is excluded. It leaves isenabled alone, so an imported member hidden with disableuser stays
# hidden.
IMPORT_MEMBER_SQL = """
INSERT INTO users (name, bgguser, isimported)
SELECT %s::varchar, %s::varchar, TRUE
WHERE NOT EXISTS (
    SELECT 1 FROM users WHERE NOT isimported AND lower(bgguser) = lower(%s)
)
AND NOT EXISTS (SELECT 1 FROM bgg_import_exclusions WHERE bgguser = lower(%s))
ON CONFLICT (lower(bgguser)) WHERE isimported DO UPDATE
SET name = EXCLUDED.name, bgguser = EXCLUDED.bgguser
RETURNING id;
"""
# Parameter: the BGG names to keep, in lower case.
REMOVE_IMPORTED_EXCEPT_SQL = (
    """
DELETE FROM boardgames
WHERE userid IN (
    SELECT id FROM users WHERE isimported AND NOT (lower(bgguser) = ANY (%s::text[]))
);
""",
    "DELETE FROM users WHERE isimported AND NOT (lower(bgguser) = ANY (%s::text[]));",
)
# These run before a removal, with its parameter: a member hidden with disableuser would come back
# enabled if a later sync imported them again.
EXCLUDE_HIDDEN_EXCEPT_SQL = """
INSERT INTO bgg_import_exclusions (bgguser)
SELECT lower(bgguser) FROM users
WHERE isimported AND isenabled = FALSE AND NOT (lower(bgguser) = ANY (%s::text[]))
ON CONFLICT DO NOTHING;
"""
EXCLUDE_HIDDEN_MEMBER_SQL = """
INSERT INTO bgg_import_exclusions (bgguser)
SELECT lower(bgguser) FROM users
WHERE isimported AND isenabled = FALSE AND lower(bgguser) = lower(%s)
ON CONFLICT DO NOTHING;
"""

EXCLUDE_BGG_NAME_SQL = """
INSERT INTO bgg_import_exclusions (bgguser) VALUES (lower(%s)) ON CONFLICT DO NOTHING;
"""
ALLOW_BGG_NAME_SQL = "DELETE FROM bgg_import_exclusions WHERE bgguser = lower(%s);"
EXCLUDED_BGG_NAMES_SQL = "SELECT bgguser FROM bgg_import_exclusions;"


@dataclass(frozen=True)
class GuildRoster:
    """A guild's members in BGG's spelling and order, and the total BGG reports."""

    name: str
    members: list[str]
    count: int

    @property
    def complete(self) -> bool:
        """Whether the list holds every member BGG reports; an empty guild never counts."""
        return self.count > 0 and len(self.members) == self.count


def parse_guild_page(xml_data: str | None) -> tuple[str, int, list[str]] | None:
    """Parse one page into (guild name, total members, names); None when it is not a guild."""
    try:
        root = ET.fromstring(xml_data or "")
    except ET.ParseError:
        return None
    members = root.find("members")
    if root.tag != "guild" or members is None:
        return None
    count = safe_convert(members.get("count"), None)
    if count is None:
        return None
    names = [name for member in members.findall("member") if (name := member.get("name"))]
    return root.get("name") or "", count, names


async def _fetch_page(
    session: aiohttp.ClientSession, logger, guild_id: int, page: int, api_token: str | None
) -> tuple[tuple[str, int, list[str]] | None, int | None]:
    try:
        async with session.get(
            f"{API2_BASE_URL}guild",
            headers=build_bgg_lookup_headers(None, api_token),
            params={"id": guild_id, "members": 1, "page": page},
        ) as response:
            status = response.status
            if status == 200:
                body = await response.text()
                result = parse_guild_page(body)
                if result is None:
                    logger.warning(
                        "BGG sent no guild for guild %s, page %s: %s", guild_id, page, body[:200]
                    )
                return result, 200
    except (aiohttp.ClientError, TimeoutError) as e:
        logger.warning("BGG guild request for %s, page %s failed: %r", guild_id, page, e)
        return None, None

    logger.warning("BGG guild request for %s, page %s returned %s", guild_id, page, status)
    return None, status


async def fetch_guild_roster(
    session: aiohttp.ClientSession,
    logger,
    guild_id: int,
    api_token: str | None,
    request_delay: float = SYNC_REQUEST_DELAY,
) -> tuple[GuildRoster | None, int | None]:
    """Fetch every page of a guild's members; returns (roster or None, HTTP status or None).

    One failed page fails the whole fetch. A roster that BGG lists only in part is returned with
    ``complete`` false.
    """
    guild_name = ""
    members: dict[str, str] = {}
    count = 0
    page = 1
    while True:
        result, status = await _fetch_page(session, logger, guild_id, page, api_token)
        if result is None:
            return None, status

        page_name, page_count, names = result
        guild_name = guild_name or page_name
        # When someone leaves between two pages, a member can slip past both. Keeping the highest
        # total makes such a roster incomplete.
        count = max(count, page_count)
        known = len(members)
        for name in names:
            members.setdefault(name.lower(), name)
        if len(members) >= count or len(members) == known:
            return GuildRoster(guild_name, list(members.values()), count), status

        page += 1
        await asyncio.sleep(request_delay)


async def linked_bgg_names(db_pool) -> set[str]:
    """The BGG names of all linked members, in lower case."""
    async with db_pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(LINKED_BGG_NAMES_SQL)
            return {name.lower() for (name,) in await cursor.fetchall()}


async def excluded_bgg_names(db_pool) -> set[str]:
    """The BGG names kept out of the import, in lower case."""
    async with db_pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(EXCLUDED_BGG_NAMES_SQL)
            return {name for (name,) in await cursor.fetchall()}


def owned_only(games: list[dict]) -> list[dict]:
    """Copies of the owned games without the member's other flags, rating and play count.

    The rating becomes 0, BGG's value for "not rated": an empty one would sort first in
    listboardgames and hide another member's rated copy.
    """
    cleared = {field: False for field in COPY_FIELDS if field != "own"}
    cleared.update(avgrating=0.0, numplays=None)
    return [{**game, **cleared} for game in games if game["own"]]


async def _remove(
    db_pool, exclude_hidden: str, statements: tuple[str, str], param
) -> tuple[int, int]:
    """Exclude hidden members, then delete games and users, in one transaction.

    Returns the rows each delete removed.
    """
    delete_games, delete_users = statements
    async with db_pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(exclude_hidden, (param,))
            await cursor.execute(delete_games, (param,))
            games = cursor.rowcount
            await cursor.execute(delete_users, (param,))
            return games, cursor.rowcount


async def remove_imported_except(db_pool, logger, keep: list[str]) -> int:
    """Delete every imported member whose BGG name is not in ``keep``; returns members removed.

    Those hidden with disableuser are excluded from later imports.
    """
    _, members = await _remove(
        db_pool,
        EXCLUDE_HIDDEN_EXCEPT_SQL,
        REMOVE_IMPORTED_EXCEPT_SQL,
        [name.lower() for name in keep],
    )
    if members:
        logger.info("Removed %s imported BGG guild members", members)
    return members


async def remove_imported_member(db_pool, logger, bgguser: str) -> int:
    """Delete one imported member; returns the number of their games deleted.

    A member hidden with disableuser is excluded from later imports.
    """
    games, _ = await _remove(db_pool, EXCLUDE_HIDDEN_MEMBER_SQL, TAKE_OVER_IMPORTED_SQL, bgguser)
    if games:
        logger.info("Removed the imported BGG guild member %s and %s games", bgguser, games)
    return games


async def exclude_from_import(db_pool, logger, bgguser: str) -> int:
    """Keep a BGG name out of the import and delete its imported entry, in one transaction.

    Returns the number of imported games deleted. A linked member's games stay. The caller holds
    the write lock that it shares with the import.
    """
    delete_games, delete_user = TAKE_OVER_IMPORTED_SQL
    async with db_pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(EXCLUDE_BGG_NAME_SQL, (bgguser,))
            await cursor.execute(delete_games, (bgguser,))
            games = cursor.rowcount
            await cursor.execute(delete_user, (bgguser,))
    logger.info("Excluded %s from the guild import and deleted %s games", bgguser, games)
    return games


async def allow_import(db_pool, logger, bgguser: str) -> bool:
    """Lift a BGG name's exclusion; False when it was not excluded.

    The caller holds the write lock that it shares with the import.
    """
    async with db_pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(ALLOW_BGG_NAME_SQL, (bgguser,))
            allowed = cursor.rowcount > 0
    if allowed:
        logger.info("%s can be imported from the guild again", bgguser)
    return allowed


async def _import_member(db_pool, logger, bgguser: str) -> int | None:
    """Create or update a member's imported row; returns its id, or None if linked or excluded."""
    async with db_pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(IMPORT_MEMBER_SQL, (bgguser,) * 4)
            row = await cursor.fetchone()
    if row is None:
        logger.info(
            "BGG user %s was linked or excluded during the guild import - skipping", bgguser
        )
        return None
    return int(row[0])


async def import_guild_members(
    db_pool,
    session: aiohttp.ClientSession,
    logger,
    guild_id: int,
    api_token: str | None,
    write_lock: asyncio.Lock,
    bgg_answered: bool,
    request_delay: float = SYNC_REQUEST_DELAY,
) -> dict[str, int] | None:
    """Store the owned games of guild members who are neither linked nor excluded.

    Returns None without a full roster. Imported members who left the guild, or are linked or
    excluded by now, are removed first. A member whose collection BGG refuses is removed too, but
    only when BGG answered another collection request, here or earlier in the same sync
    (``bgg_answered``): otherwise the token may be the problem.

    No request sends the session cookie, so only public collections are read. Every write takes
    ``write_lock``, which callers share with the link, unlink and exclude commands.
    """
    await asyncio.sleep(request_delay)
    roster, _ = await fetch_guild_roster(session, logger, guild_id, api_token, request_delay)
    if roster is None:
        return None
    if not roster.complete:
        logger.warning(
            "BGG listed %d of %d members of guild %s - not importing",
            len(roster.members),
            roster.count,
            guild_id,
        )
        return None

    async with write_lock:
        skipped = await linked_bgg_names(db_pool) | await excluded_bgg_names(db_pool)
        wanted = [name for name in roster.members if name.lower() not in skipped]
        removed = await remove_imported_except(db_pool, logger, wanted)
    result = {"members": len(roster.members), "imported": 0, "removed": removed, "failed": 0}
    refused: list[str] = []

    for bgguser in wanted:
        await asyncio.sleep(request_delay)
        try:
            xml_data, status = await fetch_bgg_collection(
                bgguser,
                logger,
                session,
                cookie_value=None,
                api_token=api_token,
                queued_attempts=QUEUED_ATTEMPTS,
                backoff=SYNC_BACKOFF,
            )
            if status in (401, 403):
                refused.append(bgguser)
                continue
            if is_bgg_collection(xml_data):
                bgg_answered = True
            collection = parse_bgg_collection(xml_data or "")
            if not collection:
                logger.warning("No BGG collection for guild member %s (status %s)", bgguser, status)
                result["failed"] += 1
                continue

            games = owned_only(collection)
            if not games:
                async with write_lock:
                    result["removed"] += bool(
                        await remove_imported_member(db_pool, logger, bgguser)
                    )
                continue

            await asyncio.sleep(request_delay)
            await flag_expansions(
                session,
                logger,
                bgguser,
                games,
                cookie_value=None,
                api_token=api_token,
                backoff=SYNC_BACKOFF,
            )
            async with write_lock:
                user_id = await _import_member(db_pool, logger, bgguser)
                if user_id is None:
                    continue
                await store_collection(db_pool, logger, user_id, games)
            result["imported"] += 1
        except Exception as e:
            logger.exception("Error importing BGG guild member %s: %s", bgguser, e)
            result["failed"] += 1

    if refused and not bgg_answered:
        logger.error(
            "BGG refused %d guild members' collections and answered none; keeping their games",
            len(refused),
        )
        result["failed"] += len(refused)
        return result

    for bgguser in refused:
        try:
            async with write_lock:
                result["removed"] += bool(await remove_imported_member(db_pool, logger, bgguser))
        except Exception as e:
            logger.exception("Error removing BGG guild member %s: %s", bgguser, e)
            result["failed"] += 1
    return result
