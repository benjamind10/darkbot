"""
Events Cog
==========

Reads and displays Discord scheduled events from the guild, and reminds each event's
interested members in the server's events channel, with a vote on the games that fit them.
Also handles Discord bot events like guild joins and removals.
"""

from dataclasses import replace
from datetime import datetime
from itertools import batched
from time import monotonic

import aiohttp
import discord
import pytz
from discord.ext import commands, tasks
from utils.discord_context import defer_if_interaction, send_for_context
from utils.event_picks import fitting_games, interested_members
from utils.event_reminders import (
    DAY_BEFORE,
    HOUR_BEFORE,
    MENTIONS_PER_MESSAGE,
    Kind,
    LivePost,
    claim_reminder,
    due_reminder,
    end_posts,
    events_channels,
    last_post,
    live_posts,
    mark_edited,
    mention_batches,
    move_post,
    release_reminder,
    reminder_embed,
    result_text,
    save_message,
    sent_reminders,
    set_events_channel,
)
from utils.event_vote import (
    VOTE_GAMES,
    EventVoteButton,
    close_vote,
    edit_reminder_message,
    load_vote,
    new_vote,
    refresh_vote_message,
    vote_view,
    winner,
)
from utils.library import game_owners, linked_members

REMINDER_PERMISSIONS = {
    "view_channel": "View Channel",
    "send_messages": "Send Messages",
    "embed_links": "Embed Links",
}

# discord.py waits at least this long before it sends a request again.
RESEND_DELAY_SECONDS = 1


def _missing_permissions(channel, member) -> list[str]:
    """The names of the permissions the member needs to post reminders there but lacks."""
    permissions = channel.permissions_for(member)
    return [label for name, label in REMINDER_PERMISSIONS.items() if not getattr(permissions, name)]


def _surely_not_posted(error: Exception, seconds: float) -> bool:
    """Whether a failed send left no message behind.

    discord.py resends after a server error or a reset connection, and the earlier attempt may
    have been posted. Only an error faster than its first resend answers the only attempt.
    """
    if seconds >= RESEND_DELAY_SECONDS:
        return False
    if isinstance(error, discord.HTTPException):
        return 400 <= error.status < 500
    return isinstance(error, aiohttp.ClientConnectorError)


class Events(commands.Cog):
    """Event management and listener cog for Discord scheduled events."""

    def __init__(self, bot):
        self.bot = bot
        self.logger = bot.logger
        self.redis = bot.redis_manager

    async def cog_load(self):
        self.bot.add_dynamic_items(EventVoteButton)
        self.event_reminder_loop.start()

    async def cog_unload(self):
        self.event_reminder_loop.cancel()
        self.bot.remove_dynamic_items(EventVoteButton)

    # ==================== Event Reminders ====================

    @tasks.loop(minutes=5)
    async def event_reminder_loop(self):
        """Close every vote that is over, and post every reminder that is due and not yet sent."""
        try:
            channels = await events_channels(self.bot.db_pool)
            posts = await live_posts(self.bot.db_pool)
        except Exception as e:
            self.logger.exception(f"Events | Could not read the channels and live posts: {e}")
            return

        for guild_id in channels | posts:
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                continue
            try:
                await self._run_guild(guild, channels.get(guild_id), posts.get(guild_id, []))
            except Exception as e:
                self.logger.exception(f"Events | Reminders failed for guild {guild_id}: {e}")

    @event_reminder_loop.before_loop
    async def _before_event_reminder_loop(self):
        await self.bot.wait_until_ready()

    async def _run_guild(self, guild, channel_id: int | None, posts: list[LivePost]) -> None:
        now = discord.utils.utcnow()
        try:
            listed = await guild.fetch_scheduled_events(with_counts=False)
        except Exception:
            await self._close_unreadable_posts(posts, now)
            raise
        unchecked = await self._check_posts(guild, posts, {e.id: e for e in listed}, now)
        if channel_id is None:
            return

        events = [
            event
            for event in listed
            if event.status == discord.EventStatus.scheduled and event.id not in unchecked
        ]
        if not events:
            return

        sent = await sent_reminders(self.bot.db_pool, [event.id for event in events])
        has_post = {post.event_id for post in posts}
        for event in events:
            start = event.start_time
            created = discord.utils.snowflake_time(event.id)
            kind = due_reminder(now, start, created)
            try:
                if (
                    event.id not in has_post
                    and now < start <= now + DAY_BEFORE
                    and (event.id, start, "day") in sent
                ):
                    await self._revive_post(event, now)
                if kind is not None and (event.id, start, kind) not in sent:
                    await self._remind_event(guild, event, kind, channel_id)
            except Exception as e:
                self.logger.exception(f"Events | Reminder failed for event {event.id}: {e}")

    async def _check_posts(
        self, guild, posts: list[LivePost], listed: dict, now: datetime
    ) -> set[int]:
        """End, move or edit the posts and close the votes; return the events that failed."""
        failed = set()
        for post in posts:
            try:
                await self._check_post(guild, post, listed.get(post.event_id), now)
            except Exception as e:
                failed.add(post.event_id)
                self.logger.exception(
                    f"Events | Could not check the reminder of event {post.event_id}: {e}"
                )
        return failed

    async def _check_post(self, guild, post: LivePost, event, now: datetime) -> None:
        if event is None:
            try:
                event = await guild.fetch_scheduled_event(post.event_id, with_counts=False)
            except discord.NotFound:
                await self._end_posts(post.event_id)
                return
            except Exception:
                await self._close_unreadable(post, now)
                raise

        moved = event.start_time != post.current_start
        if event.status != discord.EventStatus.scheduled or (
            moved and event.start_time - now > DAY_BEFORE
        ):
            await self._end_posts(post.event_id)
            return

        if moved:
            post = await self._move_post(post, event, now)
        closed = now >= event.start_time - HOUR_BEFORE and await close_vote(
            self.bot.db_pool, post.id
        )
        if post.needs_edit:
            await self._edit_post(post, event)
        elif closed:
            await refresh_vote_message(self.bot, post.id)

    async def _close_unreadable_posts(self, posts: list[LivePost], now: datetime) -> None:
        """Close the votes that are over when Discord does not show the server's events."""
        for post in posts:
            try:
                await self._close_unreadable(post, now)
            except Exception as e:
                self.logger.exception(
                    f"Events | Could not close the vote of event {post.event_id}: {e}"
                )

    async def _close_unreadable(self, post: LivePost, now: datetime) -> None:
        """Close a vote by its stored start when Discord does not show the event.

        The post stays live for a day after that start, in case the event was only moved.
        """
        start = post.current_start
        if start is None or now < start - HOUR_BEFORE:
            return
        if now >= start + DAY_BEFORE:
            await self._end_posts(post.event_id)
        elif await close_vote(self.bot.db_pool, post.id):
            await refresh_vote_message(self.bot, post.id)

    async def _revive_post(self, event, now: datetime) -> None:
        """Have the event's last post serve a start that was already reminded about."""
        post = await last_post(self.bot.db_pool, event.id)
        if post is not None:
            await self._edit_post(await self._move_post(post, event, now), event)

    async def _move_post(self, post: LivePost, event, now: datetime) -> LivePost:
        start = event.start_time
        await move_post(self.bot.db_pool, post.id, start, reopen=start - now > HOUR_BEFORE)
        self.logger.info(f"Events | The reminder of event {event.id} moved to {start}")
        return replace(post, current_start=start, needs_edit=True)

    async def _edit_post(self, post: LivePost, event) -> None:
        """Show the event's current start and vote on its post; a failure is tried again next run."""
        try:
            if post.message_id is None:
                self.logger.warning(
                    f"Events | The message of reminder {post.id} is unknown, not edited"
                )
            else:
                try:
                    await edit_reminder_message(
                        self.bot, post.id, post.channel_id, post.message_id, reminder_embed(event)
                    )
                except discord.NotFound:
                    self.logger.warning(f"Events | The message of reminder {post.id} is gone")
            await mark_edited(self.bot.db_pool, post.id)
        except Exception as e:
            self.logger.exception(f"Events | Could not edit reminder {post.id}: {e}")

    async def _end_posts(self, event_id: int) -> None:
        for reminder_id in await end_posts(self.bot.db_pool, event_id):
            await refresh_vote_message(self.bot, reminder_id)

    async def _remind_event(self, guild, event, kind: Kind, channel_id: int) -> None:
        channel = guild.get_channel(channel_id)
        if channel is None:
            self.logger.warning(
                f"Events | Events channel {channel_id} not found | Guild: {guild.id}"
            )
            return
        missing = _missing_permissions(channel, guild.me)
        if missing:
            self.logger.warning(
                f"Events | Cannot post reminders in channel {channel_id}, "
                f"missing {', '.join(missing)} | Guild: {guild.id}"
            )
            return

        members = await interested_members(event)
        batches = list(
            zip(mention_batches(members), batched(members, MENTIONS_PER_MESSAGE), strict=True)
        )
        first_text, first_members = batches[0] if batches else (None, ())

        games = []
        if kind == "day":
            _, games = await fitting_games(self.bot.db_pool, members, limit=VOTE_GAMES)
        result = await self._vote_result(event, members) if kind == "hour" else None
        embed = reminder_embed(event, result)

        # Nothing between the claim and the post may fail: a claim that stays is never retried.
        reminder_id = await claim_reminder(self.bot.db_pool, event, kind, channel_id, games)
        if reminder_id is None:
            return

        view = vote_view(new_vote(reminder_id, channel_id, games)) if games else None
        sent_at = monotonic()
        try:
            message = await channel.send(
                first_text,
                embed=embed,
                view=view,
                allowed_mentions=self._only(first_members),
            )
        except Exception as e:
            if _surely_not_posted(e, monotonic() - sent_at):
                await release_reminder(self.bot.db_pool, reminder_id)
            raise

        try:
            await save_message(self.bot.db_pool, reminder_id, message.id)
        except Exception as e:
            self.logger.exception(
                f"Events | Could not save the reminder message of event {event.id}: {e}"
            )
        else:
            if games:
                await self._redraw_if_closed(reminder_id)

        for text, batch in batches[1:]:
            try:
                await channel.send(text, allowed_mentions=self._only(batch))
            except Exception as e:
                self.logger.exception(
                    f"Events | {len(batch)} members of event {event.id} were not mentioned: {e}"
                )
        self.logger.info(f"Events | Posted the {kind} reminder for event {event.id}")

    async def _vote_result(self, event, members: list) -> str:
        """The result of the vote on the post that serves the event's start."""
        db_pool = self.bot.db_pool
        post = await last_post(db_pool, event.id)
        if post is None or post.current_start != event.start_time:
            return result_text(None)
        vote = await load_vote(db_pool, post.id)
        game = winner(vote) if vote is not None else None
        if game is None:
            # Without a message id the vote may never have been shown.
            return result_text(vote if post.message_id is not None else None)
        linked = await linked_members(db_pool, [member.id for member in members])
        owners = await game_owners(db_pool, game["bggid"], [row["id"] for row in linked.values()])
        return result_text(vote, *owners)

    async def _redraw_if_closed(self, vote_id: int) -> None:
        """Disable the buttons of a vote that closed while its post was on its way to Discord."""
        try:
            vote = await load_vote(self.bot.db_pool, vote_id)
        except Exception as e:
            self.logger.exception(f"Events | Could not read vote {vote_id}: {e}")
            return
        if vote is not None and vote.closed:
            await refresh_vote_message(self.bot, vote_id)

    @staticmethod
    def _only(members) -> discord.AllowedMentions:
        """Let a message ping these members and nobody else."""
        return discord.AllowedMentions(everyone=False, roles=False, users=list(members))

    # ==================== Discord Bot Events ====================

    @commands.Cog.listener()
    async def on_guild_join(self, guild):
        """Triggered when the bot joins a new guild."""
        self.logger.info(f"Events | Joined Guild: {guild.name} | ID: {guild.id}")

    @commands.Cog.listener()
    async def on_guild_remove(self, guild):
        """Triggered when the bot is removed from a guild."""
        self.logger.info(f"Events | Left Guild: {guild.name} | ID: {guild.id}")

    @commands.Cog.listener()
    async def on_scheduled_event_create(self, event):
        """Triggered when a scheduled event is created."""
        self.logger.info(f"Events | New event created: {event.name} | Guild: {event.guild.name}")

    @commands.Cog.listener()
    async def on_scheduled_event_update(self, before, after):
        """Triggered when a scheduled event is updated."""
        self.logger.info(f"Events | Event updated: {after.name} | Guild: {after.guild.name}")
        if after.status != discord.EventStatus.scheduled:
            await self._end_changed_event(after.id)

    @commands.Cog.listener()
    async def on_scheduled_event_delete(self, event):
        """Triggered when a scheduled event is deleted."""
        self.logger.info(f"Events | Event deleted: {event.name} | Guild: {event.guild.name}")
        await self._end_changed_event(event.id)

    async def _end_changed_event(self, event_id: int) -> None:
        try:
            await self._end_posts(event_id)
        except Exception as e:
            self.logger.exception(f"Events | Could not end the reminder of event {event_id}: {e}")

    # ==================== Discord Event Commands ====================

    @commands.hybrid_command(name="events", aliases=["eventlist", "upcoming"])
    @commands.guild_only()
    async def list_events(self, ctx):
        """List all upcoming Discord scheduled events in this server."""
        await defer_if_interaction(ctx)

        try:
            # Fetch all scheduled events from the guild
            events = await ctx.guild.fetch_scheduled_events(with_counts=True)

            if not events:
                await send_for_context(ctx, "📅 No scheduled events found in this server.")
                return

            # Filter for upcoming/active events
            active_events = [
                e
                for e in events
                if e.status in [discord.EventStatus.scheduled, discord.EventStatus.active]
            ]

            if not active_events:
                await send_for_context(ctx, "📅 No upcoming events scheduled.")
                return

            # Sort by start time
            active_events.sort(key=lambda e: e.start_time)

            embed = discord.Embed(
                title=f"📅 Upcoming Events in {ctx.guild.name}",
                color=discord.Color.blue(),
                timestamp=datetime.utcnow(),
            )

            for event in active_events[:10]:  # Limit to 10 events
                # Calculate time until event
                time_until = event.start_time - datetime.now(event.start_time.tzinfo)

                if time_until.days > 0:
                    time_str = f"in {time_until.days} day{'s' if time_until.days != 1 else ''}"
                elif time_until.seconds // 3600 > 0:
                    hours = time_until.seconds // 3600
                    time_str = f"in {hours} hour{'s' if hours != 1 else ''}"
                else:
                    time_str = "soon"

                # Get location/channel info
                location = ""
                if event.location:
                    location = f"📍 {event.location}\n"
                elif event.channel:
                    location = f"📍 {event.channel.mention}\n"

                # Get interested count
                interested_count = f"👥 {event.user_count} interested" if event.user_count else ""

                # Status indicator
                status_emoji = "🔴 LIVE" if event.status == discord.EventStatus.active else "🟢"

                # Format start time as human-readable in Eastern Time
                et_tz = pytz.timezone("America/New_York")
                start_time_et = event.start_time.astimezone(et_tz)
                start_time_str = start_time_et.strftime("%B %d, %Y at %I:%M %p %Z")

                embed.add_field(
                    name=f"{status_emoji} {event.name}",
                    value=f"🕒 {start_time_str} ({time_str})\n"
                    f"{location}"
                    f"{interested_count}\n"
                    f"*Use `!event {event.id}` for details*",
                    inline=False,
                )

            embed.set_footer(text=f"Showing {len(active_events)} upcoming event(s)")
            await send_for_context(ctx, embed=embed)
            self.logger.info(
                f"Events | Listed {len(active_events)} Discord events | Guild: {ctx.guild.id}"
            )

        except discord.Forbidden:
            await send_for_context(ctx, "❌ I don't have permission to view events in this server.")
        except Exception as e:
            self.logger.error(f"Events | Error listing Discord events: {e}")
            await send_for_context(ctx, "❌ Error retrieving events. Please try again later.")

    @commands.hybrid_command(name="event", aliases=["eventinfo"])
    @commands.guild_only()
    async def event_details(self, ctx, event_id: str):
        """
        Get detailed information about a specific Discord scheduled event.

        Args:
            event_id: The ID of the event
        """
        await defer_if_interaction(ctx)

        try:
            # Fetch the specific event
            try:
                event = await ctx.guild.fetch_scheduled_event(int(event_id), with_counts=True)
            except (ValueError, discord.NotFound):
                await send_for_context(ctx, f"❌ Event with ID `{event_id}` not found.")
                return

            # Create detailed embed
            embed = discord.Embed(
                title=f"📅 {event.name}",
                description=event.description or "*No description provided*",
                color=discord.Color.green()
                if event.status == discord.EventStatus.scheduled
                else discord.Color.gold(),
            )

            # Status
            status_map = {
                discord.EventStatus.scheduled: "🟢 Scheduled",
                discord.EventStatus.active: "🔴 Live Now",
                discord.EventStatus.completed: "⚫ Ended",
                discord.EventStatus.cancelled: "❌ Cancelled",
            }
            embed.add_field(
                name="Status", value=status_map.get(event.status, "Unknown"), inline=True
            )

            # Start time
            et_tz = pytz.timezone("America/New_York")
            start_time_et = event.start_time.astimezone(et_tz)
            start_time_str = start_time_et.strftime("%B %d, %Y at %I:%M %p %Z")
            time_until = event.start_time - datetime.now(event.start_time.tzinfo)

            if time_until.days > 0:
                relative_str = f"in {time_until.days} day{'s' if time_until.days != 1 else ''}"
            elif time_until.seconds // 3600 > 0:
                hours = time_until.seconds // 3600
                relative_str = f"in {hours} hour{'s' if hours != 1 else ''}"
            else:
                relative_str = "starting soon"

            embed.add_field(
                name="🕒 Starts", value=f"{start_time_str}\n({relative_str})", inline=False
            )

            # End time (if set)
            if event.end_time:
                et_tz = pytz.timezone("America/New_York")
                end_time_et = event.end_time.astimezone(et_tz)
                end_time_str = end_time_et.strftime("%B %d, %Y at %I:%M %p %Z")
                embed.add_field(name="🏁 Ends", value=end_time_str, inline=False)

            # Location
            if event.location:
                embed.add_field(name="📍 Location", value=event.location, inline=False)
            elif event.channel:
                embed.add_field(name="📍 Channel", value=event.channel.mention, inline=False)

            # Entity type (voice, stage, external)
            entity_type_map = {
                discord.EntityType.voice: "🔊 Voice Channel",
                discord.EntityType.stage_instance: "🎤 Stage Channel",
                discord.EntityType.external: "🌐 External Location",
            }
            embed.add_field(
                name="Type", value=entity_type_map.get(event.entity_type, "Unknown"), inline=True
            )

            # Interested users count
            if event.user_count:
                embed.add_field(
                    name="👥 Interested",
                    value=f"{event.user_count} user{'s' if event.user_count != 1 else ''}",
                    inline=True,
                )

            # Creator
            if event.creator:
                embed.add_field(name="Created by", value=event.creator.mention, inline=True)

            # Event image/cover
            if event.cover_image:
                embed.set_image(url=event.cover_image)

            # Event URL
            embed.add_field(
                name="🔗 Event Link", value=f"[Click to view in Discord]({event.url})", inline=False
            )

            embed.set_footer(text=f"Event ID: {event.id}")

            await send_for_context(ctx, embed=embed)
            self.logger.info(f"Events | Fetched details for event {event.id} | {event.name}")

        except discord.Forbidden:
            await send_for_context(ctx, "❌ I don't have permission to view this event.")
        except Exception as e:
            self.logger.error(f"Events | Error getting event details: {e}")
            await send_for_context(ctx, "❌ Error retrieving event details.")

    @commands.hybrid_command(name="eventusers", aliases=["eventrsvp", "eventattendees"])
    @commands.guild_only()
    async def event_users(self, ctx, event_id: str):
        """
        List all users interested in a Discord scheduled event.

        Args:
            event_id: The ID of the event
        """
        await defer_if_interaction(ctx)

        try:
            # Fetch the event
            try:
                event = await ctx.guild.fetch_scheduled_event(int(event_id))
            except (ValueError, discord.NotFound):
                await send_for_context(ctx, f"❌ Event with ID `{event_id}` not found.")
                return

            # Fetch interested users
            users = []
            async for user in event.users():
                users.append(user)

            if not users:
                await send_for_context(ctx, f"📅 No users are interested in **{event.name}** yet.")
                return

            embed = discord.Embed(
                title=f"👥 Interested Users - {event.name}",
                description=f"**{len(users)}** user{'s' if len(users) != 1 else ''} interested",
                color=discord.Color.blue(),
            )

            # Split users into chunks of 20 for display
            user_list = [
                user.mention for user in users[:50]
            ]  # Limit to 50 to avoid embed size issues

            # Create formatted list
            chunk_size = 20
            for i in range(0, len(user_list), chunk_size):
                chunk = user_list[i : i + chunk_size]
                field_name = (
                    f"Users {i + 1}-{min(i + chunk_size, len(user_list))}"
                    if len(user_list) > chunk_size
                    else "Users"
                )
                embed.add_field(name=field_name, value="\n".join(chunk), inline=False)

            if len(users) > 50:
                embed.set_footer(text=f"Showing first 50 of {len(users)} interested users")
            else:
                et_tz = pytz.timezone("America/New_York")
                start_time_et = event.start_time.astimezone(et_tz)
                start_time_str = start_time_et.strftime("%B %d, %Y at %I:%M %p %Z")
                embed.set_footer(text=f"Event starts: {start_time_str}")

            await send_for_context(ctx, embed=embed)
            self.logger.info(f"Events | Listed {len(users)} users for event {event.id}")

        except discord.Forbidden:
            await send_for_context(ctx, "❌ I don't have permission to view this event's users.")
        except Exception as e:
            self.logger.error(f"Events | Error getting event users: {e}")
            await send_for_context(ctx, "❌ Error retrieving event users.")

    @commands.hybrid_command(name="nextevent")
    @commands.guild_only()
    async def next_event(self, ctx):
        """Show the next upcoming Discord scheduled event."""
        await defer_if_interaction(ctx)

        try:
            events = await ctx.guild.fetch_scheduled_events(with_counts=True)

            # Filter for scheduled events only
            upcoming = [e for e in events if e.status == discord.EventStatus.scheduled]

            if not upcoming:
                await send_for_context(ctx, "📅 No upcoming events scheduled.")
                return

            # Sort by start time and get the first one
            upcoming.sort(key=lambda e: e.start_time)
            next_event = upcoming[0]

            embed = discord.Embed(
                title=f"⏭️ Next Event: {next_event.name}",
                description=next_event.description or "*No description*",
                color=discord.Color.green(),
            )

            et_tz = pytz.timezone("America/New_York")
            start_time_et = next_event.start_time.astimezone(et_tz)
            start_time_str = start_time_et.strftime("%B %d, %Y at %I:%M %p %Z")
            time_until = next_event.start_time - datetime.now(next_event.start_time.tzinfo)

            if time_until.days > 0:
                relative_str = f"in {time_until.days} day{'s' if time_until.days != 1 else ''}"
            elif time_until.seconds // 3600 > 0:
                hours = time_until.seconds // 3600
                relative_str = f"in {hours} hour{'s' if hours != 1 else ''}"
            else:
                relative_str = "starting soon"

            embed.add_field(
                name="🕒 When", value=f"{start_time_str}\n({relative_str})", inline=False
            )

            if next_event.location:
                embed.add_field(name="📍 Where", value=next_event.location, inline=False)
            elif next_event.channel:
                embed.add_field(name="📍 Channel", value=next_event.channel.mention, inline=False)

            if next_event.user_count:
                embed.add_field(
                    name="👥 Interested", value=f"{next_event.user_count} users", inline=True
                )

            if next_event.cover_image:
                embed.set_thumbnail(url=next_event.cover_image)

            embed.add_field(name="🔗 Link", value=f"[View Event]({next_event.url})", inline=False)

            embed.set_footer(text=f"Use !event {next_event.id} for full details")

            await send_for_context(ctx, embed=embed)

        except discord.Forbidden:
            await send_for_context(ctx, "❌ I don't have permission to view events.")
        except Exception as e:
            self.logger.error(f"Events | Error getting next event: {e}")
            await send_for_context(ctx, "❌ Error retrieving next event.")

    @commands.hybrid_command(name="eventschannel", ignore_extra=False)
    @commands.guild_only()
    @commands.has_permissions(administrator=True)
    async def events_channel(self, ctx, channel: discord.TextChannel | None = None):
        """
        Set the channel for event reminders, or turn them off.

        Args:
            channel: The channel to post reminders in; leave it out to turn them off
        """
        await defer_if_interaction(ctx)

        if channel is not None:
            missing = _missing_permissions(channel, ctx.guild.me)
            if missing:
                await send_for_context(
                    ctx,
                    f"❌ I can't post reminders in {channel.mention}. "
                    f"Missing permissions: {', '.join(missing)}.",
                )
                return

        try:
            await set_events_channel(
                self.bot.db_pool, ctx.guild.id, channel.id if channel is not None else None
            )
        except Exception as e:
            self.logger.exception(f"Events | Error saving the events channel: {e}")
            await send_for_context(
                ctx, "❌ Failed to save the events channel. Check database connection."
            )
            return

        if channel is None:
            embed = discord.Embed(
                title="✅ Event Reminders Off",
                description="Event reminders will no longer be posted in this server.",
                color=discord.Color.gold(),
            )
        else:
            embed = discord.Embed(
                title="✅ Events Channel Set",
                description=(
                    f"Reminders will be posted in {channel.mention} 24 hours and 1 hour before "
                    "each event, mentioning its interested members."
                ),
                color=discord.Color.green(),
            )
        await send_for_context(ctx, embed=embed)
        self.logger.info(
            f"Events | Events channel set to {channel.id if channel is not None else None} "
            f"| Guild: {ctx.guild.id}"
        )


async def setup(bot):
    """Load the Events cog."""
    await bot.add_cog(Events(bot))
