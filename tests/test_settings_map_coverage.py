"""The importer's key map covers exactly the keys the cog registered with Red's Config.

The registered keys come from scripts/red_schema.py, the snapshot of the cog's `register_*` calls
taken before they were deleted, so every key production's Red JSON can hold has exactly one home.
"""

import pytest

from scripts import import_red_settings as importer
from scripts.red_schema import RED_SCHEMA


def test_red_registered_89_keys_in_14_groups():
    assert len(RED_SCHEMA) == 14
    assert sum(len(g.defaults) for g in RED_SCHEMA.values()) == 89


@pytest.mark.parametrize("group", sorted(RED_SCHEMA))
def test_every_registered_key_has_exactly_one_home(group: str):
    registered = set(RED_SCHEMA[group].defaults)
    settings = set(importer.SETTINGS_MAP[group][1]) if group in importer.SETTINGS_MAP else set()
    state = set(importer.STATE_KEYS.get(group, ()))
    retired = set(importer.RETIRED_KEYS.get(group, ()))
    assert settings.isdisjoint(state) and settings.isdisjoint(retired) and state.isdisjoint(retired)
    assert settings | state | retired == registered


def test_the_importer_maps_no_group_red_did_not_register():
    assert set(importer.SETTINGS_MAP) | set(importer.STATE_KEYS) == set(RED_SCHEMA)


@pytest.mark.parametrize("group", sorted(RED_SCHEMA))
def test_identifier_depths_match_init_custom(group: str):
    assert importer.DEPTH.get(group, 1) == RED_SCHEMA[group].depth


@pytest.mark.parametrize("group", sorted(importer.SETTINGS_MAP))
def test_red_defaults_read_as_the_document_defaults(group: str):
    # A key Red never stored, or stored as its default, must read the same once imported.
    model, mapping = importer.SETTINGS_MAP[group]
    defaults = model().model_dump(mode="json")
    for key, name in mapping.items():
        red_default = RED_SCHEMA[group].defaults[key]
        imported = model.model_validate({name: red_default}) if red_default is not None else model()
        assert imported.model_dump(mode="json")[name] == defaults[name], f"{group}.{key}"
