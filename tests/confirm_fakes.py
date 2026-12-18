from typing import TYPE_CHECKING

import pytest

from rsc.views import Choice, ConfirmLayoutView

from .sync_fakes import press, view_text

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


class Staff:
    """The staff member answering every `ConfirmLayoutView` prompt a command shows.

    Each prompt is answered with `choice`, or left to time out when it is None.
    `while_open` runs first, while the prompt is still waiting, as another admin would act.
    """

    def __init__(self) -> None:
        self.choice: Choice | None = Choice.CONFIRM
        self.while_open: Callable[[], Awaitable[object]] | None = None
        self.prompts: list[ConfirmLayoutView] = []

    @property
    def prompt(self) -> str:
        """The text of the last prompt shown."""
        return view_text(self.prompts[-1])

    async def answer(self, view: ConfirmLayoutView) -> bool:
        self.prompts.append(view)
        if self.while_open:
            await self.while_open()
        await press(view, self.choice, [])
        return self.choice is None


@pytest.fixture
def staff(monkeypatch: pytest.MonkeyPatch) -> Staff:
    answers = Staff()

    async def wait(view: ConfirmLayoutView) -> bool:
        return await answers.answer(view)

    monkeypatch.setattr(ConfirmLayoutView, "wait", wait)
    return answers
