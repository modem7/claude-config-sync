# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""Apply keeps working beside a tool that links per-account profiles to ~/.claude.

Account switchers such as claude-swap ("run" mode) start Claude Code with
CLAUDE_CONFIG_DIR pointing at a profile folder elsewhere. The profile holds
symlinks to the shared items in the real Claude home (settings.json,
CLAUDE.md, keybindings.json, skills, commands, agents, rules) plus its own
.credentials.json and .claude.json. See docs/runbook.md, "Use claude-sync
beside an account switcher", and docs/risks.md, row 64.

These tests pin what that relies on: apply replaces files in place and
mirrors folders in place, so links to them keep resolving, and it never
reaches into the profile folder.
"""

from __future__ import annotations

import os

import pytest

from claude_sync.syncfiles import sync_apply, sync_capture


def _write(path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _link(link, target) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not available")


@pytest.fixture
def world(tmp_path):
    class W:
        repo = tmp_path / "repo"
        claude = tmp_path / "home" / ".claude"
        agents = tmp_path / "home" / ".agents"
        profile = tmp_path / "swap" / "sessions" / "2-account"

    for d in ("agents", "hooks", "rules", "commands"):
        (W.repo / "dot-claude" / d).mkdir(parents=True)
    (W.repo / "dot-agents" / "skills").mkdir(parents=True)
    (W.repo / "memory").mkdir()
    _write(W.repo / "dot-claude" / "CLAUDE.md", "v1 instructions\n")
    _write(W.repo / "dot-claude" / "settings.json", '{"v": 1}\n')
    _write(W.repo / "dot-claude" / "rules" / "a.md", "rule a v1\n")
    _write(W.repo / "dot-claude" / "agents" / "x.md", "agent x v1\n")
    _write(W.repo / "dot-agents" / "skills" / "s" / "SKILL.md", "skill v1\n")

    W.claude.mkdir(parents=True)
    W.agents.mkdir(parents=True)
    W.profile.mkdir(parents=True)
    _apply(W)

    # What a per-account launcher leaves: links to the shared items, and the
    # account's own login files, which are never links.
    for name in ("settings.json", "CLAUDE.md"):
        _link(W.profile / name, W.claude / name)
    for name in ("rules", "agents"):
        _link(W.profile / name, W.claude / name)
    _write(W.profile / ".credentials.json", "login-secret\n")
    _write(W.profile / ".claude.json", '{"oauthAccount": {}}\n')
    return W


def _apply(w) -> None:
    sync_apply(
        w.repo,
        w.claude,
        w.agents,
        mirror=True,
        profile_excludes=None,
        memory_dir=w.claude / "projects" / "-p" / "memory",
    )


def test_links_still_resolve_to_new_content_after_apply(world):
    _write(world.repo / "dot-claude" / "CLAUDE.md", "v2 instructions\n")
    _write(world.repo / "dot-claude" / "settings.json", '{"v": 2}\n')
    _write(world.repo / "dot-claude" / "rules" / "b.md", "rule b\n")
    (world.repo / "dot-claude" / "agents" / "x.md").unlink()
    _apply(world)

    assert (world.profile / "CLAUDE.md").is_symlink()
    assert (world.profile / "CLAUDE.md").read_text() == "v2 instructions\n"
    assert (world.profile / "settings.json").read_text() == '{"v": 2}\n'
    assert (world.profile / "rules").is_symlink()
    assert sorted(p.name for p in (world.profile / "rules").iterdir()) == [
        "a.md",
        "b.md",
    ]
    # A folder the repo emptied stays a folder, so the link is not dangling.
    assert (world.profile / "agents").is_dir()
    assert list((world.profile / "agents").iterdir()) == []


def test_apply_never_touches_the_profile_folder(world):
    before = {
        p.name: p.read_text() for p in world.profile.iterdir() if not p.is_symlink()
    }
    _write(world.repo / "dot-claude" / "CLAUDE.md", "v3\n")
    _apply(world)
    after = {
        p.name: p.read_text() for p in world.profile.iterdir() if not p.is_symlink()
    }
    assert before == after
    assert before[".credentials.json"] == "login-secret\n"


def test_capture_follows_edits_written_through_a_profile_link(world):
    # /config inside a profile session writes through the link to ~/.claude.
    (world.profile / "settings.json").write_text('{"v": 9}\n', encoding="utf-8")
    sync_capture(
        world.claude,
        world.agents,
        world.repo,
        None,
        memory_dir=world.claude / "projects" / "-p" / "memory",
    )
    assert (world.repo / "dot-claude" / "settings.json").read_text() == '{"v": 9}\n'
    assert not os.path.lexists(world.repo / "dot-claude" / ".credentials.json")
