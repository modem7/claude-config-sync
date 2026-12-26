# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""claude_sync.desktopmcp: Claude Desktop MCP servers across profiles.

tmp_path only. Fake credentials are built at runtime so no token-shaped
literal sits in this file (it is published). Placeholder names only.
"""

from __future__ import annotations

import json
from pathlib import Path

from claude_sync import desktopmcp, mcpsync

SK = "sk-" + "Zq9x" * 8
CLEAN = {"command": "npx", "args": ["-y", "some-server"]}
SECRET = {"command": "npx", "args": ["-y", "mcp-remote", "https://host.example/api/webhook/" + SK]}
SECRET_ENV = {"command": "npx", "args": ["x"], "env": {"API_TOKEN": SK}}


class Lines(list):
    def __call__(self, line: str) -> None:
        self.append(line)

    def text(self) -> str:
        return "\n".join(self)


def profile(tmp_path: Path, name: str, servers: dict | None, extra: dict | None = None) -> Path:
    d = tmp_path / name
    d.mkdir(parents=True, exist_ok=True)
    f = d / desktopmcp.CONFIG_NAME
    data = dict(extra or {})
    if servers is not None:
        data["mcpServers"] = servers
    f.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return f


def servers_of(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))["mcpServers"]


def test_secret_server_copied_locally_only(tmp_path: Path) -> None:
    a = profile(tmp_path, "a", {"ha": SECRET, "tool": CLEAN}, {"theme": "dark"})
    b = profile(tmp_path, "b", {})
    repo = tmp_path / "repo"
    repo.mkdir()
    say = Lines()
    policy = mcpsync.Policy()
    backups = tmp_path / "bk"

    assert desktopmcp.capture_all([a, b], repo, policy, say)
    assert desktopmcp.apply_all([a, b], repo, policy, backups, say)

    assert servers_of(b) == {"ha": SECRET, "tool": CLEAN}
    assert json.loads(a.read_text())["theme"] == "dark"
    repo_text = (repo / mcpsync.DESKTOP_REPO_FILE).read_text()
    assert SK not in repo_text and "ha" not in json.loads(repo_text)["mcpServers"]
    assert "tool" in json.loads(repo_text)["mcpServers"]
    assert SK not in say.text()
    assert "ha" in say.text()


def test_existing_server_never_replaced_or_deleted(tmp_path: Path) -> None:
    mine = {"command": "node", "args": ["mine"]}
    a = profile(tmp_path, "a", {"x": CLEAN, "only_a": SECRET_ENV})
    b = profile(tmp_path, "b", {"x": mine, "only_b": CLEAN})
    desktopmcp.propagate([a, b], mcpsync.Policy(), tmp_path / "bk", Lines())
    assert servers_of(b)["x"] == mine
    assert set(servers_of(b)) == {"x", "only_b", "only_a"}
    assert set(servers_of(a)) == {"x", "only_a", "only_b"}
    assert servers_of(a)["x"] == CLEAN


def test_policy_exclusions_stay_put(tmp_path: Path) -> None:
    a = profile(tmp_path, "a", {"lan": CLEAN, "ok": CLEAN})
    b = profile(tmp_path, "b", {})
    policy = mcpsync.Policy(per_machine={"lan"})
    desktopmcp.propagate([a, b], policy, tmp_path / "bk", Lines())
    assert set(servers_of(b)) == {"ok"}


def test_single_profile_and_bad_file_are_safe(tmp_path: Path) -> None:
    a = profile(tmp_path, "a", {"s": CLEAN})
    assert not desktopmcp.propagate([a], mcpsync.Policy(), tmp_path / "bk", Lines())
    bad = tmp_path / "bad" / desktopmcp.CONFIG_NAME
    bad.parent.mkdir()
    bad.write_text("{not json", encoding="utf-8")
    b = profile(tmp_path, "b", {})
    say = Lines()
    desktopmcp.propagate([a, bad, b], mcpsync.Policy(), tmp_path / "bk", say)
    assert bad.read_text() == "{not json"
    assert servers_of(b) == {"s": CLEAN}


def test_backup_made_before_write(tmp_path: Path) -> None:
    a = profile(tmp_path, "a", {"s": CLEAN})
    b = profile(tmp_path, "b", {})
    bk = tmp_path / "bk"
    desktopmcp.propagate([a, b], mcpsync.Policy(), bk, Lines())
    assert any(bk.rglob("*")), "expected a backup of the profile file"


def test_discover_standard_explicit_and_scan(tmp_path: Path) -> None:
    home = tmp_path / "home"
    msix = home / "AppData" / "Local" / "Claude-Data" / "claude_x"
    roaming = home / "AppData" / "Roaming" / "Claude"
    for d in (msix, roaming):
        d.mkdir(parents=True)
        (d / desktopmcp.CONFIG_NAME).write_text("{}", encoding="utf-8")
    extra = profile(tmp_path, "acct2", {})
    scanned = profile(tmp_path, "scanned", {})
    found = desktopmcp.discover(
        home, "win32", [str(extra.parent), str(extra)], scan=lambda: [scanned.parent, extra.parent],
    )
    assert found == [msix / desktopmcp.CONFIG_NAME, roaming / desktopmcp.CONFIG_NAME, extra, scanned]


def test_discover_other_platforms_and_missing(tmp_path: Path) -> None:
    home = tmp_path / "h"
    assert desktopmcp.discover(home, "linux", []) == []
    cfg = home / ".config" / "Claude" / desktopmcp.CONFIG_NAME
    cfg.parent.mkdir(parents=True)
    cfg.write_text("{}", encoding="utf-8")
    assert desktopmcp.discover(home, "linux", []) == [cfg]
    mac = home / "Library" / "Application Support" / "Claude" / desktopmcp.CONFIG_NAME
    mac.parent.mkdir(parents=True)
    mac.write_text("{}", encoding="utf-8")
    assert desktopmcp.discover(home, "darwin", []) == [mac]


def test_report_flags_credentials_without_values(tmp_path: Path) -> None:
    a = profile(tmp_path, "a", {"ha": SECRET, "env": SECRET_ENV, "tool": CLEAN})
    lines = desktopmcp.report([a], mcpsync.Policy(), True)
    text = "\n".join(lines)
    assert SK not in text
    assert "literal credential in arg #3" in text
    assert "literal credential in env API_TOKEN" in text
    assert "tool (a): repo: yes" in text
    assert "ha (a): repo: no" in text
    assert desktopmcp.report([], mcpsync.Policy(), True)[-1].startswith("  no claude_desktop_config")
