"""The members a scheduled event's reminders and game suggestions are for."""

import discord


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
