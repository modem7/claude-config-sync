# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""private/inventory.md lists exactly what the repo holds.

Skipped where there is no inventory (the public mirror).
"""

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
INVENTORY = ROOT / "private" / "inventory.md"


def names(pattern, key=lambda p: p.name):
    return {key(p) for p in ROOT.glob(pattern)}


def integrations(kind):
    path = ROOT / "integrations.json"
    buckets = json.loads(path.read_text(encoding="utf-8")).values()
    return {e["name"] for b in buckets if isinstance(b, list) for e in b if e["kind"] == kind}


def json_keys(pattern, key):
    found = set()
    for path in ROOT.glob(pattern):
        found |= set(json.loads(path.read_text(encoding="utf-8")).get(key, {}))
    return found


def expected():
    folder = lambda p: p.parent.name
    stem = lambda p: p.stem
    profile = lambda p: f"{p.parts[-3]}/{p.name}"
    return {
        "Shared skills": names("dot-agents/skills/*/SKILL.md", folder),
        "Profile and pool skills": names("machines/*/skills/*/SKILL.md", folder),
        "Project skills": names(".claude/skills/*/SKILL.md", folder),
        "Shared agents": names("dot-claude/agents/*.md", stem),
        "Profile agents": names("machines/*/agents/*.md", lambda p: f"{p.parts[-3]}/{p.stem}"),
        "Rules": names("dot-claude/rules/*.md", stem),
        "Hooks": names("dot-claude/hooks/*.*") | names("machines/*/hooks/*.*", profile),
        "Plugins": integrations("plugin")
        | json_keys("dot-claude/settings.json", "enabledPlugins")
        | json_keys("machines/*.settings.json", "enabledPlugins"),
        "MCP servers and connectors": integrations("mcp") | json_keys("mcp/*.json", "mcpServers"),
        "Kept outside the repo": integrations("skill"),
        "Scripts": names("*.sh") | names("*.cmd") | names("*.ps1")
        | names("scripts/*.py", lambda p: f"scripts/{p.name}"),
        "Jobs and workflows": names(".github/workflows/*.yml"),
    }


def listed():
    sections, current = {}, None
    for line in INVENTORY.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            current = line[3:].strip()
        elif match := re.match(r"\| `([^`]+)` \|", line):
            sections.setdefault(current, set()).add(match.group(1))
    return sections


@pytest.mark.skipif(not INVENTORY.is_file(), reason="private repo only")
def test_inventory_matches_repo():
    have = listed()
    problems = []
    for section, want in expected().items():
        got = have.get(section, set())
        problems += [f"{section}: add a row for {n}" for n in sorted(want - got)]
        problems += [f"{section}: remove the row for {n}" for n in sorted(got - want)]
    assert not problems, "private/inventory.md is out of date:\n" + "\n".join(problems)
