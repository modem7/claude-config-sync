#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""linux-run: send Linux-only work to a stateless worker over ssh.

Five work verbs, one per call, plus `docker` and `doctor`; the worker keeps no Claude state:

  begin                      allocate a session, print its id
  put ID [--src DIR]         send a directory in (tar over ssh)
  exec ID [--image I] ...    run a script or command in a throwaway container
  get ID --dest DIR          bring the session's workdir back
  end ID                     remove the session's containers and workdir
  docker [--src D] [--dest D] -- ARGS
                             begin, put, `docker ARGS` on the worker, get, end
  docker --id ID [--dest D] -- ARGS
                             `docker ARGS` in a session you already `put` to;
                             nothing is ended, so a built image stays until `end`
  doctor [--line [--json]]   check the setup and the worker's health

The worker is an ssh alias (`--host` or LINUX_RUN_HOST) whose key is bound to a
forced command that accepts only these verbs: `begin`, `put ID IMAGE`,
`exec ID IMAGE [SECONDS]`, `docker ID SECONDS`, `get ID`, `end ID`, and the
read-only `status`. Only the `static-vm` backend exists; the
backend name is the seam for a per-session Proxmox backend later.

Standard library only. Nothing in this file names a real host.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

ID_RE = re.compile(r"^[0-9a-f]{16}$")
IMAGE_RE = re.compile(r"^[a-z0-9][a-z0-9._/:@-]{0,199}$")
HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@:-]{0,252}$")

DEFAULT_IMAGE = "ubuntu:24.04"
DEFAULT_TIMEOUT = 600
MAX_JOB_SECONDS = 7200   # the worker clamps to this too
EXEC_GRACE = 30          # the client waits this much longer than the worker
LINE_BUDGET = 5.0        # `doctor --line` total seconds
LOW_DISK_MB = 2048
BACKENDS = ("static-vm",)

# The ssh command; tests replace it. LINUX_RUN_SSH may name another binary.
SSH_CMD = [os.environ.get("LINUX_RUN_SSH") or "ssh"]

SSH_OPTS = [
    "-T",
    "-o", "RequestTTY=no",
    "-o", "ForwardAgent=no",
    "-o", "ClearAllForwardings=yes",
    "-o", "BatchMode=yes",
    "-o", "StrictHostKeyChecking=yes",
    "-o", "ConnectTimeout=15",
    "-o", "ServerAliveInterval=15",
    "-o", "ServerAliveCountMax=4",
]


class Failure(Exception):
    """A problem to report on stderr; the exit code is `code`."""

    def __init__(self, message: str, code: int = 2):
        super().__init__(message)
        self.code = code


def check_id(value: str) -> str:
    if not ID_RE.match(value):
        raise Failure(f"bad session id {value!r}: expected 16 hex digits")
    return value


def check_image(value: str) -> str:
    if not IMAGE_RE.match(value):
        raise Failure(f"bad image name {value!r}")
    return value


def check_host(value: str | None) -> str:
    if not value:
        raise Failure("no worker: pass --host or set LINUX_RUN_HOST")
    if not HOST_RE.match(value):
        raise Failure(f"bad host {value!r}")
    return value


class StaticVm:
    """One long-lived worker VM reached through an ssh alias."""

    def __init__(self, host: str):
        self.host = host

    def _argv(self, *remote: str, connect: int | None = None) -> list[str]:
        # "--" keeps the host from ever being read as an ssh option.
        opts = SSH_OPTS if connect is None else [
            f"ConnectTimeout={connect}" if o == "ConnectTimeout=15" else o
            for o in SSH_OPTS]
        return [*SSH_CMD, *opts, "--", self.host, shlex.join(remote)]

    def begin(self) -> str:
        proc = subprocess.run(self._argv("begin"), capture_output=True,
                              text=True, timeout=60)
        if proc.returncode != 0:
            raise Failure(f"begin failed: {proc.stderr.strip()}", proc.returncode)
        sid = proc.stdout.strip()
        check_id(sid)
        return sid

    def put(self, sid: str, image: str, src: Path, timeout: int) -> int:
        data = pack(src)
        proc = subprocess.run(self._argv("put", sid, image), input=data,
                              capture_output=True, timeout=timeout)
        if proc.returncode != 0:
            raise Failure("put failed: "
                          + proc.stderr.decode(errors="replace").strip(),
                          proc.returncode)
        return len(data)

    def exec(self, sid: str, image: str, script: bytes, timeout: int) -> int:
        try:
            # The worker enforces SECONDS itself (exit 124, container removed);
            # the local wait is longer so that answer arrives first. An old
            # worker ignores the extra word and only the local wait applies.
            proc = subprocess.run(
                self._argv("exec", sid, image, str(min(timeout, MAX_JOB_SECONDS))),
                input=script, timeout=timeout + EXEC_GRACE)
        except subprocess.TimeoutExpired:
            raise Failure(
                f"exec timed out after {timeout}s and the worker did not answer; "
                f"the container may still run until `end {sid}` or the reaper "
                f"removes it", 124)
        return proc.returncode

    def docker(self, sid: str, argv: list[str], timeout: int) -> int:
        # The arguments go on stdin, NUL-terminated, so no shell ever sees them.
        data = b"".join(a.encode() + b"\0" for a in argv)
        try:
            proc = subprocess.run(
                self._argv("docker", sid, str(min(timeout, MAX_JOB_SECONDS))),
                input=data, timeout=timeout + EXEC_GRACE)
        except subprocess.TimeoutExpired:
            raise Failure(
                f"docker timed out after {timeout}s and the worker did not answer; "
                f"run `end {sid}` to remove what it left", 124)
        return proc.returncode

    def get(self, sid: str, dest: Path, timeout: int) -> int:
        with tempfile.TemporaryFile() as spool:
            proc = subprocess.run(self._argv("get", sid), stdout=spool,
                                  stderr=subprocess.PIPE, timeout=timeout)
            if proc.returncode != 0:
                raise Failure("get failed: "
                              + proc.stderr.decode(errors="replace").strip(),
                              proc.returncode)
            spool.seek(0)
            return unpack(spool, dest)

    def end(self, sid: str) -> None:
        proc = subprocess.run(self._argv("end", sid), capture_output=True,
                              text=True, timeout=120)
        if proc.returncode != 0:
            raise Failure(f"end failed: {proc.stderr.strip()}", proc.returncode)


# `egress` (version 3 workers) is deliberately not listed: the worker no longer
# restricts the LAN, so it is dropped like any unknown key and never a failure.
STATUS_ENUMS = {"firstboot": {"done", "incomplete", "running", "failed"}, "docker": {"ok", "down"}}
STATUS_NUMBERS = {"version", "disk_free_mb", "work_dirs"}


def clean(text: str, limit: int = 120) -> str:
    """Printable ASCII only: worker text never reaches a terminal or a model raw."""
    return "".join(ch if " " <= ch <= "~" else "?" for ch in text)[:limit]


def parse_status(text: str) -> dict[str, str]:
    """Known `key=value` lines from the worker's `status`. The worker is not
    trusted: unknown keys are dropped and a value outside the expected set or
    shape becomes `unexpected`, so nothing it sends is echoed."""
    out: dict[str, str] = {}
    for raw in text.splitlines():
        key, eq, value = raw.strip().partition("=")
        value = value.strip()
        if not eq:
            continue
        if key in STATUS_ENUMS:
            out[key] = value if value in STATUS_ENUMS[key] else "unexpected"
        elif key in STATUS_NUMBERS:
            out[key] = value if re.fullmatch(r"[0-9]{1,12}", value) else "unexpected"
    return out


def health_problems(st: dict[str, str]) -> list[tuple[str, str]]:
    """(FAIL|warn, text) for a parsed `status`; empty when healthy."""
    found = []
    if st.get("firstboot") == "running":
        found.append(("FAIL", "first boot is still running (about 2 minutes): "
                              "wait for it to finish and do not reboot the worker"))
    elif st.get("firstboot") != "done":
        found.append(("FAIL", f"first boot is {st.get('firstboot', 'unknown')}: "
                              "rebuild or re-run first-boot on the worker"))
    if st.get("docker") != "ok":
        found.append(("FAIL", f"docker is {st.get('docker', 'unknown')} on the worker"))
    try:
        free = int(st["disk_free_mb"])
        if free < LOW_DISK_MB:
            found.append(("warn", f"worker disk is low: {free} MB free"))
    except (KeyError, ValueError):
        found.append(("warn", "worker status has no usable disk_free_mb"))
    return found


def classify_ssh_failure(stderr: str) -> str:
    low = stderr.lower()
    if "host key verification failed" in low or "remote host identification" in low:
        return "host key not pinned or changed: check known_hosts, do not accept it blindly"
    if "permission denied" in low or "too many authentication" in low:
        return "the worker did not accept this machine's key"
    if "could not resolve" in low:
        return "the ssh alias or host name does not resolve"
    if any(t in low for t in ("timed out", "refused", "no route", "unreachable",
                              "connection closed", "connection reset")):
        return "the worker is not reachable"
    return "ssh failed: " + clean((stderr.strip().splitlines() or ["no message"])[-1])


def native_path(kh: str) -> str:
    """A known_hosts path as this Python can open it. The ssh in Git Bash prints
    `/c/Users/...`, which Windows Python cannot open: turn it into `C:/Users/...`."""
    m = re.fullmatch(r"/([A-Za-z])(/.*)?", kh)
    if os.name == "nt" and m:
        return f"{m.group(1).upper()}:{m.group(2) or '/'}"
    return kh


def host_pinned(name: str, files: list[str], left) -> bool | None:
    """Is `name` in one of the known_hosts files? None when ssh-keygen is missing."""
    keygen = shutil.which("ssh-keygen")
    if not keygen:
        return None
    for kh in files:
        kh = native_path(os.path.expanduser(kh.strip('"')))
        if not os.path.isfile(kh):
            continue
        try:
            r = subprocess.run([keygen, "-F", name, "-f", kh],
                               capture_output=True, timeout=left())
        except (OSError, subprocess.TimeoutExpired):
            continue
        if r.returncode == 0:
            return True
    return False


def run_doctor(host: str | None, line: bool, image: str,
               budget: float | None = None) -> list[tuple[str, str, str]]:
    """Run the checks in order, stopping at the first one that fails.
    Returns (state, name, detail) rows; state is ok, warn or FAIL."""
    rows: list[tuple[str, str, str]] = []
    end = time.monotonic() + (budget if budget is not None else 120.0)

    def left() -> float:
        return max(end - time.monotonic(), 0.5)

    def add(state: str, name: str, detail: str = "") -> None:
        rows.append((state, name, detail))

    if not host:
        add("FAIL", "host", "LINUX_RUN_HOST is not set (pass --host)")
        return rows
    if not HOST_RE.match(host):
        add("FAIL", "host", f"bad host {host!r}")
        return rows
    add("ok", "host", host)
    try:
        g = subprocess.run([*SSH_CMD, "-G", "--", host], capture_output=True,
                           text=True, timeout=left())
    except (OSError, subprocess.TimeoutExpired) as exc:
        add("FAIL", "ssh", f"cannot run ssh: {type(exc).__name__}")
        return rows
    if g.returncode != 0:
        add("FAIL", "ssh config", "ssh -G failed: " + clean(g.stderr.strip()))
        return rows
    cfg = {}
    for ln in g.stdout.splitlines():
        k, _, v = ln.partition(" ")
        cfg.setdefault(k.lower(), v.strip())
    add("ok", "ssh config", f"{cfg.get('user', '?')}@{cfg.get('hostname', '?')}")
    if not line and cfg.get("stricthostkeychecking", "ask") not in ("yes", "true"):
        add("warn", "host key policy", "alias lacks StrictHostKeyChecking yes "
            "(linux-run still passes it on the command line)")
    name = cfg.get("hostkeyalias") or cfg.get("hostname") or host
    if cfg.get("port", "22") != "22":
        name = f"[{name}]:{cfg['port']}"
    pinned = host_pinned(name, (cfg.get("userknownhostsfile") or "").split(), left)
    if pinned is None:
        add("warn", "host key", "ssh-keygen not found: not checked directly")
    elif pinned:
        add("ok", "host key", "pinned in known_hosts")
    else:
        add("FAIL", "host key", f"{name} is not in known_hosts; pin it first "
            "(compare the fingerprint with the worker's)")
        return rows
    backend = StaticVm(host)
    connect = max(1, min(15, int(left()) - 1)) if line else None
    try:
        p = subprocess.run(backend._argv("status", connect=connect),
                           capture_output=True, text=True, timeout=left())
    except subprocess.TimeoutExpired:
        add("FAIL", "worker", "no answer in time")
        return rows
    except OSError as exc:
        add("FAIL", "worker", f"cannot run ssh: {type(exc).__name__}")
        return rows
    if p.returncode == 255:
        why = classify_ssh_failure(p.stderr)
        if line and why.startswith("ssh failed: "):  # never echo stderr into a hook line
            why = "ssh failed; run linux-run doctor"
        add("FAIL", "worker", why)
        return rows
    add("ok", "worker", "reachable, key accepted")
    if p.returncode == 0:
        st = parse_status(p.stdout)
        problems = health_problems(st)
        if not problems:
            add("ok", "health", ", ".join(f"{k}={v}" for k, v in st.items()))
        for state, text in problems:
            add(state, "health", text)
        return rows
    if "unknown verb" not in p.stderr.lower():
        add("FAIL", "health", "status failed; run linux-run doctor" if line
            else "status failed: " + clean(p.stderr.strip()))
        return rows
    if line:  # old worker: reachable and key accepted is all a hook needs
        return rows
    add("warn", "health", "old worker without a status verb: probing with a "
        "throwaway session; rebuild the template to get status")
    sid = None
    try:
        sid = backend.begin()
        code = backend.exec(sid, image, b"echo linux-run-doctor\n", 90)
        add("ok" if code == 0 else "FAIL", "probe", f"exec exit {code}")
    except (Failure, subprocess.TimeoutExpired, OSError) as exc:
        add("FAIL", "probe", clean(str(exc)))
    finally:
        if sid:
            try:
                backend.end(sid)
            except (Failure, subprocess.TimeoutExpired, OSError) as exc:
                add("warn", "probe", f"end failed: {clean(str(exc))}")
    return rows


def doctor(args: argparse.Namespace) -> int:
    rows = run_doctor(args.host, args.line, args.image,
                      LINE_BUDGET if args.line else None)
    bad = [r for r in rows if r[0] != "ok"]
    if args.line:
        if bad:
            state, name, detail = bad[0]
            text = f"linux-run worker {clean(args.host or '(unset)', 60)}: {clean(detail)}"
            print(hook_json(text) if args.json else text)
        return 0 if not any(r[0] == "FAIL" for r in rows) else 1
    for state, name, detail in rows:
        print(f"{state:<4}  {name:<16} {detail}".rstrip())
    return 1 if any(r[0] == "FAIL" for r in rows) else 0


def hook_json(line: str) -> str:
    """The line as one SessionStart hook object, ASCII only."""
    return json.dumps({
        "systemMessage": line,
        "hookSpecificOutput": {"hookEventName": "SessionStart",
                               "additionalContext": line},
    })


def make_backend(name: str, host: str) -> StaticVm:
    if name not in BACKENDS:
        raise Failure(f"unknown backend {name!r}; available: {', '.join(BACKENDS)}")
    return StaticVm(check_host(host))


def project_files(src: Path) -> list[Path]:
    """Files to send: tracked plus untracked-not-ignored in a git tree,
    otherwise everything under src (symlinks are skipped either way)."""
    try:
        out = subprocess.run(
            ["git", "-C", str(src), "ls-files", "-z", "-c", "-o",
             "--exclude-standard"],
            capture_output=True, check=True).stdout
        names = [os.fsdecode(n) for n in out.split(b"\0") if n]
        paths = [src / n for n in names]
    except (OSError, subprocess.CalledProcessError):
        print("linux-run: warning: not a git tree (or no git): sending every "
              "file except .git; check for secrets first", file=sys.stderr)
        paths = [p for p in src.rglob("*") if ".git" not in p.relative_to(src).parts]
    return sorted(p for p in paths if p.is_file() and not p.is_symlink())


def pack(src: Path) -> bytes:
    if not src.is_dir():
        raise Failure(f"--src {src} is not a directory")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for path in project_files(src):
            info = tar.gettarinfo(str(path), arcname=path.relative_to(src).as_posix())
            info.uid = info.gid = 0
            if os.name == "nt":  # no exec bit on Windows: keep it for scripts
                with path.open("rb") as head:
                    info.mode = 0o755 if head.read(2) == b"#!" else 0o644
            info.uname = info.gname = ""
            with path.open("rb") as handle:
                tar.addfile(info, handle)
    return buf.getvalue()


def unpack(stream, dest: Path) -> int:
    """Extract a tar stream under dest with the `data` filter: no absolute
    paths, no escapes, no links out of dest, no special files."""
    dest.mkdir(parents=True, exist_ok=True)
    count = 0
    with tarfile.open(fileobj=stream, mode="r|") as tar:
        for member in tar:
            if member.name in (".", "./"):
                continue
            tar.extract(member, path=dest, filter="data")
            count += 1
    return count


def read_script(args: argparse.Namespace) -> bytes:
    if args.file:
        body = sys.stdin.buffer.read() if args.file == "-" else Path(args.file).read_bytes()
        return body.replace(b"\r\n", b"\n")  # CRLF would break sh on the worker
    if not args.command:
        raise Failure("exec needs a command after `--`, or -f FILE (`-` for stdin)")
    return ("set -e\n" + shlex.join(args.command) + "\n").encode()


DOCKER_SUBCOMMANDS = {"build", "run", "images", "ps", "logs"}
# Options that would hand a container the worker itself. The worker refuses
# them too; checking here gives a clear error before anything is sent.
DOCKER_DENIED = {"--privileged", "-v", "--volume", "--mount", "--device",
                 "--cap-add", "--security-opt", "--pid", "--ipc", "--uts",
                 "--userns", "-H", "--host", "--context"}
DOCKER_DENIED_PAIRS = {("--network", "host"), ("--net", "host")}
# A build may only read the sent project and write nothing outside it.
DOCKER_BUILD_DENIED = {"--build-context", "--secret", "--ssh", "--allow", "--output", "-o"}


def check_docker_args(argv: list[str]) -> list[str]:
    """Refuse an argument list the worker would refuse; return it unchanged."""
    if not argv:
        raise Failure("docker needs arguments after `--`, e.g. docker -- build .")
    if argv[0] not in DOCKER_SUBCOMMANDS:
        raise Failure(f"docker {argv[0]!r} is not allowed; use one of "
                      + ", ".join(sorted(DOCKER_SUBCOMMANDS)))
    for i, arg in enumerate(argv):
        name, _, value = arg.partition("=")
        glued = not name.startswith("--") and name[:2] in ("-v", "-H")  # -v/x:/y
        if name in DOCKER_DENIED or glued:
            raise Failure(f"docker option {name!r} is not allowed on the worker")
        nxt = value or (argv[i + 1] if i + 1 < len(argv) else "")
        if (name, nxt) in DOCKER_DENIED_PAIRS:
            raise Failure(f"docker option {name} {nxt} is not allowed on the worker")
    if argv[0] == "build":
        for arg in argv:
            name = arg.partition("=")[0]
            parts = arg.replace("=", "/").split("/")
            if name in DOCKER_BUILD_DENIED or (name.startswith("-o") and not name.startswith("--")):
                raise Failure(f"docker build option {name!r} is not allowed on the worker")
            if arg.startswith("/") or "=/" in arg or ".." in parts:
                raise Failure(f"docker build path {arg!r} is not allowed on the worker")
    if any("\0" in a or "\n" in a for a in argv):
        raise Failure("docker arguments cannot contain newlines or NUL")
    return argv


def run_docker(backend, args: argparse.Namespace) -> int:
    """begin, put, docker, optional get, end: one throwaway docker run.

    With --id the session belongs to the caller: only docker and the optional
    get run, so what a build leaves is there for the next call.
    """
    argv = check_docker_args(args.command)
    if args.id is not None:
        sid = check_id(args.id)
        if args.src is not None:
            raise Failure("--src cannot be used with --id; send files with `put`")
        code = backend.docker(sid, argv, args.timeout)
        if args.dest:
            backend.get(sid, Path(args.dest), args.timeout)
        return code
    sid = backend.begin()
    try:
        backend.put(sid, check_image(args.image), Path(args.src or ".").resolve(), args.timeout)
        code = backend.docker(sid, argv, args.timeout)
        if args.dest:
            backend.get(sid, Path(args.dest), args.timeout)
        return code
    finally:
        try:
            backend.end(sid)
        except Failure as exc:
            print(f"linux-run: {exc}; run `end {sid}` by hand", file=sys.stderr)


def _seconds(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"not a number of seconds: {value!r}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="linux-run", description=__doc__.split("\n\n")[0])
    p.add_argument("--host", default=os.environ.get("LINUX_RUN_HOST"),
                   help="worker ssh alias (default: $LINUX_RUN_HOST)")
    p.add_argument("--backend", default=os.environ.get("LINUX_RUN_BACKEND", "static-vm"),
                   help="backend name (default: static-vm)")
    p.add_argument("--image", default=os.environ.get("LINUX_RUN_IMAGE", DEFAULT_IMAGE),
                   help=f"container image (default: $LINUX_RUN_IMAGE or {DEFAULT_IMAGE})")
    p.add_argument("--timeout", type=_seconds,
                   default=os.environ.get("LINUX_RUN_TIMEOUT", DEFAULT_TIMEOUT),
                   help=f"seconds for put, exec and get (default {DEFAULT_TIMEOUT})")
    sub = p.add_subparsers(dest="verb", required=True)
    sub.add_parser("begin", help="allocate a session and print its id")
    s = sub.add_parser("put", help="send a directory into the session")
    s.add_argument("id")
    s.add_argument("--src", default=".", help="directory to send (default .)")
    s = sub.add_parser("exec", help="run a command or script in a container")
    s.add_argument("id")
    s.add_argument("-f", "--file", help="shell script to run (`-` for stdin)")
    s = sub.add_parser("get", help="fetch the session workdir")
    s.add_argument("id")
    s.add_argument("--dest", required=True, help="local directory to extract into")
    s = sub.add_parser("end", help="remove the session")
    s.add_argument("id")
    s = sub.add_parser("docker", help="run `docker ARGS` on the worker")
    s.add_argument("--id", help="use this session and leave it open (default: a throwaway one)")
    s.add_argument("--src", help="directory to send (default .; not with --id)")
    s.add_argument("--dest", help="fetch the workdir here afterwards")
    s = sub.add_parser("doctor", help="check the setup and the worker's health")
    s.add_argument("--line", action="store_true",
                   help="silent when healthy, else one line; 5 s budget")
    s.add_argument("--json", action="store_true",
                   help="with --line: print the line as a SessionStart hook object")
    return p


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    command: list[str] = []
    if "--" in argv:  # everything after the first `--` is the command to run
        cut = argv.index("--")
        argv, command = argv[:cut], argv[cut + 1:]
    args = build_parser().parse_args(argv)
    args.command = command
    try:
        if args.timeout < 1:
            raise Failure("--timeout must be at least 1")
        if args.verb == "doctor":
            return doctor(args)
        backend = make_backend(args.backend, args.host)
        if args.verb == "docker":
            return run_docker(backend, args)
        if args.verb == "begin":
            print(backend.begin())
            return 0
        sid = check_id(args.id)
        if args.verb == "put":
            size = backend.put(sid, check_image(args.image),
                               Path(args.src).resolve(), args.timeout)
            print(f"sent {size} bytes", file=sys.stderr)
        elif args.verb == "exec":
            if args.file and args.command:
                raise Failure("give a command after `--` or -f FILE, not both")
            return backend.exec(sid, check_image(args.image),
                                read_script(args), args.timeout)
        elif args.verb == "get":
            count = backend.get(sid, Path(args.dest), args.timeout)
            print(f"extracted {count} entries to {args.dest}", file=sys.stderr)
        elif args.verb == "end":
            backend.end(sid)
        return 0
    except Failure as exc:
        print(f"linux-run: {exc}", file=sys.stderr)
        return exc.code
    except (tarfile.TarError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"linux-run: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
