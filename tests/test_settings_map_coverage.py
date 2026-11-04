"""The importer's key map covers exactly the keys the code registers with Red's Config.

The registered keys come from the repo's own `register_*` calls, read with `ast`, so a key added
to or removed from a `register_custom` call fails here until the importer maps it.
"""

import ast
from pathlib import Path
from typing import Any

import pytest

from scripts import import_red_settings as importer

REPO = Path(__file__).resolve().parent.parent


def _module_values(tree: ast.Module) -> dict[str, ast.expr]:
    out: dict[str, ast.expr] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            out.update({t.id: node.value for t in node.targets if isinstance(t, ast.Name)})
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            out[node.target.id] = node.value
    return out


def registered_config() -> dict[str, dict[str, Any]]:
    """{group: {"depth": n, "defaults": {key: default}}} from every register_guild and register_custom call under rsc/."""
    groups: dict[str, dict[str, Any]] = {}
    for path in sorted((REPO / "rsc").rglob("*.py")):
        source = path.read_text()
        if "register_" not in source:
            continue
        tree = ast.parse(source)
        values = _module_values(tree)
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)]

        def name_of(arg: ast.expr, values: dict[str, ast.expr] = values) -> str:
            node = values.get(arg.id, arg) if isinstance(arg, ast.Name) else arg
            return str(ast.literal_eval(node))

        depths = {
            name_of(c.args[0]): ast.literal_eval(c.args[1])
            for c in calls
            if isinstance(c.func, ast.Attribute) and c.func.attr == "init_custom"
        }
        for call in calls:
            attr = call.func.attr if isinstance(call.func, ast.Attribute) else ""
            if attr not in ("register_guild", "register_custom"):
                continue
            group = "GUILD" if attr == "register_guild" else name_of(call.args[0])
            defaults: dict[str, Any] = {}
            for kw in call.keywords:
                if kw.arg is not None:
                    defaults[kw.arg] = ast.literal_eval(kw.value)
                elif isinstance(kw.value, ast.Name):
                    value = values[kw.value.id]
                    if isinstance(value, ast.Dict):
                        defaults |= {
                            ast.literal_eval(k): ast.literal_eval(v) for k, v in zip(value.keys, value.values, strict=True) if k is not None
                        }
                    elif isinstance(value, ast.Call):
                        defaults |= {k.arg: ast.literal_eval(k.value) for k in value.keywords if k.arg}
            groups[group] = {"depth": 1 if group == "GUILD" else depths[group], "defaults": defaults}
    return groups


REGISTERED = registered_config()


def test_the_code_registers_89_keys_in_14_groups():
    assert len(REGISTERED) == 14
    assert sum(len(g["defaults"]) for g in REGISTERED.values()) == 89


@pytest.mark.parametrize("group", sorted(REGISTERED))
def test_every_registered_key_has_exactly_one_home(group: str):
    registered = set(REGISTERED[group]["defaults"])
    settings = set(importer.SETTINGS_MAP[group][1]) if group in importer.SETTINGS_MAP else set()
    state = set(importer.STATE_KEYS.get(group, ()))
    assert settings.isdisjoint(state)
    assert settings | state == registered


def test_the_importer_maps_no_group_the_code_does_not_register():
    assert set(importer.SETTINGS_MAP) | set(importer.STATE_KEYS) == set(REGISTERED)


@pytest.mark.parametrize("group", sorted(REGISTERED))
def test_identifier_depths_match_init_custom(group: str):
    assert importer.DEPTH.get(group, 1) == REGISTERED[group]["depth"]


@pytest.mark.parametrize("group", sorted(importer.SETTINGS_MAP))
def test_red_defaults_read_as_the_document_defaults(group: str):
    # A key Red never stored, or stored as its default, must read the same once imported.
    model, mapping = importer.SETTINGS_MAP[group]
    defaults = model().model_dump(mode="json")
    for key, name in mapping.items():
        red_default = REGISTERED[group]["defaults"][key]
        imported = model.model_validate({name: red_default}) if red_default is not None else model()
        assert imported.model_dump(mode="json")[name] == defaults[name], f"{group}.{key}"
