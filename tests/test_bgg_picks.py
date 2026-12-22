import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
import pytest_asyncio
from discord.ext import commands
from utils.boardgames import BGG_CREDIT_FOOTER
from utils.library import PickFilters
from utils.pager import LIST_TIMEOUT
from utils.picks import PicksView

CALLER = 1
SOMEONE_ELSE = 2


@pytest.fixture
def send(monkeypatch):
    mock = AsyncMock(return_value=SimpleNamespace(edit=AsyncMock()))
    monkeypatch.setattr("bot.cogs.BoardGames.send_for_context", mock)
    return mock


@pytest.fixture
def cog(bot):
    from bot.cogs.BoardGames import BoardGames

    return BoardGames(bot)


def _ctx(guild=None):
    return SimpleNamespace(
        interaction=None, author=SimpleNamespace(id=CALLER), guild=guild, command="picks"
    )


def _playable_rows(count, unknown_facts=0):
    return [(i, f"Game {i}", 1, 4, 30, "Alice", count, 0, unknown_facts) for i in range(count)]


def _reply(send):
    """Everything the last reply says, as one text."""
    call = send.await_args
    if len(call.args) > 1:
        return call.args[1]
    return f"{call.kwargs['embed'].title}\n{call.kwargs['embed'].description}"


def _params(bot):
    return bot.db_pool.cursor.execute.await_args.args[1]


# Filters on bgplayable


@pytest_asyncio.fixture
async def real_bot(bot):
    """A real, never logged in, commands.Bot carrying the cog."""
    from bot.cogs.BoardGames import BoardGames

    real = commands.Bot(command_prefix="!", intents=discord.Intents.default(), help_command=None)
    for name in ("config", "db_pool", "embed_color", "http_session", "logger", "redis_manager"):
        setattr(real, name, getattr(bot, name))
    real._connection.user = SimpleNamespace(id=999)
    await real.add_cog(BoardGames(real))
    yield real
    await real.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "players", "minutes", "filters"),
    [
        ("!bgplayable 4", 4, None, PickFilters()),
        ("!bgplayable 4 60", 4, 60, PickFilters()),
        (
            '!bgplayable 4 60 2.5 yes economic "dice rolling"',
            4,
            60,
            PickFilters(2.5, True, "economic", "dice rolling"),
        ),
    ],
)
async def test_prefix_call_is_parsed(
    real_bot, send, monkeypatch, content, players, minutes, filters
):
    find = AsyncMock(return_value=[])
    monkeypatch.setattr("bot.cogs.BoardGames.find_playable", find)
    message = MagicMock(spec=discord.Message)
    message.content = content
    message.author.id = CALLER

    await real_bot.invoke(await real_bot.get_context(message))

    find.assert_awaited_once_with(real_bot.db_pool, players, minutes, filters=filters)


@pytest.mark.asyncio
async def test_filter_text_repeated_in_a_reply_pings_nobody(cog, send):
    await cog.bg_playable.callback(cog, _ctx(), 4, category="@everyone")

    assert "'@everyone'" in _reply(send)
    assert send.await_args.kwargs["allowed_mentions"].to_dict() == {"parse": []}


@pytest.mark.asyncio
@pytest.mark.parametrize("max_weight", [0, 0.99, 5.01, 6, float("nan"), float("inf")])
async def test_complexity_outside_bggs_scale_is_refused(bot, cog, send, max_weight):
    guild = SimpleNamespace(fetch_scheduled_event=AsyncMock())

    await cog.bg_playable.callback(cog, _ctx(), 4, max_weight=max_weight)
    assert "from 1 to 5" in _reply(send)
    send.reset_mock()
    await cog.event_games.callback(cog, _ctx(guild), "123", max_weight=max_weight)
    assert "from 1 to 5" in _reply(send)

    bot.db_pool.connection.assert_not_called()
    guild.fetch_scheduled_event.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("max_weight", [1, 5])
async def test_complexity_limits_are_accepted(bot, cog, send, max_weight):
    bot.db_pool.cursor.fetchall.return_value = _playable_rows(1)

    await cog.bg_playable.callback(cog, _ctx(), 4, max_weight=max_weight)

    assert _params(bot)["max_weight"] == max_weight
    assert "Game 0" in _reply(send)


@pytest.mark.asyncio
async def test_blank_category_and_mechanic_are_no_filter(bot, cog, send):
    bot.db_pool.cursor.fetchall.return_value = _playable_rows(1)

    await cog.bg_playable.callback(cog, _ctx(), 4, category=" ", mechanic="")

    assert (_params(bot)["category"], _params(bot)["mechanic"]) == (None, None)
    assert "Filters" not in _reply(send)


@pytest.mark.asyncio
async def test_bgplayable_names_the_filters_and_counts_games_without_facts(bot, cog, send):
    bot.db_pool.cursor.fetchall.return_value = _playable_rows(1, unknown_facts=3)

    await cog.bg_playable.callback(cog, _ctx(), 4, None, 2.5, True, "economic", "dice")

    text = _reply(send)
    assert "complexity up to 2.5, best with 4, category 'economic', mechanic 'dice'" in text
    assert "not have the details these filters need: 3" in text


@pytest.mark.asyncio
async def test_bgplayable_without_filters_mentions_neither_filters_nor_details(bot, cog, send):
    bot.db_pool.cursor.fetchall.return_value = _playable_rows(1)

    await cog.bg_playable.callback(cog, _ctx(), 4)

    assert _reply(send).split("\n")[1:] == ["**Game 0** (1-4 players, 30 min): Alice"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("options", "mentioned"), [({"category": "economic"}, True), ({}, False)])
async def test_bgplayable_nothing_fits_says_games_without_details_are_left_out(
    bot, cog, send, options, mentioned
):
    bot.db_pool.cursor.fetchall.return_value = []

    await cog.bg_playable.callback(cog, _ctx(), 4, **options)

    text = _reply(send)
    assert "No game in the community library fits 4 players" in text
    assert ("without stored details are not included" in text) is mentioned
    assert "view" not in send.await_args.kwargs


@pytest.mark.asyncio
async def test_very_long_filter_text_still_fits_a_reply(bot, cog, send):
    """Slash options can be up to 6000 characters; a message holds 2000 and an embed 4096."""
    text = "x" * 6000
    bot.db_pool.cursor.fetchall.return_value = []
    await cog.bg_playable.callback(cog, _ctx(), 4, category=text, mechanic=text)
    assert len(_reply(send)) <= 2000

    bot.db_pool.cursor.fetchall.return_value = _playable_rows(1)
    await cog.bg_playable.callback(cog, _ctx(), 4, category=text, mechanic=text)
    assert len(send.await_args.kwargs["embed"].description) <= 4096
    assert _params(bot)["category"] == f"%{text}%"


# Filters on eventgames


class _Event:
    name = "Game Night"

    def users(self, **_kwargs):
        async def gen():
            for uid in (1, 2, 3):
                yield SimpleNamespace(id=uid, display_name=f"User{uid}", bot=False)

        return gen()


@pytest.fixture
def run_event(bot, cog, send):
    """Run eventgames for three interested members, one of them linked unless told otherwise."""

    async def _run(rows, linked=((1, 11, "Alice", "alicebgg"),), **options):
        bot.db_pool.cursor.fetchall.side_effect = [list(linked), rows]
        guild = SimpleNamespace(fetch_scheduled_event=AsyncMock(return_value=_Event()))
        await cog.event_games.callback(cog, _ctx(guild), "123", **options)
        return send.await_args.kwargs.get("view")

    return _run


def _event_rows(count, unknown_facts=0):
    return [(i, f"Game {i}", 1, 4, "Alice", count, unknown_facts) for i in range(count)]


@pytest.mark.asyncio
async def test_eventgames_passes_filters_and_counts_games_without_facts(bot, send, run_event):
    await run_event(
        _event_rows(1, unknown_facts=2), max_weight=3, best=True, category="eco", mechanic="dice"
    )

    params = _params(bot)
    assert (params["max_weight"], params["best"]) == (3, True)
    assert (params["category"], params["mechanic"]) == ("%eco%", "%dice%")
    assert "best with 3" in _reply(send)
    assert "not have the details these filters need: 2" in _reply(send)


@pytest.mark.asyncio
@pytest.mark.parametrize(("options", "mentioned"), [({"best": True}, True), ({}, False)])
async def test_eventgames_nothing_fits(send, run_event, options, mentioned):
    view = await run_event([], **options)

    assert view is None
    assert "No game owned by the interested members fits 3 players" in _reply(send)
    assert ("without stored details are not included" in _reply(send)) is mentioned


@pytest.mark.asyncio
async def test_eventgames_with_nobody_linked_has_no_buttons(send, run_event):
    view = await run_event([], linked=())

    assert view is None
    assert "no linked members yet" in _reply(send)


# Which buttons a reply has


def _labels(view):
    return [button.label for button in view.children]


@pytest.mark.asyncio
async def test_bgplayable_offers_pick_one_but_no_vote(bot, cog, send):
    bot.db_pool.cursor.fetchall.return_value = _playable_rows(3)

    await cog.bg_playable.callback(cog, _ctx(), 4)

    view = send.await_args.kwargs["view"]
    assert _labels(view) == ["Previous", "Next", "Pick one"]
    assert view.message is send.return_value


@pytest.mark.asyncio
@pytest.mark.parametrize(("count", "vote"), [(1, False), (2, True)])
async def test_eventgames_offers_a_vote_from_two_games(run_event, count, vote):
    view = await run_event(_event_rows(count))

    assert ("Start vote" in _labels(view)) is vote
    assert "Pick one" in _labels(view)


# Clicks


def _http_error(cls=discord.HTTPException, status=500):
    return cls(MagicMock(status=status, reason="Error"), "Discord said no")


class _Click:
    """A component interaction that records what was sent, in order."""

    def __init__(self, user_id=CALLER, send_polls=True, poll_error=None):
        self.user = SimpleNamespace(id=user_id)
        self.app_permissions = discord.Permissions(send_polls=send_polls)
        self.poll_error = poll_error
        self.log = []
        self.sent = []
        self.response = SimpleNamespace(defer=self._defer, edit_message=self._edit)
        self.followup = SimpleNamespace(send=self._send)

    async def _defer(self):
        self.log.append("defer")

    async def _edit(self, *, view):
        self.log.append(("edit", _button(view, "Start vote").disabled))

    async def edit_original_response(self, *, view):
        self.log.append(("edit", _button(view, "Start vote").disabled))

    async def _send(self, content=None, **kwargs):
        if "poll" in kwargs:
            self.log.append("poll")
            if self.poll_error is not None:
                raise self.poll_error
        self.sent.append({"content": content, **kwargs})

    @property
    def polls(self):
        return [message["poll"] for message in self.sent if "poll" in message]

    @property
    def private_text(self):
        (message,) = self.sent
        assert message["ephemeral"] is True
        return message["content"]


def _button(view, label):
    return next(b for b in view.children if b.label == label)


def _games(count):
    return [{"name": f"Game {i}", "bggid": i, "owners": ["Alice"]} for i in range(1, count + 1)]


def _view(games, event_name="Game Night", load_card=None):
    return PicksView(
        [discord.Embed(title="Games")],
        games,
        author_id=CALLER,
        event_name=event_name,
        load_card=load_card or AsyncMock(),
    )


async def _press(view, label, click):
    await _button(view, label).callback(click)


# Pick one


@pytest.mark.asyncio
async def test_anyone_may_pick_and_gets_the_drawn_games_card(monkeypatch):
    games = _games(3)
    drawn_from = []

    def _last(options):
        drawn_from.append(list(options))
        return options[-1]

    monkeypatch.setattr("utils.picks.random.choice", _last)
    card = discord.Embed(title="Card")
    load_card = AsyncMock(return_value=card)
    click = _Click(user_id=SOMEONE_ELSE)

    await _press(_view(games, load_card=load_card), "Pick one", click)

    assert drawn_from == [games]
    load_card.assert_awaited_once_with(games[-1])
    assert click.log == ["defer"]
    assert click.sent == [{"content": None, "embed": card}]


def _facts_row():
    return (
        *(0, "Stored Game", 2000, 10, 2, 4, 30, 60, 2.5, "4", 100, 7.5),
        *(["Economic"], ["Dice Rolling"], "https://img/full.jpg", "https://img/thumb.jpg"),
    )


@pytest_asyncio.fixture
async def pick_from_reply(bot, cog, send):
    """Send a one-game bgplayable reply, then return a function that clicks Pick one."""
    bot.db_pool.cursor.fetchall.return_value = _playable_rows(1)
    await cog.bg_playable.callback(cog, _ctx(), 4)
    view = send.await_args.kwargs["view"]

    async def _pick():
        click = _Click()
        await _press(view, "Pick one", click)
        (message,) = click.sent
        assert message["embed"].footer.text == BGG_CREDIT_FOOTER
        return message["embed"]

    return _pick


@pytest.mark.asyncio
async def test_pick_shows_the_stored_card(bot, pick_from_reply):
    bot.db_pool.cursor.fetchall.return_value = [_facts_row()]

    card = await pick_from_reply()

    assert _params(bot) == ([0], False, 30)
    assert card.title == "**Stored Game**"
    assert "2.50 / 5" in card.description
    assert card.image.url == "https://img/full.jpg"


@pytest.mark.asyncio
async def test_pick_without_facts_shows_name_and_owners(bot, pick_from_reply):
    bot.db_pool.cursor.fetchall.return_value = []

    card = await pick_from_reply()

    assert "Game 0" in card.title
    assert "Alice" in card.description
    assert "details arrive with the daily sync" in card.description


@pytest.mark.asyncio
async def test_pick_when_the_database_fails_still_names_the_game(bot, pick_from_reply, caplog):
    bot.db_pool.cursor.execute.side_effect = RuntimeError("db down")

    with caplog.at_level(logging.ERROR):
        card = await pick_from_reply()

    assert "Game 0" in card.title
    assert "Alice" in card.description
    assert "could not be read" in card.description
    assert "daily sync" not in card.description
    assert "db down" in caplog.text


# Start vote


@pytest.mark.asyncio
async def test_caller_starts_a_poll_of_the_top_five():
    view = _view(_games(6))
    click = _Click()

    await _press(view, "Start vote", click)

    (poll,) = click.polls
    assert [answer.text for answer in poll.answers] == [f"Game {i}" for i in range(1, 6)]
    assert "Game Night" in poll.question
    assert poll.multiple is True
    assert poll.duration.total_seconds() == 24 * 3600
    assert click.log == [("edit", True), "poll"]


@pytest.mark.asyncio
async def test_someone_else_cannot_start_the_vote():
    view = _view(_games(3))
    click = _Click(user_id=SOMEONE_ELSE)

    await _press(view, "Start vote", click)

    assert "Only the person who ran" in click.private_text
    assert _button(view, "Start vote").disabled is False


@pytest.mark.asyncio
async def test_double_click_starts_one_poll():
    """The second click arrives while Discord is still answering the first."""
    view = _view(_games(3))
    first, second = _Click(), _Click()

    async def _edit(*, view):
        await _press(view, "Start vote", second)

    first.response.edit_message = _edit

    await _press(view, "Start vote", first)

    assert len(first.polls) == 1
    assert "already" in second.private_text


@pytest.mark.asyncio
async def test_poll_texts_are_cut_to_discords_limits():
    games = _games(2)
    games[0]["name"] = "T" * 70
    click = _Click()

    await _press(_view(games, event_name="N" * 400), "Start vote", click)

    (poll,) = click.polls
    assert poll.answers[0].text == "T" * 55
    assert len(poll.question) == 300


@pytest.mark.asyncio
async def test_missing_poll_permission_is_explained_and_the_button_stays():
    view = _view(_games(3))
    click = _Click(send_polls=False)

    await _press(view, "Start vote", click)

    assert "Create Polls" in click.private_text
    assert _button(view, "Start vote").disabled is False
    allowed = _Click()
    await _press(view, "Start vote", allowed)
    assert len(allowed.polls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [_http_error(), TimeoutError("no answer")])
async def test_failed_poll_enables_the_button_again(caplog, error):
    view = _view(_games(3))
    click = _Click(poll_error=error)

    with caplog.at_level(logging.WARNING):
        await _press(view, "Start vote", click)

    assert click.log == [("edit", True), "poll", ("edit", False)]
    assert "could not start the vote" in click.private_text
    assert str(error) in caplog.text
    retry = _Click()
    await _press(view, "Start vote", retry)
    assert len(retry.polls) == 1


@pytest.mark.asyncio
async def test_vote_click_discord_did_not_accept_leaves_the_button_usable():
    view = _view(_games(3))
    click = _Click()
    click.response.edit_message = AsyncMock(side_effect=_http_error(discord.NotFound, 404))

    with pytest.raises(discord.NotFound):
        await _press(view, "Start vote", click)

    assert click.sent == []
    assert _button(view, "Start vote").disabled is False


# Timeout


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("label", "options"),
    [
        ("Pick one", {}),
        ("Start vote", {}),
        ("Start vote", {"user_id": SOMEONE_ELSE}),
        ("Start vote", {"send_polls": False}),
    ],
)
async def test_timeout_edits_through_the_newest_click_on_any_button(label, options):
    """Every click restarts the 10 minutes, so the original reply's token may have expired."""
    view = _view(_games(3))
    view.message = SimpleNamespace(edit=AsyncMock())
    click = _Click(**options)
    await _press(view, label, click)
    click.log.clear()

    await view.on_timeout()

    assert view.timeout == LIST_TIMEOUT
    assert click.log == [("edit", True)]
    view.message.edit.assert_not_awaited()
    assert all(button.disabled for button in view.children)


# Category and mechanic suggestions


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["bgplayable", "eventgames"])
async def test_command_tree_reports_tag_suggestions(real_bot, command):
    payload = real_bot.tree.get_command(command).to_dict(real_bot.tree)

    options = {o["name"]: o for o in payload["options"]}
    assert options["category"]["autocomplete"] is True
    assert options["mechanic"]["autocomplete"] is True
    assert not any(options[name]["required"] for name in ("max_weight", "best", "category"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("callback", "kind"),
    [("suggest_categories", "categories"), ("suggest_mechanics", "mechanics")],
)
async def test_tag_suggestions(bot, cog, callback, kind):
    bot.db_pool.cursor.fetchall.return_value = [("Dice Rolling",), ("D" * 140,)]

    choices = await getattr(cog, callback)(SimpleNamespace(), "d")

    assert _params(bot)["kind"] == kind
    assert [(c.name, c.value) for c in choices] == [
        ("Dice Rolling", "Dice Rolling"),
        ("D" * 100, "D" * 100),
    ]


@pytest.mark.asyncio
async def test_tag_suggestions_are_empty_when_the_database_fails(bot, cog, caplog):
    bot.db_pool.cursor.execute.side_effect = RuntimeError("db down")

    with caplog.at_level(logging.WARNING):
        assert await cog.suggest_categories(SimpleNamespace(), "d") == []

    assert "db down" in caplog.text
