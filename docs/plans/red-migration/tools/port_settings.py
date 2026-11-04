#!/usr/bin/env python3
"""Port Red Config settings reads and writes onto the settings store, one Red group at a time.

    uv run python docs/plans/red-migration/tools/port_settings.py Welcome Thread
    uv run python docs/plans/red-migration/tools/port_settings.py Welcome --dry-run

SETTINGS_MAP in scripts/import_red_settings.py drives it: (Red group, key) -> (document, field).
State keys are never touched.

Pass 1 inlines pass-through accessors. An accessor is a method whose whole body is one
`self.config.custom("<Group>", str(guild.id)).<Key>()` read, `self.config.guild(guild).<Key>()`
for GUILD, or one `.<Key>.set(x)` write. Every `await <recv>.<accessor>(...)` under rsc/ becomes

    <recv>.store.settings.get(<Doc>, <guild>.id).<field>
    await <recv>.store.settings.update(<Doc>, <guild>.id, lambda s: s.replace(<field>=<x>))

and the accessor and its rsc/abc.py declaration are deleted. A read is inlined only when the field
holds what Red returned (bool, int, str or None). A secret, a time zone, a collection or a mapping
changes type at the read, so its accessor is reported for a hand port.

Pass 2 swaps any Config read of such a field and any Config write of a settings key that is left,
in place. That covers accessors with real logic (id to Discord object, validation), which keep
their name and signature.

It prints what it changed, every Config line of the group it left, and every reference to a
deleted accessor it could not rewrite, tests included.
"""

import argparse
import ast
import re
import shutil
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from types import NoneType, UnionType
from typing import Annotated, Union, get_args, get_origin

ROOT = Path(__file__).resolve().parents[4]
RSC = ROOT / "rsc"
ABC = RSC / "abc.py"
sys.path.insert(0, str(ROOT))

from scripts.import_red_settings import SETTINGS_MAP  # noqa: E402

FAITHFUL = (bool, int, str, NoneType)


def faithful(group: str, key: str) -> bool:
    model, mapping = SETTINGS_MAP[group]
    annotation = model.model_fields[mapping[key]].annotation
    members = get_args(annotation) if get_origin(annotation) in (Union, UnionType) else (annotation,)
    return all((get_args(m)[0] if get_origin(m) is Annotated else m) in FAITHFUL for m in members)


@dataclass(frozen=True)
class Target:
    """One `<recv>.config...<Key>` access: who holds the config, which group, which guild id."""

    recv: str
    group: str
    key: str
    guild_id: str


def config_group(node: ast.expr, src: str) -> tuple[str, str, str] | None:
    """(recv, group, guild id source) for `<recv>.config.custom("G", str(X))` or `<recv>.config.guild(G)`."""
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
        return None
    holder = node.func.value
    if not (isinstance(holder, ast.Attribute) and holder.attr == "config"):
        return None
    recv = seg(src, holder.value)
    if node.func.attr == "guild" and len(node.args) == 1:
        return recv, "GUILD", member(src, node.args[0], "id")
    if node.func.attr != "custom" or len(node.args) != 2:
        return None
    group, ident = node.args
    if not (isinstance(group, ast.Constant) and isinstance(group.value, str)):
        return None
    if not (isinstance(ident, ast.Call) and isinstance(ident.func, ast.Name) and ident.func.id == "str" and len(ident.args) == 1):
        return None
    return recv, group.value, seg(src, ident.args[0])


def read_target(node: ast.expr, src: str) -> Target | None:
    """`await <config group>.<Key>()`."""
    if not (isinstance(node, ast.Await) and isinstance(node.value, ast.Call) and not node.value.args):
        return None
    func = node.value.func
    if not isinstance(func, ast.Attribute):
        return None
    found = config_group(func.value, src)
    return Target(*found[:2], func.attr, found[2]) if found else None


def write_target(node: ast.expr, src: str) -> tuple[Target, ast.expr] | None:
    """`await <config group>.<Key>.set(x)`, with x."""
    if not (isinstance(node, ast.Await) and isinstance(node.value, ast.Call) and len(node.value.args) == 1):
        return None
    func = node.value.func
    if not (isinstance(func, ast.Attribute) and func.attr == "set" and isinstance(func.value, ast.Attribute)):
        return None
    found = config_group(func.value.value, src)
    return (Target(*found[:2], func.value.attr, found[2]), node.value.args[0]) if found else None


SKIP: set[str] = set()


def is_setting(t: Target, groups: set[str]) -> bool:
    return t.group in groups and t.key in SETTINGS_MAP[t.group][1] and f"{t.group}.{t.key}" not in SKIP


def seg(src: str, node: ast.AST) -> str:
    text = ast.get_source_segment(src, node)
    assert text is not None
    return text


def member(src: str, node: ast.expr, attr: str) -> str:
    text = seg(src, node)
    return f"{text}.{attr}" if isinstance(node, (ast.Name, ast.Attribute, ast.Call, ast.Subscript)) else f"({text}).{attr}"


def doc_of(t: Target) -> tuple[str, str]:
    model, mapping = SETTINGS_MAP[t.group]
    return model.__name__, mapping[t.key]


def get_expr(t: Target) -> str:
    doc, field = doc_of(t)
    return f"{t.recv}.store.settings.get({doc}, {t.guild_id}).{field}"


def update_call(t: Target, value: str) -> str:
    doc, field = doc_of(t)
    used = {n.id for n in ast.walk(ast.parse(f"({value})", mode="eval")) if isinstance(n, ast.Name)}
    p = "doc" if "s" in used else "s"
    return f"{t.recv}.store.settings.update({doc}, {t.guild_id}, lambda {p}: {p}.replace({field}={value}))"


def names(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


@dataclass
class Accessor:
    name: str
    path: Path
    node: ast.FunctionDef | ast.AsyncFunctionDef
    target: Target
    guild_param: str
    value_param: str | None = None
    value: ast.expr | None = None
    value_src: str = ""


def params(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    return [a.arg for a in fn.args.args]


def find_accessor(path: Path, src: str, fn: ast.FunctionDef | ast.AsyncFunctionDef, groups: set[str]) -> Accessor | str | None:
    """An Accessor, a reason it cannot be inlined, or None if it touches no settings key of `groups`."""
    body = fn.body
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
        body = body[1:]
    names_ = params(fn)
    if len(body) != 1 or not names_ or names_[0] != "self" or len(names_) not in (2, 3):
        return None
    stmt = body[0]
    guild = names_[1]
    if isinstance(stmt, ast.Return) and stmt.value is not None and len(names_) == 2:
        t = read_target(stmt.value, src)
        if t is None or t.recv != "self" or not is_setting(t, groups) or t.guild_id != f"{guild}.id":
            return None
        if not faithful(t.group, t.key):
            return f"reads {t.group}.{t.key}, whose field changes type"
        return Accessor(fn.name, path, fn, t, guild)
    if isinstance(stmt, ast.Expr) and len(names_) == 3:
        found = write_target(stmt.value, src)
        if found is None:
            return None
        t, value = found
        if t.recv != "self" or not is_setting(t, groups) or t.guild_id != f"{guild}.id":
            return None
        if guild in names(value):
            return f"writes {t.group}.{t.key} from the guild"
        return Accessor(fn.name, path, fn, t, guild, names_[2], value, seg(src, value))
    return None


def substitute(acc: Accessor, arg_src: str, arg: ast.expr) -> str:
    """The setter's value expression with its parameter replaced by the caller's argument."""
    assert acc.value is not None and acc.value_param is not None
    if isinstance(acc.value, ast.Name):
        return arg_src
    atomic = isinstance(arg, (ast.Name, ast.Attribute, ast.Call, ast.Subscript, ast.Constant))
    text = arg_src if atomic else f"({arg_src})"
    base_line, base_col = acc.value.lineno, acc.value.col_offset
    spots = sorted(
        ((n.lineno - base_line, n.col_offset, n.end_col_offset) for n in ast.walk(acc.value) if isinstance(n, ast.Name) and n.id == acc.value_param),
        reverse=True,
    )
    lines = acc.value_src.split("\n")
    for row, start, end in spots:
        shift = base_col if row == 0 else 0
        line = lines[row].encode()
        lines[row] = (line[: start - shift] + text.encode() + line[end - shift :]).decode()
    return "\n".join(lines)


class Edits:
    """Byte-range replacements on one file, applied back to front."""

    def __init__(self, src: str) -> None:
        self.src = src
        self.raw = src.encode()
        self.starts = [0]
        for line in self.raw.split(b"\n")[:-1]:
            self.starts.append(self.starts[-1] + len(line) + 1)
        self.spans: list[tuple[int, int, str]] = []

    def offset(self, line: int, col: int) -> int:
        return self.starts[line - 1] + col

    def node(self, node: ast.AST, text: str) -> None:
        assert node.end_lineno is not None and node.end_col_offset is not None
        self.spans.append((self.offset(node.lineno, node.col_offset), self.offset(node.end_lineno, node.end_col_offset), text))

    def lines(self, first: int, last: int) -> None:
        """Delete whole lines first..last, and one blank line above them."""
        start = self.starts[first - 1]
        end = self.starts[last] if last < len(self.starts) else len(self.raw)
        if first > 1 and not self.raw[self.starts[first - 2] : start].strip():
            start = self.starts[first - 2]
        self.spans.append((start, end, ""))

    def apply(self) -> str:
        out = self.raw
        last = len(out) + 1
        for start, end, text in sorted(self.spans, reverse=True):
            if end > last:
                raise SystemExit(f"overlapping edits at byte {start}")
            out = out[:start] + text.encode() + out[end:]
            last = start
        return out.decode()


def retire_typed_dict(src: str, edits: Edits, docs: set[str]) -> set[str]:
    """Free the document's name where an rsc.types TypedDict of the same name only builds Red's
    registration defaults: its calls become dict literals and its import goes. Returns the names freed."""
    tree = ast.parse(src)
    freed: set[str] = set()
    for node in tree.body:
        if not (isinstance(node, ast.ImportFrom) and node.module == "rsc.types"):
            continue
        clash = {a.name for a in node.names if a.asname is None} & docs
        if not clash:
            continue
        rest = [a.name if a.asname is None else f"{a.name} as {a.asname}" for a in node.names if a.name not in clash]
        if rest:
            edits.node(node, f"from rsc.types import {', '.join(rest)}")
        else:
            assert node.end_lineno is not None
            edits.lines(node.lineno, node.end_lineno)
        freed |= clash
    converted: set[int] = set()
    for call in ast.walk(tree):
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id in freed:
            if call.args or any(k.arg is None for k in call.keywords):
                raise SystemExit(f"{call.func.id}(...) at line {call.lineno} is not keywords only")
            items = ", ".join(f'"{k.arg}": {seg(src, k.value)}' for k in call.keywords)
            edits.node(call, "{" + items + "}")
            converted.add(id(call.func))
    for name in ast.walk(tree):
        if isinstance(name, ast.Name) and name.id in freed and id(name) not in converted:
            raise SystemExit(f"the rsc.types {name.id} is used at line {name.lineno} for more than registration defaults")
    return freed


def def_lines(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[int, int]:
    first = min([fn.lineno, *(d.lineno for d in fn.decorator_list)])
    assert fn.end_lineno is not None
    return first, fn.end_lineno


def add_import(src: str, edits: Edits, docs: set[str]) -> None:
    tree = ast.parse(src)
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "rsc.db" and node.level == 0:
            have = {a.name for a in node.names}
            edits.node(node, f"from rsc.db import {', '.join(sorted(have | docs))}")
            return
    rsc_imports = [n for n in tree.body if isinstance(n, ast.ImportFrom) and (n.module or "").startswith("rsc.")]
    after = [n for n in rsc_imports if (n.module or "") > "rsc.db"]
    line = f"from rsc.db import {', '.join(sorted(docs))}\n"
    if after:
        edits.spans.append((edits.offset(after[0].lineno, 0), edits.offset(after[0].lineno, 0), line))
    else:
        anchor = rsc_imports[-1] if rsc_imports else [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))][-1]
        assert anchor.end_lineno is not None
        at = edits.starts[anchor.end_lineno] if anchor.end_lineno < len(edits.starts) else len(edits.raw)
        edits.spans.append((at, at, line))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("groups", nargs="+", choices=sorted(SETTINGS_MAP), help="Red groups to port")
    parser.add_argument("--dry-run", action="store_true", help="report only, write nothing")
    parser.add_argument("--skip", action="append", default=[], metavar="GROUP.KEY", help="leave this key on Config")
    args = parser.parse_args()
    groups = set(args.groups)
    SKIP.update(args.skip)

    files = sorted(p for p in RSC.rglob("*.py") if "migrations" not in p.parts)
    sources = {p: p.read_text(encoding="utf-8") for p in files}
    trees = {p: ast.parse(s) for p, s in sources.items()}

    accessors: dict[str, Accessor] = {}
    kept: list[str] = []
    for path, tree in trees.items():
        for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
            for fn in cls.body:
                if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or path == ABC:
                    continue
                found = find_accessor(path, sources[path], fn, groups)
                if isinstance(found, Accessor):
                    if fn.name in accessors:
                        raise SystemExit(f"{fn.name} is defined twice")
                    accessors[fn.name] = found
                elif isinstance(found, str):
                    kept.append(f"{path.relative_to(ROOT)}:{fn.lineno} {fn.name}: {found}")

    edits = {p: Edits(s) for p, s in sources.items()}
    needs: dict[Path, set[str]] = defaultdict(set)
    inlined: dict[str, int] = defaultdict(int)
    swapped: dict[Path, int] = defaultdict(int)
    unhandled: list[str] = []
    handled_ids: set[int] = set()
    deleted_bodies: set[int] = set()

    for acc in accessors.values():
        first, last = def_lines(acc.node)
        edits[acc.path].lines(first, last)
        deleted_bodies.update(id(n) for n in ast.walk(acc.node))

    for path, tree in trees.items():
        src = sources[path]
        for node in ast.walk(tree):
            if id(node) in deleted_bodies:
                continue
            if isinstance(node, ast.Await) and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Attribute):
                acc = accessors.get(node.value.func.attr)
                if acc is not None and path != ABC:
                    call = node.value
                    handled_ids.add(id(call.func))
                    guild = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == acc.guild_param), None)
                    value = None
                    if acc.value_param is not None:
                        value = call.args[1] if len(call.args) > 1 else next((k.value for k in call.keywords if k.arg == acc.value_param), None)
                    if guild is None or (acc.value_param is not None and value is None):
                        unhandled.append(f"{path.relative_to(ROOT)}:{node.lineno} call shape: {seg(src, node)}")
                        continue
                    t = Target(seg(src, call.func.value), acc.target.group, acc.target.key, member(src, guild, "id"))
                    if value is None:
                        edits[path].node(node, get_expr(t))
                    else:
                        new_value = substitute(acc, seg(src, value), value)
                        edits[path].node(call, update_call(t, new_value))
                    needs[path].add(doc_of(t)[0])
                    inlined[acc.name] += 1
                    continue
                t = read_target(node, src)
                if t is not None and is_setting(t, groups) and faithful(t.group, t.key):
                    edits[path].node(node, get_expr(t))
                    needs[path].add(doc_of(t)[0])
                    swapped[path] += 1
                    continue
                found = write_target(node, src)
                if found is not None and is_setting(found[0], groups):
                    t, value = found
                    edits[path].node(node.value, update_call(t, seg(src, value)))
                    needs[path].add(doc_of(t)[0])
                    swapped[path] += 1
            elif isinstance(node, ast.Attribute) and node.attr in accessors and id(node) not in handled_ids:
                if path == ABC:
                    continue
                unhandled.append(f"{path.relative_to(ROOT)}:{node.lineno} not an awaited call: {seg(src, node)}")

    for fn in (n for n in ast.walk(trees[ABC]) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
        if fn.name in accessors:
            edits[ABC].lines(*def_lines(fn))

    freed: set[str] = set()
    for path, docs in needs.items():
        freed |= retire_typed_dict(sources[path], edits[path], docs)
    types_py = RSC / "types.py"
    for name in sorted(freed):
        still_used = any(
            re.search(rf"from rsc\.types import .*\b{name}\b", sources[p]) and p not in needs for p in files if p != types_py
        )
        cls = next(n for n in trees[types_py].body if isinstance(n, ast.ClassDef) and n.name == name)
        if not still_used:
            edits[types_py].lines(*def_lines(cls))
            print(f"Deleted the rsc.types TypedDict {name}, which only built Red's registration defaults")

    changed: list[Path] = []
    for path, e in edits.items():
        if not e.spans:
            continue
        if needs[path]:
            add_import(sources[path], e, needs[path])
        changed.append(path)
        if not args.dry_run:
            path.write_text(e.apply(), encoding="utf-8")

    if changed and not args.dry_run:
        paths = [str(p) for p in changed]
        ruff = shutil.which("ruff") or "ruff"
        subprocess.run([ruff, "check", "--fix", "--select", "F401", "--quiet", *paths], check=False, cwd=ROOT)
        subprocess.run([ruff, "format", "--quiet", *paths], check=True, cwd=ROOT)

    print(f"Inlined and deleted {len(accessors)} accessors:")
    for name, acc in sorted(accessors.items()):
        doc, field = doc_of(acc.target)
        print(f"    {name} -> {doc}.{field}, {inlined[name]} call sites")
    print("Swapped in place:")
    for path, n in sorted(swapped.items()):
        print(f"    {path.relative_to(ROOT)}: {n}")
    print("Left for a hand port:")
    for line in kept + unhandled:
        print(f"    {line}")
    print("Config lines left in these groups (state keys stay until Phase 2b):")
    for path in files:
        text = edits[path].apply() if args.dry_run else path.read_text(encoding="utf-8")
        for n, line in enumerate(text.splitlines(), 1):
            if ".config." in line and any(f'"{g}"' in line or (g == "GUILD" and ".config.guild(" in line) for g in groups):
                print(f"    {path.relative_to(ROOT)}:{n}: {line.strip()}")
    tests = sorted((ROOT / "tests").rglob("*.py"))
    deleted = re.compile(r"\b(" + "|".join(map(re.escape, accessors)) + r")\b") if accessors else None
    refs = [
        f"{p.relative_to(ROOT)}:{n}: {line.strip()}"
        for p in tests
        for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
        if deleted and deleted.search(line)
    ]
    print(f"Test references to deleted accessors: {len(refs)}")
    for ref in refs:
        print(f"    {ref}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
