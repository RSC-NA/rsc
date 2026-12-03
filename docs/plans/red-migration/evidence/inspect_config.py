#!/usr/bin/env python3
"""Read-only inventory of a Red instance's RSC Config data, checked against the repo's registered schema.

Usage:
    python3 -I inspect_config.py --repo /path/to/checkout --data /path/to/Red-DiscordBot/data/<instance> \
        [--red-site /path/to/site-packages] [--label NAME]

Opens every file read-only and prints Markdown. Secret-like values are reported as type and length only.
"""

import argparse
import ast
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

IDENT = "6349109713"
SECRET_KEY = re.compile(r"(?i)(^token$|authtoken|key$|secret|password|^OpenAIOrg$|^CombinesApi$|^RapidApi$)")
DIGITS = re.compile(r"^-?\d+$")
DATE_FORMATS = [
    ("iso8601 with offset", re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(\.\d+)?([+-]\d{2}:\d{2}|Z)$")),
    ("iso8601 naive", re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(\.\d+)?$")),
    ("date only", re.compile(r"^\d{4}-\d{2}-\d{2}$")),
]

# Expected stored JSON kinds for groups with no TypedDict. Hand-written from the defaults and call sites.
MANUAL_TYPES: dict[str, dict[str, str]] = {
    "GUILD": {"ApiKey": "str | None", "ApiUrl": "str | None", "League": "int | None", "ModmailBot": "int | None", "TimeZone": "str"},
    "Ballchasing": {
        "AuthToken": "str | None",
        "TopLevelGroup": "str | None",
        "LogChannel": "int | None",
        "ManagerRole": "int | None",
        "ReportCategory": "int | None",
    },
    "FreeAgents": {"CheckIns": "list"},
    "PermFAPoll": {
        "PollId": "int | None",
        "TierId": "int | None",
        "TierName": "str | None",
        "Season": "int | None",
        "CreatedAt": "int | None",
        "ExpiresAt": "int | None",
        "CreatedBy": "int | None",
        "ClosedAt": "int | None",
        "ClosedBy": "int | None",
        "LastRemindAt": "int | None",
        "DmsCleaned": "bool",
        "Recipients": "dict",
    },
}


def jtype(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, int):
        return "int"
    if isinstance(v, float):
        return "float"
    if isinstance(v, str):
        return "str"
    if isinstance(v, list):
        return "list"
    return "dict"


def date_format(s: str) -> str | None:
    for name, rx in DATE_FORMATS:
        if rx.match(s):
            return name
    return None


def describe(key: str, v: Any) -> tuple[str, str, str]:
    """Return (type, size, example) with secrets redacted."""
    t = jtype(v)
    if t in ("list", "dict"):
        return t, str(len(v)), ""
    if t == "str":
        if SECRET_KEY.search(key):
            return t, f"len {len(v)}", "<secret>"
        fmt = date_format(v)
        if fmt:
            return t, f"len {len(v)}", f"`{v}` ({fmt})"
        if DIGITS.match(v):
            return t, f"len {len(v)}", f"`{v}` (digits)"
        shown = v if len(v) <= 40 else v[:37] + "..."
        return t, f"len {len(v)}", "`" + shown.replace("\n", "\\n").replace("|", "\\|") + "`"
    if SECRET_KEY.search(key) and t != "null":
        return t, "", "<secret>"
    return t, "", f"`{json.dumps(v)}`"


def shape(v: Any, depth: int = 0) -> str:
    """Compact structural description of nested JSON (no values)."""
    t = jtype(v)
    if t == "list":
        if not v:
            return "[]"
        inner = Counter(shape(x, depth + 1) for x in v)
        return "[" + " \\| ".join(f"{s} x{n}" for s, n in inner.most_common()) + "]"
    if t == "dict":
        if not v:
            return "{}"
        if all(DIGITS.match(k) for k in v) and depth < 4:
            inner = Counter(shape(x, depth + 1) for x in v.values())
            return "{<digits>: " + " \\| ".join(f"{s} x{n}" for s, n in inner.most_common()) + "}"
        if depth >= 4:
            return "{" + ",".join(sorted(v)) + "}"
        return "{" + ", ".join(f"{k}: {shape(x, depth + 1)}" for k, x in v.items()) + "}"
    if t == "str":
        fmt = date_format(v)
        if fmt:
            return f"str({fmt})"
        if DIGITS.match(v):
            return "str(digits)"
    return t


# ---------- repo schema ----------


def module_assigns(tree: ast.Module) -> dict[str, ast.expr]:
    out: dict[str, ast.expr] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    out[t.id] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            out[node.target.id] = node.value
    return out


def literal(node: ast.expr) -> Any:
    try:
        return ast.literal_eval(node)
    except ValueError:
        return ast.unparse(node)


def typed_dicts(repo: Path) -> dict[str, dict[str, str]]:
    tree = ast.parse((repo / "rsc" / "types.py").read_text())
    out: dict[str, dict[str, str]] = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and any(ast.unparse(b) == "TypedDict" for b in node.bases):
            out[node.name] = {
                s.target.id: ast.unparse(s.annotation) for s in node.body if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name)
            }
    return out


def registered_schema(repo: Path) -> dict[str, dict[str, Any]]:
    """{group: {"depth": n, "where": path, "defaults": {k: v}, "types": {k: annotation}}}."""
    tds = typed_dicts(repo)
    schema: dict[str, dict[str, Any]] = {}
    for path in sorted((repo / "rsc").rglob("*.py")):
        src = path.read_text()
        if "register_" not in src and "init_custom" not in src:
            continue
        tree = ast.parse(src)
        assigns = module_assigns(tree)
        depths: dict[str, int] = {}

        def group_name(arg: ast.expr) -> str:
            if isinstance(arg, ast.Constant):
                return str(arg.value)
            if isinstance(arg, ast.Name) and isinstance(const := assigns.get(arg.id), ast.Constant):
                return str(const.value)
            return ast.unparse(arg)

        calls = [(n, n.func.attr) for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)]
        for c, attr in calls:
            if attr == "init_custom":
                depths[group_name(c.args[0])] = literal(c.args[1])
        for c, attr in calls:
            if attr not in ("register_custom", "register_guild", "register_global"):
                continue
            group = {"register_guild": "GUILD", "register_global": "GLOBAL"}.get(attr) or group_name(c.args[0])
            defaults: dict[str, Any] = {}
            types: dict[str, str] = {}
            for kw in c.keywords:
                if kw.arg is not None:
                    defaults[kw.arg] = literal(kw.value)
                    continue
                if not isinstance(kw.value, ast.Name):
                    continue
                val = assigns.get(kw.value.id)
                if isinstance(val, ast.Dict):
                    defaults.update({literal(k): literal(v) for k, v in zip(val.keys, val.values) if k is not None})
                elif isinstance(val, ast.Call):
                    defaults.update({k.arg: literal(k.value) for k in val.keywords if k.arg})
                    types.update(tds.get(ast.unparse(val.func), {}))
            schema[group] = {
                "depth": 1 if group == "GUILD" else (0 if group == "GLOBAL" else depths.get(group, 0)),
                "where": str(path.relative_to(repo)),
                "defaults": defaults,
                "types": types or MANUAL_TYPES.get(group, {}),
            }
    return schema


def top_level_app_commands(repo: Path) -> dict[str, str]:
    """{command name: file} for top-level chat-input commands and groups defined in rsc/."""
    out: dict[str, str] = {}
    for path in sorted((repo / "rsc").rglob("*.py")):
        tree = ast.parse(path.read_text())
        rel = str(path.relative_to(repo))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.Call):
                f = ast.unparse(node.value.func)
                kws = {k.arg: k.value for k in node.value.keywords}
                if f.endswith("app_commands.Group") and "parent" not in kws and "name" in kws:
                    out[str(literal(kws["name"]))] = rel
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for d in node.decorator_list:
                    call = d if isinstance(d, ast.Call) else None
                    f = ast.unparse(call.func if call else d)
                    if f in ("app_commands.command", "discord.app_commands.command"):
                        kws = {k.arg: k.value for k in call.keywords} if call else {}
                        out[str(literal(kws["name"])) if "name" in kws else node.name] = rel
                    if f.endswith("context_menu"):
                        out["<context menu> " + node.name] = rel
    return out


# ---------- data ----------


def load(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def entries(group_data: dict[str, Any], depth: int) -> list[tuple[tuple[str, ...], dict[str, Any]]]:
    """Flatten a Config group into (identifier path, leaf dict) pairs."""
    if depth == 0:
        return [((), group_data)]
    out = []
    for k, v in group_data.items():
        for sub, leaf in entries(v, depth - 1) if isinstance(v, dict) and depth > 1 else [((), v)]:
            out.append(((k, *sub), leaf))
    return out


def expected_kinds(annotation: str) -> set[str]:
    a = annotation.replace(" ", "")
    kinds: set[str] = set()
    for part in a.split("|"):
        if part == "None":
            kinds.add("null")
        elif part.startswith("list"):
            kinds.add("list")
        elif part.startswith("dict"):
            kinds.add("dict")
        elif part == "bool":
            kinds.add("bool")
        elif part == "str":
            kinds.add("str")
        elif part == "int" or part.startswith("discord."):
            kinds.add("int")
    return kinds


def md_table(headers: list[str], rows: list[list[Any]]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    lines += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return "\n".join(lines)


def report_rsc(data_dir: Path, schema: dict[str, dict[str, Any]]) -> list[str]:
    path = data_dir / "cogs" / "RSC" / "settings.json"
    out = [f"### RSC cog Config (`{path}`)", "", f"File size: {path.stat().st_size} bytes.", ""]
    raw = load(path)
    out.append(f"Top-level identifiers: {list(raw)}.")
    data = raw.get(IDENT, {})
    groups_stored = list(data)
    out.append(f"Groups stored under {IDENT}: {len(groups_stored)} ({', '.join(groups_stored)}).")
    reg = [g for g in schema if g != "GLOBAL"]
    out.append(f"Groups registered in code: {len(reg)}; registered keys: {sum(len(schema[g]['defaults']) for g in reg)}.")
    never = [g for g in reg if g not in data]
    out.append(f"Registered groups with no stored data (all defaults): {never or 'none'}.")
    out.append(f"Stored groups not registered: {[g for g in data if g not in schema] or 'none'}.")
    out.append("")

    guilds: set[str] = set()
    leaf_keys = 0
    inv_rows, cls_rows, anomaly_rows = [], [], []
    for group, gdata in data.items():
        depth = 0 if group == "GLOBAL" else schema.get(group, {}).get("depth", 1)
        reg_defaults = schema.get(group, {}).get("defaults", {})
        reg_types = schema.get(group, {}).get("types", {})
        stored_keys: Counter[str] = Counter()
        for idpath, leaf in entries(gdata, depth):
            if idpath:
                guilds.add(idpath[0])
            idshape = "/".join(("digits" if DIGITS.match(p) else f"NON-NUMERIC `{p}`") for p in idpath) or "-"
            if not isinstance(leaf, dict):
                inv_rows.append([group, "/".join(idpath), idshape, "(leaf is not a dict)", jtype(leaf), "", ""])
                continue
            for key, v in leaf.items():
                leaf_keys += 1
                stored_keys[key] += 1
                t, size, ex = describe(key, v)
                status = "registered" if key in reg_defaults else ("stale" if group in schema else "unregistered group")
                inv_rows.append([group, "/".join(idpath) or "-", idshape, key, t, size, ex, status])
                if key in reg_types:
                    exp = expected_kinds(reg_types[key])
                    if exp and t not in exp:
                        anomaly_rows.append([group, "/".join(idpath), key, reg_types[key], t, ex or size])
                if t == "str" and DIGITS.match(v) and not SECRET_KEY.search(key):
                    anomaly_rows.append([group, "/".join(idpath), key, reg_types.get(key, "?"), "str of digits", ex])
                if t in ("list", "dict") and v:
                    anomaly_rows.append([group, "/".join(idpath), key, reg_types.get(key, "?"), "nested shape", shape(v)])
                if t == "str" and date_format(v):
                    anomaly_rows.append([group, "/".join(idpath), key, reg_types.get(key, "?"), "datetime string", date_format(v)])
        for key in sorted(set(reg_defaults) | set(stored_keys)):
            n_ids = len(entries(gdata, depth))
            if key in reg_defaults and key in stored_keys:
                c = f"registered (stored in {stored_keys[key]}/{n_ids} ids)"
            elif key in reg_defaults:
                c = "missing (default used everywhere)"
            else:
                c = f"STALE (stored in {stored_keys[key]}/{n_ids} ids, not registered)"
            cls_rows.append(
                [
                    group,
                    key,
                    c,
                    f"`{json.dumps(reg_defaults[key]) if not isinstance(reg_defaults.get(key), str) or key in reg_defaults and reg_defaults[key] is None else reg_defaults[key]}`"
                    if key in reg_defaults
                    else "-",
                ]
            )
    for g in never:
        for key, d in schema[g]["defaults"].items():
            cls_rows.append([g, key, "missing (group never written)", f"`{json.dumps(d) if not isinstance(d, str) else d}`"])

    out.append(f"Distinct first-level ids across groups: {sorted(guilds)}. Leaf keys stored: {leaf_keys}.")
    out += ["", "#### Inventory", "", md_table(["group", "id path", "id shape", "key", "type", "size", "example", "status"], inv_rows)]
    out += ["", "#### Stored vs registered", "", md_table(["group", "key", "classification", "registered default"], cls_rows)]
    out += ["", "#### Type and shape notes", "", md_table(["group", "id path", "key", "annotation", "stored", "detail"], anomaly_rows)]
    return out


def report_core(data_dir: Path, red_site: Path | None, repo_cmds: dict[str, str]) -> list[str]:
    path = data_dir / "core" / "settings.json"
    out = [f"### Red core settings (`{path}`)", "", f"File size: {path.stat().st_size} bytes.", ""]
    core = load(path)["0"]
    out.append(f"Core top-level groups: {list(core)}.")
    g = core.get("GLOBAL", {})
    red_defaults: dict[str, Any] = {}
    if red_site:
        tree = ast.parse((red_site / "redbot" / "core" / "bot.py").read_text())
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "register_global":
                for kw in n.keywords:
                    if kw.arg:
                        red_defaults[kw.arg] = literal(kw.value)
                break
    flat: dict[str, Any] = {}
    for k, v in g.items():
        if isinstance(v, dict) and k not in ("enabled_slash_commands", "enabled_user_commands", "enabled_message_commands"):
            for kk, vv in v.items():
                flat[f"{k}__{kk}"] = vv
        else:
            flat[k] = v
    rows = []
    for k in sorted(set(flat) | set(red_defaults)):
        v = flat.get(k, "<absent>")
        if k == "token":
            shown = f"<secret> {jtype(v)} len {len(v) if isinstance(v, str) else '-'}"
        elif k == "enabled_slash_commands":
            shown = f"dict, {len(v)} entries"
        else:
            shown = f"`{json.dumps(v)}`"
        d = red_defaults.get(k, "<not registered>")
        nondefault = "" if k not in red_defaults or v == "<absent>" or v == d else "non-default"
        rows.append([k, shown, f"`{json.dumps(d)}`" if k != "token" else "`null`", nondefault])
    out += ["", "#### GLOBAL", "", md_table(["key", "stored", "Red default", "note"], rows)]
    for grp in ("GUILD", "MEMBER", "USER", "CHANNEL", "ROLE"):
        out.append(
            f"\n{grp}: {('%d ids, keys ' % len(core[grp])) + str(sorted({kk for v in core[grp].values() for kk in v})) if grp in core else 'absent (no per-' + grp.lower() + ' overrides)'}."
        )
    for grp, gv in core.items():
        if grp not in ("GLOBAL", "GUILD", "MEMBER", "USER", "CHANNEL", "ROLE", "CUSTOM_GROUPS"):
            out.append(f"\nOther core group `{grp}`: {shape(gv)}.")
    cg = core.get("CUSTOM_GROUPS", {})
    out.append(f"\nCUSTOM_GROUPS registry: {json.dumps({c: {i: list(v) for i, v in ids.items()} for c, ids in cg.items()})}.")

    slash = g.get("enabled_slash_commands", {})
    stored = set(slash)
    tree_names = set(repo_cmds)
    out += [
        "",
        "#### enabled_slash_commands vs the repo's top-level app commands",
        "",
        f"Stored entries: {len(slash)}. Value type: {Counter(jtype(v) for v in slash.values())}. Repo top-level commands: {len(tree_names)}.",
        f"Stored names (in order): {', '.join(slash)}.",
        f"Stored but not in the tree (stale): {sorted(stored - tree_names) or 'none'}.",
        f"In the tree but not enabled: {sorted(tree_names - stored) or 'none'}.",
        f"enabled_user_commands: {len(g.get('enabled_user_commands', {}))}, enabled_message_commands: {len(g.get('enabled_message_commands', {}))}.",
    ]
    return out


def report_other_cogs(data_dir: Path) -> list[str]:
    out = ["### Other cogs", ""]
    for f in sorted((data_dir / "cogs").glob("*/settings.json")):
        if f.parent.name == "RSC":
            continue
        d = load(f)
        out.append(f"- `{f.parent.name}` ({f.stat().st_size} bytes): {shape(d)}")
    perms = data_dir / "cogs" / "Permissions" / "settings.json"
    if perms.exists():
        p = load(perms)
        for ident, v in p.items():
            out.append(
                f"  - Permissions {ident}: COG={json.dumps(v.get('COG'))} COMMAND={json.dumps(v.get('COMMAND'))} other={[k for k in v if k not in ('COG', 'COMMAND')]}"
            )
    modlog = data_dir / "cogs" / "ModLog" / "settings.json"
    if modlog.exists():
        m = load(modlog)
        for ident, v in m.items():
            cases = v.get("CASES", {})
            out.append(
                f"  - ModLog {ident}: groups {list(v)}; CASES guilds={len(cases)}, total cases={sum(len(c) for c in cases.values()) if isinstance(cases, dict) else '?'}; CASETYPES={len(v.get('CASETYPES', {}))}; GUILD={json.dumps(v.get('GUILD', {}))[:200]}"
            )
    dl = data_dir / "cogs" / "Downloader" / "settings.json"
    if dl.exists():
        out.append(f"  - Downloader: {json.dumps(load(dl))}")
    rm = data_dir / "cogs" / "RepoManager" / "settings.json"
    if rm.exists():
        out.append(f"  - RepoManager: {json.dumps(load(rm))}")
    cm = data_dir / "cogs" / "CogManager" / "settings.json"
    if cm.exists():
        out.append(f"  - CogManager: {json.dumps(load(cm))}")
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", type=Path, required=True)
    ap.add_argument("--data", type=Path, required=True)
    ap.add_argument("--red-site", type=Path)
    ap.add_argument("--label", default="")
    ap.add_argument("--schema-only", action="store_true")
    a = ap.parse_args()
    schema = registered_schema(a.repo)
    cmds = top_level_app_commands(a.repo)
    if a.schema_only:
        rows = [[g, s["depth"], s["where"], len(s["defaults"]), ", ".join(s["defaults"])] for g, s in schema.items()]
        print(md_table(["group", "id depth", "file", "keys", "key names"], rows))
        print(f"\nTotal registered keys: {sum(len(s['defaults']) for s in schema.values())}")
        print(f"\nTop-level app commands in repo ({len(cmds)}): {', '.join(sorted(cmds))}")
        return
    print(f"## {a.label or a.data}\n")
    print("\n".join(report_rsc(a.data, schema)))
    print()
    print("\n".join(report_core(a.data, a.red_site, cmds)))
    print()
    print("\n".join(report_other_cogs(a.data)))


if __name__ == "__main__":
    main()
