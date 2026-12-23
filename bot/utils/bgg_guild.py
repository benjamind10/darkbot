"""The members of the community's BGG guild, read live from BoardGameGeek."""

import asyncio
import xml.etree.ElementTree as ET
from dataclasses import dataclass

import aiohttp
from utils.boardgames import (
    API2_BASE_URL,
    SYNC_REQUEST_DELAY,
    build_bgg_lookup_headers,
    safe_convert,
)

# Disabled members and those with a private collection count as linked.
LINKED_BGG_NAMES_SQL = "SELECT bgguser FROM users WHERE bgguser IS NOT NULL;"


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
