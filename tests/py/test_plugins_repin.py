# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""Tests for doctor.repin_marketplaces: after an apply, a marketplace this
machine already has, from the same repo, is re-added when only its pinned
`ref` changed, and its installed plugins are updated. Claude Code otherwise
leaves them unloaded. Placeholder names only: this file is published.
"""

from __future__ import annotations

import json
import time

import pytest
from test_doctor import (  # noqa: F401 - fake_claude is a fixture
    _path_without_claude,
    fake_claude,
    needs_posix,
)

from claude_sync import doctor
from claude_sync.util import run

OLD, NEW = "a" * 40, "b" * 40


def _settings(ref=NEW, repo="example-org/market-a", enabled=True):
    source = {"source": "github", "repo": repo}
    if ref:
        source["ref"] = ref
    return {
        "extraKnownMarketplaces": {"market-a": {"source": source}},
        "enabledPlugins": {"tool@market-a": enabled},
    }


def _machine(world, settings, known_ref=OLD, installed=("tool@market-a",), known=True):
    world.commit_on_origin({"dot-claude/settings.json": (json.dumps(settings) + "\n").encode()}, "pin")
    a = world.machine("a")
    pdir = a.claude / "plugins"
    pdir.mkdir(parents=True, exist_ok=True)
    records = {i: [{"scope": "user", "version": "1.0.0"}] for i in installed}
    (pdir / "installed_plugins.json").write_text(json.dumps({"version": 2, "plugins": records}))
    source = {"source": "github", "repo": "example-org/market-a"}
    if known_ref:
        source["ref"] = known_ref
    entries = {"market-a": {"source": source}} if known else {}
    (pdir / "known_marketplaces.json").write_text(json.dumps(entries))
    return a


REPIN = [
    ["plugin", "marketplace", "add", f"example-org/market-a#{NEW}"],
    ["plugin", "update", "tool@market-a"],
]


@needs_posix
def test_sync_re_adds_a_marketplace_whose_pin_moved(world, fake_claude):
    a = _machine(world, _settings())
    rc, out = world.cli(a, "sync")
    assert rc == 0, out
    assert fake_claude() == REPIN


@needs_posix
def test_pull_re_adds_when_a_pin_is_first_added(world, fake_claude):
    a = _machine(world, _settings(), known_ref=None)
    rc, out = world.cli(a, "pull")
    assert rc == 0, out
    assert fake_claude() == REPIN


@needs_posix
@pytest.mark.parametrize("kwargs", [{"known_ref": NEW}, {"known": False}])
def test_nothing_runs_when_the_pin_matches_or_the_marketplace_is_absent(world, fake_claude, kwargs):
    a = _machine(world, _settings(), **kwargs)
    rc, out = world.cli(a, "pull")
    assert rc == 0, out
    assert fake_claude() == []


@needs_posix
def test_a_different_repo_is_never_added(world, fake_claude):
    a = _machine(world, _settings(repo="other-org/market-a"))
    rc, out = world.cli(a, "pull")
    assert rc == 0, out
    assert fake_claude() == []


@needs_posix
def test_only_installed_and_enabled_plugins_are_updated(world, fake_claude):
    a = _machine(world, _settings(enabled=False))
    rc, out = world.cli(a, "pull")
    assert rc == 0, out
    assert fake_claude() == REPIN[:1]


@needs_posix
def test_dry_run_runs_nothing(world, fake_claude):
    a = _machine(world, _settings())
    rc, out = world.cli(a, "pull", "--dry-run")
    assert rc == 0, out
    assert fake_claude() == []


def test_without_a_claude_cli_it_warns_with_the_commands(world, monkeypatch, capsys):
    a = _machine(world, _settings())
    (a.claude / "settings.json").write_text(json.dumps(_settings()))
    monkeypatch.setenv("PATH", _path_without_claude())
    monkeypatch.delenv("CLAUDE_CODE_EXECPATH", raising=False)
    doctor.repin_marketplaces(a.ctx())
    err = capsys.readouterr().err
    assert "claude plugin marketplace add" in err
    assert f"claude plugin update {doctor._paste_arg('tool@market-a')}" in err


@needs_posix
def test_uses_the_apps_claude_when_none_is_on_path(world, fake_claude, monkeypatch, tmp_path):
    a = _machine(world, _settings())
    (a.claude / "settings.json").write_text(json.dumps(_settings()))
    monkeypatch.setenv("CLAUDE_CODE_EXECPATH", str(tmp_path / "fake-claude-bin" / "claude"))
    monkeypatch.setenv("PATH", _path_without_claude())
    doctor.repin_marketplaces(a.ctx())
    assert fake_claude() == REPIN


@needs_posix
def test_an_unfinished_re_add_is_retried_although_the_ref_now_matches(world, fake_claude):
    a = _machine(world, _settings(), known_ref=NEW)
    (a.claude / "settings.json").write_text(json.dumps(_settings()))
    marker = a.claude / "plugins" / ".claude-sync-repin.json"
    marker.write_text('["market-a"]')
    doctor.repin_marketplaces(a.ctx())
    assert fake_claude() == REPIN
    assert not marker.exists()


def test_a_source_that_is_not_a_string_is_ignored(world):
    a = _machine(world, _settings())
    bad = {"extraKnownMarketplaces": {"market-a": {"source": {"source": ["github"]}}}}
    (a.claude / "settings.json").write_text(json.dumps(bad))
    doctor.repin_marketplaces(a.ctx())


def test_run_stops_a_child_after_the_timeout(tmp_path):
    script = tmp_path / "slow.py"
    script.write_text("import time\ntime.sleep(60)\n")
    assert run([str(script)], timeout=1).returncode == 124


def test_a_failed_re_add_leaves_the_marker_for_the_next_run(world, monkeypatch, tmp_path, capsys):
    a = _machine(world, _settings())
    (a.claude / "settings.json").write_text(json.dumps(_settings()))
    stub = tmp_path / "claude.py"
    stub.write_text("import sys\nsys.exit('no network')\n")
    monkeypatch.setenv("CLAUDE_CODE_EXECPATH", str(stub))
    monkeypatch.setenv("PATH", _path_without_claude())
    doctor.repin_marketplaces(a.ctx())
    assert "no network" in capsys.readouterr().err
    assert (a.claude / "plugins" / ".claude-sync-repin.json").exists()


def test_run_timeout_is_not_held_open_by_a_grandchild(tmp_path):
    script = tmp_path / "parent.py"
    script.write_text(
        "import subprocess, sys\n"
        "subprocess.run([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
    )
    start = time.monotonic()
    assert run([str(script)], timeout=2).returncode == 124
    assert time.monotonic() - start < 20
