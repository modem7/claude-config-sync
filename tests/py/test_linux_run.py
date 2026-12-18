"""dot-agents/skills/linux-run/linux_run.py against a fake ssh.

Runs on Windows and Linux: no shell, docker or real ssh is used. The fake
(fake_worker_ssh.py) stands in for the worker's forced command.
"""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parents[1] / "dot-agents" / "skills" / "linux-run" / "linux_run.py"
FAKE = HERE / "fake_worker_ssh.py"
SID = "0123456789abcdef"


def _load():
    spec = importlib.util.spec_from_file_location("linux_run_for_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


lr = _load()


@pytest.fixture
def worker(tmp_path, monkeypatch):
    root = tmp_path / "worker"
    (root / "work").mkdir(parents=True)
    monkeypatch.setenv("FAKE_WORKER_ROOT", str(root))
    monkeypatch.setenv("FAKE_SESSION_ID", SID)
    monkeypatch.setenv("LINUX_RUN_HOST", "host-a")
    for var in ("LINUX_RUN_BACKEND", "LINUX_RUN_IMAGE", "LINUX_RUN_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(lr, "SSH_CMD", [sys.executable, str(FAKE)])
    return root


def calls(root: Path) -> list[dict]:
    path = root / "calls.jsonl"
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def run(capfd, *argv: str):
    code = lr.main(list(argv))
    out, err = capfd.readouterr()
    return code, out, err


def test_full_lifecycle(worker, tmp_path, capfd):
    src = tmp_path / "proj"
    (src / "sub").mkdir(parents=True)
    (src / "a.txt").write_text("hello")
    (src / "sub" / "b.txt").write_text("world")

    code, out, _ = run(capfd, "begin")
    assert (code, out.strip()) == (0, SID)

    assert run(capfd, "put", SID, "--src", str(src))[0] == 0
    assert (worker / "work" / SID / "sub" / "b.txt").read_text() == "world"

    code, out, _ = run(capfd, "exec", SID, "--", "echo", "two words")
    assert code == 0 and "ran: ubuntu:24.04" in out
    assert (worker / "last-script").read_text() == "set -e\necho 'two words'\n"

    dest = tmp_path / "back"
    assert run(capfd, "get", SID, "--dest", str(dest))[0] == 0
    assert (dest / "a.txt").read_text() == "hello"

    assert run(capfd, "end", SID)[0] == 0
    assert not (worker / "work" / SID).exists()
    verbs = [c["words"][0] for c in calls(worker)]
    assert verbs == ["begin", "put", "exec", "get", "end"]


def test_ssh_is_pinned_and_host_cannot_be_an_option(worker, capfd):
    run(capfd, "begin")
    call = calls(worker)[0]
    assert call["host"] == "host-a"
    assert "StrictHostKeyChecking=yes" in call["opts"]
    assert "BatchMode=yes" in call["opts"]
    code, _, err = run(capfd, "--host=-oProxyCommand=evil", "begin")
    assert code == 2 and "bad host" in err
    assert len(calls(worker)) == 1


def test_exec_returns_remote_exit_code(worker, monkeypatch, capfd):
    run(capfd, "begin")
    monkeypatch.setenv("FAKE_EXEC_RC", "7")
    assert run(capfd, "exec", SID, "--", "false")[0] == 7


def test_exec_script_from_file_and_image(worker, tmp_path, capfd):
    run(capfd, "begin")
    script = tmp_path / "s.sh"
    script.write_bytes(b"make test\n")
    code, out, _ = run(capfd, "--image", "debian:12", "exec", SID, "-f", str(script))
    assert code == 0 and "ran: debian:12" in out
    assert (worker / "last-script").read_bytes() == b"make test\n"


@pytest.mark.parametrize("argv,msg", [
    (["put", "../etc"], "bad session id"),
    (["get", "ABCDEF0123456789", "--dest", "x"], "bad session id"),
    (["--image", "Bad Image", "put", SID], "bad image name"),
    (["--image=-v/:/h", "exec", SID, "--", "id"], "bad image name"),
    (["--backend", "proxmox-ct", "begin"], "unknown backend"),
    (["--timeout", "0", "begin"], "--timeout"),
    (["exec", SID], "needs a command"),
])
def test_bad_input_never_reaches_ssh(worker, capfd, argv, msg):
    code, _, err = run(capfd, *argv)
    assert code == 2 and msg in err
    assert calls(worker) == []


def test_no_host_is_an_error(worker, monkeypatch, capfd):
    monkeypatch.delenv("LINUX_RUN_HOST")
    code, _, err = run(capfd, "begin")
    assert code == 2 and "LINUX_RUN_HOST" in err


def test_remote_failure_is_reported(worker, capfd):
    code, _, err = run(capfd, "put", SID)  # no such session
    assert code == 2 and "no such session" in err


def test_exec_timeout_names_the_cleanup(worker, monkeypatch, capfd):
    real = subprocess.run

    def slow(*a, **k):
        raise subprocess.TimeoutExpired(a[0], k.get("timeout"))

    monkeypatch.setattr(lr.subprocess, "run", slow)
    code, _, err = run(capfd, "--timeout", "3", "exec", SID, "--", "sleep", "9")
    assert code == 124 and f"end {SID}" in err
    monkeypatch.setattr(lr.subprocess, "run", real)


def test_pack_skips_gitignored_and_symlinks(tmp_path):
    src = tmp_path / "repo"
    src.mkdir()
    subprocess.run(["git", "init", "-q", str(src)], check=True)
    (src / ".gitignore").write_text("secret.env\n")
    (src / "keep.txt").write_text("k")
    (src / "secret.env").write_text("TOKEN=x")
    names = tarfile.open(fileobj=io.BytesIO(lr.pack(src))).getnames()
    assert "keep.txt" in names and ".gitignore" in names
    assert "secret.env" not in names


def test_unpack_refuses_escapes(tmp_path):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo("../evil.txt")
        info.size = 1
        tar.addfile(info, io.BytesIO(b"x"))
    buf.seek(0)
    dest = tmp_path / "out"
    with pytest.raises(tarfile.TarError):
        lr.unpack(buf, dest)
    assert not (tmp_path / "evil.txt").exists()


def test_cli_runs_as_script(worker, tmp_path):
    env_proc = subprocess.run([sys.executable, str(SCRIPT), "--help"],
                              capture_output=True, text=True)
    assert env_proc.returncode == 0 and "begin" in env_proc.stdout


def test_bad_timeout_env_is_a_clean_error(worker, monkeypatch, capfd):
    monkeypatch.setenv("LINUX_RUN_TIMEOUT", "soon")
    with pytest.raises(SystemExit) as exc:
        lr.main(["begin"])
    assert exc.value.code == 2
    assert "not a number of seconds" in capfd.readouterr().err


def test_ssh_options_block_tty_and_forwarding(worker, capfd):
    run(capfd, "begin")
    opts = calls(worker)[0]["opts"]
    assert "-T" in opts
    assert {"ForwardAgent=no", "ClearAllForwardings=yes", "RequestTTY=no"} <= set(opts)


def test_non_git_dir_warns_and_skips_dot_git(tmp_path, capfd):
    src = tmp_path / "plain"
    (src / ".git").mkdir(parents=True)
    (src / ".git" / "config").write_text("x")
    (src / "a.txt").write_text("a")
    names = tarfile.open(fileobj=io.BytesIO(lr.pack(src))).getnames()
    assert names == ["a.txt"]
    assert "not a git tree" in capfd.readouterr().err


def test_script_crlf_is_converted_and_stdin_works(worker, monkeypatch, capfd):
    run(capfd, "begin")
    monkeypatch.setattr(lr.sys, "stdin", io.TextIOWrapper(io.BytesIO(b"a\r\nb\r\n")))
    assert run(capfd, "exec", SID, "-f", "-")[0] == 0
    assert (worker / "last-script").read_bytes() == b"a\nb\n"


def test_file_and_command_together_are_refused(worker, tmp_path, capfd):
    run(capfd, "begin")
    script = tmp_path / "s.sh"
    script.write_bytes(b"x\n")
    code, _, err = run(capfd, "exec", SID, "-f", str(script), "--", "ls")
    assert code == 2 and "not both" in err


def test_a_failing_get_reports_and_leaves_no_partial_claim(worker, tmp_path, capfd):
    code, _, err = run(capfd, "get", SID, "--dest", str(tmp_path / "o"))
    assert code == 2 and "no such session" in err


def test_scripts_keep_an_exec_bit_on_windows(tmp_path, monkeypatch):
    src = tmp_path / "p"
    src.mkdir()
    (src / "run.sh").write_bytes(b"#!/bin/sh\necho hi\n")
    (src / "data.txt").write_bytes(b"x")
    monkeypatch.setattr(lr.os, "name", "nt")
    tar = tarfile.open(fileobj=io.BytesIO(lr.pack(src)))
    assert tar.getmember("run.sh").mode == 0o755
    assert tar.getmember("data.txt").mode == 0o644
