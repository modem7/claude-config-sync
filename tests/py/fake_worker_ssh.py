"""A stand-in for ssh that behaves like the worker's forced command.

Called as: fake_worker_ssh.py [-o OPT ...] -- HOST "VERB ARGS". State lives in
$FAKE_WORKER_ROOT. No shell, no docker: `exec` records the script it was given
and exits with $FAKE_EXEC_RC. Every call is appended to calls.jsonl.
"""
import json
import os
import re
import shlex
import shutil
import sys
import tarfile
from pathlib import Path

root = Path(os.environ["FAKE_WORKER_ROOT"])
argv = sys.argv[1:]
sep = argv.index("--")
host, remote = argv[sep + 1], argv[sep + 2]
opts = argv[:sep]
words = shlex.split(remote)
verb, args = words[0], words[1:]
with (root / "calls.jsonl").open("a") as log:
    log.write(json.dumps({"host": host, "opts": opts, "words": words}) + "\n")


def die(msg):
    print(f"fake-worker: {msg}", file=sys.stderr)
    sys.exit(2)


def workdir():
    if not args or not re.fullmatch(r"[0-9a-f]{16}", args[0]):
        die("bad session id")
    d = root / "work" / args[0]
    if not d.is_dir():
        die("no such session")
    return d


if verb == "begin":
    sid = os.environ.get("FAKE_SESSION_ID", "0123456789abcdef")
    (root / "work" / sid).mkdir(parents=True)
    print(sid)
elif verb == "put":
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as tar:
        tar.extractall(workdir(), filter="data")
elif verb == "exec":
    d = workdir()
    script = sys.stdin.buffer.read()
    (root / "last-script").write_bytes(script)
    print("ran:", args[1])
    sys.exit(int(os.environ.get("FAKE_EXEC_RC", "0")))
elif verb == "get":
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as tar:
        tar.add(workdir(), arcname=".")
elif verb == "end":
    shutil.rmtree(root / "work" / args[0], ignore_errors=True)
else:
    die("unknown verb")
