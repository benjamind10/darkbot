import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from utils.boardgames import BGG_CREDIT_FOOTER
from utils.pager import LIST_TIMEOUT, PagerView


@pytest.fixture
def send(monkeypatch):
    message = SimpleNamespace(edit=AsyncMock())
    mock = AsyncMock(return_value=message)
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", mock)
    return mock


@pytest.fixture
def send_list(bot, send):
    """Send a list of numbered lines through the cog's shared helper."""
    from bot.cogs.BoardGames import BoardGames

    cog = BoardGames(bot)

    async def _send(count, **kwargs):
        lines = [f"Line {i}" for i in range(1, count + 1)]
        await cog._send_paginated_embeds(SimpleNamespace(), lines, "Games", 0x123456, **kwargs)
        return send

    return _send


def _pages(count):
    return [discord.Embed(title=f"Page {i}") for i in range(1, count + 1)]


def _click():
    return SimpleNamespace(
        response=SimpleNamespace(edit_message=AsyncMock()), edit_original_response=AsyncMock()
    )


def _states(view):
    return {button.label: button.disabled for button in view.children}


async def _press(view, label):
    """Click a button; returns the embed Discord was asked to show."""
    interaction = _click()
    button = next(b for b in view.children if b.label == label)
    await button.callback(interaction)
    interaction.response.edit_message.assert_awaited_once()
    assert interaction.response.edit_message.await_args.kwargs["view"] is view
    return interaction.response.edit_message.await_args.kwargs["embed"]


def _not_found():
    return discord.NotFound(MagicMock(status=404, reason="Not Found"), "Unknown Message")


@pytest.mark.asyncio
async def test_long_list_is_one_message_with_every_page_reachable(send_list):
    send = await send_list(60)

    send.assert_awaited_once()
    first = send.await_args.kwargs["embed"]
    view = send.await_args.kwargs["view"]
    assert first.title == "Games (Page 1 of 3)"
    assert first.description.split("\n") == [f"Line {i}" for i in range(1, 26)]
    assert _states(view) == {"Previous": True, "Next": False}

    second = await _press(view, "Next")
    assert second.title == "Games (Page 2 of 3)"
    assert _states(view) == {"Previous": False, "Next": False}

    third = await _press(view, "Next")
    assert third.title == "Games (Page 3 of 3)"
    assert third.description.split("\n") == [f"Line {i}" for i in range(51, 61)]
    assert third.footer.text == BGG_CREDIT_FOOTER
    assert _states(view) == {"Previous": False, "Next": True}

    back = await _press(view, "Previous")
    assert back.title == "Games (Page 2 of 3)"


@pytest.mark.asyncio
async def test_single_page_is_sent_without_a_view_argument(send_list):
    send = await send_list(25)

    send.assert_awaited_once()
    assert send.await_args.kwargs["embed"].title == "Games (Page 1 of 1)"
    assert "view" not in send.await_args.kwargs


@pytest.mark.asyncio
async def test_no_lines_sends_nothing(send_list):
    send = await send_list(0)

    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_given_view_shows_the_built_pages_even_when_there_is_one(send_list):
    view = PagerView([])

    send = await send_list(3, view=view)

    assert send.await_args.kwargs["view"] is view
    assert [e.title for e in view.embeds] == ["Games (Page 1 of 1)"]
    assert view.message is send.return_value
    assert _states(view) == {"Previous": True, "Next": True}


@pytest.mark.asyncio
async def test_second_click_on_the_last_page_stays_there():
    """Two quick clicks can both arrive before Discord shows the button as disabled."""
    view = PagerView(_pages(2))

    await _press(view, "Next")
    assert (await _press(view, "Next")).title == "Page 2"
    await _press(view, "Previous")
    assert (await _press(view, "Previous")).title == "Page 1"


@pytest.mark.asyncio
async def test_view_times_out_ten_minutes_after_the_last_click():
    assert LIST_TIMEOUT == 600.0
    assert PagerView(_pages(2)).timeout == LIST_TIMEOUT


@pytest.mark.asyncio
async def test_timeout_before_any_click_disables_buttons_on_the_sent_message(send_list):
    send = await send_list(60)
    view = send.await_args.kwargs["view"]

    await view.on_timeout()

    send.return_value.edit.assert_awaited_once_with(view=view)
    assert _states(view) == {"Previous": True, "Next": True}


@pytest.mark.asyncio
async def test_timeout_after_clicks_edits_through_the_newest_click():
    view = PagerView(_pages(3))
    view.message = SimpleNamespace(edit=AsyncMock())
    older, newer = _click(), _click()
    await view.next_page.callback(older)
    await view.next_page.callback(newer)

    await view.on_timeout()

    newer.edit_original_response.assert_awaited_once_with(view=view)
    older.edit_original_response.assert_not_awaited()
    view.message.edit.assert_not_awaited()
    assert _states(view) == {"Previous": True, "Next": True}


@pytest.mark.asyncio
async def test_timeout_ignores_a_click_discord_did_not_accept():
    view = PagerView(_pages(3))
    view.message = SimpleNamespace(edit=AsyncMock())
    expired = _click()
    expired.response.edit_message.side_effect = _not_found()
    with pytest.raises(discord.NotFound):
        await view.next_page.callback(expired)

    await view.on_timeout()

    expired.edit_original_response.assert_not_awaited()
    view.message.edit.assert_awaited_once_with(view=view)


@pytest.mark.asyncio
@pytest.mark.parametrize("clicked", [False, True])
async def test_timeout_edit_failure_is_logged_not_raised(caplog, clicked):
    view = PagerView(_pages(2))
    view.message = SimpleNamespace(edit=AsyncMock(side_effect=_not_found()))
    if clicked:
        interaction = _click()
        interaction.edit_original_response.side_effect = _not_found()
        await view.next_page.callback(interaction)

    with caplog.at_level(logging.WARNING):
        await view.on_timeout()

    assert "Unknown Message" in caplog.text


@pytest.mark.asyncio
async def test_timeout_without_a_sent_message_does_nothing(caplog):
    """An expired slash command with no channel to fall back to sends no message."""
    with caplog.at_level(logging.WARNING):
        await PagerView(_pages(2)).on_timeout()

    assert not caplog.records
