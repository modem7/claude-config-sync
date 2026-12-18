#!/usr/bin/env python3
"""linux-run: send Linux-only work to a stateless worker over ssh.

Five verbs, one per call; the worker keeps no Claude state:

  begin                      allocate a session, print its id
  put ID [--src DIR]         send a directory in (tar over ssh)
  exec ID [--image I] ...    run a script or command in a throwaway container
  get ID --dest DIR          bring the session's workdir back
  end ID                     remove the session's containers and workdir

The worker is an ssh alias (`--host` or LINUX_RUN_HOST) whose key is bound to a
forced command that accepts only these verbs: `begin`, `put ID IMAGE`,
`exec ID IMAGE`, `get ID`, `end ID`. Only the `static-vm` backend exists; the
backend name is the seam for a per-session Proxmox backend later.

Standard library only. Nothing in this file names a real host.
"""

from __future__ import annotations

import argparse
import io
import os
import re
import shlex
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ID_RE = re.compile(r"^[0-9a-f]{16}$")
IMAGE_RE = re.compile(r"^[a-z0-9][a-z0-9._/:@-]{0,199}$")
HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@:-]{0,252}$")

DEFAULT_IMAGE = "ubuntu:24.04"
DEFAULT_TIMEOUT = 600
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

    def _argv(self, *remote: str) -> list[str]:
        # "--" keeps the host from ever being read as an ssh option.
        return [*SSH_CMD, *SSH_OPTS, "--", self.host, shlex.join(remote)]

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
            proc = subprocess.run(self._argv("exec", sid, image), input=script,
                                  timeout=timeout)
        except subprocess.TimeoutExpired:
            raise Failure(
                f"exec timed out after {timeout}s; the container may still run "
                f"on the worker until `end {sid}` or the reaper removes it", 124)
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
        backend = make_backend(args.backend, args.host)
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
