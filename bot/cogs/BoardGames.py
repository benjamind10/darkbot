"""
BoardGames Cog
===============

Handles board game related commands, including integration with BoardGameGeek (BGG).
"""

import asyncio
import datetime
from typing import Any, Literal

import discord
from discord import app_commands
from discord.ext import commands, tasks
from utils import boardgames as bg_utils
from utils.bgg_guild import (
    allow_import,
    exclude_from_import,
    fetch_guild_roster,
    import_guild_members,
    linked_bgg_names,
    remove_imported_except,
)
from utils.bgg_search import find_bgg_games
from utils.discord_context import defer_if_interaction, send_for_context
from utils.game_facts import refresh_game_facts, stored_game_facts
from utils.library import (
    PickFilters,
    find_event_games,
    find_owners,
    find_playable,
    find_similar,
    find_trades,
    linked_members,
    member_play_stats,
    owners_by_game,
    resolve_library_game,
    suggest_games,
    suggest_tags,
)
from utils.pager import PagerView
from utils.picks import PicksView


class BoardGames(commands.Cog):
    API2_BASE_URL = bg_utils.API2_BASE_URL

    def __init__(self, bot):
        self.bot = bot
        self.redis = bot.redis_manager
        self._sync_lock = asyncio.Lock()
        self._library_write_lock = asyncio.Lock()

    MISSING_TOKEN_MESSAGE = (
        "BoardGameGeek lookups are unavailable: the bot's BGG API token is not configured."
    )

    async def cog_load(self):
        if not bg_utils.has_bgg_token(self._bgg_api_token()):
            self.bot.logger.warning(
                "BoardGames | BGG_API_TOKEN is not set; BGG commands will refuse to run. "
                "Register an app at https://boardgamegeek.com/applications."
            )
            return
        self.daily_library_sync.start()

    async def cog_unload(self):
        self.daily_library_sync.cancel()

    @tasks.loop(time=datetime.time(hour=9, minute=0, tzinfo=datetime.UTC))
    async def daily_library_sync(self):
        try:
            async with self._sync_lock:
                summary = await self._run_library_sync()
                self.bot.logger.info("Daily BGG library sync completed: %s", summary)
                await self._refresh_facts()
        except bg_utils.BGGAuthError as e:
            self.bot.logger.error(
                "Daily BGG library sync aborted, no linked members were changed: %s", e
            )
        except Exception as e:
            self.bot.logger.exception("Daily BGG library sync failed: %s", e)

    @daily_library_sync.before_loop
    async def _before_daily_library_sync(self):
        await self.bot.wait_until_ready()

    def _import_guild_id(self) -> int | None:
        """The BGG guild to import members from; None when the import is off."""
        services = self.bot.config.services
        if not getattr(services, "bgg_guild_import_enabled", False):
            return None
        return getattr(services, "bgg_guild_id", None) or None

    async def _run_library_sync(self) -> dict[str, Any]:
        """Sync every linked member's collection, then import the BGG guild's other members.

        Returns the linked members' summary with the import's result under ``guild``: None when the
        import is off, had no complete roster, or raised, which also sets ``guild_error``. When BGG
        refuses every linked member, the import still runs before the BGGAuthError is raised. The
        caller holds ``_sync_lock``.
        """
        guild_id = self._import_guild_id()
        if guild_id is None:
            # Before the linked members, whose sync ends the run when BGG rejects the token.
            try:
                async with self._library_write_lock:
                    await remove_imported_except(self.bot.db_pool, self.bot.logger, [])
            except Exception as e:
                self.bot.logger.exception("Removing the imported guild members failed: %s", e)

        refused = None
        summary: dict[str, Any] = {"synced": 0}
        try:
            summary = await bg_utils.process_bgg_users(
                self.bot.db_pool,
                self.bot.http_session,
                self.bot.logger,
                cookie_value=self.bot.config.services.bgg_cookie,
                api_token=self._bgg_api_token(),
                write_lock=self._library_write_lock,
            )
        except bg_utils.BGGAuthError as e:
            if guild_id is None:
                raise
            # The token may be fine and every linked collection private. With a bad token the
            # import gets no roster and changes nothing.
            refused = e
        summary = {**summary, "guild": None}
        if guild_id is not None:
            try:
                summary["guild"] = await import_guild_members(
                    self.bot.db_pool,
                    self.bot.http_session,
                    self.bot.logger,
                    guild_id,
                    self._bgg_api_token(),
                    self._library_write_lock,
                    summary["synced"] > 0,
                )
            except Exception as e:
                self.bot.logger.exception("BGG guild import failed: %s", e)
                summary["guild_error"] = True
        if refused is not None:
            self.bot.logger.info("Guild import after the refused sync: %s", summary["guild"])
            raise refused
        return summary

    def _guild_import_text(self, summary: dict[str, Any]) -> str:
        """The import's part of the manual update's reply; empty when the import is off."""
        if self._import_guild_id() is None:
            return ""
        if summary.get("guild_error"):
            return " Guild import failed; the log has the details."
        if summary["guild"] is None:
            return " Guild import skipped: BGG did not send a complete roster."
        return " Guild import: {imported} imported, {removed} removed, {failed} failed.".format(
            **summary["guild"]
        )

    async def _refresh_facts(self) -> None:
        """Update the stored game facts. The caller holds ``_sync_lock``."""
        try:
            result = await refresh_game_facts(
                self.bot.db_pool, self.bot.http_session, self.bot.logger, self._bgg_api_token()
            )
            self.bot.logger.info("BGG game facts refreshed: %s", result)
        except Exception as e:
            self.bot.logger.exception("BGG game facts refresh failed: %s", e)

    def _bgg_api_token(self):
        return getattr(self.bot.config.services, "bgg_api_token", None)

    async def _ensure_bgg_token(self, ctx) -> bool:
        if bg_utils.has_bgg_token(self._bgg_api_token()):
            return True
        await send_for_context(ctx, self.MISSING_TOKEN_MESSAGE)
        self.bot.logger.warning("BGG command %s refused: BGG_API_TOKEN not configured", ctx.command)
        return False

    @staticmethod
    def _range(low: int | None, high: int | None) -> str | None:
        known = [str(value) for value in (low, high) if value is not None]
        return "-".join(dict.fromkeys(known)) or None

    def _build_bgg_info_embed(self, game):
        facts = (
            ("ID", game["bggid"], ""),
            ("Published", game["yearpublished"], ""),
            ("Recommended Age", game["minage"], "+"),
            ("Players", self._range(game["minplayers"], game["maxplayers"]), ""),
            ("Best Player Count", game["best_count"], ""),
            ("Play Time", self._range(game["minplaytime"], game["maxplaytime"]), " min"),
            ("Complexity", f"{game['weight']:.2f}" if game["weight"] else None, " / 5"),
            ("Users Rated", game["users_rated"], ""),
            ("Average Rating", game["avg_rating"], ""),
        )
        embed = discord.Embed(
            color=self.bot.embed_color,
            title=f"**{game['name']}**",
            url=f"{bg_utils.GAME_PAGE_URL}{game['bggid']}",
            description="\n".join(
                f"**{label}:** {value}{unit}"
                for label, value, unit in facts
                if value not in (None, "N/A")
            ),
        )
        if game["image"]:
            embed.set_image(url=game["image"])
        embed.set_footer(text=bg_utils.BGG_CREDIT_FOOTER)
        return embed

    def _build_bgg_search_results_embed(self, search_query, games, description=None):
        embed = discord.Embed(
            color=self.bot.embed_color,
            title=f"Top 5 search results for '{search_query}'",
            description=description,
        )
        for game in games:
            embed.add_field(
                name=f"{game['name']} ({game['yearpublished']})",
                value=f"ID: {game['bggid']}",
                inline=False,
            )
        embed.set_footer(text=bg_utils.BGG_CREDIT_FOOTER)
        return embed

    async def _send_bgg_info_result(self, ctx, game, status, game_id):
        if status == 200 and game is not None:
            await send_for_context(ctx, embed=self._build_bgg_info_embed(game))
            return

        if status in (401, 403):
            await send_for_context(
                ctx,
                f"Failed to retrieve game info for {game_id}. BGG rejected the request ({status}); the bot's BGG API token may be invalid or expired.",
            )
            self.bot.logger.warning("BGG info lookup for %s returned %s", game_id, status)
            return

        if status is None:
            await send_for_context(ctx, f"Failed to retrieve game info for {game_id}.")
            self.bot.logger.error("BGG info fetch failed for %s with no status", game_id)
            return

        await send_for_context(ctx, "Failed to retrieve game info from BGG.")
        self.bot.logger.error("BGG info fetch failed for %s, status: %s", game_id, status)

    # Library lists are capped at 25 games, so give them room to fit one message (Discord allows 4096).
    LIBRARY_PAGE = {"max_lines": 40, "max_length": 3900}

    async def _send_paginated_embeds(
        self, ctx, games, title, color, max_lines=25, max_length=2048, view=None
    ):
        """
        Helper function to send a list as one message, with buttons when it has several pages.

        Args:
            ctx (commands.Context): The command context.
            games (List[str]): List of game description strings.
            title (str): Embed title.
            color (discord.Color): Embed color.
            max_lines (int): Most lines per page.
            max_length (int): Most characters per page, not counting line breaks.
            view (PagerView | None): Buttons to use instead of the plain ones, also shown when
                there is only one page. It is given the pages built here.
        """
        pages = []
        current_page = []
        current_length = 0

        for game in games:
            if current_length + len(game) > max_length or len(current_page) >= max_lines:
                pages.append(current_page)
                current_page = []
                current_length = 0
            current_page.append(game)
            current_length += len(game)

        if current_page:
            pages.append(current_page)

        if not pages:
            return

        embeds = []
        for i, page in enumerate(pages):
            embed = discord.Embed(
                title=f"{title} (Page {i + 1} of {len(pages)})",
                description="\n".join(page),
                color=color,
            )
            embed.set_footer(text=bg_utils.BGG_CREDIT_FOOTER)
            embeds.append(embed)

        if view is not None:
            view.set_pages(embeds)
        elif len(embeds) > 1:
            view = PagerView(embeds)

        if view is None:
            await send_for_context(ctx, embed=embeds[0])
        else:
            view.message = await send_for_context(ctx, embed=embeds[0], view=view)
        self.bot.logger.info(f"Sent {title} ({len(embeds)} pages)")

    MAX_CHOICES = 25
    MAX_CHOICE_LENGTH = 100
    # Discord drops suggestions that take longer than 3 seconds.
    SUGGEST_TIMEOUT = 2.0

    async def _suggestions(self, search) -> list:
        """What the database search finds, or nothing when it fails or is slow."""
        query = asyncio.create_task(search)
        # Not asyncio.timeout: it waits for the cancelled query to clean up, which can take
        # longer than Discord allows when the database hangs.
        done, _ = await asyncio.wait({query}, timeout=self.SUGGEST_TIMEOUT)
        if not done:
            query.cancel()
            self.bot.logger.warning("Suggestions: no answer from the database in time")
            return []
        try:
            return query.result()
        except Exception as e:
            self.bot.logger.warning("Suggestions failed: %r", e)
            return []

    async def _suggested_games(self, text: str) -> list[dict]:
        return await self._suggestions(suggest_games(self.bot.db_pool, text, self.MAX_CHOICES))

    async def _suggested_tags(self, kind, text: str) -> list[app_commands.Choice[str]]:
        tags = await self._suggestions(suggest_tags(self.bot.db_pool, kind, text, self.MAX_CHOICES))
        names = [self._choice_text(tag) for tag in tags]
        return [app_commands.Choice(name=name, value=name) for name in names]

    def _choice_text(self, text: str) -> str:
        return text[: self.MAX_CHOICE_LENGTH].rstrip()

    @commands.hybrid_command(
        name="bgsearch", help="Search BGG for board games. Example: !bgsearch Catan"
    )
    async def search_boardgame(self, ctx, *, search_query: str):
        """
        Searches the BoardGameGeek (BGG) API for a board game by name.

        Args:
            ctx (commands.Context): The command context.
            search_query (str): The name or keyword to search.
        """
        if ctx.interaction and not ctx.interaction.response.is_done():
            await defer_if_interaction(ctx)

        if not await self._ensure_bgg_token(ctx):
            return

        self.bot.logger.info(f"BGG search query: {search_query}")
        games, details, status = await find_bgg_games(
            self.bot.http_session,
            search_query,
            self.bot.logger,
            api_token=self._bgg_api_token(),
        )
        games = games[:5]

        if not games:
            if status == 200:
                await send_for_context(ctx, "No games found.")
                self.bot.logger.warning("No BGG results for: %s", search_query)
            elif status == 429:
                await send_for_context(
                    ctx, "BoardGameGeek is limiting requests right now. Try again in a minute."
                )
            else:
                await send_for_context(ctx, "Failed to retrieve search results from BGG.")
            return

        top_game = games[0]
        self.bot.logger.info(
            "BGG search top result selected: %s (%s)",
            top_game["bggid"],
            top_game["name"],
        )
        game = details.get(top_game["bggid"])
        if game is not None:
            embed = self._build_bgg_info_embed(game)
            others = [details.get(g["bggid"], g) for g in games[1:]]
            if others:
                embed.add_field(
                    name="Other matches (use /bginfo with the ID)",
                    value="\n".join(
                        f"{o['name'][:150]} ({o['yearpublished']}) - ID {o['bggid']}"
                        for o in others
                    ),
                    inline=False,
                )
            await send_for_context(ctx, embed=embed)
            return

        embed = self._build_bgg_search_results_embed(
            search_query, games, description="Could not fetch details for the top result."
        )
        await send_for_context(ctx, embed=embed)

    async def _stored_facts(self, game_id: str, current_only: bool = False) -> dict | None:
        """A game's stored details, or None when there are none or they cannot be read."""
        try:
            stored = await stored_game_facts(
                self.bot.db_pool, [int(game_id)], current_only=current_only
            )
        except Exception as e:
            self.bot.logger.exception(f"Error reading stored facts for {game_id}: {e}")
            return None
        return stored.get(game_id)

    @commands.hybrid_command(
        name="bginfo", help="Get BGG board game details by ID. Example: !bginfo 12345"
    )
    async def boardgame_info(self, ctx, game_id: str):
        """
        Shows a game's details by its BGG object ID, from stored facts when there are any.

        Args:
            ctx (commands.Context): The command context.
            game_id (str): The BGG object ID.
        """
        if ctx.interaction and not ctx.interaction.response.is_done():
            await defer_if_interaction(ctx)

        if not await self._ensure_bgg_token(ctx):
            return

        game_id = game_id.strip()
        if not (game_id.isascii() and game_id.isdigit()):
            await send_for_context(
                ctx,
                "Please give the game's numeric BGG ID, for example 13. "
                "Use bgsearch to find a game by name.",
            )
            return
        if len(game_id) > len(str(bg_utils.MAX_GAME_ID)) or int(game_id) > bg_utils.MAX_GAME_ID:
            await send_for_context(ctx, "Game not found.")
            return
        game_id = str(int(game_id))

        stored = await self._stored_facts(game_id, current_only=True)
        if stored is not None:
            await send_for_context(ctx, embed=self._build_bgg_info_embed(stored))
            return

        self.bot.logger.info(f"Fetching BGG info for ID: {game_id}")
        game, status = await bg_utils.fetch_bgg_thing(
            self.bot.http_session,
            game_id,
            self.bot.logger,
            api_token=self._bgg_api_token(),
        )
        if game is None:
            stored = await self._stored_facts(game_id)
            if stored is not None:
                await send_for_context(ctx, embed=self._build_bgg_info_embed(stored))
                return
        if game is None and status == 200:
            await send_for_context(ctx, "Game not found.")
            self.bot.logger.warning(f"No game found for ID {game_id}")
            return

        await self._send_bgg_info_result(ctx, game, status, game_id)

    @boardgame_info.autocomplete("game_id")
    async def suggest_game_ids(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Suggest library games by name; picking one submits its BGG ID."""
        return [
            app_commands.Choice(name=self._choice_text(game["name"]), value=str(game["bggid"]))
            for game in await self._suggested_games(current)
        ]

    @commands.hybrid_command(
        name="bggcollection", help="Fetch a BGG user's collection by username."
    )
    async def bgg_collection(self, ctx, username: str):
        """
        Fetches the board game collection of a BGG user who owns games.

        Args:
            ctx (commands.Context): The command context.
            username (str): BGG username.
        """
        if ctx.interaction and not ctx.interaction.response.is_done():
            await defer_if_interaction(ctx)

        if not await self._ensure_bgg_token(ctx):
            return

        self.bot.logger.info(f"Fetching BGG collection for: {username}")

        try:
            xml_data, status = await bg_utils.fetch_bgg_collection(
                username,
                self.bot.logger,
                self.bot.http_session,
                cookie_value=self.bot.config.services.bgg_cookie,
                api_token=self._bgg_api_token(),
                queued_attempts=bg_utils.QUEUED_ATTEMPTS,
            )

            bgg_error = bg_utils.parse_bgg_error(xml_data) if status == 200 and xml_data else None
            if bgg_error == "Invalid username specified":
                await send_for_context(ctx, f"BGG has no user named {username}.")
                self.bot.logger.warning(f"BGG has no user named {username}")
            elif bgg_error:
                await send_for_context(ctx, f"BGG returned an error: {bgg_error}")
                self.bot.logger.warning(f"BGG collection error for {username}: {bgg_error}")
            elif status == 200 and xml_data:
                games = bg_utils.parse_bgg_collection(xml_data)
                if not games:
                    await send_for_context(ctx, f"{username}'s collection has no board games.")
                    self.bot.logger.info(f"BGG collection for {username} is empty")
                    return

                formatted_games = []
                for item in games:
                    min_players = item.get("minplayers", "N/A")
                    max_players = item.get("maxplayers", "N/A")
                    max_playtime = item.get("maxplaytime", "N/A")
                    formatted_games.append(
                        f"{item.get('name', 'Unknown')} (ID: {item.get('bggid', 'N/A')}, Avg Rating: {item.get('avgrating', 'N/A')}, Players: {min_players}-{max_players}, Playtime: {max_playtime} mins)"
                    )

                await self._send_paginated_embeds(
                    ctx, formatted_games, f"{username}'s BGG Collection", self.bot.embed_color
                )
                self.bot.logger.info(f"Collection fetched for {username}")
            elif status == 202 or status == 429 or status is None:
                await send_for_context(
                    ctx, f"Collection for {username} is being prepared. Try again later."
                )
                self.bot.logger.warning(f"BGG collection preparing for {username}")
            elif status in (401, 403):
                await send_for_context(
                    ctx,
                    f"BGG denied access to {username}'s collection ({status}). The collection may be private, or the bot's BGG API token may be invalid.",
                )
                self.bot.logger.warning(f"BGG collection private or unauthorized for {username}")
            else:
                await send_for_context(ctx, "Failed to fetch collection.")
                self.bot.logger.error(f"Failed fetch for BGG {username}, status: {status}")
        except Exception as e:
            self.bot.logger.exception(f"Error fetching BGG collection for {username}: {e}")
            await send_for_context(ctx, "An error occurred during fetch.")

    VISIBILITY_NOTICE = (
        "Your games, wishlist, trade list and logged plays are visible to everyone in this server. "
        "Use bgunlink to stop this and delete your stored games."
    )

    @commands.hybrid_command(
        name="bglink", help="Link your own BGG account. Example: !bglink MyBggName"
    )
    async def bgg_link(self, ctx, bgg_username: str):
        """
        Links the caller's Discord account to a BGG username after BGG confirms it.

        Args:
            ctx (commands.Context): The command context.
            bgg_username (str): The BGG username to link.
        """
        if ctx.interaction and not ctx.interaction.response.is_done():
            await defer_if_interaction(ctx)

        if not await self._ensure_bgg_token(ctx):
            return

        discord_id = ctx.author.id
        bgg_username = bgg_username.strip()
        try:
            if await bg_utils.bgg_name_linked_to_other(
                self.bot.db_pool, self.bot.logger, discord_id, bgg_username
            ):
                await send_for_context(
                    ctx, f"The BGG name {bgg_username} is already linked to another member."
                )
                return

            outcome, games = await bg_utils.verify_bgg_username(
                self.bot.http_session,
                self.bot.logger,
                bgg_username,
                cookie_value=self.bot.config.services.bgg_cookie,
                api_token=self._bgg_api_token(),
            )
        except Exception as e:
            self.bot.logger.exception(f"Error preparing BGG link for {bgg_username}: {e}")
            await send_for_context(ctx, "Failed to link your BGG account.")
            return

        if outcome == "unknown":
            await send_for_context(ctx, f"BGG has no user named {bgg_username}.")
            return
        if outcome == "denied":
            await send_for_context(
                ctx,
                f"BGG denied access to {bgg_username}'s collection. The collection may be private, or the bot's BGG API token may be invalid.",
            )
            return
        if outcome == "pending":
            await send_for_context(
                ctx,
                f"BGG is still preparing {bgg_username}'s collection. Try again in a minute.",
            )
            return
        if outcome != "ok" or games is None:
            await send_for_context(ctx, "Failed to verify your BGG account with BGG.")
            return

        if games:
            await bg_utils.flag_expansions(
                self.bot.http_session,
                self.bot.logger,
                bgg_username,
                games,
                cookie_value=self.bot.config.services.bgg_cookie,
                api_token=self._bgg_api_token(),
            )

        async with self._library_write_lock:
            try:
                user_id = await bg_utils.link_bgg_user(
                    self.bot.db_pool,
                    self.bot.logger,
                    discord_id,
                    ctx.author.display_name,
                    bgg_username,
                )
            except Exception:
                await send_for_context(ctx, "Failed to link your BGG account.")
                return

            try:
                result = await bg_utils.store_collection(
                    self.bot.db_pool, self.bot.logger, user_id, games
                )
            except Exception as e:
                self.bot.logger.exception(f"Error storing collection for {bgg_username}: {e}")
                await send_for_context(
                    ctx,
                    f"Linked {bgg_username}, but syncing the collection failed. It will sync at the next daily update. {self.VISIBILITY_NOTICE}",
                )
                return

        await send_for_context(
            ctx,
            f"Linked {bgg_username} - {result['upserted']} games synced. {self.VISIBILITY_NOTICE}",
        )

    @commands.hybrid_command(
        name="bgunlink", help="Unlink your BGG account and remove your stored library."
    )
    async def bgg_unlink(self, ctx):
        """
        Removes the caller's BGG link and stored library rows.

        Args:
            ctx (commands.Context): The command context.
        """
        if ctx.interaction and not ctx.interaction.response.is_done():
            await defer_if_interaction(ctx)

        try:
            async with self._library_write_lock:
                changed = await bg_utils.unlink_bgg_user(
                    self.bot.db_pool, self.bot.logger, ctx.author.id
                )
        except Exception:
            await send_for_context(ctx, "Failed to unlink your BGG account.")
            return

        if not changed:
            await send_for_context(ctx, "You have no BGG account linked.")
            return
        await send_for_context(ctx, "Unlinked your BGG account and removed your stored games.")

    MAX_UNLINKED_NAMES = 15
    LIBRARY_ERROR_MESSAGE = "Failed to read the community library. Try again later."

    @staticmethod
    def _shown_of(shown: int, total: int) -> str:
        return f" (showing {shown} of {total})" if total > shown else ""

    @staticmethod
    def _owners_line(game) -> str:
        return f"**{game['name']}** (ID {game['bggid']}): {', '.join(game['owners'])}"

    @commands.hybrid_command(
        name="bgowners",
        help="Find who in the community owns a game. Example: !bgowners Catan",
    )
    async def bg_owners(self, ctx, *, game: str):
        """
        Lists the linked members who own games matching a name.

        Args:
            ctx (commands.Context): The command context.
            game (str): Part of the game's name.
        """
        if ctx.interaction and not ctx.interaction.response.is_done():
            await defer_if_interaction(ctx)

        try:
            games = await find_owners(self.bot.db_pool, game)
        except Exception as e:
            self.bot.logger.exception(f"Error finding owners of {game}: {e}")
            await send_for_context(ctx, self.LIBRARY_ERROR_MESSAGE)
            return

        if not games:
            await send_for_context(ctx, f"Nobody in the community owns a game matching '{game}'.")
            return

        title = f"Who owns '{game}'{self._shown_of(len(games), games[0]['total'])}"
        lines = [self._owners_line(g) for g in games]
        await self._send_paginated_embeds(
            ctx, lines, title, self.bot.embed_color, **self.LIBRARY_PAGE
        )

    @bg_owners.autocomplete("game")
    async def suggest_owned_names(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Suggest the names of library games, each name once."""
        games = await self._suggested_games(current)
        names = dict.fromkeys(self._choice_text(game["name"]) for game in games)
        return [app_commands.Choice(name=name, value=name) for name in names]

    MAX_FILTER_TEXT = 100
    MISSING_DETAILS_NOTE = " Games without stored details are not included."

    async def _pick_filters(self, ctx, max_weight, best, category, mechanic) -> PickFilters | None:
        """The filters to use, or None after telling the member what is wrong with them."""
        if max_weight is not None and not 1 <= max_weight <= 5:
            await send_for_context(ctx, "The highest complexity must be from 1 to 5.")
            return None
        return PickFilters(
            max_weight=max_weight,
            best=best,
            category=(category or "").strip() or None,
            mechanic=(mechanic or "").strip() or None,
        )

    def _filters_text(self, filters: PickFilters, count: int) -> str:
        parts = []
        if filters.max_weight is not None:
            parts.append(f"complexity up to {filters.max_weight:g}")
        if filters.best:
            parts.append(f"best with {count}")
        if filters.category:
            parts.append(f"category '{filters.category[: self.MAX_FILTER_TEXT]}'")
        if filters.mechanic:
            parts.append(f"mechanic '{filters.mechanic[: self.MAX_FILTER_TEXT]}'")
        return ", ".join(parts)

    @staticmethod
    def _filter_lines(filters_text: str, unknown_facts: int) -> list[str]:
        lines = []
        if filters_text:
            lines.append(f"**Filters:** {filters_text}")
        if unknown_facts:
            lines.append(
                f"*Games left out because we do not have the details these filters need: "
                f"{unknown_facts} (details arrive with the daily sync).*"
            )
        return lines

    async def _pick_card(self, game) -> discord.Embed:
        """The stored card of a listed game, or its name and owners when there is none."""
        try:
            facts = await stored_game_facts(self.bot.db_pool, [game["bggid"]])
            missing = "Its details arrive with the daily sync."
        except Exception as e:
            self.bot.logger.exception(f"Error reading stored facts for {game['bggid']}: {e}")
            facts = {}
            missing = "Its details could not be read right now."

        stored = facts.get(str(game["bggid"]))
        if stored is not None:
            return self._build_bgg_info_embed(stored)

        embed = discord.Embed(
            color=self.bot.embed_color,
            title=f"**{game['name'][:250]}**",
            url=f"{bg_utils.GAME_PAGE_URL}{game['bggid']}",
            description=f"**Owned by:** {', '.join(game['owners'])[:3900]}\n{missing}",
        )
        embed.set_footer(text=bg_utils.BGG_CREDIT_FOOTER)
        return embed

    @commands.hybrid_command(
        name="bgplayable",
        help="List community games for N players, optionally within M minutes. Example: !bgplayable 4 60",
    )
    async def bg_playable(
        self,
        ctx,
        players: int,
        minutes: int | None = None,
        max_weight: float | None = None,
        best: bool = False,
        category: str | None = None,
        mechanic: str | None = None,
    ):
        """
        Lists owned games that support the player count and fit the play time.

        Args:
            ctx (commands.Context): The command context.
            players (int): Number of players.
            minutes (int | None): Longest play time in minutes.
            max_weight (float | None): Highest complexity, from 1 (light) to 5 (heavy).
            best (bool): Only games most voters call best at this player count.
            category (str | None): Part of a BGG category, for example Economic.
            mechanic (str | None): Part of a BGG mechanic, for example Dice Rolling.
        """
        if ctx.interaction and not ctx.interaction.response.is_done():
            await defer_if_interaction(ctx)

        if players < 1 or (minutes is not None and minutes < 1):
            await send_for_context(ctx, "Players and minutes must be at least 1.")
            return

        filters = await self._pick_filters(ctx, max_weight, best, category, mechanic)
        if filters is None:
            return

        try:
            games = await find_playable(self.bot.db_pool, players, minutes, filters=filters)
        except Exception as e:
            self.bot.logger.exception(f"Error finding games for {players} players: {e}")
            await send_for_context(ctx, self.LIBRARY_ERROR_MESSAGE)
            return

        within = f" within {minutes} minutes" if minutes is not None else ""
        filters_text = self._filters_text(filters, players)
        if not games:
            wanted = f" ({filters_text})" if filters_text else ""
            message = f"No game in the community library fits {players} players{within}{wanted}."
            if minutes is not None:
                message += " Games with no known play time are not included."
            if filters_text:
                message += self.MISSING_DETAILS_NOTE
            await send_for_context(ctx, message, allowed_mentions=discord.AllowedMentions.none())
            return

        lines = self._filter_lines(filters_text, games[0]["unknown_facts"])
        unknown = games[0]["unknown_playtime"]
        if unknown:
            lines.append(
                f"*{unknown} games with no known play time are not included "
                "(play times fill in at the next daily sync).*"
            )
        for g in games:
            playtime = f", {g['maxplaytime']} min" if g["maxplaytime"] is not None else ""
            lines.append(
                f"**{g['name']}** ({g['minplayers']}-{g['maxplayers']} players{playtime}): "
                f"{', '.join(g['owners'])}"
            )
        title = (
            f"Games for {players} players{within}{self._shown_of(len(games), games[0]['total'])}"
        )
        view = PicksView(
            [], games, author_id=ctx.author.id, event_name=None, load_card=self._pick_card
        )
        await self._send_paginated_embeds(
            ctx, lines, title, self.bot.embed_color, view=view, **self.LIBRARY_PAGE
        )

    @staticmethod
    async def _interested_users(event) -> list:
        """Every interested user, once each.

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
                return list(users.values())
            after = last

    @commands.hybrid_command(
        name="eventgames",
        help="List community games for an event's interested members. Example: !eventgames 12345",
    )
    @commands.guild_only()
    async def event_games(
        self,
        ctx,
        event_id: str,
        max_weight: float | None = None,
        best: bool = False,
        category: str | None = None,
        mechanic: str | None = None,
    ):
        """
        Lists games owned by a scheduled event's interested members that fit their head count.

        Args:
            ctx (commands.Context): The command context.
            event_id (str): The Discord scheduled event ID.
            max_weight (float | None): Highest complexity, from 1 (light) to 5 (heavy).
            best (bool): Only games most voters call best at the head count.
            category (str | None): Part of a BGG category, for example Economic.
            mechanic (str | None): Part of a BGG mechanic, for example Dice Rolling.
        """
        if ctx.interaction and not ctx.interaction.response.is_done():
            await defer_if_interaction(ctx)

        filters = await self._pick_filters(ctx, max_weight, best, category, mechanic)
        if filters is None:
            return

        try:
            event = await ctx.guild.fetch_scheduled_event(int(event_id))
        except (ValueError, discord.NotFound):
            await send_for_context(ctx, f"❌ Event with ID `{event_id}` not found.")
            return
        except discord.HTTPException as e:
            self.bot.logger.warning("Could not read event %s: %s", event_id, e)
            await send_for_context(ctx, "I couldn't read that event. Check that I can see it.")
            return

        try:
            members = [user for user in await self._interested_users(event) if not user.bot]
        except Exception as e:
            self.bot.logger.exception(f"Error fetching interested users for {event_id}: {e}")
            await send_for_context(ctx, "Failed to fetch the event's interested users.")
            return

        if not members:
            await send_for_context(ctx, f"Nobody is interested in {event.name} yet.")
            return

        head_count = len(members)
        try:
            linked = await linked_members(self.bot.db_pool, [m.id for m in members])
            games = []
            if linked:
                games = await find_event_games(
                    self.bot.db_pool,
                    [row["id"] for row in linked.values()],
                    head_count,
                    filters=filters,
                )
        except Exception as e:
            self.bot.logger.exception(f"Error finding games for event {event_id}: {e}")
            await send_for_context(ctx, self.LIBRARY_ERROR_MESSAGE)
            return

        view = None
        filters_text = self._filters_text(filters, head_count)
        lines = [f"**{head_count} interested** (bots not counted)"]
        if not linked:
            lines.append("There are no linked members yet among them.")
        elif not games:
            wanted = f" ({filters_text})" if filters_text else ""
            note = self.MISSING_DETAILS_NOTE if filters_text else ""
            lines.append(
                f"No game owned by the interested members fits {head_count} players{wanted}.{note}"
            )
        else:
            view = PicksView(
                [],
                games,
                author_id=ctx.author.id,
                event_name=event.name,
                load_card=self._pick_card,
            )
            lines.extend(self._filter_lines(filters_text, games[0]["unknown_facts"]))
            shown = self._shown_of(len(games), games[0]["total"])
            lines.append(f"Games that fit, most owned first{shown}:")
            lines.extend(self._owners_line(g) for g in games)

        unlinked = [m.display_name for m in members if m.id not in linked]
        if unlinked:
            names = ", ".join(unlinked[: self.MAX_UNLINKED_NAMES])
            more = len(unlinked) - self.MAX_UNLINKED_NAMES
            if more > 0:
                names += f" and {more} more"
            lines.append(f"**Interested without a BGG link:** {names}. Use /bglink to add yours.")

        await self._send_paginated_embeds(
            ctx,
            lines,
            f"Games for {event.name}",
            self.bot.embed_color,
            view=view,
            **self.LIBRARY_PAGE,
        )

    @event_games.autocomplete("event_id")
    async def suggest_events(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Suggest the server's scheduled and active events by name, soonest first."""
        if interaction.guild is None:
            return []
        open_statuses = (discord.EventStatus.scheduled, discord.EventStatus.active)
        events = sorted(
            (
                event
                for event in interaction.guild.scheduled_events
                if event.status in open_statuses and current.casefold() in event.name.casefold()
            ),
            key=lambda event: event.start_time,
        )
        return [
            app_commands.Choice(name=self._choice_text(event.name), value=str(event.id))
            for event in events[: self.MAX_CHOICES]
        ]

    @bg_playable.autocomplete("category")
    @event_games.autocomplete("category")
    async def suggest_categories(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Suggest the BGG categories of games in the community library."""
        return await self._suggested_tags("categories", current)

    @bg_playable.autocomplete("mechanic")
    @event_games.autocomplete("mechanic")
    async def suggest_mechanics(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Suggest the BGG mechanics of games in the community library."""
        return await self._suggested_tags("mechanics", current)

    @commands.hybrid_command(
        name="bgtrades", help="List games a member offers for trade that another member wants."
    )
    async def bg_trades(self, ctx):
        """
        Lists games one linked member offers for trade and another wants.

        Args:
            ctx (commands.Context): The command context.
        """
        if ctx.interaction and not ctx.interaction.response.is_done():
            await defer_if_interaction(ctx)

        try:
            games = await find_trades(self.bot.db_pool)
        except Exception as e:
            self.bot.logger.exception(f"Error finding trades: {e}")
            await send_for_context(ctx, self.LIBRARY_ERROR_MESSAGE)
            return

        if not games:
            await send_for_context(
                ctx, "No linked member offers a game for trade that another linked member wants."
            )
            return

        lines = [
            f"{game['name']}: {offerer} → {', '.join(wanting)}"
            for game in games
            for offerer, wanting in game["trades"]
        ]
        title = f"Possible trades{self._shown_of(len(games), games[0]['total'])}"
        await self._send_paginated_embeds(
            ctx, lines, title, self.bot.embed_color, **self.LIBRARY_PAGE
        )

    MAX_TITLE_NAME = 200

    @commands.hybrid_command(
        name="bgsimilar", help="List community games similar to one. Example: !bgsimilar Catan"
    )
    async def bg_similar(self, ctx, *, game: str):
        """
        Lists owned games that share the most mechanics and categories with a library game.

        Args:
            ctx (commands.Context): The command context.
            game (str): The game's BGG ID, or part of its name.
        """
        if ctx.interaction and not ctx.interaction.response.is_done():
            await defer_if_interaction(ctx)

        try:
            target = await resolve_library_game(self.bot.db_pool, game)
            has_facts = False
            similar = []
            if target is not None:
                has_facts = bool(await stored_game_facts(self.bot.db_pool, [target["bggid"]]))
            if target is not None and has_facts:
                similar = await find_similar(self.bot.db_pool, target["bggid"])
        except Exception as e:
            self.bot.logger.exception(f"Error finding games similar to {game}: {e}")
            await send_for_context(ctx, self.LIBRARY_ERROR_MESSAGE)
            return

        if target is None:
            await send_for_context(
                ctx,
                f"No game in the community library matches '{game[: self.MAX_FILTER_TEXT]}'.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        name = target["name"][: self.MAX_TITLE_NAME]
        if not has_facts:
            await send_for_context(
                ctx,
                f"We do not have the details of {name} yet, so it cannot be compared. "
                "Details arrive with the daily sync.",
            )
            return
        if not similar:
            await send_for_context(
                ctx,
                f"No other game in the community library shares a mechanic or category with {name}."
                f"{self.MISSING_DETAILS_NOTE}",
            )
            return

        lines = []
        unknown = similar[0]["unknown_facts"]
        if unknown:
            lines.append(
                f"*Owned games not compared because we do not have their details: {unknown} "
                "(details arrive with the daily sync).*"
            )
        lines.extend(f"{self._owners_line(g)}\nShares {', '.join(g['shared'])}" for g in similar)
        await self._send_paginated_embeds(
            ctx, lines, f"Games similar to {name}", self.bot.embed_color, **self.LIBRARY_PAGE
        )

    bg_similar.autocomplete("game")(suggest_game_ids)

    @staticmethod
    def _no_answer_text(wanted: str, status: int | None) -> str:
        """What to reply when BGG did not send the wanted list."""
        if status == 429:
            return (
                "BoardGameGeek did not answer because it is limiting requests right now. "
                "Try again in a minute."
            )
        if status in (401, 403):
            return (
                f"BoardGameGeek did not answer because it rejected the request ({status}); "
                "the bot's BGG API token may be invalid or expired."
            )
        return f"BoardGameGeek did not answer with {wanted}. Try again later."

    HOT_PAGE = {"max_lines": 25, "max_length": 3900}

    @commands.hybrid_command(
        name="bghot", help="List the games that are hot on BGG and who in the community owns them."
    )
    async def bg_hot(self, ctx):
        """
        Lists BGG's hot games, marking the ones linked members own.

        Args:
            ctx (commands.Context): The command context.
        """
        if ctx.interaction and not ctx.interaction.response.is_done():
            await defer_if_interaction(ctx)

        if not await self._ensure_bgg_token(ctx):
            return

        games, status = await bg_utils.fetch_hot_games(
            self.bot.http_session, self.bot.logger, api_token=self._bgg_api_token()
        )
        if not games:
            await send_for_context(ctx, self._no_answer_text("its hot list", status))
            return

        title = "Hot games on BoardGameGeek"
        try:
            owners = await owners_by_game(self.bot.db_pool, [g["bggid"] for g in games])
        except Exception as e:
            self.bot.logger.exception(f"Error finding owners of the hot games: {e}")
            owners = {}
            title += " - could not check who owns them"

        lines = []
        for g in games:
            line = f"**{g['rank'] or '-'}.** {g['name']} (ID {g['bggid']})"
            if g["bggid"] in owners:
                line += f" - **owned by {', '.join(owners[g['bggid']])}**"
            lines.append(line)
        await self._send_paginated_embeds(ctx, lines, title, self.bot.embed_color, **self.HOT_PAGE)

    MISSING_GUILD_MESSAGE = "The BGG guild is not configured: BGG_GUILD_ID is not set."
    MAX_NAMES_LINE = 1000

    def _name_lines(self, label: str, names: list[str]) -> list[str]:
        """The names after a label, split into lines short enough for the paged list."""
        lines = []
        line = f"**{label}:**"
        for i, name in enumerate(names, start=1):
            text = discord.utils.escape_markdown(name) + ("," if i < len(names) else "")
            if len(line) + 1 + len(text) > self.MAX_NAMES_LINE:
                lines.append(line)
                line = text
            else:
                line += f" {text}"
        return [*lines, line]

    @commands.hybrid_command(
        name="bgguild", help="List the members of our BGG guild and who has linked their account."
    )
    async def bg_guild(self, ctx):
        """
        Lists the BGG guild's members, live from BGG, by whether their BGG name is linked.

        Args:
            ctx (commands.Context): The command context.
        """
        if ctx.interaction and not ctx.interaction.response.is_done():
            await defer_if_interaction(ctx)

        guild_id = getattr(self.bot.config.services, "bgg_guild_id", None)
        if not guild_id:
            await send_for_context(ctx, self.MISSING_GUILD_MESSAGE)
            return
        if not await self._ensure_bgg_token(ctx):
            return

        roster, status = await fetch_guild_roster(
            self.bot.http_session, self.bot.logger, guild_id, self._bgg_api_token()
        )
        if roster is None:
            await send_for_context(ctx, self._no_answer_text("the guild roster", status))
            return

        try:
            linked_names = await linked_bgg_names(self.bot.db_pool)
        except Exception as e:
            self.bot.logger.exception(f"Error reading the linked BGG names: {e}")
            await send_for_context(ctx, self.LIBRARY_ERROR_MESSAGE)
            return

        linked = [name for name in roster.members if name.lower() in linked_names]
        unlinked = [name for name in roster.members if name.lower() not in linked_names]
        lines = []
        if len(roster.members) < roster.count:
            lines.append(
                f"BGG reports {roster.count} members but listed {len(roster.members)}, "
                "so this list is incomplete."
            )
        lines.append(f"{len(roster.members)} members, {len(linked)} linked")
        if roster.members:
            lines.append("")
        if linked:
            lines += self._name_lines("Linked", linked)
        if unlinked:
            lines += self._name_lines("Not linked", unlinked)
            lines.append("Run bglink with your BGG name to add your games.")
        await self._send_paginated_embeds(
            ctx,
            lines,
            f"BGG guild: {roster.name[: self.MAX_TITLE_NAME]}",
            self.bot.embed_color,
            **self.LIBRARY_PAGE,
        )

    async def _linked_member(self, ctx, member) -> dict | None:
        """The member's stored link, or None after telling the caller why there is none."""
        try:
            linked = await linked_members(self.bot.db_pool, [member.id])
        except Exception as e:
            self.bot.logger.exception(f"Error reading the BGG link of {member.id}: {e}")
            await send_for_context(ctx, self.LIBRARY_ERROR_MESSAGE)
            return None

        if member.id not in linked:
            await send_for_context(
                ctx,
                f"{member.display_name} has no BGG account linked. "
                "Members can link their own with bglink.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return None
        return linked[member.id]

    # Without ignore_extra=False, a prefix command given a name it cannot find would drop the
    # name and answer about the caller.
    @commands.hybrid_command(
        name="bgstats",
        help="Show a member's most played games and owned games with no logged plays.",
        ignore_extra=False,
    )
    @commands.guild_only()
    async def bg_stats(self, ctx, member: discord.Member | None = None):
        """
        Shows a linked member's most played games and owned games with no logged plays.

        Args:
            ctx (commands.Context): The command context.
            member (discord.Member | None): The member to show; the caller when not given.
        """
        if ctx.interaction and not ctx.interaction.response.is_done():
            await defer_if_interaction(ctx)

        member = member or ctx.author
        link = await self._linked_member(ctx, member)
        if link is None:
            return

        try:
            stats = await member_play_stats(self.bot.db_pool, link["id"])
        except Exception as e:
            self.bot.logger.exception(f"Error reading the play stats of {member.id}: {e}")
            await send_for_context(ctx, self.LIBRARY_ERROR_MESSAGE)
            return

        lines = []
        if stats["most_played"]:
            lines.append("**Most played**")
            lines.extend(
                f"{name}: {plays} {'play' if plays == 1 else 'plays'}"
                for name, plays in stats["most_played"]
            )
        if stats["unplayed"]:
            shown = self._shown_of(len(stats["unplayed"]), stats["unplayed_total"])
            lines.append(f"**Owned with no logged plays**{shown}")
            lines.extend(stats["unplayed"])
        if not lines:
            await send_for_context(
                ctx,
                f"There are no stored games with a known play count for {member.display_name}.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        await self._send_paginated_embeds(
            ctx,
            lines,
            f"{member.display_name}'s play stats",
            self.bot.embed_color,
            **self.LIBRARY_PAGE,
        )

    MAX_PLAYS_SHOWN = 25

    @commands.hybrid_command(
        name="bgplays",
        help="Show a member's newest plays logged on BGG.",
        ignore_extra=False,
    )
    @commands.guild_only()
    async def bg_plays(self, ctx, member: discord.Member | None = None):
        """
        Shows a linked member's newest logged plays, live from BGG.

        Args:
            ctx (commands.Context): The command context.
            member (discord.Member | None): The member to show; the caller when not given.
        """
        if ctx.interaction and not ctx.interaction.response.is_done():
            await defer_if_interaction(ctx)

        if not await self._ensure_bgg_token(ctx):
            return

        member = member or ctx.author
        link = await self._linked_member(ctx, member)
        if link is None:
            return

        result, status = await bg_utils.fetch_plays(
            self.bot.http_session,
            link["bgguser"],
            self.bot.logger,
            api_token=self._bgg_api_token(),
        )
        plays, total = result or ([], None)
        if not plays:
            message = self._no_answer_text(f"the plays of {member.display_name}", status)
            if total == 0:
                message = f"{member.display_name} has no logged plays on BGG."
            await send_for_context(ctx, message, allowed_mentions=discord.AllowedMentions.none())
            return

        shown = plays[: self.MAX_PLAYS_SHOWN]
        lines = []
        for play in shown:
            line = f"{play['date'] or 'Date unknown'}: **{play['name']}** (ID {play['bggid']})"
            if play["quantity"] > 1:
                line += f", {play['quantity']} times"
            lines.append(line)
        await self._send_paginated_embeds(
            ctx,
            lines,
            f"{member.display_name}'s newest logged plays (showing {len(shown)} of {total})",
            self.bot.embed_color,
            **self.LIBRARY_PAGE,
        )

    @commands.hybrid_command(
        name="manualbggupdate", help="Trigger manual BGG update for all users (owner only)."
    )
    @commands.is_owner()
    async def manual_bgg_update(self, ctx):
        """
        Manually triggers the process to update all users' BGG collections.
        """
        if not await self._ensure_bgg_token(ctx):
            return

        if self._sync_lock.locked():
            await send_for_context(ctx, "A BGG sync is already running.")
            return

        try:
            async with self._sync_lock:
                await send_for_context(
                    ctx, "Starting manual update of BGG collections. Please wait..."
                )
                summary = await self._run_library_sync()
                await send_for_context(
                    ctx,
                    "BGG collections updated: {synced}/{users} synced, {marked_private} marked private, "
                    "{failed} failed.".format(**summary)
                    + self._guild_import_text(summary),
                )
                self.bot.logger.info("Manual BGG update completed: %s", summary)
                await self._refresh_facts()
        except bg_utils.BGGAuthError as e:
            await send_for_context(ctx, f"BGG update aborted, no linked members were changed: {e}")
            self.bot.logger.error("Manual BGG update aborted: %s", e)
        except Exception as e:
            await send_for_context(ctx, f"Failed to update BGG collections: {str(e)}")
            self.bot.logger.error(f"Manual BGG update failed: {str(e)}")

    @commands.hybrid_command(
        name="bgexclude",
        help="Keep a BGG name out of the guild import, or undo that (owner only).",
        ignore_extra=False,
    )
    @commands.is_owner()
    async def bg_exclude(self, ctx, bgg_username: str, action: Literal["undo"] | None = None):
        """
        Excludes a BGG name from the guild import and deletes the games imported for it.

        Args:
            ctx (commands.Context): The command context.
            bgg_username (str): The BGG username to exclude.
            action (Literal["undo"] | None): "undo" lifts the exclusion instead.
        """
        if ctx.interaction and not ctx.interaction.response.is_done():
            await defer_if_interaction(ctx)

        bgg_username = bgg_username.strip()
        try:
            async with self._library_write_lock:
                if action == "undo":
                    if await allow_import(self.bot.db_pool, self.bot.logger, bgg_username):
                        message = (
                            f"{bgg_username} can be imported again, starting with the next sync."
                        )
                    else:
                        message = f"{bgg_username} is not excluded."
                else:
                    games = await exclude_from_import(
                        self.bot.db_pool, self.bot.logger, bgg_username
                    )
                    message = (
                        f"Excluded {bgg_username} from the guild import and deleted {games} "
                        "imported games."
                    )
        except Exception as e:
            self.bot.logger.exception(f"Error updating the import exclusion of {bgg_username}: {e}")
            message = "Failed to update the guild import exclusions."
        await send_for_context(ctx, message, allowed_mentions=discord.AllowedMentions.none())


async def setup(bot):
    """Register the Boardgames cog with the bot."""
    await bot.add_cog(BoardGames(bot))
