"""Buttons under a list of games: draw one at random, or let the members vote on the top ones."""

import datetime
import logging
import random
from collections.abc import Awaitable, Callable

import discord
from utils.pager import PagerView

logger = logging.getLogger("darkbot.picks")

POLL_GAMES = 5
POLL_DURATION = datetime.timedelta(hours=24)
# Discord refuses longer texts, and discord.py sends them as they are.
MAX_POLL_QUESTION = 300
MAX_POLL_ANSWER = 55


class PicksView(PagerView):
    """A paged list of games with Pick one, and Start vote when it belongs to an event.

    Anyone may draw a game; only the member with ``author_id`` may start the vote, once.
    ``load_card`` returns the embed to show for a drawn game.
    """

    def __init__(
        self,
        embeds: list[discord.Embed],
        games: list[dict],
        *,
        author_id: int,
        event_name: str | None,
        load_card: Callable[[dict], Awaitable[discord.Embed]],
    ):
        super().__init__(embeds)
        self._games = games
        self._author_id = author_id
        self._event_name = event_name
        self._load_card = load_card
        if event_name is None or len(games) < 2:
            self.remove_item(self.start_vote)

    async def _acknowledge(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        self._last_click = interaction

    async def _refuse(self, interaction: discord.Interaction, reason: str) -> None:
        await self._acknowledge(interaction)
        await interaction.followup.send(reason, ephemeral=True)

    def _build_poll(self) -> discord.Poll:
        question = f"What should we play at {self._event_name}?"
        poll = discord.Poll(
            question=question[:MAX_POLL_QUESTION], duration=POLL_DURATION, multiple=True
        )
        for game in self._games[:POLL_GAMES]:
            poll.add_answer(text=game["name"][:MAX_POLL_ANSWER])
        return poll

    @discord.ui.button(label="Pick one", style=discord.ButtonStyle.primary)
    async def pick_one(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._acknowledge(interaction)
        card = await self._load_card(random.choice(self._games))
        await interaction.followup.send(embed=card)

    @discord.ui.button(label="Start vote", style=discord.ButtonStyle.success)
    async def start_vote(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self._author_id:
            await self._refuse(interaction, "Only the person who ran the command can start a vote.")
            return
        if button.disabled:
            await self._refuse(interaction, "The vote has already been started.")
            return
        if not interaction.app_permissions.send_polls:
            await self._refuse(
                interaction,
                "I need the Create Polls permission in this channel to start a vote.",
            )
            return

        button.disabled = True
        try:
            await interaction.response.edit_message(view=self)
        except Exception:
            button.disabled = False
            raise
        self._last_click = interaction

        try:
            await interaction.followup.send(poll=self._build_poll())
        except Exception as e:
            logger.warning("Could not start a vote: %r", e)
            button.disabled = False
            await interaction.edit_original_response(view=self)
            await interaction.followup.send(
                "I could not start the vote. Try again in a moment.", ephemeral=True
            )
