"""The members a scheduled event's reminders and game suggestions are for."""

import discord
from utils.library import NO_FILTERS, PickFilters, find_event_games, linked_members


async def interested_members(event) -> list:
    """Every interested user once, bots left out.

    discord.py's own paging assumes newest-first pages, but Discord sends the
    lowest ids first, so past 100 users it repeats people and misses others.
    """
    users = {}
    after = 0
    while True:
        page = [u async for u in event.users(limit=100, after=discord.Object(id=after))]
        users.update((u.id, u) for u in page)
        last = max((u.id for u in page), default=0)
        if len(page) < 100 or last <= after:
            return [user for user in users.values() if not user.bot]
        after = last


async def fitting_games(
    db_pool, members: list, limit: int = 25, filters: PickFilters = NO_FILTERS
) -> tuple[dict[int, dict], list[dict]]:
    """The linked members among the given ones, and the games they own that fit everyone given.

    The games come in the order `find_event_games` ranks them.
    """
    linked = await linked_members(db_pool, [member.id for member in members])
    if not linked:
        return linked, []
    user_ids = [row["id"] for row in linked.values()]
    games = await find_event_games(db_pool, user_ids, len(members), limit=limit, filters=filters)
    return linked, games
