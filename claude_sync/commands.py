# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""The commands the installer puts in ~/.local/bin, each calling a script in
the clone it set up:

  claude-sync, claude-sync.sh  -> claude-sync.sh   (Windows: claude-sync.cmd)
  claude-integration           -> scripts/integration.py
  claude-list-disabled         -> scripts/list_disabled.py

They are small wrappers, not symlinks: claude-sync.sh finds its folder from
its own path. A file is only replaced when its second line is MARKER, so a
moved clone is fixed by a re-run and nothing of the user's is overwritten.
A link is never written through. Every problem is a warning: the commands
are a convenience and never stop an install.
"""

from __future__ import annotations

import os
import shlex
import stat
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path

MARKER = "claude-sync installer command (rewritten by the installer; do not edit)"

# command -> script in the clone
_POSIX = {
    "claude-sync": "claude-sync.sh",
    "claude-sync.sh": "claude-sync.sh",
    "claude-integration": "scripts/integration.py",
    "claude-list-disabled": "scripts/list_disabled.py",
}
_WINDOWS = {
    "claude-sync.cmd": "claude-sync.cmd",
    "claude-integration.cmd": "scripts/integration.py",
    "claude-list-disabled.cmd": "scripts/list_disabled.py",
}
# list_disabled.py reads ~/claude-config unless told otherwise; a --repo the
# caller adds comes later, so it still wins.
_NEEDS_REPO = "scripts/list_disabled.py"


def _warn(text: str) -> None:
    print(text, file=sys.stderr)


def _sh_wrapper(repo: Path, script: str) -> str:
    argv = [shlex.quote(str(repo / script))]
    if script.endswith(".py"):
        argv.insert(0, "python3")
    if script == _NEEDS_REPO:
        argv += ["--repo", shlex.quote(str(repo))]
    return f'#!/bin/sh\n# {MARKER}\nexec {" ".join(argv)} "$@"\n'


def _cmd_path(path: Path, home: Path) -> str:
    """`path` quoted for a batch file. Under the home folder it is written
    through %USERPROFILE%, so a non-ASCII user name is never in the file."""
    if path.is_relative_to(home):
        rest = "\\".join(path.relative_to(home).parts).replace("%", "%%")
        return f'"%USERPROFILE%\\{rest}"'
    return '"' + str(path).replace("%", "%%") + '"'


def _cmd_wrapper(repo: Path, script: str, home: Path) -> str:
    """Like the repo's .cmd shims: `py -3` when the launcher is there, else
    `python`, each run the last thing the script does."""
    lines = ["@echo off", f"rem {MARKER}"]
    target = _cmd_path(repo / script, home)
    if not script.endswith(".py"):
        lines.append(f"{target} %*")  # claude-sync.cmd finds Python itself
    else:
        if script == _NEEDS_REPO:
            target += f" --repo {_cmd_path(repo, home)}"
        lines += [
            "where py >nul 2>nul",
            "if errorlevel 1 goto nopy",
            f"py -3 {target} %* & exit /b",
            ":nopy",
            f"python {target} %* & exit /b",
        ]
    return "".join(line + "\r\n" for line in lines)


def _write(target: Path, data: bytes) -> bool:
    """Puts our wrapper at `target`; False when something else is there."""
    if target.is_symlink() or target.is_junction():
        _warn(f"{target} is a link, so it was left alone. Remove it and re-run the installer to get the command.")
        return False
    try:
        info = target.lstat()
    except FileNotFoundError:
        info = None
    if info is not None:
        # Only a regular file is opened: reading a FIFO would block.
        current = target.read_bytes() if stat.S_ISREG(info.st_mode) else b""
        second = current.split(b"\n", 2)[1:2]
        marks = (f"# {MARKER}".encode(), f"rem {MARKER}".encode())
        if not second or second[0].rstrip(b"\r") not in marks:
            _warn(f"{target} was not written by this installer, so it was left alone.")
            return False
        if current == data and (os.name == "nt" or stat.S_IMODE(info.st_mode) == 0o755):
            return True
    # A new file moved into place: os.replace never writes through a link.
    fd, temp = tempfile.mkstemp(prefix=".claude-sync.", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(temp, 0o755)
        os.replace(temp, target)
    finally:
        Path(temp).unlink(missing_ok=True)
    print(f"Installed command {target}.")
    return True


def _on_path(folder: Path, path: str) -> bool:
    def norm(value: str) -> str:
        return os.path.normcase(os.path.normpath(value))

    return any(entry and norm(entry) == norm(str(folder)) for entry in path.split(os.pathsep))


def install_commands(repo: Path, home: Path, env: Mapping[str, str], *, windows: bool) -> None:
    """Writes the wrappers into <home>/.local/bin for the clone at `repo`."""
    repo = Path(os.path.abspath(repo))
    bin_dir = home / ".local" / "bin"
    try:
        bin_dir.mkdir(parents=True, exist_ok=True)
    except OSError as err:
        _warn(f"Could not create {bin_dir}, so no commands were installed: {err} — continuing.")
        return
    installed = False
    for name, script in (_WINDOWS if windows else _POSIX).items():
        target = bin_dir / name
        try:
            if not (repo / script).is_file():
                _warn(f"{repo / script} is not in the clone, so {name} was not installed.")
                continue
            if windows:
                # cmd.exe reads a batch file in the console code page.
                encoding = "oem" if os.name == "nt" else "utf-8"
                data = _cmd_wrapper(repo, script, home).encode(encoding)
            else:
                data = os.fsencode(_sh_wrapper(repo, script))
            installed = _write(target, data) or installed
        except (OSError, UnicodeError) as err:
            _warn(f"Could not install {target}: {err} — continuing.")
    if installed and not _on_path(bin_dir, env.get("PATH", "")):
        _warn(f"Note: {bin_dir} is not on PATH. Add it (or log in again) to run these commands by name.")
