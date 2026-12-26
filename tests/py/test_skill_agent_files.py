# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""Tracked skill and agent files need valid frontmatter and no dangling relative links.

A bad SKILL.md or agent file is synced to every machine, so CI catches it here.
The checker and its self-tests live in this one module (standard library only).
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import unquote

import pytest

ROOT = Path(__file__).resolve().parents[2]
PATTERNS = (
    "dot-agents/skills/*/SKILL.md",
    "dot-claude/agents/*.md",
    "machines/*/skills/*/SKILL.md",
    "machines/*/agents/*.md",
)


KEY_RE = re.compile(r"^([A-Za-z0-9_-]+):(?:[ \t]+(.*))?$")
BLOCK_RE = re.compile(r"^[|>][-+0-9]*$")
FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
CODE_SPAN_RE = re.compile(r"(`+)(?!`).*?(?<!`)\1(?!`)")
TITLE = r"""(?:\s+(?:"[^"]*"|'[^']*'|\([^)]*\)))?"""
DEST = r"(<[^<>\n]*>|[^\s()<]*(?:\([^\s()]*\)[^\s()]*)*)"
INLINE_RE = re.compile(r"!?\[(?:[^\[\]]|\[[^\[\]]*\])*\]\(\s*" + DEST + TITLE + r"\s*\)")
REFDEF_RE = re.compile(r"^ {0,3}\[([^\]]+)\]:\s*(<[^<>\n]*>|\S+)" + TITLE + r"\s*$")
SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def tracked_files(root: Path) -> list[Path]:
    """Every file the patterns match; none at all is fine (public mirror)."""
    found = {p for pattern in PATTERNS for p in root.glob(pattern) if p.is_file()}
    return sorted(found, key=lambda p: p.relative_to(root).as_posix())


def split_frontmatter(lines: list[str]) -> tuple[list[str], list[str]] | str:
    """(frontmatter lines, body lines), or a problem string."""
    if not lines or lines[0].rstrip() != "---":
        return "no frontmatter (first line must be ---)"
    for i, line in enumerate(lines[1:], start=1):
        if line.rstrip() == "---":
            return lines[1:i], lines[i + 1:]
    return "frontmatter not closed (no second --- line)"


def scalar(first: str, more: list[str]) -> str:
    """The text of a YAML scalar, enough to tell whether it is empty."""
    first = first.strip()
    if BLOCK_RE.match(first):
        return " ".join(line.strip() for line in more).strip()
    if first.startswith(('"', "'")):
        quote = first[0]
        text = " ".join([first, *(line.strip() for line in more)]).strip()
        inner = text[1:-1] if len(text) > 1 and text.endswith(quote) else text[1:]
        return inner.replace("''", "'").strip() if quote == "'" else inner.strip()
    parts = [first, *(line.strip() for line in more if not line.lstrip().startswith("#"))]
    return " ".join(p for p in parts if p and not p.startswith("#")).strip()


def top_level_keys(block: list[str]) -> dict[str, str]:
    """Unindented keys with their values; indented and other lines continue the last key."""
    keys: dict[str, tuple[str, list[str]]] = {}
    current = None
    for line in block:
        m = KEY_RE.match(line) if line[:1] not in " \t" else None
        if m:
            current = m.group(1)
            keys[current] = (m.group(2) or "", [])
        elif current is not None:
            keys[current][1].append(line)
    return {key: scalar(first, more) for key, (first, more) in keys.items()}


def strip_code(lines: list[str]) -> list[str]:
    """Lines outside fenced blocks, with inline code spans blanked."""
    out: list[str] = []
    fence = ""
    for line in lines:
        m = FENCE_RE.match(line)
        if fence:
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence) and not m.group(2).strip():
                fence = ""
            continue
        if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
            fence = m.group(1)
            continue
        out.append(CODE_SPAN_RE.sub(" ", line))
    return out


def link_targets(lines: list[str]) -> list[str]:
    """Raw destinations of inline links, images and reference definitions."""
    found: list[str] = []
    for line in strip_code(lines):
        ref = REFDEF_RE.match(line)
        if ref:
            if not ref.group(1).startswith("^"):
                found.append(ref.group(2))
            continue
        found.extend(m.group(1) for m in INLINE_RE.finditer(line))
    return found


def local_path(dest: str) -> str:
    """The relative file path a destination points at, or "" to skip it."""
    if dest.startswith("<") and dest.endswith(">"):
        dest = dest[1:-1]
    dest = dest.strip()
    if not dest or dest[0] in "#/\\~" or SCHEME_RE.match(dest):
        return ""
    dest = re.split(r"[#?]", dest, maxsplit=1)[0]
    return unquote(dest)


def check_file(path: Path, root: Path) -> list[str]:
    rel = path.relative_to(root).as_posix()
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    split = split_frontmatter(lines)
    if isinstance(split, str):
        return [f"{rel}: {split}"]
    block, body = split
    keys = top_level_keys(block)
    problems = [f"{rel}: frontmatter '{key}' is missing or empty"
                for key in ("name", "description") if not keys.get(key)]
    for dest in link_targets(body):
        target = local_path(dest)
        if target and not (path.parent / target).exists():
            problems.append(f"{rel}: dangling link '{dest}' (no {target} next to this file)")
    return problems


# --- the real files -------------------------------------------------------

FILES = tracked_files(ROOT)


@pytest.mark.parametrize("path", FILES, ids=[p.relative_to(ROOT).as_posix() for p in FILES])
def test_real_file(path):
    problems = check_file(path, ROOT)
    assert not problems, "\n".join(problems)


# --- self-tests -----------------------------------------------------------

GOOD = "---\nname: demo\ndescription: A demo skill.\n---\n"
REL = "dot-agents/skills/demo/SKILL.md"


def write(root: Path, text: str, rel: str = REL) -> Path:
    """Write a fixture byte-exact on every OS (no newline translation)."""
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")
    return path


def problems(tmp_path: Path, text: str) -> list[str]:
    return check_file(write(tmp_path, text), tmp_path)


def assert_flags(found: list[str], *words: str) -> None:
    """Exactly one problem, naming the file and every given word."""
    assert len(found) == 1, found
    assert REL in found[0], found
    for word in words:
        assert word in found[0], found


# Frontmatter that must be flagged.

def test_no_frontmatter(tmp_path):
    assert_flags(problems(tmp_path, "# Demo\n\nNo frontmatter here.\n"), "frontmatter")


def test_empty_file(tmp_path):
    assert_flags(problems(tmp_path, ""), "frontmatter")


def test_unclosed_frontmatter(tmp_path):
    assert_flags(problems(tmp_path, "---\nname: demo\ndescription: x\n# Body\n"), "not closed")


@pytest.mark.parametrize("value", ["", " ", '""', "''", "'  '", "# just a comment"])
def test_empty_name(tmp_path, value):
    text = f"---\nname: {value}\ndescription: x\n---\n".replace(": \n", ":\n")
    assert_flags(problems(tmp_path, text), "name")


def test_empty_description(tmp_path):
    assert_flags(problems(tmp_path, "---\nname: demo\ndescription:\n---\n"), "description")


def test_missing_description(tmp_path):
    assert_flags(problems(tmp_path, "---\nname: demo\n---\n"), "description")


@pytest.mark.parametrize("indicator", [">", ">-", "|", "|-"])
def test_empty_block_scalar(tmp_path, indicator):
    text = f"---\nname: demo\ndescription: {indicator}\n\n---\n"
    assert_flags(problems(tmp_path, text), "description")


def test_indented_key_does_not_count(tmp_path):
    text = "---\nmetadata:\n  name: demo\ndescription: x\n---\n"
    assert_flags(problems(tmp_path, text), "name")


# Frontmatter that must pass.

@pytest.mark.parametrize("value", ["demo", '"demo"', "'demo'", "'it''s'", '"a \\" b"'])
def test_name_styles(tmp_path, value):
    assert problems(tmp_path, f"---\nname: {value}\ndescription: x\n---\n") == []


@pytest.mark.parametrize("indicator", [">", ">-", "|", "|-", "|+", ">2"])
def test_block_scalar_description(tmp_path, indicator):
    text = f"---\nname: demo\ndescription: {indicator}\n  First line.\n  Second line.\n---\n"
    assert problems(tmp_path, text) == []


def test_multiline_plain_description(tmp_path):
    text = "---\nname: demo\ndescription:\n  Spread over\n  two lines.\ntools: Read\n---\n"
    assert problems(tmp_path, text) == []


def test_bom_and_crlf(tmp_path):
    path = tmp_path / REL
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xef\xbb\xbf---\r\nname: demo\r\ndescription: x\r\n---\r\n[ok](SKILL.md)\r\n")
    assert check_file(path, tmp_path) == []


def test_link_inside_frontmatter_is_ignored(tmp_path):
    text = "---\nname: demo\ndescription: >\n  See [x](missing.md).\n---\n"
    assert problems(tmp_path, text) == []


# Links that must be flagged.

def test_dangling_link(tmp_path):
    assert_flags(problems(tmp_path, GOOD + "See [ref](missing.md).\n"), "missing.md")


def test_dangling_image(tmp_path):
    assert_flags(problems(tmp_path, GOOD + "![pic](img/none.png)\n"), "img/none.png")


def test_dangling_reference_definition(tmp_path):
    text = GOOD + 'See [ref][r].\n\n[r]: gone.md "A title"\n'
    assert_flags(problems(tmp_path, text), "gone.md")


def test_dangling_link_with_fragment(tmp_path):
    assert_flags(problems(tmp_path, GOOD + "[x](gone.md#part)\n"), "gone.md")


def test_link_after_closed_fence(tmp_path):
    text = GOOD + "```\n[a](inside.md)\n```\n[b](outside.md)\n"
    assert_flags(problems(tmp_path, text), "outside.md")


def test_link_beside_code_span(tmp_path):
    assert_flags(problems(tmp_path, GOOD + "`code` then [x](gone.md)\n"), "gone.md")


def test_each_dangling_link_reported(tmp_path):
    found = problems(tmp_path, GOOD + "[a](one.md) and [b](two.md)\n")
    assert len(found) == 2, found


# Links that must not be flagged.

@pytest.mark.parametrize("dest", [
    "ref.md",
    "./ref.md",
    "ref.md#section",
    "ref.md?plain=1",
    "../demo/ref.md",
    "my%20file.md",
    "<my file.md>",
    '<my file.md> "Title"',
    "ref.md 'Title'",
    "ref.md (Title)",
    "sub",
])
def test_existing_target(tmp_path, dest):
    write(tmp_path, "x", "dot-agents/skills/demo/ref.md")
    write(tmp_path, "x", "dot-agents/skills/demo/my file.md")
    write(tmp_path, "x", "dot-agents/skills/demo/sub/inner.md")
    assert problems(tmp_path, GOOD + f"[x]({dest}) and ![i]({dest})\n\n[r]: {dest}\n") == []


@pytest.mark.parametrize("dest", [
    "https://example.com/x.md",
    "http://example.com",
    "mailto:someone@example.com",
    "vscode:extension/x",
    "#anchor",
    "/abs/path.md",
    "~/notes.md",
    "C:/x.md",
    "C:\\x.md",
    "<>",
])
def test_skipped_destinations(tmp_path, dest):
    assert problems(tmp_path, GOOD + f"[x]({dest})\n\n[r]: {dest}\n") == []


@pytest.mark.parametrize("body", [
    "```\n[x](gone.md)\n```\n",
    "```markdown\n[x](gone.md)\n```\n",
    "~~~\n[x](gone.md)\n~~~\n",
    "~~~\n```\n[x](gone.md)\n```\n~~~\n",
    "````\n```\n[x](gone.md)\n```\n````\n",
    "- item\n\n    ```\n    [x](gone.md)\n    ```\n",
    "```\n[x](gone.md)\n",
    "Use `[x](gone.md)` literally.\n",
    "Use `` a ` [x](gone.md) `` literally.\n",
    "[^1]: a footnote, not a link\n",
    "Text[^1].\n\n[^1]: gone.md\n",
])
def test_not_links(tmp_path, body):
    assert problems(tmp_path, GOOD + body) == []


def test_fence_close_needs_same_char_and_length(tmp_path):
    body = "````\n```\n~~~~\n```` info\n[x](gone.md)\n````\n"
    assert problems(tmp_path, GOOD + body) == []


def test_relative_to_file_not_root(tmp_path):
    write(tmp_path, "x", "ref.md")
    assert_flags(problems(tmp_path, GOOD + "[x](ref.md)\n"), "ref.md")


# File discovery.

def test_tracked_files_finds_every_pattern(tmp_path):
    rels = [
        "dot-agents/skills/a/SKILL.md",
        "dot-claude/agents/b.md",
        "machines/m1/skills/c/SKILL.md",
        "machines/m1/agents/d.md",
    ]
    for rel in rels:
        write(tmp_path, GOOD, rel)
    write(tmp_path, GOOD, "dot-agents/skills/a/other.md")
    found = [p.relative_to(tmp_path).as_posix() for p in tracked_files(tmp_path)]
    assert found == sorted(rels)


def test_tracked_files_empty_tree(tmp_path):
    """The public mirror has no machines/ folder; an empty glob is fine."""
    assert tracked_files(tmp_path) == []
