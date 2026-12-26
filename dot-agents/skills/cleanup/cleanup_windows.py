#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""Disk and hygiene cleanup for a Windows machine (the cleanup skill).

  report   disk usage only
  scan     report plus cleanup candidates; writes a plan, deletes nothing
  apply    acts on plan items named by --ids or --category; a dry run
           unless --yes is given

Standard library only, Python 3.12+. Windows only.

The platform-neutral parts (plan, keep list, git, Docker, CI, the apply
loop) come from cleanup_linux.py in this folder. It is loaded as a private
copy, and its file, process and path helpers are swapped for the Windows
ones below (see _install). Every deletion goes through remove_path(),
which enforces the hard refusals whatever the plan says. No shell is ever
used: PowerShell runs only the fixed scripts in PS_SCRIPTS, through
powershell().
"""

from __future__ import annotations

import argparse
import base64
import heapq
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
CORE_NAME = "_cleanup_core_for_windows"


def _load_core():
    """A private copy of cleanup_linux.py: the overrides below never reach
    anyone else who imports it."""
    spec = importlib.util.spec_from_file_location(CORE_NAME, HERE / "cleanup_linux.py")
    if spec is None or spec.loader is None:
        raise ImportError("cleanup_linux.py must sit next to cleanup_windows.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[CORE_NAME] = mod  # dataclasses look the module up
    spec.loader.exec_module(mod)
    return mod


core = _load_core()

Item = core.Item
TreeInfo = core.TreeInfo
mkid = core.mkid
fmt_size = core.fmt_size
within = core.within
secret_name = core.secret_name
last_line = core.last_line
DAY = core.DAY
MIB = core.MIB
TIMEOUT = core.TIMEOUT
LONG_TIMEOUT = core.LONG_TIMEOUT
VERY_LONG = 7200

REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
DIRECTORY = getattr(stat, "FILE_ATTRIBUTE_DIRECTORY", 0x10)
TAG_SYMLINK = getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C)
TAG_JUNCTION = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
CREATE_NO_WINDOW = 0x08000000
# cmd.exe runs .cmd and .bat files; never hand it these characters.
BATCH_META = re.compile(r'[%^&|<>"!\r\n]')
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
NEEDS_ADMIN = ("needs an elevated (administrator) shell: open the terminal with"
               " Run as administrator, then scan again")
SKIPPED = "skipped: "
WSL_WARNING = "runs wsl --shutdown: stops every running WSL distro and Docker Desktop"
DOWNLOADS_GUID = "{374DE290-123F-4565-9164-39C4925E467B}"

# name: (item by item only, title). Listed in apply and display order.
# wsl is last, so a compaction runs after Docker has pruned.
CATEGORIES: dict[str, tuple[bool, str]] = {
    "docker-containers": (True, "Docker containers"),
    "docker": (False, "Docker system prune and buildx cache"),
    "docker-builders": (True, "Docker buildx builders"),
    "docker-volumes": (True, "Docker volumes"),
    "pkg-cache": (False, "Package and tool caches"),
    "old-versions": (False, "Old tool versions"),
    "git-worktrees": (False, "Stale git worktrees"),
    "git-branches": (False, "Merged local branches"),
    "remote-branches": (True, "Merged remote branches"),
    "artifacts": (True, "Build artifacts in stale projects"),
    "downloads": (True, "Old downloads"),
    "archives": (True, "Old archives and installers"),
    "ai-logs": (True, "Old AI tool logs"),
    "temp": (False, "Old entries in temp folders"),
    "recycle-bin": (False, "Recycle Bin"),
    "system": (False, "Windows Update files and component store (elevated)"),
    "stale-repos": (True, "Stale local clones"),
    "ci": (True, "CI artifacts and GHCR versions (network)"),
    "wsl": (True, "Compact WSL and Docker Desktop virtual disks (elevated; stops WSL)"),
    "rebase": (False, "Branches to consider rebasing (report only)"),
}
ORDER = list(CATEGORIES)
SCANNERS = ("caches", "docker", "wsl", "versions", "system", "git", "files", "ci")

AI_LOG_DIRS = (".claude/debug", ".claude/shell-snapshots", ".codex/log",
               ".vscode-server/data/logs", ".cursor-server/data/logs")
LOCAL_AI_LOG_DIRS = ("claude-cli-nodejs",)

PS_PRELUDE = ("try { [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false } catch { }; "
              "$ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue'; ")
# The only PowerShell this script runs. Values reach them through
# environment variables, never through the script text.
PS_SCRIPTS = {
    "processes": ("Get-CimInstance -ClassName Win32_Process | Select-Object "
                  "ProcessId,Name,ExecutablePath,CommandLine | ConvertTo-Json -Compress"),
    "clear-recycle-bin": "Clear-RecycleBin -Force",
    "has-optimize-vhd": ("if (Get-Command -Name Optimize-VHD -ErrorAction SilentlyContinue)"
                         " { 'yes' } else { 'no' }"),
    "optimize-vhd": ("Mount-VHD -Path $env:CLEANUP_VHD -ReadOnly; "
                     "try { Optimize-VHD -Path $env:CLEANUP_VHD -Mode Full } "
                     "finally { Dismount-VHD -Path $env:CLEANUP_VHD }"),
}
PS_ITEMS = {"clear-recycle-bin"}  # scripts a plan item may name


# ---------------------------------------------------------------- platform

def is_windows() -> bool:
    return sys.platform == "win32"


def is_admin() -> bool:
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())  # type: ignore[attr-defined]
    except (ImportError, AttributeError, OSError):
        return False


def norm(p) -> str:
    """Absolute, case-folded, forward-slash form for comparing paths."""
    s = os.path.normcase(os.path.abspath(os.fspath(p)))
    return s.replace("\\", "/") if os.sep == "\\" else s


def _slash(p) -> str:
    s = os.path.normcase(str(p))
    return s.replace("\\", "/") if os.sep == "\\" else s


_core_str_under = core.str_under


def str_under(child: str, parent: str) -> bool:
    """core.str_under, but case-insensitive and backslash-aware on Windows."""
    return _core_str_under(_slash(child), _slash(parent))


def long_path(p: str) -> str:
    """The \\\\?\\ form for long paths on Windows; unchanged elsewhere."""
    if os.name != "nt" or len(p) < 240 or p.startswith("\\\\?\\"):
        return p
    p = os.path.abspath(p)
    return "\\\\?\\UNC\\" + p[2:] if p.startswith("\\\\") else "\\\\?\\" + p


def link_kind(st) -> str | None:
    """'link' for a symlink or junction, 'special' for any other reparse
    point (cloud placeholder, dedup, app alias), None for a plain entry."""
    if stat.S_ISLNK(st.st_mode):
        return "link"
    if getattr(st, "st_file_attributes", 0) & REPARSE:
        tag = getattr(st, "st_reparse_tag", 0)
        return "link" if tag in (TAG_SYMLINK, TAG_JUNCTION) else "special"
    return None


def _size(st) -> int:
    blocks = getattr(st, "st_blocks", None)
    return blocks * 512 if blocks is not None else st.st_size


def _env_dir(var: str, default: Path | None) -> Path | None:
    v = os.environ.get(var)
    return Path(os.path.abspath(v)) if v and os.path.isabs(v) else default


def _home() -> Path:
    return Path(os.path.abspath(os.environ.get("USERPROFILE") or str(Path.home())))


def _localappdata() -> Path:
    return _env_dir("LOCALAPPDATA", None) or _home() / "AppData" / "Local"


# ------------------------------------------------------------ processes

def _spawn(argv: list[str], cwd, env, timeout) -> subprocess.CompletedProcess:
    kw = {"creationflags": CREATE_NO_WINDOW} if os.name == "nt" else {}
    return subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, check=False, **kw)


def run(argv, *, cwd=None, timeout=TIMEOUT, env=None) -> subprocess.CompletedProcess:
    """Run a command without a shell. Never raises for a missing tool.

    The program is found on PATH with PATHEXT (npm is npm.cmd). Windows
    runs a .cmd or .bat file through cmd.exe, so those get no argument
    holding a cmd special character."""
    argv = [str(a) for a in argv]
    exe = argv[0] if os.path.isabs(argv[0]) else shutil.which(argv[0])
    if not exe:
        return subprocess.CompletedProcess(argv, 127, "", f"{argv[0]}: not found")
    if exe.lower().endswith((".cmd", ".bat")) and any(BATCH_META.search(a) for a in argv[1:]):
        return subprocess.CompletedProcess(argv, 126, "", "refusing special characters for a batch file")
    # git, gh and docker print UTF-8; PYTHONUTF8 makes pip do the same.
    full_env = os.environ.copy()
    full_env["PYTHONUTF8"] = "1"
    full_env.update(env or {})
    try:
        return _spawn([exe, *argv[1:]], cwd, full_env, timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", "timed out")
    except OSError as exc:
        return subprocess.CompletedProcess(argv, 127, "", str(exc))


def powershell_exe() -> str | None:
    for name in ("powershell.exe", "powershell", "pwsh.exe", "pwsh"):
        p = shutil.which(name)
        if p:
            return p
    return None


def powershell(name: str, *, env: dict | None = None, timeout=TIMEOUT) -> subprocess.CompletedProcess:
    """The one way PowerShell is run: a fixed script from PS_SCRIPTS, passed
    encoded, so nothing in it is ever parsed from a value."""
    script = PS_PRELUDE + PS_SCRIPTS[name]
    exe = powershell_exe()
    if not exe:
        return subprocess.CompletedProcess(["powershell"], 127, "", "PowerShell not found")
    enc = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    r = run([exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-OutputFormat", "Text",
             "-EncodedCommand", enc], env=env, timeout=timeout)
    r.stderr = ANSI_RE.sub("", r.stderr or "")  # pwsh colours its errors
    return r


def _process_rows() -> list[dict] | None:
    r = powershell("processes", timeout=60)
    if r.returncode != 0:
        return None
    try:
        data = json.loads((r.stdout or "[]").lstrip("\ufeff"))
    except ValueError:
        return None
    return [data] if isinstance(data, dict) else [x for x in data if isinstance(x, dict)]


class Procs:
    """Running processes (Win32_Process). Our own process is left out.

    Windows gives no cheap list of open files, so "in use" means a process
    runs from the path or names it in its command line. Open, locked files
    are caught at delete time instead and skipped."""

    def __init__(self, rows: list[dict] | None = None):
        self.ok = True
        if rows is None:
            rows = _process_rows()
            if rows is None:
                self.ok, rows = False, []
        me = os.getpid()
        self.items: list = []
        for r in rows:
            try:
                pid = int(r.get("ProcessId") or 0)
            except (TypeError, ValueError):
                continue
            if pid in (0, me):
                continue
            cmd = str(r.get("CommandLine") or "")
            self.items.append(core.Proc(pid, str(r.get("Name") or ""), [cmd] if cmd else [],
                                        "", str(r.get("ExecutablePath") or ""), []))

    @staticmethod
    def _names(text: str, path: str) -> bool:
        """True when text holds path as a whole path (not a longer name)."""
        start = 0
        while (i := text.find(path, start)) >= 0:
            end = i + len(path)
            if end == len(text) or text[end] in "/\\\"' ":
                return True
            start = i + 1
        return False

    def users(self, path) -> list[str]:
        real = _slash(os.path.realpath(path))
        lexical = _slash(os.path.abspath(path))
        out = []
        for p in self.items:
            how = ""
            if p.exe and (str_under(p.exe, real) or str_under(p.exe, lexical)):
                how = "running from it"
            elif any(self._names(_slash(a), real) or self._names(_slash(a), lexical) for a in p.argv):
                how = "named in its command line"
            if how:
                out.append(f"{p.comm or '?'} (pid {p.pid}, {how})")
        return out

    def mentions(self, text: str) -> list[str]:
        t = text.lower()
        return [f"{p.comm or '?'} (pid {p.pid})" for p in self.items
                if any(t in a.lower() for a in p.argv) or t in p.exe.lower()]

    def named(self, names) -> list:
        want = {n.lower().removesuffix(".exe") for n in names}
        return [p for p in self.items if p.comm.lower().removesuffix(".exe") in want]


# -------------------------------------------------------------- keep list

class KeepList(core.KeepList):
    """core.KeepList with paths compared case-folded and with forward
    slashes, so its glob and parent rules work on Windows paths."""

    @classmethod
    def load(cls, path: Path | None) -> KeepList:
        kl = super().load(path)
        kl.entries = [(k, _slash(p) if k == "path" else p) for k, p in kl.entries]
        return kl

    def match(self, kind: str, value: str) -> str | None:
        return super().match(kind, _slash(value) if kind == "path" else value)


# ----------------------------------------------------------------- context

class Ctx(core.Ctx):
    def __init__(self, args):  # replaces the parent's POSIX-only init
        self.args = args
        self.now = time.time()
        self.home = _home()
        self.homes = list(dict.fromkeys([self.home, Path(os.path.realpath(self.home))]))
        self.localappdata = _localappdata()
        self.appdata = _env_dir("APPDATA", None) or self.home / "AppData" / "Roaming"
        self.temp = _env_dir("TEMP", None) or _env_dir("TMP", None) or self.localappdata / "Temp"
        self.user_temps = list(dict.fromkeys(
            [self.temp] + ([t] if (t := _env_dir("TMP", None)) else [])))
        self.windir = _env_dir("SystemRoot", None) or _env_dir("windir", None) or Path("C:\\Windows")
        try:
            cwd = os.getcwd()
            self.cwds = list(dict.fromkeys([Path(os.path.abspath(cwd)), Path(os.path.realpath(cwd))]))
        except OSError:
            self.cwds = []
        self.uid = None
        self.elevated = is_admin()
        self.is_root = self.elevated
        self.items: list = []
        self.notes: list[str] = []
        self.offline = bool(getattr(args, "offline", False))
        self.allow_ignored = set(core.split_ids(getattr(args, "allow_ignored", None)))
        self.state_dir = self.localappdata / "claude-cleanup"
        keep_file = getattr(args, "keep_file", None)
        self.keep_path = Path(keep_file).expanduser() if keep_file else \
            self.appdata / "claude-cleanup" / "keep"
        self.keep = KeepList.load(self.keep_path)
        self._procs = None
        self._sudo = self.elevated
        self._docker = False
        self._pr_cache: dict = {}
        self._du_cache: dict = {}
        self.apply_skipped: list[str] = []
        self.protected_dirs: list[Path] = []
        self.protected_files: list[Path] = []
        for h in self.homes:
            for rel in (".claude/projects", ".claude/remote", ".claude/security",
                        ".claude/plugins", ".claude/skills", ".claude/agents",
                        ".claude/hooks", ".claude/rules", ".claude/commands",
                        ".claude/memory", ".agents", ".ssh", ".gnupg", ".config",
                        ".aws", ".azure", ".kube", ".password-store", ".pki", "OneDrive"):
                self.protected_dirs.append(h / rel)
            for rel in (".claude/settings.json", ".claude/settings.local.json",
                        ".claude/CLAUDE.md", ".claude/keybindings.json",
                        ".claude/.credentials.json", ".claude.json",
                        ".docker/config.json"):
                self.protected_files.append(h / rel)
        # Roaming app data holds settings and credentials; Packages holds
        # Store apps and WSL distros; Docker holds Docker Desktop's disks.
        self.protected_dirs += [self.appdata, self.localappdata / "Microsoft",
                                self.localappdata / "Packages", self.localappdata / "Docker",
                                self.state_dir]
        for var in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
            if (d := _env_dir(var, None)):
                self.protected_dirs.append(d)
        self.system_dirs = [self.windir] + [d for v in ("ProgramFiles", "ProgramFiles(x86)",
                                                        "ProgramW6432", "ProgramData")
                                            if (d := _env_dir(v, None))]
        # The only places inside a system folder that may be emptied.
        self.system_allowed = [self.windir / "Temp", self.windir / "SoftwareDistribution" / "Download"]

    def default_log_path(self) -> Path:
        return self.state_dir / "removals.jsonl"

    def short(self, p) -> str:
        s, h = str(p), str(self.home)
        if os.path.normcase(s) == os.path.normcase(h):
            return "~"
        if os.path.normcase(s).startswith(os.path.normcase(h) + os.sep):
            return "~" + s[len(h):]
        return s

    @property
    def procs(self) -> Procs:
        if self._procs is None:
            self._procs = Procs()
            if not self._procs.ok:
                self.notes.append("cannot list processes; in-use checks rely on file locks only")
        return self._procs

    @property
    def sudo_ok(self) -> bool:
        return self.elevated

    def sudo(self, argv) -> list[str]:
        return list(argv)

    @property
    def docker(self) -> list[str] | None:
        if self._docker is False:
            self._docker = None
            if shutil.which("docker") and \
                    run(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=30).returncode == 0:
                self._docker = ["docker"]
        return self._docker  # type: ignore[return-value]

    def virtualised(self) -> bool:
        return False  # no fstrim step on Windows

    def take_skips(self) -> list[str]:
        out = [f"locked, in use or access denied: {self.short(p)}" for p in self.apply_skipped]
        self.apply_skipped = []
        return out


# ------------------------------------------------------- deletion layer

def path_refusal(path, ctx: Ctx) -> str | None:
    """Why this path must never be deleted, or None. Links and junctions
    are judged as links (the link is removed, never its target)."""
    lex = Path(os.path.abspath(os.fspath(path)))
    try:
        st = os.lstat(long_path(str(lex)))
    except FileNotFoundError:
        return "does not exist"
    except OSError as exc:
        return f"cannot stat: {exc.strerror}"
    kind = link_kind(st)
    if kind == "special":
        return "a cloud placeholder or other special reparse point: not touched"
    is_link = kind == "link"
    is_dir = stat.S_ISDIR(st.st_mode) and not is_link
    real = Path(os.path.realpath(lex.parent)) / lex.name if is_link \
        else Path(os.path.realpath(lex))
    for cand in dict.fromkeys([lex, real]):
        why = _refusal_for(cand, ctx, is_dir)
        if why:
            return why
    if is_dir and os.path.ismount(real):
        return "is a mount point"
    return None


def _refusal_for(p: Path, ctx: Ctx, is_dir: bool) -> str | None:
    if p == Path(p.anchor):
        return "refusing a drive root"
    for h in ctx.homes:
        if p == h:
            return "refusing the user profile folder itself"
        if p in h.parents:
            return "refusing a folder that contains the user profile"
    for c in ctx.cwds:
        if within(c, p):
            return "refusing the current working folder or a folder above it"
    for d in ctx.system_dirs:
        if (within(p, d) or p in d.parents) \
                and not any(within(p, a) and p != a for a in ctx.system_allowed):
            return f"Windows system folder: {d}"
    for d in ctx.protected_dirs:
        if within(p, d) or p in d.parents:
            return f"protected location: {ctx.short(d)}"
    for f in ctx.protected_files:
        if p == f or p in f.parents:
            return f"protected file: {ctx.short(f)}"
    for h in ctx.homes:
        if p.parent == h and p.name.startswith(".") and not is_dir:
            return "refusing a dotfile in the user profile"
    if p.suffix.lower() in (".vhdx", ".vhd"):
        return "refusing a virtual disk (use the wsl category to compact it)"
    if secret_name(p.name):
        return f"refusing a secret-looking file: {p.name}"
    return None


def inspect_tree(path) -> TreeInfo:
    """Size, newest mtime and safety facts for a path, never following a
    link or junction into another folder or volume."""
    lex = os.path.abspath(os.fspath(path))
    try:
        st = os.lstat(long_path(lex))
    except OSError as exc:
        return TreeInfo(refusal=f"cannot stat: {exc.strerror}")
    info = TreeInfo(size=_size(st), newest=st.st_mtime, files=1)
    kind = link_kind(st)
    if kind == "special":
        info.refusal = "a cloud placeholder or other special reparse point"
        return info
    if kind == "link" or not stat.S_ISDIR(st.st_mode):
        if not kind and secret_name(os.path.basename(lex)):
            info.secrets.append(os.path.basename(lex))
        return info
    dev = st.st_dev
    seen: set[tuple[int, int]] = set()
    stack = [(lex, os.path.basename(lex) in core.GENERATED)]
    while stack:
        d, gen = stack.pop()
        try:
            it = os.scandir(long_path(d))
        except OSError as exc:
            info.refusal = f"cannot read {d}: {exc.strerror}"
            return info
        with it:
            for e in it:
                p = os.path.join(d, e.name)
                try:
                    s = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                k = link_kind(s)
                if k == "special":
                    info.refusal = f"holds a cloud placeholder or special reparse point at {p}"
                    return info
                # DirEntry gives no st_dev on Windows; junctions cover mounts there.
                if os.name != "nt" and s.st_dev != dev:
                    info.refusal = f"crosses a mount point at {p}"
                    return info
                info.newest = max(info.newest, s.st_mtime)
                if not k and stat.S_ISDIR(s.st_mode):
                    info.size += _size(s)
                    stack.append((p, gen or e.name in core.GENERATED))
                    continue
                if os.name != "nt" and s.st_nlink > 1:
                    key = (s.st_dev, s.st_ino)
                    if key in seen:
                        continue
                    seen.add(key)
                info.size += _size(s)
                info.files += 1
                if not gen and not k and secret_name(e.name) and len(info.secrets) < 20:
                    info.secrets.append(os.path.relpath(p, lex))
    return info


def _rm_file(p: str) -> None:
    os.unlink(p)


def _rm_dir(p: str) -> None:
    os.rmdir(p)


def _make_writable(p: str, st) -> None:
    """Clear the read-only attribute (Windows) or add owner write (POSIX).
    Never called on a link: chmod would follow it."""
    os.chmod(p, stat.S_IMODE(st.st_mode) | stat.S_IWRITE | stat.S_IREAD
             | (stat.S_IEXEC if stat.S_ISDIR(st.st_mode) else 0))


def _remove_one(p: str, st, *, is_dir: bool, link: bool) -> None:
    """Remove a file, an empty folder or a link. A read-only entry is made
    writable and tried once more. Raises the last OSError."""
    # A folder link (directory symlink or junction) goes with rmdir on
    # Windows; that removes the link and never touches its target.
    use_rmdir = is_dir or (link and os.name == "nt"
                           and getattr(st, "st_file_attributes", 0) & DIRECTORY)
    op = _rm_dir if use_rmdir else _rm_file
    try:
        op(p)
    except PermissionError:
        if link:
            raise
        _make_writable(p, st)
        op(p)


def _delete_tree(top: str, locked: list[str], errors: list[str]) -> None:
    """Delete top and everything under it, depth first, without following
    links. Locked or access-denied entries are skipped into `locked`."""
    stack: list[tuple[str, bool]] = [(top, False)]
    blocked: set[str] = set()  # folders that keep a skipped entry
    while stack:
        p, emptied = stack.pop()
        lp = long_path(p)
        if emptied:
            if p in blocked:
                continue
            try:
                _remove_one(lp, os.lstat(lp), is_dir=True, link=False)
            except PermissionError:
                locked.append(p)
                _block(p, top, blocked)
            except OSError as exc:
                errors.append(f"{p}: {exc.strerror or exc}")
                _block(p, top, blocked)
            continue
        try:
            st = os.lstat(lp)
        except FileNotFoundError:
            continue
        except OSError as exc:
            errors.append(f"{p}: {exc.strerror or exc}")
            _block(p, top, blocked)
            continue
        kind = link_kind(st)
        if kind == "special":
            errors.append(f"{p}: cloud placeholder or special reparse point, not touched")
            _block(p, top, blocked)
            continue
        if not kind and stat.S_ISDIR(st.st_mode):
            try:
                if not os.access(lp, os.W_OK):
                    _make_writable(lp, st)
                names = os.listdir(lp)
            except PermissionError:
                locked.append(p)
                _block(p, top, blocked)
                continue
            except OSError as exc:
                errors.append(f"{p}: {exc.strerror or exc}")
                _block(p, top, blocked)
                continue
            stack.append((p, True))
            stack.extend((os.path.join(p, n), False) for n in names)
            continue
        try:
            _remove_one(lp, st, is_dir=False, link=bool(kind))
        except FileNotFoundError:
            pass
        except PermissionError:
            locked.append(p)
            _block(p, top, blocked)
        except OSError as exc:
            errors.append(f"{p}: {exc.strerror or exc}")
            _block(p, top, blocked)


def _block(p: str, top: str, blocked: set[str]) -> None:
    """Mark every folder from p's parent up to top as not removable."""
    d = os.path.dirname(p)
    while len(d) >= len(top) and d not in blocked:
        blocked.add(d)
        if d == top:
            break
        nd = os.path.dirname(d)
        if nd == d:
            break
        d = nd


def remove_path(path, ctx: Ctx, *, allow_secrets: bool = False) -> tuple[int, str | None]:
    """The only place that deletes files. Returns (bytes freed, error).
    Locked entries are skipped and listed in ctx.apply_skipped; the error
    starts with 'skipped: ' only when nothing at all could be removed."""
    why = path_refusal(path, ctx)
    if why:
        return 0, why
    hit = ctx.keep.match("path", os.path.abspath(path)) or \
        ctx.keep.match("path", os.path.realpath(path))
    if hit:
        return 0, f"in keep list ({hit})"
    info = inspect_tree(path)
    if info.refusal:
        return 0, info.refusal
    if info.secrets and not allow_secrets:
        return 0, "contains secret-looking files: " + ", ".join(info.secrets[:3])
    lex = os.path.abspath(path)
    locked: list[str] = []
    errors: list[str] = []
    _delete_tree(lex, locked, errors)
    left = inspect_tree(lex).size if os.path.lexists(long_path(lex)) else 0
    freed = max(0, info.size - left)
    ctx.apply_skipped.extend(locked)
    if errors:
        return freed, "partly removed: " + errors[0][:200]
    if locked and freed == 0 and os.path.lexists(long_path(lex)):
        return 0, SKIPPED + "locked or in use by another program"
    return freed, None


# -------------------------------------------------------- report (usage)

def _drive_type(root: str) -> str:
    try:
        import ctypes
        t = ctypes.windll.kernel32.GetDriveTypeW(root)  # type: ignore[attr-defined]
    except (ImportError, AttributeError, OSError):
        return "fixed"
    return {2: "removable", 3: "fixed", 4: "remote", 5: "cdrom", 6: "ramdisk"}.get(t, "unknown")


def _drives() -> list[str]:
    if hasattr(os, "listdrives"):
        try:
            return [d for d in os.listdrives() if _drive_type(d) in ("fixed", "removable", "ramdisk")]
        except OSError:
            pass
    return [os.path.abspath(os.sep)]


def filesystems() -> list[dict]:
    out = []
    for d in _drives():
        try:
            u = shutil.disk_usage(d)
        except OSError:
            continue
        if not u.total:
            continue
        out.append({"mount": d, "type": _drive_type(d), "total": u.total, "used": u.used,
                    "free": u.free, "percent": round(100 * u.used / max(1, u.used + u.free))})
    return out


def free_bytes(path) -> int | None:
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    try:
        return shutil.disk_usage(p).free
    except OSError:
        return None


def drive_of(path) -> str:
    return Path(os.path.abspath(path)).anchor or os.sep


def _item_fs(it) -> str | None:
    if it.kind in ("gh-artifact", "ghcr-version", "git-remote-branch", "none"):
        return None
    if it.kind.startswith("docker") or it.params.get("docker"):
        return drive_of(_localappdata())  # Docker Desktop keeps its disk there
    p = it.params.get("fs") or it.params.get("folder") or (it.params.get("paths") or [None])[0] \
        or it.params.get("path") or it.params.get("repo")
    return drive_of(p) if p else drive_of(_home())


def usage_walk(top: str, depth: int = 3, nfiles: int = 10) -> dict:
    top = os.path.abspath(top)
    try:
        dev = os.lstat(long_path(top)).st_dev
    except OSError as exc:
        return {"error": str(exc)}
    sizes: dict[str, int] = {}
    files: list[tuple[int, str]] = []
    unreadable = [0]
    seen: set = set()
    start = time.time()

    def walk(d: str, level: int) -> int:
        total = 0
        try:
            it = os.scandir(long_path(d))
        except OSError:
            unreadable[0] += 1
            return 0
        with it:
            for e in it:
                p = os.path.join(d, e.name)
                try:
                    s = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if link_kind(s) or (os.name != "nt" and s.st_dev != dev):
                    continue
                if stat.S_ISDIR(s.st_mode):
                    total += _size(s) + walk(p, level + 1)
                    continue
                if os.name != "nt" and s.st_nlink > 1:
                    if s.st_ino in seen:
                        continue
                    seen.add(s.st_ino)
                b = _size(s)
                total += b
                if len(files) < nfiles:
                    heapq.heappush(files, (b, p))
                elif b > files[0][0]:
                    heapq.heapreplace(files, (b, p))
        if 0 < level <= depth:
            sizes[d] = total
        return total

    total = walk(top, 0)
    files.sort(reverse=True)
    dirs = sorted(sizes.items(), key=lambda x: -x[1])
    return {"top": top, "total": total, "dirs": dirs, "files": files[:nfiles],
            "unreadable": unreadable[0], "seconds": round(time.time() - start, 1)}


def build_report(ctx: Ctx) -> dict:
    rep: dict = {"filesystems": filesystems(), "notes": []}
    if not getattr(ctx.args, "no_usage", False):
        rep["usage"] = usage_walk(ctx.args.path, ctx.args.depth, ctx.args.top)
        rep["notes"].append("hard links (as in C:\\Windows\\WinSxS) are counted once per link")
    rep["docker"] = core.docker_report(ctx) if "docker" in core.selected_scanners(ctx.args) else None
    if not ctx.elevated:
        n = rep.get("usage", {}).get("unreadable", 0)
        rep["notes"].append(f"not elevated: system folders are undercounted ({n} unreadable folders)"
                            " and steps that need an administrator shell are skipped")
    return rep


# ----------------------------------------------------------------- plan

def default_plan_path() -> Path:
    return _localappdata() / "claude-cleanup" / "plan.json"


def write_private(path: Path, text: str, append: bool = False) -> None:
    """Write a file only this user reads. On Windows the folder under
    %LOCALAPPDATA% already carries a user-only ACL, which the file inherits."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    pst = os.lstat(path.parent)
    if link_kind(pst) or not stat.S_ISDIR(pst.st_mode):
        raise OSError(f"{path.parent} is a link or not a folder")
    if hasattr(os, "geteuid") and pst.st_uid != os.geteuid():
        raise OSError(f"{path.parent} is not a folder you own")
    try:
        st = os.lstat(path)
        if link_kind(st) or not stat.S_ISREG(st.st_mode):
            raise OSError(f"{path} is a link or not a regular file")
    except FileNotFoundError:
        pass
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if append else os.O_TRUNC) \
        | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    try:
        if os.name != "nt":
            os.fchmod(fd, 0o600)
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)


def load_plan(path: Path) -> dict:
    st = os.lstat(path)
    if link_kind(st) or not stat.S_ISREG(st.st_mode):
        raise ValueError("plan is not a regular file")
    if hasattr(os, "geteuid"):
        if st.st_uid != os.geteuid():
            raise ValueError("plan is owned by someone else")
        if st.st_mode & 0o022:
            raise ValueError("plan is writable by others")
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("version") != core.PLAN_VERSION:
        raise ValueError("plan was written by another version of this script")
    return data


# ------------------------------------------------------------- scanners

def find_repos(ctx: Ctx, roots: list[Path], max_depth: int) -> list[Path]:
    out: dict[str, Path] = {}
    for root in roots:
        root = Path(os.path.abspath(root))
        try:
            dev = os.lstat(root).st_dev
        except OSError:
            continue
        stack = [(root, 0)]
        while stack:
            d, depth = stack.pop()
            try:
                gst = os.lstat(d / ".git")
                if stat.S_ISDIR(gst.st_mode) and not link_kind(gst):
                    out.setdefault(norm(d), d)
                continue  # a .git file is a linked worktree or submodule
            except OSError:
                pass
            if depth >= max_depth:
                continue
            try:
                entries = list(os.scandir(d))
            except OSError:
                continue
            for e in entries:
                if e.name.startswith(".") or e.name in core.SKIP_WALK or e.name == "AppData":
                    continue
                try:
                    s = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if link_kind(s) or not stat.S_ISDIR(s.st_mode):
                    continue
                if os.name != "nt" and s.st_dev != dev:
                    continue
                p = Path(e.path)
                if any(within(p, x) for x in ctx.protected_dirs):
                    continue
                stack.append((p, depth + 1))
    return sorted(out.values())


def cmd_path(argv: list[str]) -> Path | None:
    r = run(argv, timeout=30)
    line = r.stdout.strip().splitlines()[-1].strip() if r.returncode == 0 and r.stdout.strip() else ""
    return Path(line) if line and os.path.isabs(line) else None


def _folder_item(ctx: Ctx, key: str, title: str, folder: Path, mark: str, reason: str,
                 recover: str) -> None:
    if not folder.is_dir() or folder.is_symlink():
        return
    if (why := core.cache_base_refusal(ctx, folder)):
        ctx.notes.append(f"caches: {ctx.short(folder)} {why}; not offered")
        return
    size = ctx.du(folder)
    if size < ctx.args.min_size:
        return
    warns = ["in use by " + ", ".join(u[:2])] if (u := ctx.procs.users(folder)) else []
    ctx.add(Item(mkid("pkg-cache", key), "pkg-cache", mark, title, size=size, reason=reason,
                 warnings=warns, kind="paths", params={"paths": [str(folder)]}, recover=recover))


def scan_caches(ctx: Ctx) -> None:
    home, local = ctx.home, ctx.localappdata
    known: set[str] = set()
    if shutil.which("npm"):
        base = cmd_path(["npm", "config", "get", "cache"]) or local / "npm-cache"
        known.add(norm(base))
        core._cache_cmd(ctx, "npm", "npm cache", ["npm", "cache", "clean", "--force"],
                        base / "_cacache", "safe", "download cache")
    if shutil.which("pnpm"):
        p = cmd_path(["pnpm", "store", "path"])
        if p:
            known.add(norm(p))
            core._cache_cmd(ctx, "pnpm", "pnpm store (unreferenced packages)",
                            ["pnpm", "store", "prune"], p, "safe", "removes packages no project uses")
    if shutil.which("yarn"):
        p = cmd_path(["yarn", "cache", "dir"])
        if p:
            known.add(norm(p))
            core._cache_cmd(ctx, "yarn", "yarn cache", ["yarn", "cache", "clean"], p, "safe", "download cache")
    pip = shutil.which("pip3") or shutil.which("pip")
    if pip:
        name = "pip3" if shutil.which("pip3") else "pip"
        p = cmd_path([name, "cache", "dir"])
        if p:
            known.add(norm(p))
            core._cache_cmd(ctx, "pip", "pip cache", [name, "cache", "purge"], p, "safe", "download cache")
    if shutil.which("uv"):
        p = cmd_path(["uv", "cache", "dir"])
        if p:
            known.add(norm(p))
            core._cache_cmd(ctx, "uv-prune", "uv cache: unused entries", ["uv", "cache", "prune"],
                            p, "safe", "removes only entries nothing uses", min_check=False, measure=False)
            core._cache_cmd(ctx, "uv-clean", "uv cache: everything", ["uv", "cache", "clean"], p,
                            "ask", "packages must be downloaded again", "re-downloaded on next uv run")
    cargo = Path(os.environ.get("CARGO_HOME") or home / ".cargo")
    cargo_paths = [p for p in (cargo / "registry" / "cache", cargo / "registry" / "src",
                               cargo / "git" / "checkouts") if p.exists()]
    if cargo_paths:
        size = sum(ctx.du(p) for p in cargo_paths)
        if size >= ctx.args.min_size:
            ctx.add(Item(mkid("pkg-cache", "cargo"), "pkg-cache", "safe",
                         "cargo download cache (registry cache and src, git checkouts)", size=size,
                         reason="cargo has no stable clean command; downloads come back",
                         kind="paths", params={"paths": [str(p) for p in cargo_paths]},
                         recover="comes back on next cargo build"))
    if shutil.which("go"):
        r = run(["go", "env", "GOCACHE", "GOMODCACHE"], timeout=30)
        lines = [x.strip() for x in r.stdout.split("\n")] if r.returncode == 0 else []
        if len(lines) >= 2:
            known.update(norm(x) for x in lines[:2] if x)
            core._cache_cmd(ctx, "go-build", "Go build cache", ["go", "clean", "-cache"],
                            lines[0] or None, "safe", "build cache")
            core._cache_cmd(ctx, "go-mod", "Go module cache", ["go", "clean", "-modcache"],
                            lines[1] or None, "ask", "modules must be downloaded again")
    if shutil.which("dotnet"):
        r = run(["dotnet", "nuget", "locals", "all", "--list"], timeout=60)
        paths = []
        for m in re.finditer(r"^(?:info\s*:\s*)?([\w-]+):\s+(\S.*?)\s*$", r.stdout if r.returncode == 0 else "", re.MULTILINE):
            if os.path.isabs(m.group(2)) and os.path.isdir(m.group(2)):
                paths.append(m.group(2))
                known.add(norm(m.group(2)))
        size = sum(ctx.du(p) for p in paths)
        if paths and size >= ctx.args.min_size:
            ctx.add(Item(mkid("pkg-cache", "nuget"), "pkg-cache", "ask",
                         "NuGet caches (global packages, HTTP cache, temp)", size=size,
                         reason="packages must be downloaded again", kind="cmd",
                         params={"argv": ["dotnet", "nuget", "locals", "all", "--clear"], "fs": paths[0],
                                 "keep_keys": [["path", os.path.abspath(p)] for p in paths]},
                         recover="dotnet restore downloads them again"))
    # No clean command: winget and Chocolatey download into %TEMP%.
    _folder_item(ctx, "winget", "winget downloaded installers", ctx.temp / "WinGet", "safe",
                 "installers winget already ran", "downloaded again on the next install")
    _folder_item(ctx, "chocolatey", "Chocolatey download cache", ctx.temp / "chocolatey", "safe",
                 "downloaded packages", "downloaded again on the next install")
    known.update(norm(ctx.temp / x) for x in ("WinGet", "chocolatey"))
    pw_env = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    pw = Path(pw_env) if pw_env and os.path.isabs(pw_env) else local / "ms-playwright"
    known.add(norm(pw))
    _folder_item(ctx, "playwright", "Playwright browsers", pw, "ask",
                 "browsers must be downloaded again", "npx playwright install")
    cache = home / ".cache"
    if cache.is_dir() and not cache.is_symlink():
        for e in sorted(cache.iterdir()):
            if norm(e) in known or e.is_symlink() or not e.is_dir():
                continue
            size = ctx.du(e)
            if size < max(ctx.args.min_size, 50 * MIB):
                continue
            warns = ["in use by " + ", ".join(u[:2])] if (u := ctx.procs.users(e)) else []
            ctx.add(Item(mkid("pkg-cache", str(e)), "pkg-cache", "ask", ctx.short(e), size=size,
                         reason="cache folder; the tool rebuilds it", warnings=warns,
                         kind="paths", params={"paths": [str(e)]}, recover="rebuilt by its tool"))


def claude_versions(ctx: Ctx) -> list[dict]:
    """Old Claude CLI versions. The native installer keeps them under
    %USERPROFILE%\\.local\\share\\claude\\versions; %LOCALAPPDATA%\\claude\\versions
    is checked too."""
    res: list[dict] = []
    in_use: set[str] = set()
    cands = [shutil.which("claude"), str(ctx.home / ".local" / "bin" / "claude.exe")]
    exes = [os.path.realpath(c) for c in cands if c] + [p.exe for p in ctx.procs.items if p.exe]
    for base in dict.fromkeys([ctx.home / ".local" / "share" / "claude" / "versions",
                               ctx.localappdata / "claude" / "versions"]):
        if not base.is_dir():
            continue
        entries = [e for e in base.iterdir() if not e.name.startswith(".")]
        if not entries:
            continue
        for exe in exes:
            if str_under(exe, str(base)):
                rel = _slash(exe)[len(_slash(base)):].lstrip("/")
                in_use.add(norm(base / rel.split("/", 1)[0]))
        newest = max(entries, key=lambda e: core._ver_key(e.name)).name
        tag = "" if not res else " (LOCALAPPDATA)"
        for e in entries:
            keep = "newest version" if e.name == newest else ("in use" if norm(e) in in_use else None)
            res.append({"key": e.name + tag, "paths": [str(e)], "mtime": e.lstat().st_mtime,
                        "keep": keep, "title": f"Claude CLI version {e.name}{tag}"})
    return res


def _temp_entry_why(ctx: Ctx, p: str, days: int) -> tuple[str | None, int]:
    """Why a temp entry is not offered (or None) and its size."""
    info = inspect_tree(p)
    if info.refusal:
        return info.refusal, 0
    if info.secrets:
        return "holds secret-looking files", 0
    if ctx.now - info.newest < days * DAY:
        return f"changed in the last {days} days", 0
    why = path_refusal(p, ctx)
    if why:
        return why, 0
    hit = ctx.keep.match("path", os.path.abspath(p)) or ctx.keep.match("path", os.path.realpath(p))
    if hit:
        return f"in keep list ({hit})", 0
    if (u := ctx.procs.users(p)):
        return "in use by " + ", ".join(u[:2]), 0
    return None, info.size


def temp_folders(ctx: Ctx) -> list[Path]:
    return [*ctx.user_temps, *ctx.system_allowed]


def _temp_item(ctx: Ctx, folder: Path, days: int, *, admin: bool, mark: str, title: str,
               reason: str, warns: list[str] | None = None, category: str = "temp") -> None:
    if admin and not ctx.elevated:
        ctx.add(Item(mkid(category, norm(folder)), category, "keep", f"{title} (elevated)",
                     reason=NEEDS_ADMIN, kind="none", params={}))
        return
    try:
        st = os.lstat(folder)
        if link_kind(st) or not stat.S_ISDIR(st.st_mode):
            return
        names = os.listdir(long_path(str(folder)))
    except OSError as exc:
        if not isinstance(exc, FileNotFoundError):
            ctx.notes.append(f"temp: cannot read {folder}: {exc.strerror}")
        return
    paths, size = [], 0
    for name in sorted(names):
        # winget and Chocolatey downloads are pkg-cache items of their own.
        if name.lower().startswith("claude-cleanup") or name.lower() in ("winget", "chocolatey"):
            continue
        p = os.path.join(str(folder), name)
        why, sz = _temp_entry_why(ctx, p, days)
        if why is None:
            paths.append(p)
            size += sz
    if not paths or size < ctx.args.min_size:
        return
    ctx.add(Item(mkid(category, norm(folder)), category, mark,
                 f"{title}: {len(paths)} entries older than {days} days" + (" (elevated)" if admin else ""),
                 size=size, reason=reason, warnings=list(warns or []), kind="temp",
                 params={"folder": str(folder), "paths": paths, "min_age_days": days, "admin": admin},
                 recover="none"))


def recycle_bin_dirs() -> list[Path]:
    """This user's Recycle Bin folders, one per fixed drive. Other users'
    folders cannot be read and are left out."""
    out = []
    for d in _drives():
        try:
            subs = list(os.scandir(os.path.join(d, "$Recycle.Bin")))
        except OSError:
            continue
        for e in subs:
            if not e.name.startswith("S-1-") or not e.is_dir(follow_symlinks=False):
                continue
            try:
                os.listdir(e.path)
            except OSError:
                continue
            out.append(Path(e.path))
    return out


def scan_system(ctx: Ctx) -> None:
    a = ctx.args
    bins = recycle_bin_dirs()
    size = sum(inspect_tree(b).size for b in bins)
    if bins and size >= a.min_size and powershell_exe():
        ctx.add(Item(mkid("recycle-bin", "all"), "recycle-bin", "ask",
                     f"Recycle Bin ({len(bins)} drive(s))", size=size,
                     reason="deleted files that could still be restored", kind="ps",
                     params={"script": "clear-recycle-bin", "fs": str(bins[0])},
                     recover="none: emptied files are gone"))
    _temp_item(ctx, ctx.windir / "Temp", a.temp_days, admin=True, mark="ask",
               title=str(ctx.windir / "Temp"), reason="system temp files; files in use are skipped")
    _temp_item(ctx, ctx.windir / "SoftwareDistribution" / "Download", a.temp_days, admin=True,
               mark="ask", title="Windows Update download cache",
               reason="update files already downloaded; Windows fetches them again if needed",
               warns=["an update being installed may still need them; files in use are skipped"],
               category="system")
    if shutil.which("dism"):
        title = "Windows component store: DISM /StartComponentCleanup (size unknown until run)"
        if ctx.elevated:
            ctx.add(Item(mkid("system", "dism"), "system", "ask", title,
                         reason="removes superseded Windows components; can take a long time",
                         kind="cmd", params={"argv": ["dism", "/Online", "/Cleanup-Image",
                                                      "/StartComponentCleanup"],
                                             "admin": True, "fs": str(ctx.windir)},
                         recover="superseded updates can no longer be rolled back"))
        else:
            ctx.add(Item(mkid("system", "dism"), "system", "keep", title + " (elevated)",
                         reason=NEEDS_ADMIN, kind="none", params={}))
    ctx.notes.append("elevated (administrator) steps: Windows Temp, Windows Update downloads,"
                     " DISM component cleanup, WSL disk compaction; this shell is "
                     + ("elevated" if ctx.elevated else "NOT elevated, so they are skipped"))


def download_dir(ctx: Ctx) -> Path:
    try:
        import winreg  # type: ignore[import-not-found]
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as k:
            v, _ = winreg.QueryValueEx(k, DOWNLOADS_GUID)
        p = os.path.expandvars(str(v))
        if os.path.isabs(p):
            return Path(p)
    except (ImportError, OSError):
        pass
    return ctx.home / "Downloads"


def scan_files(ctx: Ctx) -> None:
    a = ctx.args
    dl = download_dir(ctx)
    if dl.is_dir() and not dl.is_symlink() and dl != ctx.home:
        for e in sorted(dl.iterdir()):
            if e.name.lower() == "desktop.ini":  # the folder's own settings
                continue
            core._old_entry_item(ctx, "downloads", e, a.download_days,
                                 f"not changed for {a.download_days}+ days")
    # Archives and installers under the roots (not in repos, AppData or hidden folders)
    roots = [Path(r).expanduser() for r in (a.root or [str(ctx.home)])]
    for root in roots:
        stack = [(Path(os.path.abspath(root)), 0)]
        while stack:
            d, depth = stack.pop()
            if norm(d) == norm(dl) or (depth and (d / ".git").exists()):
                continue
            if any(within(d, x) for x in ctx.protected_dirs):
                continue
            try:
                entries = list(os.scandir(d))
            except OSError:
                continue
            for e in entries:
                if e.name.startswith(".") or e.name in core.SKIP_WALK or e.name in core.ARTIFACT_NAMES \
                        or e.name == "AppData":
                    continue
                try:
                    s = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if link_kind(s):
                    continue
                if stat.S_ISDIR(s.st_mode):
                    if depth < 4:
                        stack.append((Path(e.path), depth + 1))
                elif stat.S_ISREG(s.st_mode) and core.ARCHIVE_RE.search(e.name) \
                        and _size(s) >= max(a.min_size, MIB):
                    core._old_entry_item(ctx, "archives", Path(e.path), a.archive_days,
                                         f"archive or installer unchanged for {a.archive_days}+ days")
    # AI tool logs, one item per log folder
    live = ctx.procs.named(["claude", "codex", "gemini", "cursor", "Code"])
    bases = [ctx.home / r for r in AI_LOG_DIRS] + [ctx.localappdata / r for r in LOCAL_AI_LOG_DIRS]
    for base in bases:
        try:
            if link_kind(os.lstat(base)) or not base.is_dir():
                continue
        except OSError:
            continue
        files, size = [], 0
        for dirpath, dirnames, filenames in os.walk(base):
            keep_dirs = []
            for x in dirnames:
                try:
                    if not link_kind(os.lstat(os.path.join(dirpath, x))):
                        keep_dirs.append(x)
                except OSError:
                    pass
            dirnames[:] = keep_dirs
            for f in filenames:
                p = os.path.join(dirpath, f)
                try:
                    s = os.lstat(p)
                except OSError:
                    continue
                if ctx.now - s.st_mtime >= a.ai_log_days * DAY and stat.S_ISREG(s.st_mode) \
                        and not link_kind(s):
                    files.append(p)
                    size += _size(s)
        if not files:
            continue
        warns = [f"{len(live)} AI tool process(es) running; locked files are skipped"] if live else []
        ctx.add(Item(mkid("ai-logs", str(base)), "ai-logs", "ask",
                     f"{ctx.short(base)}: {len(files)} file(s) older than {a.ai_log_days} days",
                     size=size, reason="logs only; transcripts and settings are never touched",
                     warnings=warns, kind="paths",
                     params={"paths": files, "min_age_days": a.ai_log_days, "skip_missing": True},
                     recover="none"))
    # Old entries in the user's temp folders
    for t in ctx.user_temps:
        _temp_item(ctx, t, a.temp_days, admin=False, mark="ask", title=ctx.short(t),
                   reason="temp files no program has touched lately; files in use are skipped")


def _lxss_entries() -> list[tuple[str, str, str]]:
    """(name, base path, disk file name) for each registered WSL distro."""
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return []
    out = []
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Lxss")
    except OSError:
        return []
    with key:
        i = 0
        while True:
            try:
                sub = winreg.EnumKey(key, i)
            except OSError:
                break
            i += 1
            try:
                with winreg.OpenKey(key, sub) as k:
                    vals = {}
                    for name in ("DistributionName", "BasePath", "VhdFileName"):
                        try:
                            vals[name] = str(winreg.QueryValueEx(k, name)[0])
                        except OSError:
                            vals[name] = ""
            except OSError:
                continue
            if vals["DistributionName"] and vals["BasePath"]:
                out.append((vals["DistributionName"], vals["BasePath"], vals["VhdFileName"] or "ext4.vhdx"))
    return out


def wsl_disks(ctx: Ctx) -> list[dict]:
    disks: dict[str, dict] = {}
    for name, base, vhd in _lxss_entries():
        p = os.path.join(base.removeprefix("\\\\?\\"), vhd)
        if os.path.isfile(p):
            disks.setdefault(norm(p), {"name": name, "path": p})
    dd = ctx.localappdata / "Docker" / "wsl"
    stack = [(dd, 0)]
    while stack:
        d, depth = stack.pop()
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        for e in entries:
            try:
                s = e.stat(follow_symlinks=False)
            except OSError:
                continue
            if link_kind(s):
                continue
            if stat.S_ISDIR(s.st_mode) and depth < 2:
                stack.append((Path(e.path), depth + 1))
            elif stat.S_ISREG(s.st_mode) and e.name.lower().endswith(".vhdx"):
                disks.setdefault(norm(e.path), {"name": f"Docker Desktop {Path(e.path).parent.name}",
                                                "path": e.path})
    out = []
    for d in disks.values():
        try:
            d["size"] = os.stat(d["path"]).st_size
        except OSError:
            continue
        out.append(d)
    return sorted(out, key=lambda d: d["path"])


def wsl_running() -> list[str]:
    r = run(["wsl", "--list", "--running", "--quiet"], timeout=60, env={"WSL_UTF8": "1"})
    if r.returncode != 0:
        return []
    return [x.strip() for x in r.stdout.replace("\x00", "").splitlines() if x.strip()]


def scan_wsl(ctx: Ctx) -> None:
    if not shutil.which("wsl"):
        ctx.notes.append("wsl: not installed")
        return
    disks = wsl_disks(ctx)
    if not disks:
        ctx.notes.append("wsl: no virtual disks found")
        return
    ctx.notes.append("wsl: virtual disks: " + ", ".join(f"{d['name']} {fmt_size(d['size'])}" for d in disks))
    running = wsl_running()
    docker_live = ctx.procs.named(["Docker Desktop", "com.docker.backend"])
    for d in disks:
        title = f"compact {d['name']} virtual disk ({fmt_size(d['size'])})"
        if not ctx.elevated:
            ctx.add(Item(mkid("wsl", norm(d["path"])), "wsl", "keep", title + " (elevated)",
                         reason=NEEDS_ADMIN, kind="none", params={}))
            continue
        warns = [WSL_WARNING]
        if running:
            warns.append("running now: " + ", ".join(running[:4]))
        if docker_live:
            warns.append("Docker Desktop is running; it stops with WSL")
        ctx.add(Item(mkid("wsl", norm(d["path"])), "wsl", "ask", title,
                     reason="hands space freed inside the disk back to Windows; files are kept",
                     warnings=warns, kind="wsl-compact",
                     params={"path": d["path"], "name": d["name"], "admin": True,
                             "keep_keys": [["path", d["path"]]]},
                     recover="nothing to recover: compaction keeps every file"))


def scan_docker(ctx: Ctx) -> None:
    n = len(ctx.items)
    core.scan_docker(ctx)
    if any(i.category.startswith("docker") for i in ctx.items[n:]):
        ctx.notes.append("docker: Docker Desktop keeps images in a virtual disk; Windows gets the"
                         " space back only after the wsl compaction item runs")


SCAN_FUNCS = {"caches": scan_caches, "docker": scan_docker, "wsl": scan_wsl,
              "versions": core.scan_versions, "system": scan_system, "git": core.scan_git,
              "files": scan_files, "ci": core.scan_ci}


# -------------------------------------------------------------- apply

_NAME = core._NAME
# (admin, docker, argv pattern). Plan argv must match one exactly.
CMD_ALLOW: list[tuple[bool, bool, list[str]]] = [
    (False, False, ["npm", "cache", "clean", "--force"]),
    (False, False, ["pnpm", "store", "prune"]),
    (False, False, ["yarn", "cache", "clean"]),
    (False, False, ["pip3?", "cache", "purge"]),
    (False, False, ["uv", "cache", "prune"]),
    (False, False, ["uv", "cache", "clean"]),
    (False, False, ["go", "clean", "-cache"]),
    (False, False, ["go", "clean", "-modcache"]),
    (False, False, ["dotnet", "nuget", "locals", "all", "--clear"]),
    (False, False, ["rustup", "toolchain", "uninstall", _NAME]),
    (True, False, ["dism", "/Online", "/Cleanup-Image", "/StartComponentCleanup"]),
    (False, True, ["system", "prune", "-af", "--volumes"]),
    (False, True, ["buildx", "prune", "-f", "--builder", _NAME, "--filter", "until=6h"]),
]


def cmd_allowed(params: dict) -> bool:
    argv = params.get("argv")
    if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
        return False
    for admin, docker, pat in CMD_ALLOW:
        if bool(params.get("admin")) == admin and bool(params.get("docker")) == docker \
                and len(pat) == len(argv) and all(re.fullmatch(x, a) for x, a in zip(pat, argv, strict=True)):
            return True
    return False


def _argv(ctx: Ctx, it) -> list[str]:
    p = it.params
    return [*(ctx.docker or ["docker"]), *p["argv"]] if p.get("docker") else list(p["argv"])


def v_cmd(ctx: Ctx, it) -> str | None:
    p = it.params
    if not cmd_allowed(p):
        return "command is not on the allow-list (edited plan?)"
    if p.get("docker"):
        if not ctx.docker:
            return "docker is not reachable"
    elif not shutil.which(p["argv"][0]):
        return f"{p['argv'][0]} is not installed"
    if p.get("admin") and not ctx.elevated:
        return NEEDS_ADMIN
    if (hit := core._keep_hit(ctx, it)):
        return hit
    if p.get("docker") and p["argv"][:2] == ["system", "prune"]:
        return core.prune_refusal(ctx, p)
    if p.get("check") == "old-version":
        for c in core.version_candidates(ctx, p["tool"]):
            if c["key"] == p["key"]:
                return f"now kept: {c['keep']}" if c["keep"] else None
        return "no longer found"
    return None


def x_cmd(ctx: Ctx, it) -> tuple[int, str | None]:
    if not cmd_allowed(it.params):
        return 0, "command is not on the allow-list"
    timeout = VERY_LONG if it.params["argv"][0] == "dism" else LONG_TIMEOUT
    r = run(_argv(ctx, it), timeout=timeout)
    if r.returncode != 0:
        return 0, f"exit {r.returncode}: {last_line(r.stderr or r.stdout)}"
    return it.size, None


def d_cmd(ctx: Ctx, it) -> list[str]:
    return ["run: " + " ".join(_argv(ctx, it))
            + ("  (elevated)" if it.params.get("admin") else "")]


def x_paths(ctx: Ctx, it) -> tuple[int, str | None, list[str]]:
    """core.x_paths, but a locked file in a many-file item is a note, not a failure."""
    p = it.params
    allow = bool(p.get("allow_ignored")) and it.id in ctx.allow_ignored
    paths = p.get("paths", [])
    many = bool(p.get("skip_missing")) or len(paths) > 1
    freed, errs = 0, []
    days = p.get("min_age_days")
    for x in paths:
        if not os.path.lexists(x):
            continue
        if p.get("skip_missing"):
            if ctx.procs.users(x):
                continue
            if days and ctx.now - os.lstat(x).st_mtime < days * DAY:
                continue
        f, err = remove_path(x, ctx, allow_secrets=allow)
        freed += f
        if err and not (many and err.startswith(SKIPPED)):
            errs.append(f"{ctx.short(x)}: {err}")
    return freed, ("; ".join(errs[:3]) if errs else None), ctx.take_skips()


def v_temp(ctx: Ctx, it) -> str | None:
    p = it.params
    if p.get("admin") and not ctx.elevated:
        return NEEDS_ADMIN
    folder = p.get("folder")
    if not isinstance(folder, str) or norm(folder) not in {norm(t) for t in temp_folders(ctx)}:
        return "not a known temp folder (edited plan?)"
    paths = p.get("paths")
    if not isinstance(paths, list) or not all(
            isinstance(x, str) and norm(os.path.dirname(os.path.abspath(x))) == norm(folder) for x in paths):
        return "a path is not directly inside the temp folder (edited plan?)"
    try:
        if link_kind(os.lstat(folder)):
            return "the temp folder is a link now"
    except OSError:
        return "the temp folder is gone"
    if not any(os.path.lexists(x) for x in paths):
        return "already gone"
    if (hit := core._keep_hit(ctx, it)):
        return hit
    return None


def x_temp(ctx: Ctx, it) -> tuple[int, str | None, list[str]]:
    days = int(it.params.get("min_age_days") or 0)
    freed, errs, notes = 0, [], []
    for x in it.params["paths"]:
        if not os.path.lexists(x):
            continue
        why, _ = _temp_entry_why(ctx, x, days)
        if why:
            notes.append(f"{ctx.short(x)}: {why}")
            continue
        f, err = remove_path(x, ctx)
        freed += f
        if err and not err.startswith(SKIPPED):
            errs.append(f"{ctx.short(x)}: {err}")
    return freed, ("; ".join(errs[:3]) if errs else None), notes + ctx.take_skips()


def d_temp(ctx: Ctx, it) -> list[str]:
    p = it.params
    ps = p.get("paths", [])
    lines = [(f"delete {len(ps)} entries in {ctx.short(p.get('folder', ''))} older than"
              f" {p.get('min_age_days')} days (checked again; files in use are skipped)")]
    lines += [f"delete {ctx.short(x)}" for x in ps[:10]]
    if len(ps) > 10:
        lines.append(f"... and {len(ps) - 10} more (--json lists all)")
    return lines


def v_ps(ctx: Ctx, it) -> str | None:
    if it.params.get("script") not in PS_ITEMS:
        return "PowerShell script is not on the allow-list (edited plan?)"
    if not powershell_exe():
        return "PowerShell not found"
    return core._keep_hit(ctx, it)


def x_ps(ctx: Ctx, it) -> tuple[int, str | None]:
    r = powershell(it.params["script"], timeout=LONG_TIMEOUT)
    if r.returncode != 0:
        return 0, f"exit {r.returncode}: {last_line(r.stderr or r.stdout)}"
    return it.size, None


def d_ps(ctx: Ctx, it) -> list[str]:
    return [f"run: powershell -NoProfile -EncodedCommand <{PS_SCRIPTS.get(it.params.get('script'), '?')}>"]


def has_optimize_vhd() -> bool:
    r = powershell("has-optimize-vhd", timeout=60)
    return r.returncode == 0 and r.stdout.strip().lower() == "yes"


def _diskpart_compact(ctx: Ctx, path: str) -> subprocess.CompletedProcess:
    script = ctx.state_dir / f"diskpart-{os.getpid()}.txt"
    write_private(script, f'select vdisk file="{path}"\r\nattach vdisk readonly\r\n'
                          "compact vdisk\r\ndetach vdisk\r\nexit\r\n")
    try:
        return run(["diskpart", "/s", str(script)], timeout=VERY_LONG)
    finally:
        try:
            os.unlink(script)
        except OSError:
            pass


def v_wsl(ctx: Ctx, it) -> str | None:
    p = it.params.get("path")
    if not isinstance(p, str) or not p.lower().endswith(".vhdx") or re.search(r'["\r\n]', p):
        return "bad virtual disk path in the plan"
    if not ctx.elevated:
        return NEEDS_ADMIN
    if not shutil.which("wsl"):
        return "wsl is not installed"
    if norm(p) not in {norm(d["path"]) for d in wsl_disks(ctx)}:
        return "no longer a known WSL or Docker Desktop disk"
    try:
        st = os.lstat(p)
    except OSError:
        return "disk is gone"
    if link_kind(st) or not stat.S_ISREG(st.st_mode):
        return "not a regular file"
    if not has_optimize_vhd() and not shutil.which("diskpart"):
        return "neither Optimize-VHD (Hyper-V module) nor diskpart is available"
    return core._keep_hit(ctx, it)


def x_wsl(ctx: Ctx, it) -> tuple[int, str | None]:
    p = it.params["path"]
    before = os.stat(p).st_size
    r = run(["wsl", "--shutdown"], timeout=300, env={"WSL_UTF8": "1"})
    if r.returncode != 0:
        return 0, f"wsl --shutdown failed: {last_line((r.stderr or r.stdout).replace(chr(0), ''))}"
    if has_optimize_vhd():
        r = powershell("optimize-vhd", env={"CLEANUP_VHD": p}, timeout=VERY_LONG)
        how = "Optimize-VHD"
    else:
        r = _diskpart_compact(ctx, p)
        how = "diskpart"
    if r.returncode != 0:
        return 0, f"{how} failed: {last_line(r.stderr or r.stdout)}"
    after = os.stat(p).st_size
    return max(0, before - after), None


def d_wsl(ctx: Ctx, it) -> list[str]:
    p = it.params.get("path", "")
    return ["run: wsl --shutdown  (stops every WSL distro and Docker Desktop)",
            (f"run: Mount-VHD -ReadOnly, Optimize-VHD -Mode Full, Dismount-VHD on {ctx.short(p)}"
             "  (elevated; diskpart compact vdisk when the Hyper-V module is missing)")]


KINDS = {k: v for k, v in core.KINDS.items()
         if k not in ("root-delete", "regrow-journald", "regrow-docker-gc")}
KINDS.update({
    "paths": (core.v_paths, x_paths, core.d_paths),
    "cmd": (v_cmd, x_cmd, d_cmd),
    "temp": (v_temp, x_temp, d_temp),
    "ps": (v_ps, x_ps, d_ps),
    "wsl-compact": (v_wsl, x_wsl, d_wsl),
})


# --------------------------------------------------------- wiring

OVERRIDES = {
    "run": run, "str_under": str_under, "Ctx": Ctx, "KeepList": KeepList,
    "path_refusal": path_refusal, "_refusal_for": _refusal_for, "inspect_tree": inspect_tree,
    "remove_path": remove_path, "free_bytes": free_bytes, "_item_fs": _item_fs,
    "filesystems": filesystems, "usage_walk": usage_walk, "build_report": build_report,
    "default_plan_path": default_plan_path, "write_private": write_private, "load_plan": load_plan,
    "find_repos": find_repos, "_cmd_path": cmd_path, "claude_versions": claude_versions,
    "CATEGORIES": CATEGORIES, "ORDER": ORDER, "SCANNERS": SCANNERS, "SCAN_FUNCS": SCAN_FUNCS,
    "KINDS": KINDS, "CMD_ALLOW": CMD_ALLOW, "cmd_allowed": cmd_allowed,
    "v_cmd": v_cmd, "x_cmd": x_cmd, "d_cmd": d_cmd, "x_paths": x_paths,
}


def _install() -> None:
    """Swap the Windows helpers into the private core copy. A missing name
    means cleanup_linux.py changed and this file needs the same change."""
    for name, value in OVERRIDES.items():
        if not hasattr(core, name):
            raise ImportError(f"cleanup_linux.py has no {name}; update cleanup_windows.py")
        setattr(core, name, value)


_install()


# --------------------------------------------------------- entry points

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="cleanup_windows.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    system_root = (os.environ.get("SystemDrive") or "C:") + "\\"

    def usage_opts(p):
        p.add_argument("--path", default=system_root, help=f"where the usage walk starts (default {system_root})")
        p.add_argument("--depth", type=int, default=3, help="folder depth in the report (default 3)")
        p.add_argument("--top", type=int, default=10, help="rows per report list (default 10)")
        p.add_argument("--json", action="store_true", help="full output as JSON")

    rp = sub.add_parser("report", help="disk usage report only")
    usage_opts(rp)
    rp.add_argument("--only", action="append", help=argparse.SUPPRESS)

    sp = sub.add_parser("scan", help="report plus candidates; writes a plan, deletes nothing")
    usage_opts(sp)
    sp.add_argument("--plan", help="where to write the plan (default %%LOCALAPPDATA%%\\claude-cleanup\\plan.json)")
    sp.add_argument("--root", action="append", help="folder to search for repos and archives (repeatable; default %%USERPROFILE%%)")
    sp.add_argument("--only", action="append", help=f"scanners to run, comma separated: {', '.join(SCANNERS)}")
    sp.add_argument("--offline", action="store_true", help="no git fetch, ls-remote or gh lookups")
    sp.add_argument("--ci", action="store_true", help="also check GitHub Actions artifacts and GHCR (network)")
    sp.add_argument("--ci-repo", action="append", help="limit CI checks to OWNER/NAME (repeatable)")
    sp.add_argument("--keep-file", help="keep list (default %%APPDATA%%\\claude-cleanup\\keep)")
    sp.add_argument("--allow-ignored", action="append", help="offer this stale repo id even with ignored files")
    sp.add_argument("--artifact-days", type=int, default=30)
    sp.add_argument("--download-days", type=int, default=30)
    sp.add_argument("--archive-days", type=int, default=30)
    sp.add_argument("--ai-log-days", type=int, default=30)
    sp.add_argument("--temp-days", type=int, default=7, help="temp and update files older than this (default 7)")
    sp.add_argument("--repo-days", type=int, default=90)
    sp.add_argument("--max-depth", type=int, default=5, help="repo search depth under each root (default 5)")
    sp.add_argument("--min-size", type=core.parse_size, default=MIB, help="skip cache and file items smaller than this (default 1M)")
    sp.add_argument("--limit", type=int, default=8, help="items shown per category (default 8)")
    sp.add_argument("--no-usage", action="store_true", help="skip the folder usage walk")

    ap_ = sub.add_parser("apply", help="act on plan items; a dry run unless --yes")
    ap_.add_argument("--plan", required=True)
    ap_.add_argument("--ids", action="append", help="item ids, comma separated (repeatable)")
    ap_.add_argument("--category", action="append", help="categories (not item-by-item ones), comma separated")
    ap_.add_argument("--yes", action="store_true", help="really remove; without it nothing changes")
    ap_.add_argument("--allow-ignored", action="append", help="confirm a stale repo id allowed at scan")
    ap_.add_argument("--keep-file", help="keep list (default %%APPDATA%%\\claude-cleanup\\keep)")
    ap_.add_argument("--log-file", help="removal log (default %%LOCALAPPDATA%%\\claude-cleanup\\removals.jsonl)")
    ap_.add_argument("--offline", action="store_true", help="skip network checks (items that need them are refused)")
    ap_.add_argument("--json", action="store_true")
    return ap


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not is_windows():
        print("cleanup_windows.py runs on Windows only. On Linux, use cleanup_linux.py.", file=sys.stderr)
        return 2
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    if args.cmd == "report":
        return core.cmd_report(args)
    if args.cmd == "scan":
        return core.cmd_scan(args)
    return core.cmd_apply(args)


if __name__ == "__main__":
    sys.exit(main())
