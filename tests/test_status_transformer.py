from unittest.mock import MagicMock

import pytest
from discord.app_commands import TransformerError

from rsc.enums import Status
from rsc.transformers import StatusTransformer

interaction = MagicMock()


@pytest.mark.parametrize("typed", ["DE", "de", "DRAFT_ELIGIBLE", "Draft Eligible", " draft eligible "])
async def test_staff_can_type_the_code_the_enum_name_or_the_display_name(typed):
    assert await StatusTransformer().transform(interaction, typed) is Status.DRAFT_ELIGIBLE


async def test_every_suggestion_turns_back_into_its_status():
    transformer = StatusTransformer()
    suggestions = await transformer.autocomplete(interaction, "")

    assert len(suggestions) == len(Status)
    for choice in suggestions:
        status = await transformer.transform(interaction, str(choice.value))
        assert status.full_name == choice.name


async def test_suggestions_narrow_to_what_is_typed():
    suggestions = await StatusTransformer().autocomplete(interaction, "waiver")

    assert {c.name for c in suggestions} == {"Waivers", "Waiver Claim", "Waiver Release"}


async def test_an_unknown_status_is_refused():
    with pytest.raises(TransformerError):
        await StatusTransformer().transform(interaction, "Retired")
