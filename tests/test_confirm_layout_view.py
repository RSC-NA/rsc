import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord.ui import ActionRow, Button, Container, TextDisplay
from discord.webhook.async_ import AsyncWebhookAdapter
from pydantic import SecretStr
from sqlalchemy.engine import URL

from rsc.bot import RSCBot
from rsc.config import BotSettings
from rsc.members.views.intent import IntentToPlayView
from rsc.views import Choice, ConfirmLayoutView, ResultView

from .discord_wire import APPLICATION_ID, CHANNEL_ID, MESSAGE, connect_wire, slash_command

STAFF_ID = 3003


def _interaction(*, responded: bool = False) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.user = MagicMock(spec=discord.Member)
    interaction.response = MagicMock()
    interaction.response.is_done.return_value = responded
    interaction.response.send_message = AsyncMock()
    interaction.response.edit_message = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    return interaction


def _view(interaction: MagicMock | None = None, **kwargs) -> ConfirmLayoutView:
    return ConfirmLayoutView(interaction or _interaction(), title="Delete Franchise", description="Delete **Hex Systems**?", **kwargs)


def _container(view: discord.ui.LayoutView) -> Container:
    container = view.children[0]
    assert isinstance(container, Container)
    return container


def _buttons(view: ConfirmLayoutView) -> list[Button]:
    return [b for row in _container(view).children if isinstance(row, ActionRow) for b in row.children if isinstance(b, Button)]


def _texts(view: discord.ui.LayoutView) -> list[str]:
    return [c.content for c in _container(view).children if isinstance(c, TextDisplay)]


class TestLayout:
    async def test_title_description_and_buttons(self):
        view = _view(confirm_label="Delete", confirm_style=discord.ButtonStyle.danger)
        assert _texts(view) == ["## Delete Franchise", "Delete **Hex Systems**?"]
        confirm, cancel = _buttons(view)
        assert (confirm.label, confirm.style) == ("Delete", discord.ButtonStyle.danger)
        assert (cancel.label, cancel.style) == ("Cancel", discord.ButtonStyle.secondary)

    async def test_defaults(self):
        confirm, _ = _buttons(_view())
        assert (confirm.label, confirm.style) == ("Confirm", discord.ButtonStyle.success)
        assert _container(_view()).accent_colour == discord.Colour.orange()

    async def test_a_dry_run_button_sits_between_confirm_and_cancel(self):
        buttons = _buttons(_view(dry_run_label="Dry run"))
        assert [(b.label, b.style) for b in buttons] == [
            ("Confirm", discord.ButtonStyle.success),
            ("Dry run", discord.ButtonStyle.secondary),
            ("Cancel", discord.ButtonStyle.secondary),
        ]


class TestPrompt:
    async def test_responds_when_unanswered(self):
        interaction = _interaction()
        view = _view(interaction)
        await view.prompt()
        interaction.response.send_message.assert_awaited_once()
        assert interaction.response.send_message.await_args.kwargs["view"] is view
        assert interaction.response.send_message.await_args.kwargs["ephemeral"] is True

    async def test_follows_up_when_already_answered(self):
        interaction = _interaction(responded=True)
        view = _view(interaction)
        await view.prompt(ephemeral=False)
        interaction.followup.send.assert_awaited_once()
        assert interaction.followup.send.await_args.kwargs["view"] is view
        assert interaction.followup.send.await_args.kwargs["ephemeral"] is False
        interaction.response.send_message.assert_not_awaited()


class TestClicks:
    @pytest.mark.parametrize(
        ("choice", "title", "colour"),
        [
            (Choice.CONFIRM, "## Deleting", discord.Colour.yellow()),
            (Choice.DRY_RUN, "## Dry Run", discord.Colour.yellow()),
            (Choice.CANCEL, "## Kept", discord.Colour.red()),
        ],
    )
    async def test_click_answers_and_records(self, choice, title, colour):
        view = _view(working_title="Deleting", cancelled_title="Kept", dry_run_label="Dry run")
        click = _interaction()

        (button,) = [b for b in _buttons(view) if getattr(b, "choice", None) is choice]
        await button.callback(click)

        assert view.choice is choice
        assert view.result is (choice is Choice.CONFIRM)
        assert view.is_finished()
        # The click itself is answered, so Discord never shows "This interaction failed"
        result = click.response.edit_message.await_args.kwargs["view"]
        assert isinstance(result, ResultView)
        assert _texts(result)[0] == title
        assert _container(result).accent_colour == colour

    async def test_a_second_click_dispatched_in_the_same_instant_changes_nothing(self):
        view = _view()
        confirm, cancel = _buttons(view)
        first, second = _interaction(), _interaction()

        await asyncio.gather(confirm.callback(first), cancel.callback(second))

        assert view.choice is Choice.CONFIRM
        first.response.edit_message.assert_awaited_once()
        second.response.edit_message.assert_not_awaited()

    async def test_timeout_means_no(self):
        interaction = _interaction()
        view = _view(interaction)
        await view.on_timeout()
        assert view.choice is None
        assert view.result is False
        result = interaction.edit_original_response.await_args.kwargs["view"]
        assert _texts(result) == ["## Time Out", "Sorry, you didn't respond quick enough. Nothing was changed. Please try again."]
        assert _container(result).accent_colour == discord.Colour.yellow()


@pytest.fixture
async def bot(migrated_url: URL):
    settings = BotSettings(
        discord_token=SecretStr("not-a-real-token"),
        database_url=SecretStr(migrated_url.render_as_string(hide_password=False)),
        owner_ids=frozenset({1}),
        web_port=0,
        _env_file=None,
    )
    bot = RSCBot(settings)
    async with bot:
        yield bot


def _click(custom_id: str | None, number: int) -> Any:
    """The INTERACTION_CREATE payload Discord sends when the staff member presses a button on the prompt."""
    command = slash_command("admin", user_id=STAFF_ID)
    return {
        **command,
        "id": str(100 + number),
        "type": 3,
        "token": f"click-token-{number}",
        "data": {"custom_id": custom_id, "component_type": 2},
        "message": MESSAGE | {"flags": discord.MessageFlags(components_v2=True, ephemeral=True).value},
        "channel_id": str(CHANNEL_ID),
        "application_id": str(APPLICATION_ID),
    }


async def test_a_double_click_on_confirm_is_answered_once_through_discord_py(bot, monkeypatch):
    """Through discord.py's own view store: the first press locks the prompt before its answer is sent."""
    wire = connect_wire(bot, monkeypatch)
    send = AsyncWebhookAdapter.request

    async def slow_first_answer(adapter: AsyncWebhookAdapter, route: Any, **kwargs: Any) -> Any:
        if "click-token-1" in route.url:
            await asyncio.sleep(0.05)
        return await send(adapter, route, **kwargs)

    monkeypatch.setattr(AsyncWebhookAdapter, "request", slow_first_answer)
    command = discord.Interaction(data=slash_command("admin", user_id=STAFF_ID), state=bot._connection)
    view = ConfirmLayoutView(command, title="Delete Franchise", description="Delete **Hex Systems**?", working_title="Deleting")
    pressed: list[discord.Interaction] = []

    async def author_only(interaction: discord.Interaction) -> bool:
        pressed.append(interaction)
        return interaction.user == view.author

    monkeypatch.setattr(view, "interaction_check", author_only)
    await view.prompt()
    (prompt,) = wire.to("/callback")
    confirm, cancel = (b.custom_id for b in _buttons(view))

    bot._connection.parse_interaction_create(_click(confirm, 1))
    await asyncio.sleep(0.01)
    # Pressed again while the answer to the first press is on its way.
    bot._connection.parse_interaction_create(_click(confirm, 2))
    bot._connection.parse_interaction_create(_click(cancel, 3))
    async with asyncio.timeout(5):
        await view.wait()
    await wire.wait_for("/callback", count=2)
    await asyncio.sleep(0.1)

    assert view.choice is Choice.CONFIRM
    assert len(pressed) == 1
    prompt_reply, *clicks = wire.to("/callback")
    assert prompt_reply is prompt
    (answer,) = clicks
    assert "click-token-1" in answer.url
    assert answer.card.title == "Deleting"
    assert answer.card.colour == discord.Colour.yellow()


async def test_the_command_edits_the_prompt_only_after_the_click_is_answered(bot, monkeypatch):
    """Discord applies edits to the prompt in arrival order, so the outcome must go out after the working card."""
    wire = connect_wire(bot, monkeypatch)
    send = AsyncWebhookAdapter.request

    async def slow_click_answer(adapter: AsyncWebhookAdapter, route: Any, **kwargs: Any) -> Any:
        if "click-token-1" in route.url:
            await asyncio.sleep(0.05)
        return await send(adapter, route, **kwargs)

    monkeypatch.setattr(AsyncWebhookAdapter, "request", slow_click_answer)
    command = discord.Interaction(data=slash_command("admin", user_id=STAFF_ID), state=bot._connection)
    view = ConfirmLayoutView(command, title="Queue DMs", description="DM **59** players?", working_title="Queueing")
    await view.prompt()
    confirm, _ = (b.custom_id for b in _buttons(view))

    bot._connection.parse_interaction_create(_click(confirm, 1))
    async with asyncio.timeout(5):
        await view.wait()
    await command.edit_original_response(view=ResultView(title="Queued", description="**59** DMs queued.", colour=discord.Colour.green()))

    edits = [request.card.title for request in wire.sent if "click-token-1" in request.url or "@original" in request.url]
    assert edits == ["Queueing", "Queued"]


async def test_the_intent_command_replies_only_after_the_confirm_click_is_answered(bot, monkeypatch):
    """The player's /intent reply must reach Discord after the locked prompt, or the prompt covers it."""
    wire = connect_wire(bot, monkeypatch)
    send = AsyncWebhookAdapter.request

    async def slow_confirm_answer(adapter: AsyncWebhookAdapter, route: Any, **kwargs: Any) -> Any:
        if "click-token-2" in route.url:
            await asyncio.sleep(0.05)
        return await send(adapter, route, **kwargs)

    monkeypatch.setattr(AsyncWebhookAdapter, "request", slow_confirm_answer)
    command = discord.Interaction(data=slash_command("intent", user_id=STAFF_ID), state=bot._connection)
    view = IntentToPlayView(command)
    await view.prompt()

    bot._connection.parse_interaction_create(
        {**_click(None, 1), "data": {"custom_id": view._select.custom_id, "component_type": 3, "values": ["yes"]}}
    )
    await wire.wait_for("click-token-1")
    bot._connection.parse_interaction_create(_click(view._confirm_btn.custom_id, 2))
    async with asyncio.timeout(5):
        await view.wait()
    reply = ResultView(title="Intent Declared", description="See you next season.", colour=discord.Colour.green())
    await command.edit_original_response(view=reply)

    order = ["confirm" if "click-token-2" in r.url else "reply" for r in wire.sent if "click-token-2" in r.url or "@original" in r.url]
    assert order == ["confirm", "reply"]
