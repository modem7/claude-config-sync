#!/usr/bin/env python3
"""Disk and hygiene cleanup for a Linux machine (the cleanup skill).

  report   disk usage only
  scan     report plus cleanup candidates; writes a plan, deletes nothing
  apply    acts on plan items named by --ids or --category; a dry run
           unless --yes is given

Standard library only, Python 3.12+. Linux only.
Every deletion goes through remove_path(), which enforces the hard
refusals whatever the plan says. No shell is ever used.
"""

from __future__ import annotations

import argparse
import base64
import calendar
import heapq
import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path

PLAN_VERSION = 1
DAY = 86400.0
RECENT = 6 * 3600
TIMEOUT = 120
NET_TIMEOUT = 60
LONG_TIMEOUT = 900
SCRIPT = Path(__file__).resolve()
MIB = 1024 * 1024

# name: (item by item only, title). Listed in apply and display order.
CATEGORIES: dict[str, tuple[bool, str]] = {
    "docker-containers": (True, "Docker containers"),
    "docker": (False, "Docker images, build cache and networks"),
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
    "scratch": (True, "Old scratch files in temp folders"),
    "stale-repos": (True, "Stale local clones"),
    "ci": (True, "CI artifacts and GHCR versions (network)"),
    "packages": (True, "Unused packages and snap revisions"),
    "system": (False, "System logs and apt cache"),
    "regrowth": (True, "Regrowth limits (writes to /etc)"),
    "rebase": (False, "Branches to consider rebasing (report only)"),
}
ORDER = list(CATEGORIES)
SCANNERS = ("caches", "docker", "versions", "system", "git", "files", "ci")

ARTIFACT_NAMES = {
    "node_modules", ".venv", "venv", "target", "dist", "build", ".next",
    ".nuxt", ".svelte-kit", ".turbo", ".parcel-cache", ".gradle", "coverage",
    ".tox", ".nox", "__pycache__", ".pytest_cache", ".mypy_cache",
    ".ruff_cache", ".angular", ".expo", "bower_components", ".eggs", "htmlcov",
}
REGEN_GLOBS = ("*.pyc", "*.pyo", "*.egg-info", ".coverage", ".DS_Store",
               "Thumbs.db", ".cache")
# Secret-looking names are not flagged inside these (generated) folders.
GENERATED = ARTIFACT_NAMES | {"site-packages", "dist-packages", "_cacache",
                              "_npx", "registry"}
SECRET_RE = re.compile(
    r"^(\.env(\..+)?|\.envrc|id_(rsa|dsa|ecdsa|ed25519)(_sk)?|\.netrc"
    r"|\.git-credentials|\.pgpass|\.?credentials(\.(json|ya?ml|toml|ini))?"
    r"|.*\.(pem|key|p12|pfx|jks|keystore|kdbx|gpg)"
    r"|.*(recovery[-_ ]?(phrase|key|codes?)|seed[-_ ]?phrase|backup[-_ ]?codes?)"
    r".*\.(txt|md|pdf|csv|png|jpe?g|docx?))$", re.I)
ENV_EXAMPLE_RE = re.compile(r"^\.env\.(example|sample|template|dist|defaults)$",
                            re.I)
ARCHIVE_RE = re.compile(
    r"\.(zip|tar|tgz|tbz2?|txz|tar\.(gz|bz2|xz|zst)|7z|rar|deb|rpm|appimage"
    r"|iso|run|msi|exe|dmg|pkg|apk|whl)$", re.I)
ROTATED_RE = re.compile(
    r"(\.\d+(\.(gz|xz|bz2|zst))?|\.(gz|xz|bz2|zst)|\.old|-\d{8}(\.(gz|xz|bz2|zst))?)$")
SKIP_WALK = {"node_modules", "__pycache__", "proc", "sys"}
PSEUDO_FS = {
    "proc", "sysfs", "devtmpfs", "devpts", "cgroup", "cgroup2", "pstore",
    "bpf", "tracefs", "debugfs", "securityfs", "configfs", "fusectl",
    "mqueue", "hugetlbfs", "autofs", "binfmt_misc", "rpc_pipefs", "nsfs",
    "efivarfs", "ramfs", "squashfs", "overlay", "fuse.lxcfs", "fuse.portal",
    "fuse.gvfsd-fuse", "nfsd", "selinuxfs", "sunrpc", "fuse.snapfuse",
}
AI_LOG_DIRS = (".claude/debug", ".claude/shell-snapshots",
               ".cache/claude-cli-nodejs", ".codex/log",
               ".vscode-server/data/logs", ".cursor-server/data/logs")
KEEP_KINDS = ("path", "repo", "branch", "image", "container", "volume",
              "builder", "package", "id")


# ---------------------------------------------------------------- helpers

def run(argv, *, cwd=None, timeout=TIMEOUT, env=None) -> subprocess.CompletedProcess:
    """Run a command without a shell. Never raises for a missing tool."""
    argv = [str(a) for a in argv]
    full_env = None
    if env:
        full_env = os.environ.copy()
        full_env.update(env)
    try:
        return subprocess.run(
            argv, cwd=cwd, env=full_env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, errors="replace",
            timeout=timeout, start_new_session=True, check=False)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", "timed out")
    except OSError as exc:
        return subprocess.CompletedProcess(argv, 127, "", str(exc))


GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never",
           "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"}


def git(repo, *args, timeout=TIMEOUT) -> subprocess.CompletedProcess:
    return run(["git", "-C", str(repo), *args], timeout=timeout, env=GIT_ENV)


def git_out(repo, *args, timeout=TIMEOUT) -> str | None:
    r = git(repo, *args, timeout=timeout)
    return r.stdout if r.returncode == 0 else None


def last_line(text: str) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return lines[-1][:200] if lines else ""


def mkid(category: str, key: str) -> str:
    raw = category + "\0" + key
    return f"{category}-{hashlib.sha1(raw.encode()).hexdigest()[:8]}"


def fmt_size(n: int | float | None) -> str:
    if n is None:
        return "?"
    n = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TiB"


def fmt_age(days: float | None) -> str:
    if days is None:
        return "-"
    if days < 1:
        return f"{days * 24:.0f}h"
    if days < 730:
        return f"{days:.0f}d"
    return f"{days / 365:.1f}y"


def parse_size(text: str) -> int:
    """'356MB' (docker, powers of 1000), '430.8M' or '1.2GiB' (powers of 1024)."""
    m = re.match(r"^\s*([\d.]+)\s*([kKMGTP]?)(i?)([bB]?)\s*$", text or "")
    if not m:
        return 0
    num = float(m.group(1))
    prefix = m.group(2).upper()
    if not prefix:
        return int(num)
    exp = "KMGTP".index(prefix) + 1
    binary = bool(m.group(3)) or not m.group(4)
    return int(num * ((1024 if binary else 1000) ** exp))


def size_arg(text: str) -> str:
    if not re.fullmatch(r"\d+[KMGT]?", text):
        raise argparse.ArgumentTypeError("use a size like 500M or 20G")
    return text


def clean_url(url: str) -> str:
    """Strip credentials, query and fragment from a remote URL."""
    url = (url or "").strip()
    try:
        u = urllib.parse.urlsplit(url)
    except ValueError:
        return ""
    if u.scheme and u.netloc:
        host = u.hostname or ""
        if u.port:
            host += f":{u.port}"
        return urllib.parse.urlunsplit((u.scheme, host, u.path, "", ""))
    if "@" in url and ":" in url.split("@", 1)[1]:
        user, rest = url.split("@", 1)
        return f"{user.split(':', 1)[0]}@{rest}"
    return url


def github_slug(url: str) -> str | None:
    url = clean_url(url)
    m = re.match(r"^(?:https?://|ssh://)?(?:[^@/]+@)?github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?/?$", url)
    return f"{m.group(1)}/{m.group(2)}" if m else None


def within(child: Path, parent: Path) -> bool:
    return child == parent or parent in child.parents


def str_under(child: str, parent: str) -> bool:
    parent = parent.rstrip("/") or "/"
    return child == parent or child.startswith(parent if parent == "/" else parent + "/")


def secret_name(name: str) -> bool:
    return bool(SECRET_RE.match(name)) and not ENV_EXAMPLE_RE.match(name)


def free_bytes(path) -> int | None:
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    try:
        st = os.statvfs(p)
    except OSError:
        return None
    return st.f_bavail * st.f_frsize


def mount_of(path) -> str:
    p = Path(os.path.realpath(path))
    while not os.path.ismount(p) and p != p.parent:
        p = p.parent
    return str(p)


def read_text(path, limit=1 << 20) -> str:
    try:
        with open(path, "rb") as fh:
            return fh.read(limit).decode("utf-8", "replace")
    except OSError:
        return ""


def split_ids(values) -> list[str]:
    out: list[str] = []
    for v in values or []:
        out.extend(x.strip() for x in v.split(",") if x.strip())
    return out


# -------------------------------------------------------------- the model

@dataclass
class Item:
    id: str
    category: str
    mark: str  # safe, ask or keep
    title: str
    size: int = 0
    age_days: float | None = None
    reason: str = ""
    warnings: list[str] = field(default_factory=list)
    kind: str = "paths"
    params: dict = field(default_factory=dict)
    recover: str = ""


@dataclass
class TreeInfo:
    size: int = 0
    newest: float = 0.0
    files: int = 0
    refusal: str | None = None
    secrets: list[str] = field(default_factory=list)


@dataclass
class Proc:
    pid: int
    comm: str
    argv: list[str]
    cwd: str
    exe: str
    fds: list[str]


class Procs:
    """Running processes from /proc. Our own process is left out."""

    def __init__(self, root: str = "/proc"):
        self.items: list[Proc] = []
        me = os.getpid()
        try:
            names = os.listdir(root)
        except OSError:
            names = []
        for name in names:
            if not name.isdigit() or int(name) == me:
                continue
            base = f"{root}/{name}"
            comm = read_text(f"{base}/comm", 256).strip()
            try:
                with open(f"{base}/cmdline", "rb") as fh:
                    argv = [a.decode("utf-8", "replace")
                            for a in fh.read(65536).split(b"\0") if a]
            except OSError:
                continue
            fds = []
            try:
                for fd in os.listdir(f"{base}/fd"):
                    t = self._link(f"{base}/fd/{fd}")
                    if t.startswith("/"):
                        fds.append(t)
            except OSError:
                pass
            self.items.append(Proc(int(name), comm, argv,
                                   self._link(f"{base}/cwd"),
                                   self._link(f"{base}/exe"), fds))

    @staticmethod
    def _link(path: str) -> str:
        try:
            t = os.readlink(path)
        except OSError:
            return ""
        return t[:-10] if t.endswith(" (deleted)") else t

    def users(self, path) -> list[str]:
        real = os.path.realpath(path)
        out = []
        for p in self.items:
            how = ""
            if p.cwd and str_under(p.cwd, real):
                how = "working folder"
            elif p.exe and str_under(p.exe, real):
                how = "running from it"
            elif any(str_under(f, real) for f in p.fds):
                how = "open file"
            if how:
                out.append(f"{p.comm or '?'} (pid {p.pid}, {how})")
        return out

    def mentions(self, text: str) -> list[str]:
        return [f"{p.comm or '?'} (pid {p.pid})" for p in self.items
                if any(text in a for a in p.argv) or text in p.exe]

    def named(self, names) -> list[Proc]:
        names = set(names)
        return [p for p in self.items
                if p.comm in names or (p.argv and os.path.basename(p.argv[0]) in names)]


class KeepList:
    """Per-machine list of things never to offer or delete.

    One entry per line, '#' starts a comment. 'kind:pattern', where kind is
    path, repo, branch, image, container, volume, builder, package or id.
    A line with no known kind is a path. Patterns are shell globs; '~' is
    expanded for paths. A kept path also protects every folder above it.
    """

    def __init__(self, path: Path | None, entries: list[tuple[str, str]]):
        self.path = path
        self.entries = entries

    @classmethod
    def load(cls, path: Path | None) -> "KeepList":
        entries: list[tuple[str, str]] = []
        if path and path.is_file():
            for raw in read_text(path).splitlines():
                line = raw.split("#", 1)[0].strip() if not raw.lstrip().startswith("#") else ""
                if not line:
                    continue
                kind, _, rest = line.partition(":")
                if kind in KEEP_KINDS and rest:
                    entries.append((kind, rest.strip()))
                else:
                    entries.append(("path", line))
        out = []
        for kind, pat in entries:
            if kind == "path":
                pat = os.path.expanduser(pat)
                if not any(c in pat for c in "*?["):
                    pat = os.path.abspath(pat)
            out.append((kind, pat))
        return cls(path, out)

    def match(self, kind: str, value: str) -> str | None:
        for k, pat in self.entries:
            if k != kind:
                continue
            if kind == "path":
                if fnmatch.fnmatchcase(value, pat) or str_under(value, pat):
                    return f"path:{pat}"
                # A folder above a kept path is kept too.
                fixed = pat
                if any(c in pat for c in "*?["):
                    fixed = re.split(r"[*?\[]", pat, maxsplit=1)[0].rsplit("/", 1)[0]
                if fixed and str_under(fixed, value):
                    return f"path:{pat}"
            elif fnmatch.fnmatchcase(value, pat):
                return f"{kind}:{pat}"
        return None

    def match_item(self, item: Item) -> str | None:
        keys = [("id", item.id)]
        keys += [tuple(k) for k in item.params.get("keep_keys", [])]
        for p in item.params.get("paths", []):
            keys.append(("path", p))
            keys.append(("path", os.path.realpath(p)))
        for kind, value in keys:
            hit = self.match(kind, value)
            if hit:
                return hit
        return None


class Ctx:
    def __init__(self, args):
        self.args = args
        self.now = time.time()
        self.home = Path(os.path.abspath(os.environ.get("HOME") or str(Path.home())))
        self.homes = list(dict.fromkeys([self.home, Path(os.path.realpath(self.home))]))
        try:
            cwd = os.getcwd()
            self.cwds = list(dict.fromkeys([Path(os.path.abspath(cwd)),
                                            Path(os.path.realpath(cwd))]))
        except OSError:
            self.cwds = []
        self.uid = os.geteuid()
        self.is_root = self.uid == 0
        self.items: list[Item] = []
        self.notes: list[str] = []
        self.offline = bool(getattr(args, "offline", False))
        self.allow_ignored = set(split_ids(getattr(args, "allow_ignored", None)))
        keep_file = getattr(args, "keep_file", None)
        self.keep_path = Path(keep_file).expanduser() if keep_file else \
            self.xdg("XDG_CONFIG_HOME", ".config") / "claude-cleanup" / "keep"
        self.keep = KeepList.load(self.keep_path)
        self._procs: Procs | None = None
        self._sudo: bool | None = None
        self._docker: list[str] | None | bool = False
        self._pr_cache: dict = {}
        self._du_cache: dict = {}
        self.protected_dirs: list[Path] = []
        self.protected_files: list[Path] = []
        for h in self.homes:
            for rel in (".claude/projects", ".claude/remote", ".claude/security",
                        ".claude/plugins", ".claude/skills", ".claude/agents",
                        ".claude/hooks", ".claude/rules", ".claude/commands",
                        ".claude/memory", ".agents", ".ssh", ".gnupg", ".config",
                        ".aws", ".azure", ".kube", ".password-store", ".pki",
                        ".local/share/keyrings", ".local/state/claude-cleanup"):
                self.protected_dirs.append(h / rel)
            for rel in (".claude/settings.json", ".claude/settings.local.json",
                        ".claude/CLAUDE.md", ".claude/keybindings.json",
                        ".claude/.credentials.json", ".claude.json",
                        ".docker/config.json"):
                self.protected_files.append(h / rel)

    def xdg(self, var: str, default_rel: str) -> Path:
        v = os.environ.get(var)
        return Path(v) if v and os.path.isabs(v) else self.home / default_rel

    def default_log_path(self) -> Path:
        return self.xdg("XDG_STATE_HOME", ".local/state") / "claude-cleanup" / "removals.jsonl"

    def short(self, p) -> str:
        s = str(p)
        h = str(self.home)
        if s == h:
            return "~"
        if s.startswith(h + "/"):
            return "~" + s[len(h):]
        return s

    @property
    def procs(self) -> Procs:
        if self._procs is None:
            self._procs = Procs()
        return self._procs

    @property
    def sudo_ok(self) -> bool:
        if self._sudo is None:
            if self.is_root:
                self._sudo = True
            elif shutil.which("sudo"):
                self._sudo = run(["sudo", "-n", "true"], timeout=15).returncode == 0
            else:
                self._sudo = False
        return self._sudo

    def sudo(self, argv) -> list[str]:
        return list(argv) if self.is_root else ["sudo", "-n", *argv]

    @property
    def docker(self) -> list[str] | None:
        if self._docker is False:
            self._docker = None
            if shutil.which("docker"):
                fmt = ["info", "--format", "{{.ServerVersion}}"]
                if run(["docker", *fmt], timeout=30).returncode == 0:
                    self._docker = ["docker"]
                elif self.sudo_ok and run(self.sudo(["docker", *fmt]), timeout=30).returncode == 0:
                    self._docker = self.sudo(["docker"])
        return self._docker  # type: ignore[return-value]

    def virtualised(self) -> bool:
        if not shutil.which("systemd-detect-virt"):
            return False
        r = run(["systemd-detect-virt", "--vm"], timeout=15)
        return r.returncode == 0 and r.stdout.strip() not in ("", "none")

    def du(self, path) -> int:
        key = str(path)
        if key not in self._du_cache:
            self._du_cache[key] = inspect_tree(path).size if os.path.lexists(path) else 0
        return self._du_cache[key]

    def add(self, item: Item) -> None:
        if item.mark != "keep":
            hit = self.keep.match_item(item)
            if hit:
                item.mark = "keep"
                item.reason = f"in keep list ({hit}); {item.reason}"
        ids = {i.id for i in self.items}
        if item.id in ids:
            n = 2
            while f"{item.id}-{n}" in ids:
                n += 1
            item.id = f"{item.id}-{n}"
        self.items.append(item)


# ------------------------------------------------------- deletion layer

def path_refusal(path, ctx: Ctx) -> str | None:
    """Why this path must never be deleted, or None. Symlinks are judged
    as links (the link is removed, never its target)."""
    lex = Path(os.path.abspath(os.fspath(path)))
    try:
        st = lex.lstat()
    except FileNotFoundError:
        return "does not exist"
    except OSError as exc:
        return f"cannot stat: {exc.strerror}"
    is_link = stat.S_ISLNK(st.st_mode)
    is_dir = stat.S_ISDIR(st.st_mode)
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
    if p == Path("/"):
        return "refusing /"
    for h in ctx.homes:
        if p == h:
            return "refusing $HOME itself"
        if p in h.parents:
            return "refusing a folder that contains $HOME"
    for c in ctx.cwds:
        if within(c, p):
            return "refusing the current working folder or a folder above it"
    for d in ctx.protected_dirs:
        if within(p, d) or p in d.parents:
            return f"protected location: {ctx.short(d)}"
    for f in ctx.protected_files:
        if p == f or p in f.parents:
            return f"protected file: {ctx.short(f)}"
    for h in ctx.homes:
        if p.parent == h and p.name.startswith(".") and not is_dir:
            return "refusing a dotfile in $HOME"
    if secret_name(p.name):
        return f"refusing a secret-looking file: {p.name}"
    return None


def inspect_tree(path) -> TreeInfo:
    """Size, newest mtime and safety facts for a path, without following
    symlinks or crossing into another filesystem."""
    lex = Path(os.path.abspath(os.fspath(path)))
    try:
        st = lex.lstat()
    except OSError as exc:
        return TreeInfo(refusal=f"cannot stat: {exc.strerror}")
    info = TreeInfo(size=st.st_blocks * 512, newest=st.st_mtime, files=1)
    if not stat.S_ISDIR(st.st_mode):
        if not stat.S_ISLNK(st.st_mode) and secret_name(lex.name):
            info.secrets.append(lex.name)
        return info
    dev = st.st_dev
    seen: set[tuple[int, int]] = set()
    stack = [(lex, lex.name in GENERATED)]
    while stack:
        d, gen = stack.pop()
        try:
            it = os.scandir(d)
        except OSError as exc:
            info.refusal = f"cannot read {d}: {exc.strerror}"
            return info
        with it:
            for e in it:
                try:
                    s = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if s.st_dev != dev:
                    info.refusal = f"crosses a mount point at {e.path}"
                    return info
                info.newest = max(info.newest, s.st_mtime)
                if stat.S_ISDIR(s.st_mode):
                    info.size += s.st_blocks * 512
                    stack.append((Path(e.path), gen or e.name in GENERATED))
                    continue
                if s.st_nlink > 1:
                    key = (s.st_dev, s.st_ino)
                    if key in seen:
                        continue
                    seen.add(key)
                info.size += s.st_blocks * 512
                info.files += 1
                if not gen and not stat.S_ISLNK(s.st_mode) and secret_name(e.name) \
                        and len(info.secrets) < 20:
                    info.secrets.append(os.path.relpath(e.path, lex))
    return info


def remove_path(path, ctx: Ctx, *, allow_secrets: bool = False) -> tuple[int, str | None]:
    """The only place that deletes files. Returns (bytes freed, error)."""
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
    lex = Path(os.path.abspath(path))
    st = lex.lstat()
    errors: list[str] = []
    try:
        if stat.S_ISDIR(st.st_mode):
            shutil.rmtree(lex, onexc=lambda _f, p, e: errors.append(f"{p}: {e}"))
        else:
            lex.unlink()
    except OSError as exc:
        errors.append(str(exc))
    if errors:
        left = inspect_tree(lex).size if os.path.lexists(lex) else 0
        return max(0, info.size - left), "partly removed: " + errors[0][:200]
    return info.size, None


# ----------------------------------------------------- root-only helpers

def rotated_base(name: str) -> str | None:
    """'syslog.2.gz' -> 'syslog'. None when the name is not a rotated copy."""
    if not ROTATED_RE.search(name):
        return None
    base = ROTATED_RE.sub("", name)
    return base if base and base != name else None


def _allowed_kind(path: str, root: str) -> str | None:
    """'lists' or 'logs' when the path's place and name fit the allow-list.
    Purely lexical: the caller opens it without following symlinks."""
    p = Path(path)
    if not p.is_absolute() or os.path.normpath(path) != path:
        return None
    lists = Path(os.path.normpath(Path(root, "var/lib/apt/lists")))
    logs = Path(os.path.normpath(Path(root, "var/log")))
    if p.parent == lists and p.name not in ("lock", "partial"):
        return "lists"
    if within(p, logs) and p != logs and not within(p, logs / "journal") and rotated_base(p.name):
        return "logs"
    return None


def _open_dir_nofollow(path: Path) -> int:
    """Open a folder walking from / one component at a time, refusing any symlink."""
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:]:
            nfd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nfd
    except OSError:
        os.close(fd)
        raise
    return fd


def _check_at(dfd: int, name: str, kind: str, procs) -> tuple[str | None, int]:
    """Refusal (or None) and size for a file opened relative to its folder."""
    try:
        st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except OSError as exc:
        return f"cannot stat: {exc.strerror}", 0
    if not stat.S_ISREG(st.st_mode):
        return "not a regular file", 0
    if kind == "logs":
        base = rotated_base(name)
        try:
            os.stat(base, dir_fd=dfd, follow_symlinks=False)
        except OSError:
            return f"no live {base} next to it, so it may not be a rotated log", 0
    return None, st.st_blocks * 512


def root_delete_refusal(path: str, root: str = "/", procs=None) -> str | None:
    """Allow-list for the sudo helper: apt list files and rotated logs whose
    live log exists, never a symlink, never a file a process has open."""
    kind = _allowed_kind(path, root)
    if not kind:
        return "outside the allow-list (apt lists, rotated logs)"
    p = Path(path)
    try:
        dfd = _open_dir_nofollow(p.parent)
    except OSError as exc:
        return f"cannot open its folder without following links: {exc.strerror}"
    try:
        why, _size = _check_at(dfd, p.name, kind, procs)
    finally:
        os.close(dfd)
    if why:
        return why
    if procs is not None and procs.users(path):
        return "open by a running process"
    return None


def root_delete(paths: list[str], root: str = "/", procs=None) -> dict:
    if procs is None and root == "/":
        procs = Procs()
    freed, errors = 0, []
    for path in paths:
        kind = _allowed_kind(path, root)
        if not kind:
            errors.append(f"{path}: outside the allow-list")
            continue
        p = Path(path)
        try:
            dfd = _open_dir_nofollow(p.parent)
        except OSError as exc:
            errors.append(f"{path}: cannot open its folder without following links: {exc.strerror}")
            continue
        try:
            why, size = _check_at(dfd, p.name, kind, procs)
            if not why and procs is not None and procs.users(path):
                why = "open by a running process"
            if why:
                errors.append(f"{path}: {why}")
                continue
            os.unlink(p.name, dir_fd=dfd)
            freed += size
        except OSError as exc:
            errors.append(f"{path}: {exc.strerror}")
        finally:
            os.close(dfd)
    return {"freed": freed, "errors": errors}


def journald_setting(root: str = "/") -> str | None:
    files = [Path(root, "etc/systemd/journald.conf")]
    for d in ("etc/systemd/journald.conf.d", "run/systemd/journald.conf.d",
              "usr/lib/systemd/journald.conf.d"):
        files += sorted(Path(root, d).glob("*.conf"))
    value = None
    for f in files:
        for line in read_text(f).splitlines():
            m = re.match(r"^\s*SystemMaxUse\s*=\s*(\S+)", line)
            if m:
                value = m.group(1)
    return value


JOURNALD_DROPIN = "etc/systemd/journald.conf.d/60-claude-cleanup.conf"


def root_write_journald(size: str, root: str = "/") -> tuple[bool, str]:
    if not re.fullmatch(r"\d+[KMGT]?", size):
        return False, "bad size"
    current = journald_setting(root)
    if current:
        return False, f"SystemMaxUse is already set ({current}); not changed"
    target = Path(root, JOURNALD_DROPIN)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    try:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    except FileExistsError:
        return False, f"{target} already exists; not changed"
    with os.fdopen(fd, "w") as fh:
        fh.write("# Added by the cleanup skill: cap the systemd journal.\n"
                 f"[Journal]\nSystemMaxUse={size}\n")
    return True, f"wrote {target}"


def docker_gc_setting(root: str = "/") -> tuple[bool, str | None, str | None]:
    """(daemon.json exists, current builder gc setting or None, error)."""
    path = Path(root, "etc/docker/daemon.json")
    if not path.exists():
        return False, None, None
    try:
        data = json.loads(read_text(path) or "{}")
    except ValueError:
        return True, None, "daemon.json is not valid JSON"
    if not isinstance(data, dict):
        return True, None, "daemon.json is not a JSON object"
    builder = data.get("builder")
    if builder is not None:
        return True, json.dumps(builder, sort_keys=True)[:120], None
    return True, None, None


def root_write_docker_gc(size: str, root: str = "/") -> tuple[bool, str]:
    if not re.fullmatch(r"\d+[KMGT]?", size):
        return False, "bad size"
    exists, current, err = docker_gc_setting(root)
    if err:
        return False, err + "; not changed"
    if current:
        return False, f"builder settings already present ({current}); not changed"
    path = Path(root, "etc/docker/daemon.json")
    data = {}
    mode = 0o644
    if exists:
        data = json.loads(read_text(path) or "{}")
        mode = stat.S_IMODE(os.stat(path).st_mode)
        backup = path.with_name(f"daemon.json.claude-cleanup-{int(time.time())}.bak")
        shutil.copy2(path, backup)
    data["builder"] = {"gc": {"enabled": True, "defaultKeepStorage": size + "B"}}
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    tmp = path.with_name(".daemon.json.claude-cleanup.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)
    return True, f"updated {path}" + (" (backup kept next to it)" if exists else "")


# ------------------------------------------------------------- git logic

def find_repos(ctx: Ctx, roots: list[Path], max_depth: int) -> list[Path]:
    out: dict[str, Path] = {}
    for root in roots:
        root = Path(os.path.abspath(root))
        try:
            dev = root.lstat().st_dev
        except OSError:
            continue
        stack = [(root, 0)]
        while stack:
            d, depth = stack.pop()
            dotgit = d / ".git"
            try:
                gst = dotgit.lstat()
                if stat.S_ISDIR(gst.st_mode):
                    out.setdefault(os.path.realpath(d), d)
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
                if e.name.startswith(".") or e.name in SKIP_WALK:
                    continue
                try:
                    if not e.is_dir(follow_symlinks=False):
                        continue
                    if e.stat(follow_symlinks=False).st_dev != dev:
                        continue
                except OSError:
                    continue
                p = Path(e.path)
                if any(within(p, x) for x in ctx.protected_dirs):
                    continue
                stack.append((p, depth + 1))
    return sorted(out.values())


def repo_activity(repo: Path) -> float:
    """Newest of: branch commits, HEAD/index/reflog writes (checkouts) and
    tracked file changes. Read before any fetch."""
    times = [0.0]
    out = git_out(repo, "for-each-ref", "refs/heads", "--format=%(committerdate:unix)")
    for line in (out or "").split():
        if line.isdigit():
            times.append(float(line))
    gd = repo / ".git"
    cands = [gd / "HEAD", gd / "index", gd / "logs" / "HEAD", gd / "ORIG_HEAD"]
    wt_dir = gd / "worktrees"
    if wt_dir.is_dir():
        for w in wt_dir.iterdir():
            cands += [w / "HEAD", w / "index", w / "logs" / "HEAD"]
    for c in cands:
        try:
            times.append(c.stat().st_mtime)
        except OSError:
            pass
    files = git_out(repo, "ls-files", "-z")
    for rel in (files or "").split("\0")[:100000]:
        if rel:
            try:
                times.append(os.lstat(repo / rel).st_mtime)
            except OSError:
                pass
    return max(times)


def origin_url(repo: Path) -> str:
    return (git_out(repo, "config", "--get", "remote.origin.url") or "").strip()


def repo_default(repo: Path) -> tuple[str | None, str | None]:
    """(ref to compare against, short default branch name)."""
    out = git_out(repo, "symbolic-ref", "-q", "refs/remotes/origin/HEAD")
    if out and out.strip():
        ref = out.strip()
        return ref, ref.rsplit("/", 1)[-1] if ref.count("/") >= 3 else ref
    for name in ("main", "master", "trunk", "develop"):
        if git(repo, "show-ref", "-q", "--verify", f"refs/remotes/origin/{name}").returncode == 0:
            return f"refs/remotes/origin/{name}", name
    for name in ("main", "master", "trunk", "develop"):
        if git(repo, "show-ref", "-q", "--verify", f"refs/heads/{name}").returncode == 0:
            return f"refs/heads/{name}", name
    return None, None


def repo_dirty(path: Path) -> list[str]:
    out = git_out(path, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if out is None:
        return ["git status failed"]
    return [x for x in out.split("\0") if x]


def stash_count(repo: Path) -> int:
    out = git_out(repo, "stash", "list")
    return len([x for x in (out or "").splitlines() if x.strip()])


def list_branches(repo: Path) -> list[dict]:
    fmt = "%(refname:short)%00%(objectname)%00%(upstream:short)%00%(upstream:track)%00%(committerdate:unix)%00%(worktreepath)"
    out = git_out(repo, "for-each-ref", "refs/heads", f"--format={fmt}")
    res = []
    for line in (out or "").splitlines():
        parts = line.split("\0")
        if len(parts) < 6:
            continue
        res.append({"name": parts[0], "sha": parts[1], "upstream": parts[2],
                    "track": parts[3], "date": float(parts[4] or 0),
                    "worktree": parts[5]})
    return res


def list_worktrees(repo: Path) -> list[dict]:
    out = git_out(repo, "worktree", "list", "--porcelain")
    res: list[dict] = []
    cur: dict = {}
    for line in (out or "").splitlines() + [""]:
        if not line:
            if cur:
                res.append(cur)
            cur = {}
            continue
        key, _, val = line.partition(" ")
        if key == "worktree":
            cur = {"path": val}
        elif key == "HEAD":
            cur["sha"] = val
        elif key == "branch":
            cur["branch"] = val.removeprefix("refs/heads/")
        elif key in ("prunable", "locked", "detached", "bare"):
            cur[key] = val or True
    return res


def is_ancestor(repo: Path, a: str, b: str) -> bool:
    return git(repo, "merge-base", "--is-ancestor", a, b).returncode == 0


def not_on_remote(repo: Path, sha: str) -> int:
    out = git_out(repo, "rev-list", "--count", sha, "--not", "--remotes")
    return int(out.strip()) if out and out.strip().isdigit() else 1 << 30


def _safe(fn, *a):
    try:
        return fn(*a)
    except Exception:
        return None


def fetch_prune(repo: Path) -> bool:
    if not origin_url(repo):
        return False
    return git(repo, "fetch", "--prune", "--quiet", "origin",
               timeout=NET_TIMEOUT).returncode == 0


def pr_heads(ctx: Ctx, repo: Path, branch: str) -> list[tuple[int, str]] | None:
    """Merged PRs whose head was this branch, or None when unknown."""
    if ctx.offline or not shutil.which("gh") or not github_slug(origin_url(repo)):
        return None
    key = (str(repo), branch)
    if key not in ctx._pr_cache:
        r = run(["gh", "pr", "list", "--head", branch, "--state", "merged",
                 "--json", "number,headRefOid", "--limit", "30"],
                cwd=repo, timeout=NET_TIMEOUT)
        val = None
        if r.returncode == 0:
            try:
                val = [(int(x["number"]), str(x["headRefOid"]))
                       for x in json.loads(r.stdout or "[]")]
            except (ValueError, KeyError, TypeError):
                val = None
        ctx._pr_cache[key] = val
    return ctx._pr_cache[key]


def recently_changed(path: Path, now: float) -> bool:
    try:
        st = path.stat()
    except OSError:
        return False
    return now - st.st_mtime < RECENT


def classify_branch(ctx: Ctx, repo: Path, default_ref: str | None,
                    b: dict, fetch_ok: bool | None = None) -> tuple[str, str, list[str]] | None:
    """Merged branches only. Anything that cannot be proven pushed is keep."""
    sha = b["sha"]
    warns: list[str] = []
    if recently_changed(repo / ".git" / "logs" / "refs" / "heads" / b["name"], ctx.now):
        warns.append("created or moved in the last few hours (another session?)")
    if default_ref and is_ancestor(repo, sha, default_ref):
        return ("ask" if warns else "safe"), "merged into the default branch", warns
    if fetch_ok is False:
        if b["track"] == "[gone]" or pr_heads(ctx, repo, b["name"]):
            return "keep", "fetch failed: cannot verify that its work is pushed", []
        return None
    prs = pr_heads(ctx, repo, b["name"])
    if prs:
        hit = [n for n, oid in prs if oid == sha]
        if hit:
            return ("ask" if warns else "safe"), f"squash-merged: tip matches merged PR #{hit[0]}", warns
        return "keep", f"merged PR #{prs[0][0]} has a different tip: unpushed work", []
    if b["track"] == "[gone]":
        n = not_on_remote(repo, sha)
        if n == 0:
            return ("ask" if warns else "safe"), "upstream gone; all commits are on a remote", warns
        if prs is None:
            return "keep", (f"upstream gone; {n} commit(s) on no remote and merged PRs could not"
                            " be checked (needs gh and the network)"), []
        return "keep", f"upstream gone but {n} commit(s) are on no remote and no merged PR matches", []
    return None


BOT_BRANCH_RE = re.compile(r"^(renovate|dependabot|snyk|greenkeeper|pre-commit-ci|github-actions)[/-]")


def gh_login(ctx: Ctx) -> str | None:
    if ctx.offline or not shutil.which("gh"):
        return None
    if "login" not in ctx._pr_cache:
        r = run(["gh", "api", "user", "--jq", ".login"], timeout=NET_TIMEOUT)
        ctx._pr_cache["login"] = r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None
    return ctx._pr_cache["login"]


def repo_owner_check(ctx: Ctx, repo: Path) -> str:
    """'mine', 'other' or 'unknown' for the origin repo against the gh login."""
    slug = github_slug(origin_url(repo))
    login = gh_login(ctx)
    if not slug or not login:
        return "unknown"
    return "mine" if slug.split("/")[0].lower() == login.lower() else "other"


def classify_remote_branch(ctx: Ctx, repo: Path, default_ref: str, name: str, sha: str,
                           date: float, min_days: int, gh_calls: list[int] | None = None
                           ) -> tuple[str, str, list[str]] | None:
    """None when not merged. Keep unless it is provably merged, old enough
    or matched to a merged PR, not a bot branch, and in a repo you own."""
    ancestor = is_ancestor(repo, sha, default_ref)
    hit: list[int] = []
    if gh_calls is None or gh_calls[0] < 30:
        if gh_calls is not None:
            gh_calls[0] += 1
        hit = [n for n, oid in (pr_heads(ctx, repo, name) or []) if oid == sha]
    if not ancestor and not hit:
        return None
    how = f"squash-merged: tip matches merged PR #{hit[0]}" if hit else "merged into the default branch"
    owner = repo_owner_check(ctx, repo)
    if owner != "mine":
        return "keep", ("cannot check that you own this repo (needs gh and the network)"
                        if owner == "unknown" else "repo not owned by your gh login"), []
    if BOT_BRANCH_RE.match(name):
        return "keep", f"bot branch; its bot manages it ({how})", []
    age = (ctx.now - date) / DAY
    if not hit and age < min_days:
        return "keep", (f"merged by ancestry only and {age:.0f} days old: may be a new branch"
                        " with no commits of its own yet"), []
    warns = ["committed in the last day"] if age < 1 else []
    return "ask", how, warns


def classify_worktree(ctx: Ctx, repo: Path, default_ref: str | None,
                      wt: dict) -> tuple[str, str, list[str]]:
    path = Path(wt["path"])
    if wt.get("locked"):
        return "keep", "locked worktree", []
    for c in ctx.cwds:
        if within(c, path):
            return "keep", "the current working folder is inside it", []
    dirty = repo_dirty(path)
    if dirty:
        return "keep", f"{len(dirty)} uncommitted or untracked file(s)", []
    info = inspect_tree(path)
    if info.refusal:
        return "keep", info.refusal, []
    other = [e for e in ignored_entries(path) if not regenerable(e)]
    if other:
        return "keep", "ignored files a removal would lose: " + ", ".join(other[:5]), []
    if info.secrets:
        return "keep", "secret-looking files: " + ", ".join(info.secrets[:3]), []
    sha = wt.get("sha", "")
    merged = bool(default_ref) and is_ancestor(repo, sha, default_ref)
    how = "merged into the default branch"
    if not merged and wt.get("branch"):
        prs = pr_heads(ctx, repo, wt["branch"]) or []
        hit = [n for n, oid in prs if oid == sha]
        if hit:
            merged, how = True, f"squash-merged (PR #{hit[0]})"
    if not merged:
        return "keep", "not merged", []
    warns = []
    if "/.claude/worktrees/" in str(path).replace(os.sep, "/") + "/":
        warns.append("belongs to an AI app session (.claude/worktrees); it may still be open")
    gitfile = path / ".git"
    if recently_changed(gitfile, ctx.now) or recently_changed(path, ctx.now):
        warns.append("created or changed in the last few hours (another session?)")
    users = ctx.procs.users(path)
    if users:
        warns.append("in use by " + ", ".join(users[:3]))
    return ("ask" if warns else "safe"), f"clean; {how}", warns


def ignored_entries(repo: Path) -> list[str]:
    out = git_out(repo, "ls-files", "-z", "--others", "--ignored",
                  "--exclude-standard", "--directory")
    return [x for x in (out or "").split("\0") if x]


def regenerable(entry: str) -> bool:
    name = entry.rstrip("/").rsplit("/", 1)[-1]
    return name in ARTIFACT_NAMES or any(fnmatch.fnmatch(name, g) for g in REGEN_GLOBS)


def stale_repo_check(ctx: Ctx, path: Path, days: int, *, fetched: bool | None,
                     activity: float | None = None) -> tuple[list[str], list[str], dict]:
    """(hard failures, override-able failures about ignored or secret files, facts)."""
    fails: list[str] = []
    soft: list[str] = []
    act = repo_activity(path) if activity is None else activity
    facts: dict = {"activity": act, "url": clean_url(origin_url(path)),
                   "head": (git_out(path, "rev-parse", "HEAD") or "").strip()}
    age = (ctx.now - act) / DAY
    if age < days:
        fails.append(f"active {age:.0f} days ago")
    if not facts["url"]:
        fails.append("no origin remote")
    elif fetched is None:
        fails.append("remote not verified (offline)")
    elif not fetched:
        fails.append("fetch failed: the remote may be gone or unreachable")
    dirty = repo_dirty(path)
    if dirty:
        fails.append(f"{len(dirty)} uncommitted or untracked file(s)")
    n = stash_count(path)
    if n:
        fails.append(f"{n} stash(es)")
    if fetched:
        verified: list[str] = []  # squash-merged tips proven by a merged PR
        for b in list_branches(path):
            k = not_on_remote(path, b["sha"])
            if k:
                prs = pr_heads(ctx, path, b["name"]) or []
                if any(oid == b["sha"] for _, oid in prs):
                    verified.append(b["sha"])
                else:
                    fails.append(f"branch {b['name']}: {k} unpushed commit(s)")
        # Anything else: detached HEAD, tags, other remotes' refs, notes.
        out = git_out(path, "rev-list", "--count", "--all", "HEAD", "--not",
                      "--remotes=origin", *verified)
        n_all = int(out.strip()) if out and out.strip().isdigit() else -1
        if n_all != 0:
            fails.append("commits not on origin (detached HEAD, tags or other remotes)"
                         if n_all > 0 else "cannot count commits missing from origin")
        tag_fail = local_tags_missing(path)
        if tag_fail:
            fails.append(tag_fail)
    linked = [w for w in list_worktrees(path)[1:] if not w.get("prunable")]
    if linked:
        fails.append(f"{len(linked)} linked worktree(s)")
    if (path / ".gitmodules").exists():
        fails.append("has submodules (not checked)")
    users = ctx.procs.users(path)
    if users:
        fails.append("in use by " + ", ".join(users[:2]))
    other = [e for e in ignored_entries(path) if not regenerable(e)]
    facts["ignored"] = other
    if other:
        soft.append("ignored files a clone will not bring back: "
                    + ", ".join(other[:5]) + (f" (+{len(other) - 5})" if len(other) > 5 else ""))
    return fails, soft, facts


def local_tags_missing(repo: Path) -> str | None:
    """A local tag that origin lacks, or that differs there, is lost on delete."""
    local = git_out(repo, "for-each-ref", "refs/tags", "--format=%(refname) %(objectname)")
    if local is None:
        return "cannot list tags"
    pairs = dict(ln.split(" ", 1) for ln in local.splitlines() if " " in ln)
    if not pairs:
        return None
    r = git(repo, "ls-remote", "--tags", "origin", timeout=NET_TIMEOUT)
    if r.returncode != 0:
        return "cannot list origin's tags"
    remote = {}
    for ln in r.stdout.splitlines():
        parts = ln.split()
        if len(parts) == 2 and not parts[1].endswith("^{}"):
            remote[parts[1]] = parts[0]
    missing = sorted(ref.removeprefix("refs/tags/") for ref, sha in pairs.items() if remote.get(ref) != sha)
    if missing:
        return "local tags not on origin: " + ", ".join(missing[:5])
    return None


def artifact_check(ctx: Ctx, repo: Path, art: Path, days: int) -> str | None:
    if not art.exists():
        return "already gone"
    age = (ctx.now - repo_activity(repo)) / DAY
    if age < days:
        return f"project active {age:.0f} days ago"
    if repo_dirty(repo):
        return "the repo has uncommitted or untracked work"
    rel = os.path.relpath(art, repo).replace(os.sep, "/")
    if git(repo, "check-ignore", "-q", "--", rel).returncode != 0:
        return "not ignored by git"
    if (git_out(repo, "ls-files", "--", rel) or "").strip():
        return "contains tracked files"
    return None


# ------------------------------------------------------------- scanners

def scan_git(ctx: Ctx) -> None:
    a = ctx.args
    roots = [Path(r).expanduser() for r in (a.root or [str(ctx.home)])]
    repos = find_repos(ctx, roots, a.max_depth)
    if not repos:
        ctx.notes.append("git: no repositories found under the roots")
        return
    acts = {r: repo_activity(r) for r in repos}
    fetched: dict[Path, bool | None] = {r: None for r in repos}
    if not ctx.offline:
        with ThreadPoolExecutor(max_workers=8) as pool:
            for r, ok in zip(repos, pool.map(fetch_prune, repos), strict=True):
                fetched[r] = ok if origin_url(r) else False
    ctx.notes.append(f"git: {len(repos)} repositories checked"
                     + (" (offline: no fetch, no PR lookups)" if ctx.offline else ""))
    for repo in repos:
        try:
            _scan_repo(ctx, repo, acts[repo], fetched[repo])
        except Exception as exc:  # keep going with the next repo
            ctx.notes.append(f"git: {ctx.short(repo)} failed: {exc}")


def _scan_repo(ctx: Ctx, repo: Path, act: float, fetched: bool | None) -> None:
    a = ctx.args
    default_ref, default_name = repo_default(repo)
    url = origin_url(repo)
    slug = github_slug(url)
    rkeys = [["repo", repo.name], ["repo", str(repo)]] + ([["repo", slug]] if slug else [])
    age = (ctx.now - act) / DAY
    if fetched is False and url:
        ctx.notes.append(f"git: fetch failed for {ctx.short(repo)}; its branches are judged on old data")

    # Worktrees
    wts = list_worktrees(repo)
    prunable = [w for w in wts[1:] if w.get("prunable")]
    if prunable:
        ctx.add(Item(mkid("git-worktrees", f"prune:{repo}"), "git-worktrees", "safe",
                     f"{ctx.short(repo)}: prune {len(prunable)} missing worktree record(s)",
                     reason="worktree folders already gone", kind="git-worktree-prune",
                     params={"repo": str(repo), "keep_keys": rkeys}))
    for wt in wts[1:]:
        if wt.get("prunable") or wt.get("bare"):
            continue
        mark, reason, warns = classify_worktree(ctx, repo, default_ref, wt)
        wpath = Path(wt["path"])
        ctx.add(Item(mkid("git-worktrees", f"{repo}:{wpath}"), "git-worktrees", mark,
                     f"worktree {ctx.short(wpath)}", size=ctx.du(wpath) if mark != "keep" else 0,
                     reason=reason, warnings=warns, kind="git-worktree",
                     params={"repo": str(repo), "path": str(wpath), "sha": wt.get("sha", ""),
                             "keep_keys": rkeys + [["path", str(wpath)]]},
                     recover=f"git worktree add {ctx.short(wpath)} {wt.get('branch') or wt.get('sha', '')[:12]}"))

    # Local branches
    for b in list_branches(repo):
        if b["name"] == default_name or b["worktree"]:
            continue
        res = classify_branch(ctx, repo, default_ref, b, fetched)
        bkeys = rkeys + [["branch", b["name"]], ["branch", f"{repo.name}:{b['name']}"]]
        if res is None:
            if default_ref and (ctx.now - b["date"]) < 90 * DAY:
                out = git_out(repo, "rev-list", "--left-right", "--count", f"{default_ref}...{b['sha']}")
                if out and len(out.split()) == 2:
                    behind, ahead = (int(x) for x in out.split())
                    if behind and ahead:
                        ctx.add(Item(mkid("rebase", f"{repo}:{b['name']}"), "rebase", "keep",
                                     f"{repo.name}: {b['name']}",
                                     reason=f"{ahead} ahead, {behind} behind {default_name}: consider rebasing",
                                     kind="none", params={"repo": str(repo)}))
            continue
        mark, reason, warns = res
        ctx.add(Item(mkid("git-branches", f"{repo}:{b['name']}"), "git-branches", mark,
                     f"{repo.name}: {b['name']}", age_days=(ctx.now - b["date"]) / DAY,
                     reason=reason, warnings=warns, kind="git-branch",
                     params={"repo": str(repo), "branch": b["name"], "sha": b["sha"],
                             "keep_keys": bkeys},
                     recover=f"git -C {ctx.short(repo)} branch {b['name']} {b['sha']}"))

    # Remote branches (merged only, needs a fresh fetch, repos you own)
    if fetched and default_ref and default_ref.startswith("refs/remotes/origin/"):
        out = git_out(repo, "for-each-ref", "refs/remotes/origin",
                      "--format=%(refname)%00%(objectname)%00%(committerdate:unix)")
        owner = repo_owner_check(ctx, repo)
        if owner == "other":
            out = None
            ctx.notes.append(f"git: {repo.name}: remote branches not offered (repo not owned by your gh login)")
        gh_calls = [0]
        for line in (out or "").splitlines():
            ref, sha, date = (line.split("\0") + ["", "", "0"])[:3]
            name = ref.removeprefix("refs/remotes/origin/")
            if name in ("HEAD", default_name) or ref == default_ref:
                continue
            res = classify_remote_branch(ctx, repo, default_ref, name, sha, float(date or 0),
                                         a.artifact_days, gh_calls)
            if res is None:
                continue
            mark, how, warns = res
            ctx.add(Item(mkid("remote-branches", f"{repo}:{name}"), "remote-branches", mark,
                         f"{repo.name}: origin/{name}", age_days=(ctx.now - float(date or 0)) / DAY,
                         reason=how, warnings=warns, kind="git-remote-branch",
                         params={"repo": str(repo), "branch": name, "sha": sha,
                                 "min_days": a.artifact_days,
                                 "keep_keys": rkeys + [["branch", name], ["branch", f"{repo.name}:{name}"]]},
                         recover=f"git -C {ctx.short(repo)} push origin {sha}:refs/heads/{name}"))

    # Stale clone
    if age >= a.repo_days:
        rid = mkid("stale-repos", str(repo))
        fails, soft, facts = stale_repo_check(ctx, repo, a.repo_days, fetched=fetched, activity=act)
        info = inspect_tree(repo)
        if info.refusal:
            fails.append(info.refusal)
        if info.secrets:
            soft.append("secret-looking files: " + ", ".join(info.secrets[:3]))
        allow = rid in ctx.allow_ignored
        if fails:
            mark, reason = "keep", "; ".join(fails[:3])
        elif soft and not allow:
            mark, reason = "keep", "; ".join(soft) + f" (rescan with --allow-ignored {rid} to offer it)"
        else:
            mark, reason = "ask", f"untouched {age:.0f} days; clean, pushed, remote exists"
        ctx.add(Item(rid, "stale-repos", mark, ctx.short(repo), size=info.size, age_days=age,
                     reason=reason, warnings=soft if (allow and soft) else [],
                     kind="paths",
                     params={"paths": [str(repo)], "check": "stale-repo", "repo_days": a.repo_days,
                             "head": facts["head"], "allow_ignored": bool(allow and soft),
                             "keep_keys": rkeys},
                     recover=f"git clone {facts['url']}" if facts["url"] else ""))

    # Build artifacts in stale projects
    if age >= a.artifact_days and not repo_dirty(repo):
        for entry in ignored_entries(repo):
            if not entry.endswith("/"):
                continue
            name = entry.rstrip("/").rsplit("/", 1)[-1]
            if name not in ARTIFACT_NAMES:
                continue
            art = repo / entry.rstrip("/")
            if (git_out(repo, "ls-files", "--", entry.rstrip("/")) or "").strip():
                continue
            info = inspect_tree(art)
            if info.size < a.min_size and name not in ("node_modules", ".venv", "target"):
                continue
            warns = ["in use by " + ", ".join(u[:2])] if (u := ctx.procs.users(art)) else []
            mark = "keep" if info.refusal else "ask"
            ctx.add(Item(mkid("artifacts", str(art)), "artifacts", mark, ctx.short(art),
                         size=info.size, age_days=age,
                         reason=info.refusal or f"git-ignored build output; project idle {age:.0f} days",
                         warnings=warns, kind="paths",
                         params={"paths": [str(art)], "check": "artifact", "repo": str(repo),
                                 "artifact_days": a.artifact_days, "keep_keys": rkeys},
                         recover="rebuild or reinstall in the project"))


def _cache_cmd(ctx: Ctx, key: str, title: str, argv: list[str], path, mark: str,
               reason: str, recover: str = "comes back on next use", min_check=True,
               measure=True) -> None:
    size = ctx.du(path) if (path and measure) else 0
    if min_check and size < ctx.args.min_size:
        return
    params: dict = {"argv": argv, "fs": str(path or ctx.home)}
    if path:
        params["keep_keys"] = [["path", os.path.abspath(path)], ["path", os.path.realpath(path)]]
    ctx.add(Item(mkid("pkg-cache", key), "pkg-cache", mark, title, size=size, reason=reason,
                 kind="cmd", params=params, recover=recover))


def _cmd_path(argv: list[str]) -> Path | None:
    r = run(argv, timeout=30)
    line = r.stdout.strip().splitlines()[-1] if r.returncode == 0 and r.stdout.strip() else ""
    return Path(line) if line.startswith("/") else None


def cache_base_refusal(ctx: Ctx, p: Path) -> str | None:
    """A cache folder must sit inside $HOME and be neither $HOME nor above it."""
    for cand in dict.fromkeys([Path(os.path.abspath(p)), Path(os.path.realpath(p))]):
        for h in ctx.homes:
            if within(h, cand):
                return "is $HOME or contains it"
        if not any(within(cand, h) for h in ctx.homes):
            return "lies outside $HOME"
    return None


def scan_caches(ctx: Ctx) -> None:
    home = ctx.home
    cache = ctx.xdg("XDG_CACHE_HOME", ".cache")
    if (why := cache_base_refusal(ctx, cache)):
        ctx.notes.append(f"caches: cache folder {ctx.short(cache)} {why}; its contents are not offered")
        cache = None
    known: set[str] = set()
    if shutil.which("npm"):
        base = _cmd_path(["npm", "config", "get", "cache"]) or home / ".npm"
        _cache_cmd(ctx, "npm", "npm cache", ["npm", "cache", "clean", "--force"],
                   base / "_cacache", "safe", "download cache")
    if shutil.which("pnpm"):
        p = _cmd_path(["pnpm", "store", "path"])
        if p:
            _cache_cmd(ctx, "pnpm", "pnpm store (unreferenced packages)",
                       ["pnpm", "store", "prune"], p, "safe", "removes packages no project uses")
    if shutil.which("yarn"):
        p = _cmd_path(["yarn", "cache", "dir"])
        if p:
            known.add(str(p))
            _cache_cmd(ctx, "yarn", "yarn cache", ["yarn", "cache", "clean"], p, "safe", "download cache")
    pip = shutil.which("pip3") or shutil.which("pip")
    if pip:
        p = _cmd_path([os.path.basename(pip), "cache", "dir"])
        if p:
            known.add(str(p))
            _cache_cmd(ctx, "pip", "pip cache", [os.path.basename(pip), "cache", "purge"],
                       p, "safe", "download cache")
    if shutil.which("uv"):
        p = _cmd_path(["uv", "cache", "dir"])
        if p:
            known.add(str(p))
            _cache_cmd(ctx, "uv-prune", "uv cache: unused entries", ["uv", "cache", "prune"],
                       p, "safe", "removes only entries nothing uses", min_check=False, measure=False)
            _cache_cmd(ctx, "uv-clean", "uv cache: everything", ["uv", "cache", "clean"], p,
                       "ask", "packages must be downloaded again", "re-downloaded on next uv run")
    cargo = Path(os.environ.get("CARGO_HOME") or home / ".cargo")
    cargo_paths = [cargo / "registry" / "cache", cargo / "registry" / "src", cargo / "git" / "checkouts"]
    cargo_paths = [p for p in cargo_paths if p.exists()]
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
        lines = r.stdout.split("\n") if r.returncode == 0 else []
        if len(lines) >= 2:
            known.update(x for x in lines[:2] if x)
            _cache_cmd(ctx, "go-build", "Go build cache", ["go", "clean", "-cache"],
                       lines[0] or None, "safe", "build cache")
            _cache_cmd(ctx, "go-mod", "Go module cache", ["go", "clean", "-modcache"],
                       lines[1] or None, "ask", "modules must be downloaded again")
    if shutil.which("brew"):
        p = _cmd_path(["brew", "--cache"])
        if p:
            known.add(str(p))
            _cache_cmd(ctx, "brew", "Homebrew cache and old versions",
                       ["brew", "cleanup", "--prune=all", "-s"], p, "safe", "download cache")
    pw_env = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    pw = Path(pw_env) if pw_env else (cache / "ms-playwright" if cache else None)
    if pw and (why := cache_base_refusal(ctx, pw)):
        ctx.notes.append(f"caches: Playwright folder {ctx.short(pw)} {why}; not offered")
        pw = None
    if pw:
        known.add(str(pw))
    if pw and pw.is_dir() and (size := ctx.du(pw)) >= ctx.args.min_size:
        warns = ["in use by " + ", ".join(u[:2])] if (u := ctx.procs.users(pw)) else []
        ctx.add(Item(mkid("pkg-cache", "playwright"), "pkg-cache", "ask", "Playwright browsers",
                     size=size, reason="browsers must be downloaded again",
                     warnings=warns, kind="paths", params={"paths": [str(pw)]},
                     recover="npx playwright install"))
    skip = {"pip", "uv", "go-build", "ms-playwright", "yarn", "pnpm", "claude-cli-nodejs"}
    if cache and cache.is_dir():
        for e in sorted(cache.iterdir()):
            if e.name in skip or str(e) in known or e.is_symlink() or not e.is_dir():
                continue
            size = ctx.du(e)
            if size < max(ctx.args.min_size, 50 * MIB):
                continue
            warns = ["in use by " + ", ".join(u[:2])] if (u := ctx.procs.users(e)) else []
            ctx.add(Item(mkid("pkg-cache", str(e)), "pkg-cache", "ask", ctx.short(e), size=size,
                         reason="cache folder; the tool rebuilds it", warnings=warns,
                         kind="paths", params={"paths": [str(e)]}, recover="rebuilt by its tool"))


# old tool versions: each returns (key, title, paths, size, mtime, keep reason or None)

VSCODE_QUALITY_RE = re.compile(r"^(?:Stable|Insiders|Exploration)-")


def vscode_lru_first(servers: Path) -> str | None:
    """Most recently used build from cli/servers/lru.json, or None if the
    file is missing or malformed."""
    try:
        data = json.loads(read_text(servers / "lru.json") or "null")
    except ValueError:
        return None
    if isinstance(data, list) and data and isinstance(data[0], str) and data[0].strip():
        return VSCODE_QUALITY_RE.sub("", data[0].strip())
    return None


def vscode_builds(ctx: Ctx) -> list[dict]:
    """Server builds in either layout: cli/servers/<Quality>-<commit> (new)
    and bin/<commit> or bin/<Quality>-<commit> (old), plus the code-<commit>
    CLI files. Keeps the newest, the most recently used (lru.json) and any
    build a running process uses."""
    base = ctx.home / ".vscode-server"
    if not base.is_dir():
        return []
    commits: dict[str, list[Path]] = {}
    servers = base / "cli" / "servers"
    if servers.is_dir():
        for d in servers.iterdir():
            if VSCODE_QUALITY_RE.match(d.name) and d.is_dir() and not d.is_symlink():
                commits.setdefault(VSCODE_QUALITY_RE.sub("", d.name), []).append(d)
    if (base / "bin").is_dir():
        for d in (base / "bin").iterdir():
            if d.is_dir() and not d.is_symlink() and not d.name.startswith("."):
                commits.setdefault(VSCODE_QUALITY_RE.sub("", d.name), []).append(d)
    for f in base.glob("code-*"):
        commits.setdefault(f.name[5:], []).append(f)
    for f in base.glob(".cli.*.log"):
        if f.name[5:-4] in commits:
            commits[f.name[5:-4]].append(f)
    res = []
    for c, paths in commits.items():
        mtime = max((p.lstat().st_mtime for p in paths), default=0)
        res.append({"key": c, "paths": [str(p) for p in paths], "mtime": mtime})
    if not res:
        return []
    newest = max(res, key=lambda x: x["mtime"])["key"]
    recent = vscode_lru_first(servers)
    for r in res:
        users = ctx.procs.mentions(r["key"])
        for p in r["paths"]:
            users += ctx.procs.users(p)
        if r["key"] == newest:
            r["keep"] = "newest build"
        elif r["key"] == recent:
            r["keep"] = "most recently used build (lru.json)"
        elif users:
            r["keep"] = "in use by " + ", ".join(users[:2])
        else:
            r["keep"] = None
        r["title"] = f"VS Code server build {r['key'][:12]}"
    return res


def _ver_key(name: str) -> tuple:
    return tuple(int(x) if x.isdigit() else -1 for x in re.split(r"[.\-+]", name))


def claude_versions(ctx: Ctx) -> list[dict]:
    base = ctx.home / ".local" / "share" / "claude" / "versions"
    if not base.is_dir():
        return []
    entries = [e for e in base.iterdir() if not e.name.startswith(".")]
    if not entries:
        return []
    in_use = set()
    for cand in (shutil.which("claude"), str(ctx.home / ".local" / "bin" / "claude")):
        if cand:
            real = os.path.realpath(cand)
            if str_under(real, str(base)):
                in_use.add(Path(real).relative_to(base).parts[0])
    for p in ctx.procs.items:
        if p.exe and str_under(p.exe, str(base)):
            in_use.add(Path(p.exe).relative_to(base).parts[0])
    newest = max(entries, key=lambda e: _ver_key(e.name)).name
    res = []
    for e in entries:
        keep = "newest version" if e.name == newest else ("in use" if e.name in in_use else None)
        res.append({"key": e.name, "paths": [str(e)], "mtime": e.lstat().st_mtime,
                    "keep": keep, "title": f"Claude CLI version {e.name}"})
    return res


def npx_dirs(ctx: Ctx, days: int) -> list[dict]:
    base = (_cmd_path(["npm", "config", "get", "cache"]) if shutil.which("npm") else None) \
        or ctx.home / ".npm"
    base = base / "_npx"
    if not base.is_dir():
        return []
    groups: dict[str, list[dict]] = {}
    for d in base.iterdir():
        if not d.is_dir() or d.is_symlink():
            continue
        try:
            data = json.loads(read_text(d / "package.json") or "{}")
            pkgs = data.get("_npx", {}).get("packages") or sorted(data.get("dependencies", {}))
        except (ValueError, AttributeError):
            pkgs = []
        name = " ".join(re.sub(r"(?<=.)@[^/@]*$", "", p) for p in pkgs) or d.name
        groups.setdefault(name, []).append({"key": d.name, "paths": [str(d)],
                                            "mtime": inspect_tree(d).newest, "pkg": name})
    res = []
    for name, ds in groups.items():
        newest = max(ds, key=lambda x: x["mtime"])["key"]
        for r in ds:
            users = ctx.procs.users(r["paths"][0])
            if r["key"] == newest:
                r["keep"] = "newest copy"
            elif users:
                r["keep"] = "in use by " + ", ".join(users[:2])
            elif ctx.now - r["mtime"] < days * DAY:
                r["keep"] = "used recently"
            else:
                r["keep"] = None
            r["title"] = f"npx package {name[:40]}"
            res.append(r)
    return res


def rustup_toolchains(ctx: Ctx) -> list[dict]:
    if not shutil.which("rustup"):
        return []
    r = run(["rustup", "toolchain", "list"], timeout=30)
    if r.returncode != 0:
        return []
    rhome = Path(os.environ.get("RUSTUP_HOME") or ctx.home / ".rustup")
    tcs = []
    for line in r.stdout.splitlines():
        m = re.match(r"^(\S+)(.*)$", line.strip())
        if not m or m.group(1).startswith("no "):
            continue
        d = rhome / "toolchains" / m.group(1)
        mtime = d.lstat().st_mtime if d.exists() else 0
        tcs.append({"key": m.group(1), "flags": m.group(2), "paths": [str(d)], "mtime": mtime})
    if not tcs:
        return []
    newest = max(tcs, key=lambda x: x["mtime"])["key"]
    for t in tcs:
        if "default" in t["flags"] or "active" in t["flags"]:
            t["keep"] = "default or active toolchain"
        elif t["key"] == newest:
            t["keep"] = "newest toolchain"
        else:
            t["keep"] = None
        t["title"] = f"Rust toolchain {t['key']}"
    return tcs


def version_candidates(ctx: Ctx, tool: str, days: int = 30) -> list[dict]:
    return {"vscode": lambda: vscode_builds(ctx), "claude": lambda: claude_versions(ctx),
            "npx": lambda: npx_dirs(ctx, days), "rustup": lambda: rustup_toolchains(ctx)}[tool]()


def scan_versions(ctx: Ctx) -> None:
    days = ctx.args.artifact_days
    for tool, mark, reason, recover in (
            ("vscode", "ask", "old build; downloaded again if an old client connects", "reconnect VS Code"),
            ("claude", "safe", "old CLI version; a newer one is installed", "reinstall that version"),
            ("npx", "ask", f"npx copy unused for {days}+ days; a newer copy exists", "npx downloads it again"),
            ("rustup", "ask", "old toolchain", "rustup toolchain install NAME")):
        for c in version_candidates(ctx, tool, days):
            if c["keep"]:
                continue
            size = sum(ctx.du(p) for p in c["paths"])
            warns = ["a project may pin it (rust-toolchain.toml)"] if tool == "rustup" else []
            params = {"tool": tool, "key": c["key"], "check": "old-version", "days": days,
                      "paths": c["paths"]}
            kind = "paths"
            if tool == "rustup":
                kind = "cmd"
                params = {"argv": ["rustup", "toolchain", "uninstall", c["key"]], "check": "old-version",
                          "tool": tool, "key": c["key"], "fs": c["paths"][0],
                          "keep_keys": [["path", c["paths"][0]]]}
            ctx.add(Item(mkid("old-versions", f"{tool}:{c['key']}"), "old-versions", mark, c["title"],
                         size=size, age_days=(ctx.now - c["mtime"]) / DAY if c["mtime"] else None,
                         reason=reason, warnings=warns, kind=kind, params=params,
                         recover=recover.replace("NAME", c["key"])))


def _tmpfs(path: str) -> bool:
    best, fstype = "", ""
    for line in read_text("/proc/self/mounts").splitlines():
        parts = line.split()
        if len(parts) >= 3:
            mnt = parts[1].replace("\\040", " ")
            if str_under(path, mnt) and len(mnt) > len(best):
                best, fstype = mnt, parts[2]
    return fstype == "tmpfs"


def apt_autoremove_list() -> list[str] | None:
    r = run(["apt-get", "-s", "autoremove", "--purge"], timeout=120,
            env={"LC_ALL": "C", "DEBIAN_FRONTEND": "noninteractive"})
    if r.returncode != 0:
        return None
    return sorted({m.group(1) for m in re.finditer(r"^(?:Purg|Remv) (\S+)", r.stdout, re.M)})


def snap_disabled() -> list[tuple[str, str]] | None:
    r = run(["snap", "list", "--all"], timeout=60, env={"LC_ALL": "C"})
    if r.returncode != 0:
        return None
    out = []
    for line in r.stdout.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 3 and "disabled" in line.split(None, 5)[-1]:
            out.append((parts[0], parts[2]))
    return out


def rotated_logs(root: str = "/var/log", procs=None) -> list[tuple[str, int, float]]:
    out = []
    try:
        dev = os.lstat(root).st_dev
    except OSError:
        return out
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != "journal"
                       and os.lstat(os.path.join(dirpath, d)).st_dev == dev]
        names = set(filenames)
        for f in filenames:
            base = rotated_base(f)
            if base and base in names:  # only copies of a live log
                p = os.path.join(dirpath, f)
                try:
                    st = os.lstat(p)
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode) and not (procs and procs.users(p)):
                    out.append((p, st.st_blocks * 512, st.st_mtime))
    return out


def scan_system(ctx: Ctx) -> None:
    sudo_note = None if ctx.sudo_ok else "needs passwordless sudo (sudo -n)"
    def mark(m):
        return "keep" if sudo_note else m
    if shutil.which("journalctl"):
        r = run(["journalctl", "--disk-usage"], timeout=30)
        m = re.search(r"take up ([\d.]+\s*[KMGT]?i?B?)", r.stdout)
        used = parse_size(m.group(1)) if m else 0
        keep = ctx.args.journal_keep
        if used > parse_size(keep):
            ctx.add(Item(mkid("system", "journal"), "system", mark("safe"),
                         f"systemd journal (keep newest {keep})", size=used - parse_size(keep),
                         reason=sudo_note or "old archived journal files", kind="cmd",
                         params={"argv": ["journalctl", f"--vacuum-size={keep}"], "sudo": True,
                                 "keep_keys": [["path", "/var/log/journal"]],
                                 "fs": "/var/log"}, recover="old log entries are gone"))
        current = journald_setting()
        if current is None and Path("/run/systemd/system").exists():
            ctx.add(Item(mkid("regrowth", "journald"), "regrowth", mark("ask"),
                         f"cap the journal: SystemMaxUse={keep}",
                         reason=sudo_note or f"adds /{JOURNALD_DROPIN} and restarts journald",
                         kind="regrow-journald", params={"size": keep, "sudo": True},
                         recover=f"delete /{JOURNALD_DROPIN} and restart systemd-journald"))
        elif current:
            ctx.notes.append(f"journald SystemMaxUse already set ({current})")
    if shutil.which("apt-get"):
        arch = Path("/var/cache/apt")
        size = ctx.du(arch) if arch.exists() else 0
        if size >= ctx.args.min_size:
            ctx.add(Item(mkid("system", "apt-clean"), "system", mark("safe"),
                         "apt package cache (apt-get clean; covers autoclean)", size=size,
                         reason=sudo_note or "downloaded .deb files", kind="cmd",
                         params={"argv": ["apt-get", "clean"], "sudo": True, "fs": "/var/cache",
                                 "keep_keys": [["path", "/var/cache/apt"]]},
                         recover="downloaded again when needed"))
        lists = Path("/var/lib/apt/lists")
        lfiles = [str(p) for p in lists.iterdir() if p.is_file() and not p.is_symlink()
                  and p.name != "lock"] if lists.is_dir() else []
        lsize = sum(os.lstat(p).st_blocks * 512 for p in lfiles)
        if lsize >= ctx.args.min_size:
            ctx.add(Item(mkid("system", "apt-lists"), "system", mark("ask"),
                         f"apt package lists ({len(lfiles)} files)", size=lsize,
                         reason=sudo_note or "apt cannot install until apt-get update runs",
                         kind="root-delete", params={"paths": lfiles, "sudo": True, "fs": str(lists)},
                         recover="sudo apt-get update"))
        pk = apt_autoremove_list()
        if pk:
            ctx.add(Item(mkid("packages", "apt-autoremove"), "packages", mark("ask"),
                         f"apt autoremove --purge: {len(pk)} package(s)",
                         reason=sudo_note or "dry run would purge: " + ", ".join(pk[:12])
                         + (f" (+{len(pk) - 12})" if len(pk) > 12 else ""),
                         kind="cmd", params={"argv": ["apt-get", "autoremove", "--purge", "-y"],
                                             "sudo": True, "check": "apt-autoremove", "packages": pk,
                                             "fs": "/usr", "keep_keys": [["package", p] for p in pk]},
                         recover="sudo apt-get install " + " ".join(pk[:20])))
    if shutil.which("snap"):
        for name, rev in snap_disabled() or []:
            f = Path(f"/var/lib/snapd/snaps/{name}_{rev}.snap")
            ctx.add(Item(mkid("packages", f"snap:{name}:{rev}"), "packages", mark("ask"),
                         f"snap {name} revision {rev} (disabled)",
                         size=f.stat().st_size if f.exists() else 0,
                         reason=sudo_note or "disabled old revision", kind="cmd",
                         params={"argv": ["snap", "remove", name, f"--revision={rev}"], "sudo": True,
                                 "check": "snap-rev", "name": name, "rev": rev, "fs": "/var/lib/snapd",
                                 "keep_keys": [["package", name]]},
                         recover="cannot be restored; the active revision stays"))
    logs = rotated_logs(procs=ctx.procs)
    if logs:
        size = sum(x[1] for x in logs)
        if size >= ctx.args.min_size:
            ctx.add(Item(mkid("system", "rotated-logs"), "system", mark("safe"),
                         f"rotated log files in /var/log ({len(logs)} files)", size=size,
                         reason=sudo_note or "rotated copies only, never live logs",
                         kind="root-delete", params={"paths": [x[0] for x in logs], "sudo": True,
                                                     "fs": "/var/log"},
                         recover="old log entries are gone"))
    if ctx.docker and Path("/etc/docker").is_dir():
        exists, current, err = docker_gc_setting()
        if err:
            ctx.notes.append(f"docker daemon.json: {err}; no build cache limit offered")
        elif current:
            ctx.notes.append("docker build cache limit already configured")
        else:
            keep = ctx.args.docker_gc_keep
            ctx.add(Item(mkid("regrowth", "docker-gc"), "regrowth", mark("ask"),
                         f"cap the Docker build cache: defaultKeepStorage={keep}B",
                         reason=sudo_note or ("adds a builder section to /etc/docker/daemon.json (backup kept)"
                                              if exists else "creates /etc/docker/daemon.json"),
                         warnings=["takes effect after a Docker restart, which this does not do"],
                         kind="regrow-docker-gc", params={"size": keep, "sudo": True},
                         recover="restore the daemon.json backup"))


def _djson_lines(text: str) -> list[dict]:
    out = []
    for line in (text or "").splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def _docker_time(s: str) -> float | None:
    try:
        return time.mktime(time.strptime(s[:19], "%Y-%m-%d %H:%M:%S")) if s else None
    except ValueError:
        return None


def docker_state(ctx: Ctx) -> dict:
    d = ctx.docker or []
    st = {"containers": [], "images": [], "volumes": [], "cache": [], "builders": []}
    r = run([*d, "system", "df", "-v", "--format", "{{json .}}"], timeout=180)
    df = {}
    if r.returncode == 0:
        try:
            df = json.loads(r.stdout.strip().splitlines()[0])
        except (ValueError, IndexError):
            df = {}
    st["images"] = df.get("Images") or []
    st["volumes"] = df.get("Volumes") or []
    st["cache"] = df.get("BuildCache") or []
    cs = _djson_lines(run([*d, "ps", "-a", "--no-trunc", "--format", "{{json .}}"], timeout=60).stdout)
    if cs:
        r = run([*d, "inspect", "--format", "{{.Id}}|{{.Image}}|{{.State.Running}}|{{.Created}}",
                 *[c["ID"] for c in cs]], timeout=60)
        info = {}
        for line in r.stdout.splitlines():
            parts = line.split("|")
            if len(parts) == 4:
                info[parts[0]] = parts
        for c in cs:
            i = info.get(c["ID"])
            c["ImageID"] = i[1] if i else ""
            c["Running"] = (i[2] == "true") if i else c.get("State") == "running"
    st["containers"] = cs
    r = run([*d, "buildx", "ls", "--format", "{{json .}}"], timeout=60)
    builders = _djson_lines(r.stdout) if r.returncode == 0 else []
    # Some buildx versions (0.39) print every builder twice.
    st["builders"] = list({b.get("Name"): b for b in builders}.values())
    return st


def scan_docker(ctx: Ctx) -> None:
    if not shutil.which("docker"):
        ctx.notes.append("docker: not installed")
        return
    if not ctx.docker:
        ctx.notes.append("docker: installed but not reachable (not in the docker group?)")
        return
    st = docker_state(ctx)
    running_imgs = {c["ImageID"] for c in st["containers"] if c.get("Running")}
    stopped_imgs = {c["ImageID"] for c in st["containers"] if not c.get("Running")}
    # Containers
    for c in st["containers"]:
        name = c.get("Names", "")
        created = _docker_time(c.get("CreatedAt", ""))
        warns = []
        if c.get("Running"):
            warns.append("running: stopping it may break a session or service")
        if created and ctx.now - created < RECENT:
            warns.append("created in the last few hours (another session?)")
        ctx.add(Item(mkid("docker-containers", c["ID"]), "docker-containers", "ask",
                     f"container {name} ({c.get('Image', '')[:40]}, {c.get('State', '')})",
                     age_days=(ctx.now - created) / DAY if created else None,
                     reason="running container" if c.get("Running") else "stopped container",
                     warnings=warns, kind="docker-container",
                     params={"id": c["ID"], "running": bool(c.get("Running")),
                             "keep_keys": [["container", name], ["container", c["ID"]]]},
                     recover="recreate it from its compose file or run command"))
    # Images
    seen: dict[str, dict] = {}
    for im in st["images"]:
        e = seen.setdefault(im["ID"], {"refs": [], "im": im})
        if im.get("Repository") not in (None, "", "<none>") and im.get("Tag") not in (None, "", "<none>"):
            e["refs"].append(f"{im['Repository']}:{im['Tag']}")
    dangling_size = 0
    for iid, e in seen.items():
        im = e["im"]
        size = parse_size(im.get("UniqueSize") or im.get("Size") or "0")
        created = _docker_time(im.get("CreatedAt", ""))
        recent = bool(created and ctx.now - created < RECENT)
        if iid in running_imgs:
            continue
        if not e["refs"]:
            if iid not in stopped_imgs and not recent:
                dangling_size += size
            continue
        warns = []
        if recent:
            warns.append("built or pulled in the last few hours (another session?)")
        if iid in stopped_imgs:
            warns.append("used by a stopped container; remove that container first")
        ctx.add(Item(mkid("docker", f"image:{iid}"), "docker", "ask",
                     f"image {', '.join(e['refs'][:2])[:60]}", size=size,
                     age_days=(ctx.now - created) / DAY if created else None,
                     reason="not used by any running container", warnings=warns,
                     kind="docker-image",
                     params={"id": iid, "refs": e["refs"],
                             "keep_keys": [["image", r] for r in e["refs"]] + [["image", iid]]},
                     recover="docker pull " + e["refs"][0] + " (or rebuild it)"))
    if dangling_size:
        ctx.add(Item(mkid("docker", "dangling"), "docker", "safe",
                     "dangling images older than 6 hours", size=dangling_size,
                     reason="untagged and unused", kind="cmd",
                     params={"argv": ["image", "prune", "-f", "--filter", "until=6h"],
                             "docker": True}, recover="rebuild"))
    cache = sum(parse_size(c.get("Size", "0")) for c in st["cache"] if not c.get("InUse"))
    if cache:
        ctx.add(Item(mkid("docker", "builder-cache"), "docker", "ask",
                     "build cache of the default builder (unused 6h+)", size=cache,
                     reason="next builds are slower until it refills", kind="cmd",
                     params={"argv": ["builder", "prune", "-f", "--filter", "until=6h"],
                             "docker": True}, recover="refills on the next build"))
    vols = {v.get("Name", ""): v for v in st["volumes"]}
    for b in st["builders"]:
        name, driver = b.get("Name", ""), b.get("Driver", "")
        if driver != "docker-container" or not name:
            continue
        bvols = [v for n, v in vols.items() if n.startswith(f"buildx_buildkit_{name}")]
        size = sum(parse_size(v.get("Size", "0")) for v in bvols)
        ctx.add(Item(mkid("docker", f"buildx-prune:{name}"), "docker", "ask",
                     f"buildx builder {name}: prune its cache (unused 6h+)", size=size,
                     reason="next builds are slower until it refills", kind="cmd",
                     params={"argv": ["buildx", "prune", "-f", "--builder", name, "--filter", "until=6h"],
                             "docker": True, "keep_keys": [["builder", name]]},
                     recover="refills on the next build"))
        ctx.add(Item(mkid("docker-builders", name), "docker-builders", "ask",
                     f"buildx builder {name} (container and cache volume)", size=size,
                     reason="whole builder; recreate before the next build that uses it",
                     kind="docker-builder", params={"name": name, "keep_keys": [["builder", name]]},
                     recover=f"docker buildx create --name {name} --driver docker-container"))
    for n, v in vols.items():
        size = parse_size(v.get("Size", "0"))
        links = int(v.get("Links") or 0) if str(v.get("Links", "0")).isdigit() else 1
        if re.match(r"^buildx_buildkit_.+_state$", n):
            mark, reason = "keep", "buildx builder cache: use the buildx prune item instead"
        elif links:
            mark, reason = "keep", f"used by {links} container(s)"
        else:
            mark, reason = "ask", "not used by any container"
        ctx.add(Item(mkid("docker-volumes", n), "docker-volumes", mark, f"volume {n[:60]}", size=size,
                     reason=reason, warnings=["may hold data that cannot be recreated"] if mark == "ask" else [],
                     kind="docker-volume", params={"name": n, "keep_keys": [["volume", n]]},
                     recover="none: the data is gone"))
    nets = _djson_lines(run([*ctx.docker, "network", "ls", "--filter", "type=custom",
                             "--format", "{{json .}}"], timeout=60).stdout)
    if nets:
        r = run([*ctx.docker, "network", "inspect", "--format", "{{len .Containers}}",
                 *[n["ID"] for n in nets]], timeout=60)
        unused = [x for x in r.stdout.split() if x == "0"]
        if unused:
            ctx.add(Item(mkid("docker", "networks"), "docker", "safe",
                         f"unused custom networks ({len(unused)}, older than 6h)",
                         reason="no container attached", kind="cmd",
                         params={"argv": ["network", "prune", "-f", "--filter", "until=6h"],
                                 "docker": True}, recover="docker network create NAME"))


def download_dir(ctx: Ctx) -> Path:
    conf = ctx.xdg("XDG_CONFIG_HOME", ".config") / "user-dirs.dirs"
    m = re.search(r'^XDG_DOWNLOAD_DIR="([^"]+)"', read_text(conf), re.M)
    if m:
        return Path(m.group(1).replace("$HOME", str(ctx.home)))
    return ctx.home / "Downloads"


def _old_entry_item(ctx: Ctx, cat: str, p: Path, days: int, reason: str,
                    extra_warn: list[str] | None = None) -> None:
    info = inspect_tree(p)
    age = (ctx.now - info.newest) / DAY
    if age < days:
        return
    warns = list(extra_warn or [])
    if (u := ctx.procs.users(p)):
        warns.append("in use by " + ", ".join(u[:2]))
    why = info.refusal or path_refusal(p, ctx)
    if not why and info.secrets:
        why = "contains secret-looking files: " + ", ".join(info.secrets[:3])
    ctx.add(Item(mkid(cat, str(p)), cat, "keep" if why else "ask", ctx.short(p), size=info.size,
                 age_days=age, reason=why or reason, warnings=warns, kind="paths",
                 params={"paths": [str(p)], "min_age_days": days}, recover="none"))


def scratch_dirs() -> list[str]:
    return list(dict.fromkeys([tempfile.gettempdir(), "/var/tmp"]))


def scan_files(ctx: Ctx) -> None:
    a = ctx.args
    dl = download_dir(ctx)
    if dl.is_dir() and dl != ctx.home:
        for e in sorted(dl.iterdir()):
            _old_entry_item(ctx, "downloads", e, a.download_days, f"not changed for {a.download_days}+ days")
    # Archives and installers under the roots (not inside repos or hidden folders)
    roots = [Path(r).expanduser() for r in (a.root or [str(ctx.home)])]
    for root in roots:
        try:
            dev = root.lstat().st_dev
        except OSError:
            continue
        stack = [(root, 0)]
        while stack:
            d, depth = stack.pop()
            if d == dl or (d / ".git").exists() and d != root:
                continue
            try:
                entries = list(os.scandir(d))
            except OSError:
                continue
            for e in entries:
                if e.name.startswith(".") or e.name in SKIP_WALK or e.name in ARTIFACT_NAMES:
                    continue
                try:
                    s = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if s.st_dev != dev:
                    continue
                if stat.S_ISDIR(s.st_mode):
                    if depth < 4:
                        stack.append((Path(e.path), depth + 1))
                elif stat.S_ISREG(s.st_mode) and ARCHIVE_RE.search(e.name) \
                        and s.st_blocks * 512 >= max(a.min_size, MIB):
                    _old_entry_item(ctx, "archives", Path(e.path), a.archive_days,
                                    f"archive or installer unchanged for {a.archive_days}+ days")
    # AI tool logs, one item per log folder
    live = ctx.procs.named(["claude", "codex", "gemini", "cursor"])
    for rel in AI_LOG_DIRS:
        base = ctx.home / rel
        if not base.is_dir() or base.is_symlink():
            continue
        files, size = [], 0
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [x for x in dirnames if not os.path.islink(os.path.join(dirpath, x))]
            for f in filenames:
                p = os.path.join(dirpath, f)
                try:
                    s = os.lstat(p)
                except OSError:
                    continue
                if ctx.now - s.st_mtime >= a.ai_log_days * DAY and stat.S_ISREG(s.st_mode):
                    files.append(p)
                    size += s.st_blocks * 512
        if not files:
            continue
        warns = [f"{len(live)} AI tool session(s) running; open files are skipped"] if live else []
        ctx.add(Item(mkid("ai-logs", str(base)), "ai-logs", "ask",
                     f"{ctx.short(base)}: {len(files)} file(s) older than {a.ai_log_days} days",
                     size=size, reason="logs only; transcripts and settings are never touched",
                     warnings=warns, kind="paths",
                     params={"paths": files, "min_age_days": a.ai_log_days, "skip_missing": True},
                     recover="none"))
    # Scratch in temp folders
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    for tdir in scratch_dirs():
        if not os.path.isdir(tdir):
            continue
        tmpfs = _tmpfs(tdir)
        if tmpfs:
            ctx.notes.append(f"{tdir} is tmpfs: cleaning it frees memory, not disk")
        try:
            entries = list(os.scandir(tdir))
        except OSError:
            continue
        for e in entries:
            try:
                s = e.stat(follow_symlinks=False)
            except OSError:
                continue
            if s.st_uid != ctx.uid or e.path == runtime or e.name.startswith("claude-cleanup"):
                continue
            _old_entry_item(ctx, "scratch", Path(e.path), a.download_days,
                            f"temp entry unchanged for {a.download_days}+ days",
                            ["tmpfs: frees memory, not disk"] if tmpfs else None)


# ----------------------------------------------------------------- CI

def ghcr_classify(versions: list[dict], fetch, limit: int = 200) -> dict:
    """Decide each GHCR version: tagged ones are keep; an untagged one is
    ask only when verified that no tagged manifest references its digest.

    versions: [{"id", "name" (digest), "tags"}]. fetch(ref) returns the
    manifest as a dict or raises. Returns {id: (mark, reason)}.
    """
    out: dict = {}
    tagged = [v for v in versions if v.get("tags")]
    untagged = [v for v in versions if not v.get("tags")]
    for v in tagged:
        out[v["id"]] = ("keep", "tagged: " + ", ".join(v["tags"][:3]))
    referenced: set[str] = {v["name"] for v in tagged}
    error = None

    def walk(ref: str, depth: int) -> None:
        m = fetch(ref)
        subj = (m.get("subject") or {}).get("digest")
        if subj:
            referenced.add(subj)
        for child in m.get("manifests") or []:
            dg = child.get("digest")
            if dg:
                referenced.add(dg)
                mt = child.get("mediaType") or ""
                if depth < 2 and ("index" in mt or "manifest.list" in mt):
                    walk(dg, depth + 1)

    try:
        for v in tagged:
            walk(v["name"], 0)
    except Exception as exc:
        error = str(exc)[:120]
    for n, v in enumerate(untagged):
        if error:
            out[v["id"]] = ("keep", f"cannot verify references ({error})")
        elif n >= limit:
            out[v["id"]] = ("keep", "not checked (limit reached)")
        elif v["name"] in referenced:
            out[v["id"]] = ("keep", "referenced by a tagged image (platform image or attestation)")
        else:
            try:
                m = fetch(v["name"])
            except Exception as exc:
                out[v["id"]] = ("keep", f"cannot verify ({str(exc)[:80]})")
                continue
            subj = (m.get("subject") or {}).get("digest")
            if subj and subj in referenced:
                out[v["id"]] = ("keep", "attestation or signature of a tagged image")
            else:
                out[v["id"]] = ("ask", "untagged; no tagged image references it")
    return out


class GhcrFetcher:
    ACCEPT = ", ".join([
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json"])

    def __init__(self, owner: str, name: str, login: str, token: str):
        self.repo = f"{owner.lower()}/{name}"
        self.login, self.gh_token = login, token
        self.token: str | None = None

    def _bearer(self) -> str:
        if self.token is None:
            q = urllib.parse.urlencode({"scope": f"repository:{self.repo}:pull", "service": "ghcr.io"})
            req = urllib.request.Request(f"https://ghcr.io/token?{q}")
            cred = base64.b64encode(f"{self.login}:{self.gh_token}".encode()).decode()
            req.add_header("Authorization", f"Basic {cred}")
            with urllib.request.urlopen(req, timeout=30) as resp:
                self.token = json.loads(resp.read())["token"]
        return self.token

    def __call__(self, ref: str) -> dict:
        req = urllib.request.Request(f"https://ghcr.io/v2/{self.repo}/manifests/{ref}")
        req.add_header("Accept", self.ACCEPT)
        req.add_header("Authorization", f"Bearer {self._bearer()}")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"registry returned {exc.code}") from None


def gh_lines(args: list[str]) -> list | None:
    r = run(["gh", "api", "--paginate", *args], timeout=NET_TIMEOUT * 2)
    if r.returncode != 0:
        return None
    out = []
    for line in r.stdout.splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def repo_artifacts(repo: str) -> list[dict] | None:
    rows = gh_lines([f"repos/{repo}/actions/artifacts?per_page=100", "--jq",
                     ".artifacts[] | [.id, .name, .size_in_bytes, .created_at, .expired] | @json"])
    if rows is None:
        return None
    out = []
    for row in rows:
        aid, name, size, created, expired = json.loads(row) if isinstance(row, str) else row
        out.append({"id": aid, "name": name, "size": int(size or 0), "created": created,
                    "expired": bool(expired)})
    return out


def ghcr_versions(pkg: str) -> list[dict] | None:
    q = urllib.parse.quote(pkg, safe="")
    rows = gh_lines([f"user/packages/container/{q}/versions?per_page=100", "--jq",
                     ".[] | [.id, .name, (.metadata.container.tags // []), .created_at] | @json"])
    if rows is None:
        return None
    return [{"id": r[0], "name": r[1], "tags": r[2], "created": r[3]}
            for r in (json.loads(x) if isinstance(x, str) else x for x in rows)]


def _iso_age(ctx: Ctx, s: str) -> float | None:
    try:
        return (ctx.now - calendar.timegm(time.strptime(s[:19], "%Y-%m-%dT%H:%M:%S"))) / DAY
    except (ValueError, TypeError):
        return None


def scan_ci(ctx: Ctx) -> None:
    if not shutil.which("gh"):
        ctx.notes.append("ci: gh not installed")
        return
    r = run(["gh", "api", "user", "--jq", ".login"], timeout=NET_TIMEOUT)
    login = r.stdout.strip()
    if r.returncode != 0 or not login:
        ctx.notes.append("ci: gh is not logged in")
        return
    if ctx.args.ci_repo:
        repos = [x for x in ctx.args.ci_repo if x.split("/")[0].lower() == login.lower()]
        skipped = set(ctx.args.ci_repo) - set(repos)
        if skipped:
            ctx.notes.append("ci: skipped repos you do not own: " + ", ".join(sorted(skipped)))
    else:
        rr = run(["gh", "repo", "list", login, "--limit", "200", "--json", "nameWithOwner"],
                 timeout=NET_TIMEOUT)
        try:
            repos = [x["nameWithOwner"] for x in json.loads(rr.stdout or "[]")]
        except ValueError:
            repos = []
        repos = [x for x in repos if x.split("/")[0].lower() == login.lower()]
    days = ctx.args.artifact_days
    for repo in repos:
        old = [a for a in repo_artifacts(repo) or []
               if not a["expired"] and (_iso_age(ctx, a["created"]) or 0) >= days]
        if not old:
            continue
        names = sorted({a["name"] for a in old})
        ctx.add(Item(mkid("ci", f"artifacts:{repo}"), "ci", "ask",
                     f"{repo}: {len(old)} Actions artifact(s) older than {days} days",
                     size=sum(a["size"] for a in old),
                     age_days=max(_iso_age(ctx, a["created"]) or 0 for a in old),
                     reason="old workflow artifacts: " + ", ".join(names[:4])
                     + (f" (+{len(names) - 4} names)" if len(names) > 4 else ""),
                     kind="gh-artifact",
                     params={"repo": repo, "artifact_ids": [a["id"] for a in old],
                             "keep_keys": [["repo", repo]]},
                     recover="re-run the workflows"))
    pkgs = gh_lines(["user/packages?package_type=container&per_page=100", "--jq",
                     ".[] | [.name, (.repository.full_name // \"\")] | @json"])
    if pkgs is None:
        ctx.notes.append("ci: cannot list GHCR packages (gh auth refresh -s read:packages)")
        return
    token = run(["gh", "auth", "token"], timeout=30).stdout.strip()
    for row in pkgs:
        name, repo = json.loads(row) if isinstance(row, str) else row
        if ctx.args.ci_repo and repo not in ctx.args.ci_repo:
            continue
        versions = ghcr_versions(name)
        if versions is None:
            ctx.notes.append(f"ci: cannot list versions of package {name}")
            continue
        marks = ghcr_classify(versions, GhcrFetcher(login, name, login, token))
        kept = [v for v in versions if marks[v["id"]][0] == "keep"]
        if kept:
            ctx.add(Item(mkid("ci", f"ghcr-keep:{name}"), "ci", "keep",
                         f"ghcr {name}: {len(kept)} version(s) kept",
                         reason="; ".join(sorted({marks[v['id']][1].split(':')[0] for v in kept}))[:150],
                         kind="none", params={}))
        for v in versions:
            mark, reason = marks[v["id"]]
            if mark != "ask":
                continue
            ctx.add(Item(mkid("ci", f"ghcr:{name}:{v['id']}"), "ci", "ask",
                         f"ghcr {name}@{v['name'][:19]}", age_days=_iso_age(ctx, v.get("created")),
                         reason=reason, kind="ghcr-version",
                         params={"package": name, "version_id": v["id"], "digest": v["name"],
                                 "login": login, "keep_keys": [["image", f"ghcr.io/{login}/{name}"]]},
                         recover="none: push the image again"))


# ------------------------------------------------------- report (usage)

def filesystems() -> list[dict]:
    seen, out = set(), []
    for line in read_text("/proc/self/mounts").splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        mnt = re.sub(r"\\(\d{3})", lambda m: chr(int(m.group(1), 8)), parts[1])
        fstype = parts[2]
        if fstype in PSEUDO_FS or mnt.startswith(("/proc", "/sys", "/snap/", "/run/", "/dev")):
            continue
        if fstype == "tmpfs" and mnt not in ("/tmp", tempfile.gettempdir()):
            continue
        try:
            st = os.statvfs(mnt)
            dev = os.stat(mnt).st_dev
        except OSError:
            continue
        if st.f_blocks == 0 or dev in seen:
            continue
        seen.add(dev)
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        used = (st.f_blocks - st.f_bfree) * st.f_frsize
        out.append({"mount": mnt, "type": fstype, "total": total, "used": used, "free": free,
                    "percent": round(100 * used / max(1, used + free))})
    return out


def usage_walk(top: str, depth: int = 3, nfiles: int = 10) -> dict:
    top = os.path.abspath(top)
    try:
        dev = os.lstat(top).st_dev
    except OSError as exc:
        return {"error": str(exc)}
    sizes: dict[str, int] = {}
    files: list[tuple[int, str]] = []  # min-heap of the largest files
    unreadable = [0]
    seen: set = set()
    start = time.time()

    def walk(d: str, level: int) -> int:
        total = 0
        try:
            it = os.scandir(d)
        except OSError:
            unreadable[0] += 1
            return 0
        with it:
            for e in it:
                try:
                    s = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if s.st_dev != dev:
                    continue
                if stat.S_ISDIR(s.st_mode):
                    total += s.st_blocks * 512 + walk(e.path, level + 1)
                    continue
                if s.st_nlink > 1:
                    if (s.st_ino) in seen:
                        continue
                    seen.add(s.st_ino)
                b = s.st_blocks * 512
                total += b
                if len(files) < nfiles:
                    heapq.heappush(files, (b, e.path))
                elif b > files[0][0]:
                    heapq.heapreplace(files, (b, e.path))
        if 0 < level <= depth:
            sizes[d] = total
        return total

    total = walk(top, 0)
    files.sort(reverse=True)
    dirs = sorted(sizes.items(), key=lambda x: -x[1])
    return {"top": top, "total": total, "dirs": dirs, "files": files[:nfiles],
            "unreadable": unreadable[0], "seconds": round(time.time() - start, 1)}


def docker_report(ctx: Ctx) -> dict | None:
    if not shutil.which("docker") or not ctx.docker:
        return None
    rows = _djson_lines(run([*ctx.docker, "system", "df", "--format", "{{json .}}"], timeout=120).stdout)
    st = docker_state(ctx)
    vols = sorted(((v.get("Name", ""), parse_size(v.get("Size", "0")), v.get("Links", ""))
                   for v in st["volumes"]), key=lambda x: -x[1])
    return {"summary": rows, "volumes": vols, "root": run(
        [*ctx.docker, "info", "--format", "{{.DockerRootDir}}"], timeout=30).stdout.strip()}


def build_report(ctx: Ctx) -> dict:
    rep: dict = {"filesystems": filesystems(), "notes": []}
    if not getattr(ctx.args, "no_usage", False):
        rep["usage"] = usage_walk(ctx.args.path, ctx.args.depth, ctx.args.top)
    rep["docker"] = docker_report(ctx) if "docker" in selected_scanners(ctx.args) else None
    if not ctx.is_root:
        n = rep.get("usage", {}).get("unreadable", 0)
        rep["notes"].append(f"running without sudo: system folders are undercounted ({n} unreadable folders)")
    if _tmpfs("/tmp"):
        rep["notes"].append("/tmp is tmpfs: cleaning it frees memory, not disk")
    return rep


def print_report(ctx: Ctx, rep: dict, top: int) -> None:
    print("== Filesystems")
    for f in rep["filesystems"]:
        extra = "  (memory: frees RAM, not disk)" if f["type"] == "tmpfs" else ""
        print(f"  {f['mount']:<18} {f['type']:<6} {fmt_size(f['total']):>10}  used {fmt_size(f['used']):>10}"
              f" ({f['percent']}%)  free {fmt_size(f['free'])}{extra}")
    u = rep.get("usage")
    if u and "error" not in u:
        print(f"== Largest folders on {ctx.short(u['top'])} (one filesystem, {u['seconds']}s)")
        level1 = [(p, s) for p, s in u["dirs"] if os.path.dirname(p) == u["top"]]
        for p, s in level1[:top]:
            print(f"  {fmt_size(s):>10}  {ctx.short(p)}")
        deeper = [(p, s) for p, s in u["dirs"] if (p, s) not in level1]
        print("== Largest subfolders")
        for p, s in deeper[:top]:
            print(f"  {fmt_size(s):>10}  {ctx.short(p)}")
        print("== Largest files")
        for s, p in u["files"][:top]:
            print(f"  {fmt_size(s):>10}  {ctx.short(p)}")
    elif u:
        print(f"== Usage walk failed: {u['error']}")
    d = rep.get("docker")
    if d:
        print(f"== Docker ({d['root'] or 'root unknown'})")
        for r in d["summary"]:
            print(f"  {r.get('Type', ''):<14} {r.get('TotalCount', '')} total, {r.get('Active', '')} active,"
                  f" {r.get('Size', '')}, reclaimable {r.get('Reclaimable', '')}")
        for n, s, links in d["volumes"][:5]:
            print(f"  volume {n[:50]:<50} {fmt_size(s):>10}  containers: {links}")
        if len(d["volumes"]) > 5:
            print(f"  ... {len(d['volumes']) - 5} more volumes (--json for all)")
    for n in rep["notes"]:
        print(f"Note: {n}")


# ---------------------------------------------------------------- plan

def default_plan_path() -> Path:
    rt = os.environ.get("XDG_RUNTIME_DIR")
    if rt and os.path.isdir(rt) and os.stat(rt).st_uid == os.geteuid():
        return Path(rt) / "claude-cleanup" / "plan.json"
    return Path(tempfile.gettempdir()) / f"claude-cleanup-{os.geteuid()}" / "plan.json"


def write_private(path: Path, text: str, append: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    pst = path.parent.lstat()
    if stat.S_ISLNK(pst.st_mode) or pst.st_uid != os.geteuid():
        raise OSError(f"{path.parent} is not a folder you own")
    flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | (os.O_APPEND if append else os.O_TRUNC)
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, text.encode())
    finally:
        os.close(fd)


def load_plan(path: Path) -> dict:
    st = path.lstat()
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ValueError("plan is not a regular file")
    if st.st_uid != os.geteuid():
        raise ValueError("plan is owned by someone else")
    if st.st_mode & 0o022:
        raise ValueError("plan is writable by others")
    data = json.loads(path.read_text())
    if data.get("version") != PLAN_VERSION:
        raise ValueError("plan was written by another version of this script")
    return data


def selected_scanners(args) -> list[str]:
    only = split_ids(getattr(args, "only", None)) or [s for s in SCANNERS if s != "ci"]
    bad = [s for s in only if s not in SCANNERS]
    if bad:
        raise SystemExit(f"unknown scanner(s): {', '.join(bad)} (choose from {', '.join(SCANNERS)})")
    if getattr(args, "ci", False) and "ci" not in only and not getattr(args, "only", None):
        only.append("ci")
    if "ci" in only and not getattr(args, "ci", False):
        only.remove("ci")
    return only


def print_items(ctx: Ctx, items: list[Item], limit: int) -> None:
    by_cat: dict[str, list[Item]] = {}
    for it in items:
        by_cat.setdefault(it.category, []).append(it)
    rank = {"safe": 0, "ask": 1, "keep": 2}
    for cat in ORDER:
        its = by_cat.get(cat)
        if not its:
            continue
        ibi, title = CATEGORIES[cat]
        counts = {m: sum(1 for i in its if i.mark == m) for m in ("safe", "ask", "keep")}
        total = sum(i.size for i in its if i.mark != "keep")
        how = "report only" if all(i.kind == "none" for i in its) else \
            ("item by item" if ibi else "by category or item")
        cs = ", ".join(f"{n} {m}" for m, n in counts.items() if n)
        print(f"== {cat}: {title} [{cs}] {fmt_size(total)} ({how})")
        its.sort(key=lambda i: (rank[i.mark], -i.size, i.title))
        shown = 0
        hidden_keep = 0
        for it in its:
            if it.mark == "keep" and shown >= limit:
                hidden_keep += 1
                continue
            if shown >= limit:
                continue
            shown += 1
            print(f"  {it.id:<26} {it.mark:<4} {fmt_size(it.size):>10} {fmt_age(it.age_days):>6}  {it.title[:70]}")
            if it.reason:
                print(f"      {it.reason[:160]}")
            for w in it.warnings[:3]:
                print(f"      ! {w[:160]}")
        rest = len(its) - shown
        if rest:
            print(f"  ... {rest} more ({hidden_keep} keep); see --json or --limit")


# -------------------------------------------------------------- apply

def _item_fs(it: Item) -> str | None:
    if it.kind in ("gh-artifact", "ghcr-version", "git-remote-branch", "none"):
        return None
    p = it.params.get("fs") or (it.params.get("paths") or [None])[0] or it.params.get("path") \
        or it.params.get("repo")
    if it.kind.startswith("docker") or it.params.get("docker"):
        return mount_of("/var/lib/docker")
    return mount_of(p) if p else "/"


def _repo_branch(repo: Path, branch: str) -> dict | None:
    for b in list_branches(repo):
        if b["name"] == branch:
            return b
    return None


def v_paths(ctx: Ctx, it: Item) -> str | None:
    p = it.params
    live = [x for x in p.get("paths", []) if os.path.lexists(x)]
    if not live:
        return "already gone"
    if len(live) < len(p["paths"]) and not p.get("skip_missing"):
        return "some paths are gone since the scan"
    for x in live:
        why = path_refusal(x, ctx)
        if why:
            return f"{ctx.short(x)}: {why}"
        if not p.get("skip_missing"):
            users = ctx.procs.users(x)
            if users:
                return f"{ctx.short(x)} is in use by " + ", ".join(users[:2])
    days = p.get("min_age_days")
    if days and not p.get("skip_missing"):
        for x in live:
            if ctx.now - inspect_tree(x).newest < days * DAY:
                return f"{ctx.short(x)} changed since the scan"
    check = p.get("check")
    if check == "artifact":
        return artifact_check(ctx, Path(p["repo"]), Path(live[0]), p["artifact_days"])
    if check == "stale-repo":
        repo = Path(live[0])
        if ctx.offline:
            return "needs the network to verify the remote (drop --offline)"
        fails, soft, facts = stale_repo_check(ctx, repo, p["repo_days"], fetched=fetch_prune(repo))
        if fails:
            return "; ".join(fails[:3])
        if facts["head"] != p.get("head"):
            return "HEAD moved since the scan"
        if soft and not (p.get("allow_ignored") and it.id in ctx.allow_ignored):
            return "; ".join(soft) + f" (needs --allow-ignored {it.id} at scan and apply)"
    if check == "old-version":
        for c in version_candidates(ctx, p["tool"], p.get("days", 30)):
            if c["key"] == p["key"]:
                return f"now kept: {c['keep']}" if c["keep"] else None
        return "no longer found"
    return None


def x_paths(ctx: Ctx, it: Item) -> tuple[int, str | None]:
    allow = bool(it.params.get("allow_ignored")) and it.id in ctx.allow_ignored
    freed, errs = 0, []
    days = it.params.get("min_age_days")
    for x in it.params.get("paths", []):
        if not os.path.lexists(x):
            continue
        if it.params.get("skip_missing"):
            if ctx.procs.users(x):
                continue
            if days and ctx.now - os.lstat(x).st_mtime < days * DAY:
                continue
        f, err = remove_path(x, ctx, allow_secrets=allow)
        freed += f
        if err:
            errs.append(f"{ctx.short(x)}: {err}")
    return freed, ("; ".join(errs[:3]) if errs else None)


def d_paths(ctx: Ctx, it: Item) -> list[str]:
    ps = it.params.get("paths", [])
    lines = [f"delete {ctx.short(x)}" for x in ps[:10]]
    if len(ps) > 10:
        lines.append(f"... and {len(ps) - 10} more files (--json lists all)")
    return lines


_NAME = r"[A-Za-z0-9][A-Za-z0-9_.+@:/\-]*"
_SIZE = r"\d+[KMGT]?"
# (sudo, docker, argv pattern). Plan argv must match one exactly.
CMD_ALLOW: list[tuple[bool, bool, list[str]]] = [
    (False, False, ["npm", "cache", "clean", "--force"]),
    (False, False, ["pnpm", "store", "prune"]),
    (False, False, ["yarn", "cache", "clean"]),
    (False, False, ["pip3?", "cache", "purge"]),
    (False, False, ["uv", "cache", "prune"]),
    (False, False, ["uv", "cache", "clean"]),
    (False, False, ["go", "clean", "-cache"]),
    (False, False, ["go", "clean", "-modcache"]),
    (False, False, ["brew", "cleanup", "--prune=all", "-s"]),
    (False, False, ["rustup", "toolchain", "uninstall", _NAME]),
    (True, False, ["journalctl", "--vacuum-size=" + _SIZE]),
    (True, False, ["apt-get", "clean"]),
    (True, False, ["apt-get", "autoremove", "--purge", "-y"]),
    (True, False, ["snap", "remove", _NAME, r"--revision=\d+"]),
    (False, True, ["image", "prune", "-f", "--filter", "until=6h"]),
    (False, True, ["builder", "prune", "-f", "--filter", "until=6h"]),
    (False, True, ["buildx", "prune", "-f", "--builder", _NAME, "--filter", "until=6h"]),
    (False, True, ["network", "prune", "-f", "--filter", "until=6h"]),
]


def cmd_allowed(params: dict) -> bool:
    argv = params.get("argv")
    if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
        return False
    for sudo, docker, pat in CMD_ALLOW:
        if bool(params.get("sudo")) == sudo and bool(params.get("docker")) == docker \
                and len(pat) == len(argv) and all(re.fullmatch(x, a) for x, a in zip(pat, argv, strict=True)):
            return True
    return False


def safe_name(value) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(_NAME, value))


def _argv(ctx: Ctx, it: Item) -> list[str]:
    p = it.params
    if p.get("docker"):
        return [*(ctx.docker or ["docker"]), *p["argv"]]
    return ctx.sudo(p["argv"]) if p.get("sudo") else list(p["argv"])


def v_cmd(ctx: Ctx, it: Item) -> str | None:
    p = it.params
    if not cmd_allowed(p):
        return "command is not on the allow-list (edited plan?)"
    if p.get("docker"):
        if not ctx.docker:
            return "docker is not reachable"
    elif not shutil.which(p["argv"][0]):
        return f"{p['argv'][0]} is not installed"
    if p.get("sudo") and not ctx.sudo_ok:
        return "needs passwordless sudo (sudo -n)"
    for kind, value in p.get("keep_keys", []):
        hit = ctx.keep.match(kind, value)
        if hit:
            return f"in keep list ({hit})"
    check = p.get("check")
    if check == "apt-autoremove":
        now = apt_autoremove_list()
        if now != p.get("packages"):
            return "the autoremove list changed since the scan; rescan"
    elif check == "snap-rev":
        # Judge what the command will remove, not the labels beside it.
        argv = p["argv"]
        if len(argv) != 4 or argv[:2] != ["snap", "remove"] or not argv[3].startswith("--revision="):
            return "unexpected snap command"
        name, rev = argv[2], argv[3].split("=", 1)[1]
        if (name, rev) not in (snap_disabled() or []):
            return f"snap {name} revision {rev} is no longer disabled or present"
    elif check == "old-version":
        for c in version_candidates(ctx, p["tool"]):
            if c["key"] == p["key"]:
                return f"now kept: {c['keep']}" if c["keep"] else None
        return "no longer found"
    return None


def x_cmd(ctx: Ctx, it: Item) -> tuple[int, str | None]:
    if not cmd_allowed(it.params):
        return 0, "command is not on the allow-list"
    r = run(_argv(ctx, it), timeout=LONG_TIMEOUT)
    if r.returncode != 0:
        return 0, f"exit {r.returncode}: {last_line(r.stderr or r.stdout)}"
    return it.size, None


def d_cmd(ctx: Ctx, it: Item) -> list[str]:
    return ["run: " + " ".join(_argv(ctx, it))]


def _helper(ctx: Ctx, *args: str) -> list[str]:
    return ctx.sudo([sys.executable, "-I", str(SCRIPT), *args])


def v_root_delete(ctx: Ctx, it: Item) -> str | None:
    if not ctx.sudo_ok:
        return "needs passwordless sudo (sudo -n)"
    live = [x for x in it.params["paths"] if os.path.lexists(x)]
    if not live:
        return "already gone"
    for x in live:
        why = root_delete_refusal(x, procs=ctx.procs)
        if why:
            return f"{x}: {why}"
    return None


def x_root_delete(ctx: Ctx, it: Item) -> tuple[int, str | None]:
    live = [x for x in it.params["paths"] if os.path.lexists(x)]
    freed, errs = 0, []
    for i in range(0, len(live), 200):
        r = run(_helper(ctx, "_root-delete", *live[i:i + 200]), timeout=LONG_TIMEOUT)
        if r.returncode not in (0, 1):
            errs.append(f"helper exit {r.returncode}: {last_line(r.stderr)}")
            continue
        try:
            res = json.loads(r.stdout.strip().splitlines()[-1])
            freed += int(res.get("freed", 0))
            errs += res.get("errors", [])
        except (ValueError, IndexError):
            if r.returncode == 0:
                freed += it.size * len(live[i:i + 200]) // max(1, len(live))
    return freed, ("; ".join(errs[:3]) if errs else None)


def d_root_delete(ctx: Ctx, it: Item) -> list[str]:
    ps = it.params["paths"]
    lines = [f"run: {' '.join(ctx.sudo(['<this script>', '_root-delete']))} PATHS"]
    lines += [f"delete {x}" for x in ps[:10]]
    if len(ps) > 10:
        lines.append(f"... and {len(ps) - 10} more files (--json lists all)")
    return lines


def v_branch(ctx: Ctx, it: Item) -> str | None:
    p = it.params
    repo = Path(p["repo"])
    if not (repo / ".git").exists():
        return "repo is gone"
    for kind, value in p.get("keep_keys", []):
        if (hit := ctx.keep.match(kind, value)):
            return f"in keep list ({hit})"
    b = _repo_branch(repo, p["branch"])
    if not b:
        return "branch is gone"
    if b["sha"] != p["sha"]:
        return "branch tip moved since the scan"
    if b["worktree"]:
        return "branch is checked out"
    fetch_ok = None
    if not ctx.offline and origin_url(repo):
        fk = ("fetched", str(repo))
        if fk not in ctx._pr_cache:
            ctx._pr_cache[fk] = fetch_prune(repo)
        fetch_ok = ctx._pr_cache[fk]
        if not fetch_ok:
            return "fetch failed: cannot verify that its work is pushed"
        b = _repo_branch(repo, p["branch"]) or b
    default_ref, default_name = repo_default(repo)
    if p["branch"] == default_name:
        return "refusing the default branch"
    res = classify_branch(ctx, repo, default_ref, b, fetch_ok)
    if not res or res[0] == "keep":
        return "no longer counts as merged" + (f": {res[1]}" if res else "")
    return None


def x_branch(ctx: Ctx, it: Item) -> tuple[int, str | None]:
    r = git(it.params["repo"], "branch", "-D", "--", it.params["branch"])
    return 0, None if r.returncode == 0 else last_line(r.stderr)


def v_worktree(ctx: Ctx, it: Item) -> str | None:
    p = it.params
    repo, path = Path(p["repo"]), Path(p["path"])
    why = path_refusal(path, ctx)
    if why:
        return why
    for kind, value in p.get("keep_keys", []):
        if (hit := ctx.keep.match(kind, value)):
            return f"in keep list ({hit})"
    wt = next((w for w in list_worktrees(repo) if os.path.realpath(w["path"]) == os.path.realpath(path)), None)
    if not wt:
        return "no longer a worktree of that repo"
    if wt.get("sha") != p["sha"]:
        return "worktree HEAD moved since the scan"
    users = ctx.procs.users(path)
    if users:
        return "in use by " + ", ".join(users[:2])
    default_ref, _ = repo_default(repo)
    mark, reason, _w = classify_worktree(ctx, repo, default_ref, wt)
    return None if mark != "keep" else reason


def x_worktree(ctx: Ctx, it: Item) -> tuple[int, str | None]:
    r = git(it.params["repo"], "worktree", "remove", "--", it.params["path"])
    return (it.size, None) if r.returncode == 0 else (0, last_line(r.stderr))


def v_wt_prune(ctx: Ctx, it: Item) -> str | None:
    out = git_out(it.params["repo"], "worktree", "prune", "--dry-run", "-v")
    return None if out and out.strip() else "nothing to prune"


def x_wt_prune(ctx: Ctx, it: Item) -> tuple[int, str | None]:
    r = git(it.params["repo"], "worktree", "prune")
    return 0, None if r.returncode == 0 else last_line(r.stderr)


def v_remote_branch(ctx: Ctx, it: Item) -> str | None:
    p = it.params
    repo = Path(p["repo"])
    if ctx.offline:
        return "needs the network (drop --offline)"
    for kind, value in p.get("keep_keys", []):
        if (hit := ctx.keep.match(kind, value)):
            return f"in keep list ({hit})"
    r = git(repo, "ls-remote", "origin", f"refs/heads/{p['branch']}", timeout=NET_TIMEOUT)
    if r.returncode != 0:
        return "cannot reach origin"
    if not r.stdout.strip():
        return "remote branch is already gone"
    if r.stdout.split()[0] != p["sha"]:
        return "remote branch moved since the scan"
    head = git(repo, "ls-remote", "--symref", "origin", "HEAD", timeout=NET_TIMEOUT).stdout
    m = re.search(r"ref: refs/heads/(\S+)\s+HEAD", head)
    if m and m.group(1) == p["branch"]:
        return "refusing the default branch"
    if not fetch_prune(repo):
        return "fetch failed"
    default_ref, _ = repo_default(repo)
    if not default_ref:
        return "cannot find the default branch"
    date = git_out(repo, "log", "-1", "--format=%ct", p["sha"])
    res = classify_remote_branch(ctx, repo, default_ref, p["branch"], p["sha"],
                                 float(date.strip()) if date and date.strip() else ctx.now,
                                 int(p.get("min_days", 30)))
    if res is None:
        return "no longer counts as merged"
    return None if res[0] == "ask" else res[1]


def x_remote_branch(ctx: Ctx, it: Item) -> tuple[int, str | None]:
    p = it.params
    r = git(p["repo"], "push", f"--force-with-lease=refs/heads/{p['branch']}:{p['sha']}",
            "origin", f":refs/heads/{p['branch']}", timeout=NET_TIMEOUT)
    return 0, None if r.returncode == 0 else last_line(r.stderr)


def _dk(ctx: Ctx, *args: str, timeout=TIMEOUT) -> subprocess.CompletedProcess:
    return run([*(ctx.docker or ["docker"]), *args], timeout=timeout)


def _keep_hit(ctx: Ctx, it: Item) -> str | None:
    for kind, value in it.params.get("keep_keys", []):
        if (hit := ctx.keep.match(kind, value)):
            return f"in keep list ({hit})"
    return None


def v_container(ctx: Ctx, it: Item) -> str | None:
    if not safe_name(it.params.get("id")):
        return "bad container id in the plan"
    if not ctx.docker:
        return "docker is not reachable"
    if (hit := _keep_hit(ctx, it)):
        return hit
    r = _dk(ctx, "inspect", "--format", "{{.State.Running}}", it.params["id"])
    if r.returncode != 0:
        return "container is gone"
    running = r.stdout.strip() == "true"
    if running and not it.params["running"]:
        return "container is running now; it was stopped at scan time"
    return None


def x_container(ctx: Ctx, it: Item) -> tuple[int, str | None]:
    cid = it.params["id"]
    if it.params["running"]:
        r = _dk(ctx, "stop", cid)
        if r.returncode != 0:
            return 0, last_line(r.stderr)
    r = _dk(ctx, "rm", cid)
    return it.size, None if r.returncode == 0 else last_line(r.stderr)


def v_image(ctx: Ctx, it: Item) -> str | None:
    if not safe_name(it.params.get("id")) or not all(safe_name(r) for r in it.params.get("refs", [])):
        return "bad image name in the plan"
    if not ctx.docker:
        return "docker is not reachable"
    if (hit := _keep_hit(ctx, it)):
        return hit
    if _dk(ctx, "image", "inspect", it.params["id"]).returncode != 0:
        return "image is gone"
    for ref in it.params.get("refs", []):
        if (why := _ref_moved(ctx, ref, it.params["id"])):
            return why
    ps = _djson_lines(_dk(ctx, "ps", "--no-trunc", "--format", "{{json .}}").stdout)
    if ps:
        r = _dk(ctx, "inspect", "--format", "{{.Image}}", *[c["ID"] for c in ps])
        if it.params["id"] in r.stdout.split():
            return "now used by a running container"
    return None


def _ref_moved(ctx: Ctx, ref: str, image_id: str) -> str | None:
    """Refusal when a tag no longer points at the scanned image (rebuilt?)."""
    r = _dk(ctx, "image", "inspect", "--format", "{{.Id}}", ref)
    if r.returncode != 0:
        return f"tag {ref} is gone"
    if r.stdout.strip() != image_id:
        return f"tag {ref} now points at another image (rebuilt since the scan?)"
    return None


def x_image(ctx: Ctx, it: Item) -> tuple[int, str | None]:
    refs = it.params["refs"] or [it.params["id"]]
    for ref in refs:
        if ref != it.params["id"] and (why := _ref_moved(ctx, ref, it.params["id"])):
            return 0, why
        r = _dk(ctx, "image", "rm", ref)
        if r.returncode != 0:
            return 0, last_line(r.stderr)
    return it.size, None


def v_volume(ctx: Ctx, it: Item) -> str | None:
    n = it.params["name"]
    if not safe_name(n):
        return "bad volume name in the plan"
    if not ctx.docker:
        return "docker is not reachable"
    if re.match(r"^buildx_buildkit_.+_state$", n):
        return "refusing a buildx builder volume: prune the builder instead"
    if (hit := _keep_hit(ctx, it)):
        return hit
    if _dk(ctx, "volume", "inspect", n).returncode != 0:
        return "volume is gone"
    if _dk(ctx, "ps", "-a", "-q", "--filter", f"volume={n}").stdout.strip():
        return "now used by a container"
    return None


def x_volume(ctx: Ctx, it: Item) -> tuple[int, str | None]:
    r = _dk(ctx, "volume", "rm", it.params["name"])
    return it.size, None if r.returncode == 0 else last_line(r.stderr)


def v_builder(ctx: Ctx, it: Item) -> str | None:
    if not safe_name(it.params.get("name")):
        return "bad builder name in the plan"
    if not ctx.docker:
        return "docker is not reachable"
    if (hit := _keep_hit(ctx, it)):
        return hit
    names = [b.get("Name") for b in _djson_lines(_dk(ctx, "buildx", "ls", "--format", "{{json .}}").stdout)]
    return None if it.params["name"] in names else "builder is gone"


def x_builder(ctx: Ctx, it: Item) -> tuple[int, str | None]:
    r = _dk(ctx, "buildx", "rm", it.params["name"])
    return it.size, None if r.returncode == 0 else last_line(r.stderr)


def d_docker(ctx: Ctx, it: Item) -> list[str]:
    d = " ".join(ctx.docker or ["docker"])
    p = it.params
    return {"docker-container": ([f"run: {d} stop {p.get('id', '')[:12]}"] if p.get("running") else [])
            + [f"run: {d} rm {p.get('id', '')[:12]}"],
            "docker-image": [f"run: {d} image rm {r}" for r in (p.get("refs") or [p.get("id", "")])],
            "docker-volume": [f"run: {d} volume rm {p.get('name')}"],
            "docker-builder": [f"run: {d} buildx rm {p.get('name')}"]}[it.kind]


def _live_artifacts(it: Item) -> list[dict] | None:
    current = repo_artifacts(it.params["repo"])
    if current is None:
        return None
    wanted = set(it.params["artifact_ids"])
    return [a for a in current if a["id"] in wanted and not a["expired"]]


def v_gh_artifact(ctx: Ctx, it: Item) -> str | None:
    if ctx.offline:
        return "needs the network"
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", str(it.params.get("repo"))) or \
            not all(isinstance(a, int) for a in it.params.get("artifact_ids", [])):
        return "bad repo or artifact id in the plan"
    if (hit := _keep_hit(ctx, it)):
        return hit
    live = _live_artifacts(it)
    if live is None:
        return "cannot list the artifacts"
    return None if live else "all those artifacts are gone or expired"


def x_gh_artifact(ctx: Ctx, it: Item) -> tuple[int, str | None]:
    freed, errs = 0, []
    for a in _live_artifacts(it) or []:
        r = run(["gh", "api", "-X", "DELETE", f"repos/{it.params['repo']}/actions/artifacts/{a['id']}"],
                timeout=NET_TIMEOUT)
        if r.returncode == 0:
            freed += a["size"]
        else:
            errs.append(f"{a['id']}: {last_line(r.stderr)}")
    return freed, ("; ".join(errs[:3]) if errs else None)


def v_ghcr(ctx: Ctx, it: Item, fetch=None) -> str | None:
    if ctx.offline:
        return "needs the network"
    p = it.params
    if not isinstance(p.get("version_id"), int) or not safe_name(p.get("login")) \
            or not safe_name(p.get("package")):
        return "bad package or version id in the plan"
    versions = ghcr_versions(p["package"])
    if versions is None:
        return "cannot list the package versions"
    v = next((x for x in versions if x["id"] == p["version_id"]), None)
    if not v:
        return "version is gone"
    if v["tags"] or v["name"] != p["digest"]:
        return "version is tagged now"
    if fetch is None:
        token = run(["gh", "auth", "token"], timeout=30).stdout.strip()
        fetch = GhcrFetcher(p["login"], p["package"], p["login"], token)
    mark, reason = ghcr_classify(versions, fetch)[v["id"]]
    return None if mark == "ask" else reason


def x_ghcr(ctx: Ctx, it: Item) -> tuple[int, str | None]:
    q = urllib.parse.quote(it.params["package"], safe="")
    r = run(["gh", "api", "-X", "DELETE", f"user/packages/container/{q}/versions/{it.params['version_id']}"],
            timeout=NET_TIMEOUT)
    return 0, None if r.returncode == 0 else last_line(r.stderr)


def v_regrow_journald(ctx: Ctx, it: Item) -> str | None:
    if not re.fullmatch(_SIZE, str(it.params.get("size"))):
        return "bad size in the plan"
    if not ctx.sudo_ok:
        return "needs passwordless sudo (sudo -n)"
    cur = journald_setting()
    return f"SystemMaxUse is already set ({cur})" if cur else None


def x_regrow_journald(ctx: Ctx, it: Item) -> tuple[int, str | None]:
    r = run(_helper(ctx, "_root-journald", it.params["size"]), timeout=60)
    if r.returncode != 0:
        return 0, last_line(r.stderr or r.stdout)
    r = run(ctx.sudo(["systemctl", "restart", "systemd-journald"]), timeout=120)
    return 0, None if r.returncode == 0 else "wrote the drop-in, but restarting journald failed: " + last_line(r.stderr)


def v_regrow_docker(ctx: Ctx, it: Item) -> str | None:
    if not re.fullmatch(_SIZE, str(it.params.get("size"))):
        return "bad size in the plan"
    if not ctx.sudo_ok:
        return "needs passwordless sudo (sudo -n)"
    _e, cur, err = docker_gc_setting()
    return err or (f"builder settings already present ({cur})" if cur else None)


def x_regrow_docker(ctx: Ctx, it: Item) -> tuple[int, str | None]:
    r = run(_helper(ctx, "_root-docker-gc", it.params["size"]), timeout=60)
    return 0, None if r.returncode == 0 else last_line(r.stderr or r.stdout)


def d_regrow(ctx: Ctx, it: Item) -> list[str]:
    if it.kind == "regrow-journald":
        return [f"write /{JOURNALD_DROPIN}: [Journal] SystemMaxUse={it.params['size']}",
                "run: " + " ".join(ctx.sudo(["systemctl", "restart", "systemd-journald"]))]
    return [f"add to /etc/docker/daemon.json: builder.gc = enabled, defaultKeepStorage {it.params['size']}B",
            "(backup kept; restart Docker yourself to apply)"]


KINDS = {
    "paths": (v_paths, x_paths, d_paths),
    "cmd": (v_cmd, x_cmd, d_cmd),
    "root-delete": (v_root_delete, x_root_delete, d_root_delete),
    "git-branch": (v_branch, x_branch,
                   lambda c, i: [f"run: git -C {c.short(i.params['repo'])} branch -D {i.params['branch']}"]),
    "git-worktree": (v_worktree, x_worktree,
                     lambda c, i: [f"run: git -C {c.short(i.params['repo'])} worktree remove {c.short(i.params['path'])}"]),
    "git-worktree-prune": (v_wt_prune, x_wt_prune,
                           lambda c, i: [f"run: git -C {c.short(i.params['repo'])} worktree prune"]),
    "git-remote-branch": (v_remote_branch, x_remote_branch,
                          lambda c, i: [f"run: git -C {c.short(i.params['repo'])} push --force-with-lease="
                                        f"refs/heads/{i.params['branch']}:{i.params['sha'][:12]} origin "
                                        f":refs/heads/{i.params['branch']}"]),
    "docker-container": (v_container, x_container, d_docker),
    "docker-image": (v_image, x_image, d_docker),
    "docker-volume": (v_volume, x_volume, d_docker),
    "docker-builder": (v_builder, x_builder, d_docker),
    "gh-artifact": (v_gh_artifact, x_gh_artifact,
                    lambda c, i: [f"run: gh api -X DELETE repos/{i.params['repo']}/actions/artifacts/ID"
                                  f" for {len(i.params['artifact_ids'])} artifact(s)"]),
    "ghcr-version": (v_ghcr, x_ghcr,
                     lambda c, i: [f"run: gh api -X DELETE user/packages/container/{i.params['package']}/versions/{i.params['version_id']}"]),
    "regrow-journald": (v_regrow_journald, x_regrow_journald, d_regrow),
    "regrow-docker-gc": (v_regrow_docker, x_regrow_docker, d_regrow),
}


def select_items(items: dict[str, Item], ids: list[str], cats: list[str]
                 ) -> tuple[list[Item], list[str], list[Item]]:
    """(chosen, errors, skipped). --category never takes an item with
    warnings (it may be in use elsewhere); those need --ids."""
    errors, chosen, skipped = [], {}, {}
    for i in ids:
        it = items.get(i)
        if not it:
            errors.append(f"unknown id: {i}")
        elif it.mark == "keep":
            errors.append(f"{i} is marked keep and can never be applied ({it.reason[:80]})")
        elif it.kind not in KINDS:
            errors.append(f"{i} is report only")
        else:
            chosen[i] = it
    for c in cats:
        if c not in CATEGORIES:
            errors.append(f"unknown category: {c}")
            continue
        if CATEGORIES[c][0]:
            errors.append(f"category {c} is item by item: name its ids with --ids")
            continue
        for it in items.values():
            if it.category == c and it.mark in ("safe", "ask") and it.kind in KINDS:
                if it.warnings and it.id not in ids:
                    skipped[it.id] = it
                else:
                    chosen[it.id] = it
    res = sorted(chosen.values(), key=lambda it: (ORDER.index(it.category), it.id))
    return res, errors, sorted(skipped.values(), key=lambda it: it.id)


def log_removal(ctx: Ctx, it: Item, freed: int) -> None:
    rec = {"time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "id": it.id, "category": it.category,
           "what": it.title, "size": freed or it.size, "recover": it.recover}
    path = ctx.log_path
    try:
        write_private(path, json.dumps(rec) + "\n", append=True)
    except OSError as exc:
        print(f"  (could not write the removal log: {exc})", file=sys.stderr)


def cmd_apply(args) -> int:
    try:
        plan = load_plan(Path(args.plan))
    except (OSError, ValueError) as exc:
        print(f"error: cannot use plan {args.plan}: {exc}", file=sys.stderr)
        return 2
    ctx = Ctx(args)
    ctx.offline = args.offline
    ctx.log_path = Path(args.log_file).expanduser() if args.log_file else ctx.default_log_path()
    items = {d["id"]: Item(**d) for d in plan["items"]}
    chosen, errors, skipped = select_items(items, split_ids(args.ids), split_ids(args.category))
    if errors:
        for e in errors:
            print(f"error: {e}", file=sys.stderr)
        return 2
    if skipped:
        print(f"Skipped {len(skipped)} item(s) with warnings; name them with --ids if you are sure:")
        for it in skipped:
            print(f"  {it.id}  {it.title[:60]}  ! {it.warnings[0][:80]}")
    if not chosen:
        print("Nothing selected. Name items with --ids or a category with --category.", file=sys.stderr)
        return 2
    age_h = (ctx.now - plan.get("created", ctx.now)) / 3600
    dry = not args.yes
    out = []
    if dry:
        print("DRY RUN: nothing is removed. Re-run with --yes to act.")
    if age_h > 24:
        print(f"Note: the plan is {age_h:.0f} hours old; every item is checked again anyway.")
    if not ctx.offline:
        # Warm the network caches in parallel; validation then hits the cache.
        brs = [it for it in chosen if it.kind == "git-branch"]
        def _warm(it):
            repo = Path(it.params["repo"])
            if (repo / ".git").exists() and origin_url(repo):
                fk = ("fetched", str(repo))
                if fk not in ctx._pr_cache:
                    ctx._pr_cache[fk] = fetch_prune(repo)
                pr_heads(ctx, repo, it.params["branch"])
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda i: _safe(_warm, i), brs))
    fs_first: dict[str, int | None] = {}
    fs_last: dict[str, int | None] = {}
    removed = 0
    for it in chosen:
        validate, execute, describe = KINDS[it.kind]
        lines = describe(ctx, it)
        res = {"id": it.id, "category": it.category, "title": it.title, "estimate": it.size,
               "actions": [ln for ln in lines if not ln.startswith(("delete ", "... and "))]}
        if it.params.get("paths"):
            res["paths"] = it.params["paths"]
        print(f"[{it.id}] {it.title} ({it.mark}, {fmt_size(it.size)})")
        for line in lines:
            print(f"    {line}")
        hit = ctx.keep.match_item(it)
        try:
            why = f"in keep list ({hit})" if hit else validate(ctx, it)
        except Exception as exc:
            why = f"check failed: {exc}"
        if why:
            print(f"    REFUSED: {why}")
            res.update(status="refused", why=why)
            out.append(res)
            continue
        if dry:
            print("    would apply (checks passed)")
            res["status"] = "dry-run"
            out.append(res)
            continue
        fs = _item_fs(it)
        before = free_bytes(fs) if fs else None
        if fs and fs not in fs_first:
            fs_first[fs] = before
        try:
            ret = execute(ctx, it)  # (freed, error) or (freed, error, skipped notes)
            freed, err = ret[0], ret[1]
            notes = list(ret[2]) if len(ret) > 2 and ret[2] else []
        except Exception as exc:
            freed, err, notes = 0, f"error: {exc}", []
        after = free_bytes(fs) if fs else None
        if fs:
            fs_last[fs] = after
        delta = (after - before) if (before is not None and after is not None) else None
        res.update(freed=freed, measured=delta)
        for n in notes[:5]:
            print(f"    skipped: {n}")
        if len(notes) > 5:
            print(f"    skipped: ... and {len(notes) - 5} more (--json lists all)")
        if notes:
            res["skipped"] = notes
        if err:
            print(f"    FAILED: {err}")
            res.update(status="failed", why=err)
        else:
            removed += 1
            dtxt = f"; free space on {fs} {'+' if (delta or 0) >= 0 else ''}{fmt_size(delta)}" if delta is not None else ""
            print(f"    OK: freed about {fmt_size(freed or it.size)}{dtxt}")
            res["status"] = "ok"
            log_removal(ctx, it, freed)
        out.append(res)
    trim = None
    if not dry and removed and ctx.virtualised() and ctx.sudo_ok and shutil.which("fstrim"):
        r = run(ctx.sudo(["fstrim", "-v", "/"]), timeout=LONG_TIMEOUT)
        trim = last_line(r.stdout) if r.returncode == 0 else f"failed: {last_line(r.stderr)}"
    # Summary
    print("== Summary")
    cats: dict[str, list[int]] = {}
    for r in out:
        if r.get("status") == "ok":
            c = cats.setdefault(r["category"], [0, 0])
            c[0] += r.get("freed") or r["estimate"]
            c[1] += r.get("measured") or 0
    for c, (est, meas) in cats.items():
        print(f"  {c:<18} freed about {fmt_size(est):>10}; measured on disk {fmt_size(meas)}")
    for fs, b in fs_first.items():
        print(f"  free space on {fs}: {fmt_size(b)} -> {fmt_size(fs_last.get(fs))}")
    if trim:
        print(f"  fstrim /: {trim}")
    n_ref = sum(1 for r in out if r["status"] == "refused")
    n_fail = sum(1 for r in out if r["status"] == "failed")
    print(f"  {'checked' if dry else 'done'}: {len(out)} item(s), refused {n_ref}, failed {n_fail}")
    if not dry and removed:
        print(f"  removal log: {ctx.short(ctx.log_path)}")
    if args.json:
        print(json.dumps({"dry_run": dry, "results": out, "fstrim": trim}, indent=1))
    return 1 if (n_ref or n_fail) else 0


# --------------------------------------------------------- entry points

SCAN_FUNCS = {"caches": scan_caches, "docker": scan_docker, "versions": scan_versions,
              "system": scan_system, "git": scan_git, "files": scan_files, "ci": scan_ci}


def cmd_report(args) -> int:
    ctx = Ctx(args)
    rep = build_report(ctx)
    if args.json:
        print(json.dumps(rep, indent=1, default=str))
    else:
        print_report(ctx, rep, args.top)
    return 0


def cmd_scan(args) -> int:
    ctx = Ctx(args)
    scanners = selected_scanners(args)
    rep = build_report(ctx) if not args.no_usage else {"filesystems": filesystems(), "notes": [], "docker": None}
    for name in scanners:
        try:
            SCAN_FUNCS[name](ctx)
        except Exception as exc:  # one broken tool must not stop the scan
            ctx.notes.append(f"{name}: scan failed: {type(exc).__name__}: {exc}")
    if not ctx.keep.entries:
        ctx.notes.append(f"keep list: none ({ctx.short(ctx.keep_path)} not found)")
    else:
        ctx.notes.append(f"keep list: {len(ctx.keep.entries)} entries from {ctx.short(ctx.keep_path)}")
    plan_path = Path(args.plan) if args.plan else default_plan_path()
    plan = {"version": PLAN_VERSION, "created": ctx.now, "scanners": scanners,
            "items": [asdict(i) for i in ctx.items], "notes": ctx.notes}
    write_private(plan_path, json.dumps(plan, indent=1))
    if args.json:
        print(json.dumps({"report": rep, "plan": str(plan_path), **plan}, indent=1, default=str))
        return 0
    print_report(ctx, rep, args.top)
    print_items(ctx, ctx.items, args.limit)
    for n in ctx.notes:
        print(f"Note: {n}")
    tot = {m: sum(i.size for i in ctx.items if i.mark == m) for m in ("safe", "ask")}
    print(f"== Totals: safe {fmt_size(tot['safe'])}, ask {fmt_size(tot['ask'])}")
    print(f"Plan: {plan_path}")
    print(f"Next: {Path(sys.argv[0]).name} apply --plan {plan_path} --category CAT | --ids ID,ID  (dry run; add --yes to act)")
    return 0


def _root_main(argv: list[str]) -> int:
    if os.geteuid() != 0:
        print("root helper must run as root", file=sys.stderr)
        return 2
    cmd, rest = argv[0], argv[1:]
    if cmd == "_root-delete":
        res = root_delete(rest)
        print(json.dumps(res))
        return 1 if res["errors"] else 0
    if cmd == "_root-journald" and len(rest) == 1:
        ok, msg = root_write_journald(rest[0])
    elif cmd == "_root-docker-gc" and len(rest) == 1:
        ok, msg = root_write_docker_gc(rest[0])
    else:
        print("bad helper call", file=sys.stderr)
        return 2
    print(msg, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="cleanup_linux.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    def usage_opts(p):
        p.add_argument("--path", default="/", help="where the usage walk starts (default /)")
        p.add_argument("--depth", type=int, default=3, help="folder depth in the report (default 3)")
        p.add_argument("--top", type=int, default=10, help="rows per report list (default 10)")
        p.add_argument("--json", action="store_true", help="full output as JSON")

    rp = sub.add_parser("report", help="disk usage report only")
    usage_opts(rp)
    rp.add_argument("--only", action="append", help=argparse.SUPPRESS)

    sp = sub.add_parser("scan", help="report plus candidates; writes a plan, deletes nothing")
    usage_opts(sp)
    sp.add_argument("--plan", help="where to write the plan (default under $XDG_RUNTIME_DIR or the temp dir)")
    sp.add_argument("--root", action="append", help="folder to search for repos and archives (repeatable; default $HOME)")
    sp.add_argument("--only", action="append", help=f"scanners to run, comma separated: {', '.join(SCANNERS)}")
    sp.add_argument("--offline", action="store_true", help="no git fetch, ls-remote or gh lookups")
    sp.add_argument("--ci", action="store_true", help="also check GitHub Actions artifacts and GHCR (network)")
    sp.add_argument("--ci-repo", action="append", help="limit CI checks to OWNER/NAME (repeatable)")
    sp.add_argument("--keep-file", help="keep list (default ~/.config/claude-cleanup/keep)")
    sp.add_argument("--allow-ignored", action="append", help="offer this stale repo id even with ignored files")
    sp.add_argument("--artifact-days", type=int, default=30)
    sp.add_argument("--download-days", type=int, default=30)
    sp.add_argument("--archive-days", type=int, default=30)
    sp.add_argument("--ai-log-days", type=int, default=30)
    sp.add_argument("--repo-days", type=int, default=90)
    sp.add_argument("--max-depth", type=int, default=5, help="repo search depth under each root (default 5)")
    sp.add_argument("--min-size", type=parse_size, default=MIB, help="skip cache and file items smaller than this (default 1M)")
    sp.add_argument("--journal-keep", type=size_arg, default="500M", help="journal size to keep and cap (default 500M)")
    sp.add_argument("--docker-gc-keep", type=size_arg, default="20G", help="Docker build cache cap (default 20G)")
    sp.add_argument("--limit", type=int, default=8, help="items shown per category (default 8)")
    sp.add_argument("--no-usage", action="store_true", help="skip the folder usage walk")

    ap_ = sub.add_parser("apply", help="act on plan items; a dry run unless --yes")
    ap_.add_argument("--plan", required=True)
    ap_.add_argument("--ids", action="append", help="item ids, comma separated (repeatable)")
    ap_.add_argument("--category", action="append", help="categories (not item-by-item ones), comma separated")
    ap_.add_argument("--yes", action="store_true", help="really remove; without it nothing changes")
    ap_.add_argument("--allow-ignored", action="append", help="confirm a stale repo id allowed at scan")
    ap_.add_argument("--keep-file", help="keep list (default ~/.config/claude-cleanup/keep)")
    ap_.add_argument("--log-file", help="removal log (default ~/.local/state/claude-cleanup/removals.jsonl)")
    ap_.add_argument("--offline", action="store_true", help="skip network checks (items that need them are refused)")
    ap_.add_argument("--json", action="store_true")
    return ap


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0].startswith("_root-"):
        return _root_main(argv)
    if not sys.platform.startswith("linux"):
        print("cleanup_linux.py runs on Linux only. On Windows, use cleanup_windows.py.",
              file=sys.stderr)
        return 2
    args = build_parser().parse_args(argv)
    if args.cmd == "report":
        return cmd_report(args)
    if args.cmd == "scan":
        return cmd_scan(args)
    return cmd_apply(args)


if __name__ == "__main__":
    sys.exit(main())
