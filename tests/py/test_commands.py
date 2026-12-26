# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""The commands the installer puts in ~/.local/bin (claude_sync.commands).
Every test uses a throwaway home under tmp_path, never the real one.
Placeholder names only: this file is published.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from helpers import git
from test_install import _cwd, _not_windows, fresh, run_install, tool_calls  # noqa: F401 - fixtures

from claude_sync import commands, install

posix_only = pytest.mark.skipif(os.name == "nt", reason="runs the /bin/sh wrappers or makes symlinks")

POSIX_NAMES = ["claude-integration", "claude-list-disabled", "claude-sync", "claude-sync.sh"]
WINDOWS_NAMES = ["claude-integration.cmd", "claude-list-disabled.cmd", "claude-sync.cmd"]
TARGETS = ("claude-sync.sh", "claude-sync.cmd", "scripts/integration.py", "scripts/list_disabled.py")


def _clone(path: Path) -> Path:
    """A stand-in clone: each script prints its own name, arguments and cwd."""
    (path / "scripts").mkdir(parents=True, exist_ok=True)
    sh = path / "claude-sync.sh"
    sh.write_bytes(b'#!/bin/sh\necho "sync $(dirname "$0")"\nprintf "[%s]\\n" "$@"\nexit 7\n')
    sh.chmod(0o755)
    (path / "claude-sync.cmd").write_bytes(b"@echo off\r\n")
    for name in ("integration", "list_disabled"):
        (path / "scripts" / f"{name}.py").write_text(
            f"import os, sys\nprint('{name}', sys.argv[1:], os.getcwd())\n", encoding="utf-8"
        )
    return path


def _install(repo: Path, home: Path, path: str = "", windows: bool = os.name == "nt") -> None:
    commands.install_commands(repo, home, {"PATH": path}, windows=windows)


def _names(home: Path) -> list[str]:
    return sorted(p.name for p in (home / ".local" / "bin").iterdir())


@pytest.fixture
def home(tmp_path) -> Path:
    (tmp_path / "h").mkdir()
    return tmp_path / "h"


@posix_only
def test_creates_the_four_wrappers_mode_755(tmp_path, home):
    repo = _clone(tmp_path / "clone")
    _install(repo, home)
    assert _names(home) == POSIX_NAMES
    for name in POSIX_NAMES:
        target = home / ".local" / "bin" / name
        assert not target.is_symlink()
        assert target.stat().st_mode & 0o777 == 0o755
        assert target.read_text(encoding="utf-8").splitlines()[:2] == ["#!/bin/sh", "# " + commands.MARKER]


@posix_only
@pytest.mark.parametrize("dirname", ["clone", "a b's \"c\" $HOME `x` ;& dir"])
def test_wrappers_run_the_clone_with_arguments_and_exit_code(tmp_path, home, dirname):
    repo = _clone(tmp_path / dirname)
    _install(repo, home)
    elsewhere = tmp_path / "cwd"
    elsewhere.mkdir()

    def call(name, *args):
        return subprocess.run(
            [str(home / ".local" / "bin" / name), *args], cwd=elsewhere, capture_output=True, text=True, timeout=30
        )

    for name in ("claude-sync", "claude-sync.sh"):
        result = call(name, "a b", "", "$x")
        assert result.returncode == 7, result.stderr
        assert result.stdout == f"sync {repo}\n[a b]\n[]\n[$x]\n"
    # The python scripts keep the caller's folder (integration.py uses it).
    result = call("claude-integration", "x y")
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"integration ['x y'] {elsewhere}\n"
    # list_disabled.py reads ~/claude-config unless told which clone.
    result = call("claude-list-disabled", "--json")
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"list_disabled {['--repo', str(repo), '--json']} {elsewhere}\n"


@posix_only
def test_a_relative_clone_path_is_made_absolute(tmp_path, home, monkeypatch):
    _clone(tmp_path / "clone")
    monkeypatch.chdir(tmp_path)
    _install(Path("clone"), home)
    assert str(tmp_path / "clone" / "claude-sync.sh") in (home / ".local/bin/claude-sync").read_text()


def test_rewrites_its_own_wrappers_when_the_clone_moves(tmp_path, home):
    _install(_clone(tmp_path / "old"), home)
    _install(_clone(tmp_path / "new"), home)
    for target in (home / ".local" / "bin").iterdir():
        text = target.read_bytes().decode()
        assert "new" in text and f"{tmp_path / 'old'}" not in text
    assert len(_names(home)) == len(WINDOWS_NAMES if os.name == "nt" else POSIX_NAMES)


@posix_only
def test_a_second_run_changes_nothing_and_restores_the_exec_bit(tmp_path, home, capsys):
    repo = _clone(tmp_path / "clone")
    _install(repo, home)
    target = home / ".local" / "bin" / "claude-sync"
    before = target.stat().st_ino
    capsys.readouterr()
    _install(repo, home, path=str(target.parent))
    assert target.stat().st_ino == before
    assert capsys.readouterr() == ("", "")
    target.chmod(0o644)
    _install(repo, home)
    assert target.stat().st_mode & 0o777 == 0o755


@pytest.mark.parametrize(
    "content",
    [
        b"#!/bin/sh\necho mine\n",
        b"",
        b"\x00\xff binary",
        # The marker elsewhere than line 2 does not make it ours.
        b"#!/bin/sh\necho mine\n# " + commands.MARKER.encode() + b"\n",
    ],
)
def test_never_overwrites_a_file_it_did_not_write(tmp_path, home, capsys, content):
    bin_dir = home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    name = "claude-sync.cmd" if os.name == "nt" else "claude-sync"
    (bin_dir / name).write_bytes(content)
    _install(_clone(tmp_path / "clone"), home)
    assert (bin_dir / name).read_bytes() == content
    assert "was not written by this installer" in capsys.readouterr().err
    assert len(_names(home)) > 1  # the others are still made


@posix_only
@pytest.mark.parametrize("kind", ["foreign", "ours", "dangling"])
def test_never_writes_through_a_symlink(tmp_path, home, capsys, kind):
    bin_dir = home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    real = tmp_path / "elsewhere"
    content = b"#!/bin/sh\n# " + commands.MARKER.encode() + b"\nold\n" if kind == "ours" else b"precious\n"
    if kind != "dangling":
        real.write_bytes(content)
    (bin_dir / "claude-sync").symlink_to(real)
    _install(_clone(tmp_path / "clone"), home)
    assert (bin_dir / "claude-sync").is_symlink()
    if kind == "dangling":
        assert not real.exists()
    else:
        assert real.read_bytes() == content
    assert "is a link" in capsys.readouterr().err


@posix_only
def test_a_folder_or_fifo_in_the_way_only_warns(tmp_path, home, capsys):
    bin_dir = home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "claude-sync").mkdir()
    os.mkfifo(bin_dir / "claude-integration")  # reading it would block
    _install(_clone(tmp_path / "clone"), home)
    assert capsys.readouterr().err.count("was not written by this installer") == 2
    assert (bin_dir / "claude-list-disabled").is_file()


def test_a_bin_folder_that_cannot_be_made_only_warns(tmp_path, home, capsys):
    (home / ".local").write_bytes(b"a file\n")
    _install(_clone(tmp_path / "clone"), home)
    assert "continuing" in capsys.readouterr().err
    assert (home / ".local").read_bytes() == b"a file\n"


def test_a_failed_write_only_warns_and_leaves_no_temp_file(tmp_path, home, capsys, monkeypatch):
    def refuse(*_a, **_k):
        raise PermissionError("read-only")

    monkeypatch.setattr(os, "replace", refuse)
    _install(_clone(tmp_path / "clone"), home)
    assert "read-only" in capsys.readouterr().err
    assert _names(home) == []


def test_a_script_missing_from_the_clone_is_skipped(tmp_path, home, capsys):
    repo = _clone(tmp_path / "clone")
    (repo / "scripts" / "list_disabled.py").unlink()
    _install(repo, home)
    assert not any(n.startswith("claude-list-disabled") for n in _names(home))
    assert "list_disabled.py" in capsys.readouterr().err


def test_says_when_the_bin_folder_is_not_on_path(tmp_path, home, capsys):
    repo = _clone(tmp_path / "clone")
    _install(repo, home, path=str(tmp_path))
    assert "is not on PATH" in capsys.readouterr().err
    bin_dir = home / ".local" / "bin"
    _install(repo, home, path=os.pathsep.join([str(tmp_path), str(bin_dir) + os.sep]))
    assert "PATH" not in capsys.readouterr().err


def test_windows_wrappers(tmp_path, home):
    repo = _clone(tmp_path / "100% (a&b)")
    _install(repo, home, windows=True)
    assert _names(home) == WINDOWS_NAMES
    bin_dir = home / ".local" / "bin"
    escaped = str(repo).replace("%", "%%")
    for name in WINDOWS_NAMES:
        data = (bin_dir / name).read_bytes()
        assert data.startswith(b"@echo off\r\nrem " + commands.MARKER.encode() + b"\r\n")
        assert data.count(b"\n") == data.count(b"\r\n")
    sync = (bin_dir / "claude-sync.cmd").read_text(encoding="utf-8").splitlines()
    assert sync[2:] == [f'"{escaped}{os.sep}claude-sync.cmd" %*']
    listing = (bin_dir / "claude-list-disabled.cmd").read_text(encoding="utf-8").splitlines()
    script = f'"{escaped}{os.sep}scripts{os.sep}list_disabled.py"'
    assert listing[2:] == [
        "where py >nul 2>nul",
        "if errorlevel 1 goto nopy",
        f'py -3 {script} --repo "{escaped}" %* & exit /b',
        ":nopy",
        f'python {script} --repo "{escaped}" %* & exit /b',
    ]


def test_windows_wrappers_name_a_clone_under_home_through_userprofile(home):
    """Keeps the user's name out of the file, so the console code page cannot
    mangle a non-ASCII one."""
    repo = _clone(home / "claude-config")
    _install(repo, home, windows=True)
    text = (home / ".local" / "bin" / "claude-sync.cmd").read_text(encoding="utf-8")
    assert '"%USERPROFILE%\\claude-config\\claude-sync.cmd" %*' in text


# ── through the installer ────────────────────────────────────────────────


@pytest.mark.parametrize("windows", [False, True])
def test_install_creates_the_commands_in_the_fake_home(world, tmp_path, fake_home, monkeypatch, windows):
    monkeypatch.setattr(install, "IS_WINDOWS", windows)
    repo, claude, agents = fresh(tmp_path, "cmds")
    git("clone", "-q", "-c", "core.autocrlf=false", world.origin, repo)
    _clone(repo)  # the world's origin holds config only, not the tool
    rc, out = run_install(world, "host-cmds", repo, claude, agents, project=str(tmp_path))
    assert rc == 0, out
    assert _names(fake_home.root) == (WINDOWS_NAMES if windows else POSIX_NAMES)
    name = "claude-sync.cmd" if windows else "claude-sync"
    assert repo.name in (fake_home.root / ".local" / "bin" / name).read_text(encoding="utf-8")


def test_install_carries_on_when_the_commands_cannot_be_made(world, tmp_path, fake_home):
    (fake_home.root / ".local").write_bytes(b"a file\n")
    repo, claude, agents = fresh(tmp_path, "nocmds")
    rc, out = run_install(world, "host-nocmds", repo, claude, agents)
    assert rc == 0, out
    assert "continuing" in out


def test_install_in_a_cloud_session_makes_no_commands(world, tmp_path, fake_home):
    repo, claude, agents = fresh(tmp_path, "cloud")
    rc, out = run_install(world, "host-cloud", repo, claude, agents, CLAUDE_CODE_REMOTE="true")
    assert rc == 1, out
    assert not (fake_home.root / ".local").exists()
