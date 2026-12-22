"""A list shown one page at a time in a single message, with Previous and Next buttons."""

import logging

import discord

logger = logging.getLogger("darkbot.pager")

# Seconds since the last click. Slash replies can only be edited for 15 minutes, so this must
# stay below that for the buttons to be disabled in time.
LIST_TIMEOUT = 600.0


class PagerView(discord.ui.View):
    """Turns the pages of a list. Anyone may click.

    The sender sets ``message`` to the sent message, so the buttons can be disabled on timeout.
    """

    def __init__(self, embeds: list[discord.Embed], *, timeout: float = LIST_TIMEOUT):
        super().__init__(timeout=timeout)
        self.message: discord.Message | None = None
        self._last_click: discord.Interaction | None = None
        self.set_pages(embeds)

    def set_pages(self, embeds: list[discord.Embed]) -> None:
        """Replace the pages and go back to the first one."""
        self.embeds = embeds
        self._go_to(0)

    def _go_to(self, page: int) -> None:
        last = max(len(self.embeds) - 1, 0)
        self.page = min(max(page, 0), last)
        self.previous_page.disabled = self.page == 0
        self.next_page.disabled = self.page == last

    async def _turn(self, interaction: discord.Interaction, step: int) -> None:
        self._go_to(self.page + step)
        await interaction.response.edit_message(embed=self.embeds[self.page], view=self)
        self._last_click = interaction

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def previous_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._turn(interaction, -1)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._turn(interaction, 1)

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        try:
            if self._last_click is not None:
                await self._last_click.edit_original_response(view=self)
            elif self.message is not None:
                await self.message.edit(view=self)
        except Exception as e:
            logger.warning("Could not disable the buttons of a list: %r", e)
