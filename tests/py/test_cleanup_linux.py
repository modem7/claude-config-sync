# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""dot-agents/skills/cleanup/cleanup_linux.py: the Linux cleanup script.

The script is loaded by path and main() runs in process. Every test uses a
fake HOME, local git repos and stub commands (gh, docker, sudo, fstrim) on
a PATH that holds nothing else, so no test touches the real system or the
network. Linux only.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")

SCRIPT = (Path(__file__).resolve().parents[2]
          / "dot-agents" / "skills" / "cleanup" / "cleanup_linux.py")
OLD = time.time() - 400 * 86400


def _load():
    spec = importlib.util.spec_from_file_location("cleanup_linux_for_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses look the module up
    spec.loader.exec_module(mod)
    return mod


cl = _load()

STUB = """#!/usr/bin/env python3
import json, os, sys
name = os.path.basename(sys.argv[0])
args = " ".join(sys.argv[1:])
base = os.environ["FAKE_DIR"]
with open(os.path.join(base, name + ".log"), "a") as fh:
    fh.write(args + "\\n")
rules_file = os.path.join(base, name + ".json")
rules = json.load(open(rules_file)) if os.path.exists(rules_file) else []
for r in rules:
    if r["match"] in args:
        sys.stdout.write(r.get("out", ""))
        sys.exit(r.get("rc", 0))
sys.exit(0 if name in ("sudo", "fstrim", "systemd-detect-virt") else 1)
"""


class Env:
    def __init__(self, tmp: Path, monkeypatch):
        self.tmp = tmp
        self.home = tmp / "home"
        self.home.mkdir()
        self.work = tmp / "w" / "work"
        self.work.mkdir(parents=True)
        self.fake = tmp / "fake"
        self.fake.mkdir()
        self.bin = tmp / "bin"
        self.bin.mkdir()
        self.plan = tmp / "state" / "plan.json"
        for tool in ("gh", "docker", "sudo", "fstrim", "systemd-detect-virt", "uv"):
            p = self.bin / tool
            p.write_text(STUB)
            p.chmod(0o755)
        (self.bin / "git").symlink_to(shutil.which("git"))
        (self.bin / "python3").symlink_to(sys.executable)
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setenv("PATH", str(self.bin))
        monkeypatch.setenv("FAKE_DIR", str(self.fake))
        for var in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR",
                    "GIT_DIR", "GIT_WORK_TREE"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.chdir(self.work)
        monkeypatch.setattr(cl, "scratch_dirs", lambda: [])

    def rules(self, tool: str, rules: list[dict]) -> None:
        (self.fake / f"{tool}.json").write_text(json.dumps(rules))

    def calls(self, tool: str) -> list[str]:
        f = self.fake / f"{tool}.log"
        return f.read_text().splitlines() if f.exists() else []

    def main(self, capsys, *argv) -> tuple[int, str, str]:
        code = cl.main([str(a) for a in argv])
        out, err = capsys.readouterr()
        return code, out, err

    def scan(self, capsys, *argv) -> tuple[int, str, dict]:
        code, out, err = self.main(capsys, "scan", "--no-usage", "--plan", self.plan, *argv)
        assert code == 0, err
        return code, out, json.loads(self.plan.read_text())

    def apply(self, capsys, *argv) -> tuple[int, str, str]:
        return self.main(capsys, "apply", "--plan", self.plan, *argv)


@pytest.fixture
def env(tmp_path, monkeypatch) -> Env:
    return Env(tmp_path, monkeypatch)


def g(repo, *args, env=None):
    full = os.environ.copy()
    full.update(env or {})
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True, env=full).stdout.strip()


def age_tree(path: Path, when: float = OLD) -> None:
    for dirpath, dirnames, filenames in os.walk(path):
        for n in dirnames + filenames:
            os.utime(os.path.join(dirpath, n), (when, when), follow_symlinks=False)
    os.utime(path, (when, when))


def items(plan: dict, **match) -> list[dict]:
    return [i for i in plan["items"] if all(i.get(k) == v for k, v in match.items())]


OLD_DATE = {"GIT_COMMITTER_DATE": "2020-01-01T00:00:00", "GIT_AUTHOR_DATE": "2020-01-01T00:00:00"}
URL = "https://user:tok3n@github.com/acme/demo.git"


def make_repo(env: Env, name="demo", url=URL, old=False) -> tuple[Path, Path]:
    """A clone under ~/src with a local bare origin hidden behind a GitHub URL."""
    origin = env.tmp / f"{name}-origin.git"
    seed = env.tmp / f"{name}-seed"
    dates = OLD_DATE if old else None
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
    (seed / "README").write_text("hi\n")
    (seed / ".gitignore").write_text(".env\nnode_modules/\n")
    (seed / "dist").mkdir()
    (seed / "dist" / "app.js").write_text("tracked build\n")
    g(seed, "add", ".")
    g(seed, "commit", "-qm", "init", env=dates)
    g(seed, "push", "-q", str(origin), "main")
    repo = env.home / "src" / name
    repo.parent.mkdir(exist_ok=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True)
    g(repo, "remote", "set-url", "origin", url)
    g(repo, "config", f"url.{origin}.insteadOf", url)
    return repo, origin


# ------------------------------------------------------------- refusals

def test_refuses_root_home_cwd_and_protected(env):
    ctx = cl.Ctx(cl.build_parser().parse_args(["report"]))
    claude = env.home / ".claude"
    for rel in ("projects/p/t.jsonl", "remote/x", "security/x", "plugins/x", "skills/s/SKILL.md"):
        (claude / rel).parent.mkdir(parents=True, exist_ok=True)
        (claude / rel).write_text("x")
    (claude / "settings.json").write_text("{}")
    (env.home / ".ssh").mkdir()
    (env.home / ".ssh" / "id_ed25519").write_text("k")
    (env.home / ".bashrc").write_text("x")
    proj = env.home / "proj"
    proj.mkdir()
    (proj / ".env").write_text("SECRET=1")
    cases = {
        "/": "refusing /",
        str(env.home): "$HOME itself",
        str(env.home.parent): "contains $HOME",
        str(env.work): "current working folder",
        str(env.work.parent): "current working folder",
        str(claude): "protected",
        str(claude / "projects" / "p"): "protected",
        str(claude / "remote" / "x"): "protected",
        str(claude / "security"): "protected",
        str(claude / "plugins" / "x"): "protected",
        str(claude / "skills"): "protected",
        str(claude / "settings.json"): "protected file",
        str(env.home / ".ssh" / "id_ed25519"): "protected",
        str(env.home / ".bashrc"): "dotfile",
        str(proj / ".env"): "secret-looking",
    }
    for path, why in cases.items():
        freed, err = cl.remove_path(path, ctx)
        assert freed == 0 and err and why in err, (path, err)
        assert os.path.lexists(path)


def test_refuses_a_tree_holding_secrets_unless_allowed(env):
    ctx = cl.Ctx(cl.build_parser().parse_args(["report"]))
    d = env.home / "proj"
    (d / "node_modules" / "pkg").mkdir(parents=True)
    (d / "node_modules" / "pkg" / ".env").write_text("generated, ignored by the scan")
    _, err = cl.remove_path(d / "node_modules", ctx)
    assert err is None and not (d / "node_modules").exists()
    (d / "config").mkdir()
    (d / "config" / "credentials.json").write_text("{}")
    _, err = cl.remove_path(d, ctx)
    assert "secret-looking" in err and d.exists()
    _, err = cl.remove_path(d, ctx, allow_secrets=True)
    assert err is None and not d.exists()


def test_symlinks_are_removed_as_links_never_followed(env):
    ctx = cl.Ctx(cl.build_parser().parse_args(["report"]))
    target = env.tmp / "precious"
    target.mkdir()
    (target / "data").write_text("keep me")
    d = env.home / "junk"
    d.mkdir()
    (d / "link").symlink_to(target)
    freed, err = cl.remove_path(d, ctx)
    assert err is None and not d.exists()
    assert (target / "data").read_text() == "keep me"
    # A link pointing at the working folder is just a link.
    (env.home / "cwdlink").symlink_to(env.work)
    _, err = cl.remove_path(env.home / "cwdlink", ctx)
    assert err is None and env.work.is_dir()


def test_refuses_mount_points_and_mount_crossing(env, monkeypatch):
    ctx = cl.Ctx(cl.build_parser().parse_args(["report"]))
    d = env.home / "mnt"
    d.mkdir()
    real_ismount = os.path.ismount
    monkeypatch.setattr(cl.os.path, "ismount", lambda p: str(p) == str(d) or real_ismount(p))
    _, err = cl.remove_path(d, ctx)
    assert err == "is a mount point" and d.exists()
    monkeypatch.setattr(cl.os.path, "ismount", real_ismount)

    class Entry:
        def __init__(self, e):
            self._e, self.name, self.path = e, e.name, e.path

        def stat(self, follow_symlinks=True):
            s = self._e.stat(follow_symlinks=follow_symlinks)
            if self.name == "other-fs":
                return os.stat_result((s.st_mode, s.st_ino, s.st_dev + 1) + tuple(s)[3:])
            return s

    class Scan:
        def __init__(self, p):
            self._it = os.scandir(p)

        def __enter__(self):
            return (Entry(e) for e in self._it)

        def __exit__(self, *a):
            self._it.close()

        def __iter__(self):
            return (Entry(e) for e in self._it)

    (d / "other-fs").mkdir()
    real_scandir = os.scandir
    Scan.__init__ = lambda self, p: setattr(self, "_it", real_scandir(p))
    monkeypatch.setattr(cl.os, "scandir", Scan)
    _, err = cl.remove_path(d, ctx)
    assert "crosses a mount point" in err and d.exists()


def test_keep_list_blocks_paths_and_their_parents(env, capsys):
    keep = env.home / ".config" / "claude-cleanup" / "keep"
    keep.parent.mkdir(parents=True)
    keep.write_text("# comment\n~/Downloads/only-copy*\nvolume:prod-*\nrepo:acme/*\n")
    kl = cl.KeepList.load(keep)
    dl = str(env.home / "Downloads")
    assert kl.match("path", dl + "/only-copy.iso")
    assert kl.match("path", dl)  # parent of a kept path
    assert not kl.match("path", dl + "/other.iso")
    assert kl.match("volume", "prod-db") and not kl.match("volume", "test-db")
    assert kl.match("repo", "acme/demo")
    ctx = cl.Ctx(cl.build_parser().parse_args(["report"]))
    f = Path(dl) / "only-copy.iso"
    f.parent.mkdir()
    f.write_text("x")
    _, err = cl.remove_path(f, ctx)
    assert "keep list" in err and f.exists()


def test_root_helper_allow_list(tmp_path):
    lists = tmp_path / "var" / "lib" / "apt" / "lists"
    logs = tmp_path / "var" / "log"
    (logs / "journal").mkdir(parents=True)
    lists.mkdir(parents=True)
    for p in (lists / "x_Packages", lists / "lock", logs / "syslog", logs / "syslog.1",
              logs / "auth.log", logs / "auth.log.2.gz", logs / "journal" / "system.1",
              logs / "wtmp", logs / "wtmp.1"):
        p.write_text("x")
    (logs / "evil.1").symlink_to(tmp_path / "home")
    ok = lambda p: cl.root_delete_refusal(str(p), str(tmp_path)) is None  # noqa: E731
    assert ok(lists / "x_Packages") and ok(logs / "syslog.1") and ok(logs / "auth.log.2.gz")
    assert ok(logs / "wtmp.1")
    assert not ok(lists / "lock") and not ok(logs / "syslog")
    assert not ok(logs / "journal" / "system.1") and not ok(logs / "evil.1")
    assert not ok(tmp_path / "etc" / "passwd")
    res = cl.root_delete([str(logs / "syslog.1"), str(logs / "syslog")], str(tmp_path))
    assert not (logs / "syslog.1").exists() and (logs / "syslog").exists()
    assert len(res["errors"]) == 1


def test_journald_dropin_never_overrides_a_setting(tmp_path):
    ok, msg = cl.root_write_journald("500M", str(tmp_path))
    drop = tmp_path / cl.JOURNALD_DROPIN
    assert ok and "SystemMaxUse=500M" in drop.read_text()
    ok, msg = cl.root_write_journald("1G", str(tmp_path))
    assert not ok and "already set" in msg
    other = tmp_path / "x"
    (other / "etc" / "systemd").mkdir(parents=True)
    (other / "etc" / "systemd" / "journald.conf").write_text("[Journal]\nSystemMaxUse=2G\n")
    ok, msg = cl.root_write_journald("500M", str(other))
    assert not ok and "2G" in msg


def test_docker_gc_merges_with_backup_and_never_overrides(tmp_path):
    d = tmp_path / "etc" / "docker"
    d.mkdir(parents=True)
    (d / "daemon.json").write_text('{"log-driver": "local"}')
    ok, _ = cl.root_write_docker_gc("20G", str(tmp_path))
    data = json.loads((d / "daemon.json").read_text())
    assert ok and data["log-driver"] == "local"
    assert data["builder"]["gc"]["defaultKeepStorage"] == "20GB"
    assert list(d.glob("daemon.json.claude-cleanup-*.bak"))
    ok, msg = cl.root_write_docker_gc("5G", str(tmp_path))
    assert not ok and "already present" in msg
    (d / "daemon.json").write_text("{broken")
    ok, msg = cl.root_write_docker_gc("5G", str(tmp_path))
    assert not ok and "not valid JSON" in msg


# -------------------------------------------- dry run, plan and the log

def _old_download(env: Env, name="old.iso", size=2 * 1024 * 1024) -> Path:
    f = env.home / "Downloads" / name
    f.parent.mkdir(exist_ok=True)
    f.write_bytes(b"x" * size)
    os.utime(f, (OLD, OLD))
    return f


def test_scan_writes_private_plan_and_deletes_nothing(env, capsys):
    f = _old_download(env)
    _, out, plan = env.scan(capsys, "--only", "files")
    assert stat.S_IMODE(env.plan.stat().st_mode) == 0o600
    it = items(plan, category="downloads")[0]
    assert it["mark"] == "ask" and it["id"].startswith("downloads-")
    assert f.exists()
    assert it["id"] in out and "item by item" in out


@pytest.mark.parametrize("name", ["keeper-recovery-phrase.txt", "github-recovery-codes.txt",
                                  "wallet seed phrase.pdf", "backup_codes.txt"])
def test_recovery_phrases_and_codes_are_keep(env, capsys, name):
    _old_download(env, name)
    _, _, plan = env.scan(capsys, "--only", "files")
    assert items(plan, category="downloads")[0]["mark"] == "keep"


def test_apply_is_a_dry_run_without_yes(env, capsys):
    f = _old_download(env)
    _, _, plan = env.scan(capsys, "--only", "files")
    iid = items(plan, category="downloads")[0]["id"]
    code, out, _ = env.apply(capsys, "--ids", iid)
    assert code == 0 and "DRY RUN" in out and "delete ~/Downloads/old.iso" in out
    assert f.exists()
    code, out, _ = env.apply(capsys, "--ids", iid, "--yes")
    assert code == 0 and "OK" in out and not f.exists()
    log = env.home / ".local" / "state" / "claude-cleanup" / "removals.jsonl"
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    rec = json.loads(log.read_text().splitlines()[-1])
    assert rec["id"] == iid and rec["size"] > 0
    assert "free space on" in out


def test_nothing_happens_without_ids_or_categories(env, capsys):
    _old_download(env)
    env.scan(capsys, "--only", "files")
    code, _, err = env.apply(capsys, "--yes")
    assert code == 2 and "Nothing selected" in err


def test_item_by_item_categories_and_keep_items_are_refused(env, capsys):
    f = _old_download(env)
    _, _, plan = env.scan(capsys, "--only", "files")
    code, _, err = env.apply(capsys, "--category", "downloads", "--yes")
    assert code == 2 and "item by item" in err and f.exists()
    # Force a keep item into the plan.
    plan["items"][0]["mark"] = "keep"
    cl.write_private(env.plan, json.dumps(plan))
    code, _, err = env.apply(capsys, "--ids", plan["items"][0]["id"], "--yes")
    assert code == 2 and "keep" in err and f.exists()


def test_deletion_layer_holds_even_if_the_plan_is_edited(env, capsys):
    _old_download(env)
    _, _, plan = env.scan(capsys, "--only", "files")
    it = plan["items"][0]
    for target in (env.home, env.work, env.home / ".claude" / "projects"):
        target.mkdir(parents=True, exist_ok=True)
        it["params"]["paths"] = [str(target)]
        it["params"].pop("min_age_days", None)
        cl.write_private(env.plan, json.dumps(plan))
        code, out, _ = env.apply(capsys, "--ids", it["id"], "--yes")
        assert code == 1 and "REFUSED" in out and target.exists()


def test_plan_must_be_private(env, capsys):
    _old_download(env)
    env.scan(capsys, "--only", "files")
    env.plan.chmod(0o666)
    code, _, err = env.apply(capsys, "--ids", "x")
    assert code == 2 and "writable by others" in err


def test_revalidation_refuses_a_file_changed_since_the_scan(env, capsys):
    f = _old_download(env)
    _, _, plan = env.scan(capsys, "--only", "files")
    iid = items(plan, category="downloads")[0]["id"]
    os.utime(f, None)  # touched now
    code, out, _ = env.apply(capsys, "--ids", iid, "--yes")
    assert code == 1 and "changed since the scan" in out and f.exists()


def test_revalidation_refuses_a_path_in_use(env, capsys):
    d = env.home / "Downloads" / "tool"
    d.mkdir(parents=True)
    age_tree(d)
    _, _, plan = env.scan(capsys, "--only", "files")
    iid = items(plan, category="downloads")[0]["id"]
    proc = subprocess.Popen(["sleep", "30"] if shutil.which("sleep", path="/usr/bin:/bin") else
                            [sys.executable, "-c", "import time; time.sleep(30)"], cwd=d,
                            env={"PATH": "/usr/bin:/bin"})
    try:
        time.sleep(0.3)
        code, out, _ = env.apply(capsys, "--ids", iid, "--yes")
    finally:
        proc.kill()
        proc.wait()
    assert code == 1 and "in use by" in out and d.exists()


def test_fstrim_runs_last_only_after_a_removal(env, capsys, monkeypatch):
    monkeypatch.setattr(cl.Ctx, "virtualised", lambda self: True)
    # As root the skill runs fstrim without sudo, so force the non-root path.
    monkeypatch.setattr(cl.Ctx, "sudo", lambda self, argv: ["sudo", "-n", *argv])
    _old_download(env)
    _, _, plan = env.scan(capsys, "--only", "files")
    iid = items(plan, category="downloads")[0]["id"]
    env.apply(capsys, "--ids", iid)
    assert not any("fstrim" in c for c in env.calls("sudo"))
    env.apply(capsys, "--ids", iid, "--yes")
    assert env.calls("sudo")[-1] == "-n fstrim -v /"
    n = len(env.calls("sudo"))
    env.apply(capsys, "--ids", iid, "--yes")  # already gone: nothing removed
    assert not any("fstrim" in c for c in env.calls("sudo")[n:])


def test_non_linux_exits_with_a_clear_message(env, capsys, monkeypatch):
    monkeypatch.setattr(cl.sys, "platform", "win32")
    code, _, err = env.main(capsys, "report")
    assert code == 2 and "Linux only" in err


# ------------------------------------------------------------------ git

def _squash_setup(env: Env):
    repo, origin = make_repo(env)
    other = env.tmp / "other"
    subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True)
    # feat: pushed, then squash-merged on main and the remote branch deleted.
    g(repo, "switch", "-qc", "feat")
    (repo / "f.txt").write_text("feature\n")
    g(repo, "add", ".")
    g(repo, "commit", "-qm", "feat")
    g(repo, "push", "-qu", "origin", "feat")
    feat = g(repo, "rev-parse", "HEAD")
    # feat2: pushed, merged as a PR, then more local work on top.
    g(repo, "switch", "-qc", "feat2", "main")
    (repo / "g.txt").write_text("two\n")
    g(repo, "add", ".")
    g(repo, "commit", "-qm", "feat2")
    g(repo, "push", "-qu", "origin", "feat2")
    feat2_pr = g(repo, "rev-parse", "HEAD")
    (repo / "g.txt").write_text("more\n")
    g(repo, "commit", "-qam", "unpushed")
    g(repo, "switch", "-q", "main")
    (other / "f.txt").write_text("feature\n")
    (other / "g.txt").write_text("two\n")
    g(other, "add", ".")
    g(other, "commit", "-qm", "squash merge")
    g(other, "push", "-q", "origin", "main", ":feat", ":feat2")
    env.rules("gh", [
        {"match": "pr list --head feat2 ", "out": json.dumps([{"number": 2, "headRefOid": feat2_pr}])},
        {"match": "pr list --head feat ", "out": json.dumps([{"number": 1, "headRefOid": feat}])},
        {"match": "pr list", "out": "[]"},
    ])
    age_tree(repo / ".git" / "logs")  # not created "in the last few hours"
    return repo, feat


def test_squash_merged_branch_is_detected_and_unpushed_work_kept(env, capsys):
    repo, feat = _squash_setup(env)
    _, out, plan = env.scan(capsys, "--only", "git", "--root", env.home / "src")
    by = {i["title"]: i for i in items(plan, category="git-branches")}
    assert by["demo: feat"]["mark"] == "safe"
    assert "squash-merged" in by["demo: feat"]["reason"]
    assert by["demo: feat2"]["mark"] == "keep"
    assert "unpushed" in by["demo: feat2"]["reason"]
    assert "tok3n" not in out and "tok3n" not in env.plan.read_text()
    code, out, _ = env.apply(capsys, "--ids", by["demo: feat"]["id"], "--yes")
    assert code == 0, out
    assert "feat" not in g(repo, "branch", "--list", "feat")
    assert "feat2" in g(repo, "branch", "--list", "feat2")
    rec = (env.home / ".local/state/claude-cleanup/removals.jsonl").read_text()
    assert feat in rec


def test_offline_gone_branch_with_unpushed_commits_is_keep(env, capsys):
    _squash_setup(env)
    # Fetch once so the upstream shows as gone, then scan offline.
    g(env.home / "src" / "demo", "fetch", "-q", "--prune")
    _, _, plan = env.scan(capsys, "--only", "git", "--root", env.home / "src", "--offline")
    by = {i["title"]: i for i in items(plan, category="git-branches")}
    assert by["demo: feat"]["mark"] == "keep"
    assert "could not be checked" in by["demo: feat"]["reason"]


def test_branch_apply_refused_when_gh_or_fetch_fails(env, capsys):
    repo, _ = _squash_setup(env)
    _, _, plan = env.scan(capsys, "--only", "git", "--root", env.home / "src")
    iid = next(i["id"] for i in items(plan, category="git-branches") if i["title"] == "demo: feat")
    env.rules("gh", [{"match": "pr list", "rc": 1}])
    code, out, _ = env.apply(capsys, "--ids", iid, "--yes")
    assert code == 1 and "REFUSED" in out and g(repo, "branch", "--list", "feat")
    env.rules("gh", [{"match": "pr list", "out": "[]"}])
    g(repo, "config", "--unset", f"url.{env.tmp / 'demo-origin.git'}.insteadOf")
    code, out, _ = env.apply(capsys, "--ids", iid, "--yes")
    assert code == 1 and "fetch failed" in out and g(repo, "branch", "--list", "feat")


def test_branches_are_keep_when_the_scan_fetch_fails(env, capsys):
    repo, _ = _squash_setup(env)
    g(repo, "config", "--unset", f"url.{env.tmp / 'demo-origin.git'}.insteadOf")
    _, _, plan = env.scan(capsys, "--only", "git", "--root", env.home / "src")
    by = {i["title"]: i for i in items(plan, category="git-branches")}
    assert all(i["mark"] == "keep" for i in by.values())
    assert "fetch failed" in by["demo: feat"]["reason"]


def test_branch_revalidation_refuses_a_moved_tip(env, capsys):
    repo, _ = _squash_setup(env)
    _, _, plan = env.scan(capsys, "--only", "git", "--root", env.home / "src")
    iid = next(i["id"] for i in items(plan, category="git-branches") if i["title"] == "demo: feat")
    g(repo, "switch", "-q", "feat")
    (repo / "h.txt").write_text("new\n")
    g(repo, "add", ".")
    g(repo, "commit", "-qm", "new work")
    g(repo, "switch", "-q", "main")
    code, out, _ = env.apply(capsys, "--ids", iid, "--yes")
    assert code == 1 and "tip moved" in out
    assert g(repo, "branch", "--list", "feat")


def test_default_and_checked_out_branches_are_never_candidates(env, capsys):
    repo, _ = make_repo(env)
    g(repo, "branch", "merged-one")
    _, _, plan = env.scan(capsys, "--only", "git", "--root", env.home / "src")
    names = {i["params"]["branch"] for i in items(plan, category="git-branches")}
    assert names == {"merged-one"}


def test_worktree_merged_clean_is_offered_and_dirty_refused(env, capsys):
    repo, _ = make_repo(env)
    wt = env.home / "src" / "demo-wt"
    g(repo, "worktree", "add", "-q", "-b", "wt-branch", str(wt))
    age_tree(wt)
    _, _, plan = env.scan(capsys, "--only", "git", "--root", env.home / "src")
    it = next(i for i in items(plan, category="git-worktrees") if i["params"].get("path") == str(wt))
    assert it["mark"] in ("safe", "ask")
    (wt / "scratch.txt").write_text("untracked work")
    code, out, _ = env.apply(capsys, "--ids", it["id"], "--yes")
    assert code == 1 and "untracked" in out and wt.exists()
    (wt / "scratch.txt").unlink()
    code, out, _ = env.apply(capsys, "--ids", it["id"], "--yes")
    assert code == 0, out
    assert not wt.exists()


def test_worktree_with_ignored_env_is_kept(env, capsys):
    repo, _ = make_repo(env)
    wt = env.home / "src" / "demo-wt"
    g(repo, "worktree", "add", "-q", "-b", "wt-branch", str(wt))
    (wt / ".env").write_text("TOKEN=abc")
    age_tree(wt)
    _, _, plan = env.scan(capsys, "--only", "git", "--root", env.home / "src")
    it = next(i for i in items(plan, category="git-worktrees") if i["params"].get("path") == str(wt))
    assert it["mark"] == "keep" and ".env" in it["reason"]
    it["mark"] = "safe"  # an edited plan is still refused at apply
    cl.write_private(env.plan, json.dumps(plan))
    code, out, _ = env.apply(capsys, "--ids", it["id"], "--yes")
    assert code == 1 and "REFUSED" in out and (wt / ".env").exists()


def test_apply_json_lists_every_path(env, capsys):
    f = _old_download(env)
    _, _, plan = env.scan(capsys, "--only", "files")
    iid = items(plan, category="downloads")[0]["id"]
    code, out, _ = env.apply(capsys, "--ids", iid, "--json")
    data = json.loads(out[out.index("{"):])
    assert data["dry_run"] and data["results"][0]["paths"] == [str(f)]


def test_worktree_holding_the_cwd_is_kept(env, capsys, monkeypatch):
    repo, _ = make_repo(env)
    wt = env.home / "src" / "demo-wt"
    g(repo, "worktree", "add", "-q", "-b", "wt-branch", str(wt))
    monkeypatch.chdir(wt)
    _, _, plan = env.scan(capsys, "--only", "git", "--root", env.home / "src")
    it = next(i for i in items(plan, category="git-worktrees") if i["params"].get("path") == str(wt))
    assert it["mark"] == "keep" and "working folder" in it["reason"]


def _stale(env: Env):
    repo, _ = make_repo(env, old=True)
    (repo / "node_modules" / "left-pad").mkdir(parents=True)
    (repo / "node_modules" / "left-pad" / "index.js").write_bytes(b"x" * 2 * 1024 * 1024)
    age_tree(repo)
    return repo


def test_stale_repo_with_ignored_env_is_keep_until_allowed_twice(env, capsys):
    repo = _stale(env)
    (repo / ".env").write_text("TOKEN=abc")
    age_tree(repo)
    _, out, plan = env.scan(capsys, "--only", "git", "--root", env.home / "src")
    it = items(plan, category="stale-repos")[0]
    assert it["mark"] == "keep" and ".env" in it["reason"] and "--allow-ignored" in it["reason"]
    assert "TOKEN" not in out
    rid = it["id"]
    _, _, plan = env.scan(capsys, "--only", "git", "--root", env.home / "src", "--allow-ignored", rid)
    it = items(plan, category="stale-repos")[0]
    assert it["mark"] == "ask"
    assert it["recover"] == "git clone https://github.com/acme/demo.git"
    code, out, _ = env.apply(capsys, "--ids", rid, "--yes")
    assert code == 1 and repo.exists()
    code, out, _ = env.apply(capsys, "--ids", rid, "--yes", "--allow-ignored", rid)
    assert code == 0, out
    assert not repo.exists()
    log = (env.home / ".local/state/claude-cleanup/removals.jsonl").read_text()
    assert "github.com/acme/demo" in log and "tok3n" not in log


def test_stale_repo_with_unpushed_or_dirty_work_is_kept(env, capsys):
    repo = _stale(env)
    g(repo, "switch", "-qc", "local-only")
    (repo / "x.txt").write_text("x")
    g(repo, "add", ".")
    g(repo, "commit", "-qm", "local", env=OLD_DATE)
    g(repo, "switch", "-q", "main")
    age_tree(repo)
    _, _, plan = env.scan(capsys, "--only", "git", "--root", env.home / "src")
    it = items(plan, category="stale-repos")[0]
    assert it["mark"] == "keep" and "unpushed" in it["reason"]


def test_stale_repo_fetch_failure_keeps_it(env, capsys):
    repo = _stale(env)
    g(repo, "config", "--unset", f"url.{env.tmp / 'demo-origin.git'}.insteadOf")
    g(repo, "remote", "set-url", "origin", str(env.tmp / "gone.git"))
    age_tree(repo)
    _, _, plan = env.scan(capsys, "--only", "git", "--root", env.home / "src")
    it = items(plan, category="stale-repos")[0]
    assert it["mark"] == "keep" and "fetch failed" in it["reason"]


def test_stale_repo_revalidation_refuses_new_work(env, capsys):
    repo = _stale(env)
    _, _, plan = env.scan(capsys, "--only", "git", "--root", env.home / "src")
    it = items(plan, category="stale-repos")[0]
    assert it["mark"] == "ask", it["reason"]
    (repo / "new.txt").write_text("fresh")
    code, out, _ = env.apply(capsys, "--ids", it["id"], "--yes")
    assert code == 1 and "untracked" in out and repo.exists()


def test_artifacts_only_ignored_output_in_stale_clean_projects(env, capsys):
    repo = _stale(env)
    _, _, plan = env.scan(capsys, "--only", "git", "--root", env.home / "src")
    arts = items(plan, category="artifacts")
    assert [Path(i["params"]["paths"][0]).name for i in arts] == ["node_modules"]  # tracked dist kept
    iid = arts[0]["id"]
    (repo / "README").write_text("edited\n")  # uncommitted work now
    age_tree(repo)
    code, out, _ = env.apply(capsys, "--ids", iid, "--yes")
    assert code == 1 and "uncommitted" in out and (repo / "node_modules").exists()
    g(repo, "checkout", "--", "README")
    age_tree(repo)
    code, out, _ = env.apply(capsys, "--ids", iid, "--yes")
    assert code == 0, out
    assert not (repo / "node_modules").exists() and (repo / "dist" / "app.js").exists()


def test_artifacts_not_offered_in_a_dirty_repo(env, capsys):
    repo = _stale(env)
    (repo / "README").write_text("edited\n")
    age_tree(repo)
    _, _, plan = env.scan(capsys, "--only", "git", "--root", env.home / "src")
    assert not items(plan, category="artifacts")


# --------------------------------------------------------------- docker

def _docker_rules(env: Env):
    df = {"Images": [
        {"ID": "sha256:aaa", "Repository": "app", "Tag": "1", "CreatedAt": "2020-01-01 00:00:00 +0000 UTC",
         "Size": "100MB", "UniqueSize": "90MB"},
        {"ID": "sha256:bbb", "Repository": "web", "Tag": "2", "CreatedAt": "2020-01-01 00:00:00 +0000 UTC",
         "Size": "50MB"}],
        "Volumes": [{"Name": "buildx_buildkit_b10_state", "Links": "0", "Size": "2GB"},
                    {"Name": "orphan", "Links": "0", "Size": "10MB"},
                    {"Name": "db", "Links": "1", "Size": "1GB"}],
        "BuildCache": [{"Size": "1.5GB", "InUse": False}], "Containers": []}
    env.rules("docker", [
        {"match": "info", "out": "29.0.0\n"},
        {"match": "system df -v", "out": json.dumps(df) + "\n"},
        {"match": "image ls", "out": ""},
        {"match": "ps -a --no-trunc", "out": json.dumps(
            {"ID": "c1", "Names": "webapp", "Image": "web:2", "State": "running",
             "CreatedAt": "2020-01-01 00:00:00 +0000 UTC"}) + "\n"},
        {"match": "inspect --format {{.Id}}", "out": "c1|sha256:bbb|true|2020\n"},
        # buildx 0.39 prints every builder twice.
        {"match": "buildx ls", "out": (json.dumps({"Name": "b1", "Driver": "docker-container"}) + "\n") * 2},
        {"match": "network ls", "out": ""},
        {"match": "volume inspect", "out": "[]"},
        {"match": "ps -a -q --filter volume=", "out": ""},
    ])


def test_docker_scan_marks_and_buildx_volume_guard(env, capsys):
    _docker_rules(env)
    _, _, plan = env.scan(capsys, "--only", "docker")
    by = {i["title"]: i for i in plan["items"]}
    assert by["docker system prune -af --volumes"]["mark"] == "ask"
    assert not any(t.startswith("image ") for t in by)
    assert by["volume buildx_buildkit_b10_state"]["mark"] == "keep"
    assert by["volume orphan"]["mark"] == "ask"
    assert by["volume db"]["mark"] == "keep"
    assert by["container webapp (web:2, running)"]["category"] == "docker-containers"
    assert any(t.startswith("buildx builder b1: prune") for t in by)
    assert len([i for i in plan["items"] if i["title"].startswith("buildx builder b1")]) == 2  # prune, remove
    code, _, err = env.apply(capsys, "--category", "docker-volumes", "--yes")
    assert code == 2 and "item by item" in err
    # Even if the plan is edited, the builder's volume is never removed.
    bv = by["volume buildx_buildkit_b10_state"]
    bv["mark"] = "ask"
    cl.write_private(env.plan, json.dumps(plan))
    code, out, _ = env.apply(capsys, "--ids", bv["id"], "--yes")
    assert code == 1 and "buildx" in out
    assert not any(c.startswith("volume rm") for c in env.calls("docker"))
    code, out, _ = env.apply(capsys, "--ids", by["volume orphan"]["id"], "--yes")
    assert "volume rm orphan" in env.calls("docker")


# ----------------------------------------------------------------- GHCR

def _fetcher(manifests: dict, fail: set | None = None):
    def fetch(ref):
        if fail and ref in fail:
            raise RuntimeError("boom")
        return manifests.get(ref, {"mediaType": "application/vnd.oci.image.manifest.v1+json"})
    return fetch


def test_ghcr_tagged_keep_children_and_attestations_keep_orphan_ask():
    index = "application/vnd.oci.image.index.v1+json"
    versions = [
        {"id": 1, "name": "sha256:idx", "tags": ["latest"]},
        {"id": 2, "name": "sha256:amd64", "tags": []},
        {"id": 3, "name": "sha256:att", "tags": []},
        {"id": 4, "name": "sha256:orphan", "tags": []},
        {"id": 5, "name": "sha256:sig", "tags": []},
    ]
    manifests = {
        "sha256:idx": {"mediaType": index, "manifests": [
            {"digest": "sha256:amd64", "mediaType": "application/vnd.oci.image.manifest.v1+json"},
            {"digest": "sha256:att", "annotations": {"vnd.docker.reference.type": "attestation-manifest"}}]},
        "sha256:sig": {"subject": {"digest": "sha256:idx"}},
    }
    res = cl.ghcr_classify(versions, _fetcher(manifests))
    assert res[1][0] == "keep"
    assert res[2][0] == "keep" and res[3][0] == "keep"
    assert res[5][0] == "keep" and "attestation" in res[5][1]
    assert res[4] == ("ask", "untagged; no tagged image references it")


def test_ghcr_unverifiable_means_keep():
    versions = [{"id": 1, "name": "sha256:t", "tags": ["v1"]},
                {"id": 2, "name": "sha256:u", "tags": []}]
    res = cl.ghcr_classify(versions, _fetcher({}, fail={"sha256:t"}))
    assert res[2][0] == "keep" and "cannot verify" in res[2][1]
    res = cl.ghcr_classify(versions, _fetcher({}, fail={"sha256:u"}))
    assert res[2][0] == "keep"


def test_ghcr_nested_index_children_are_referenced():
    index = "application/vnd.oci.image.index.v1+json"
    versions = [{"id": 1, "name": "sha256:top", "tags": ["v1"]},
                {"id": 2, "name": "sha256:leaf", "tags": []}]
    manifests = {"sha256:top": {"manifests": [{"digest": "sha256:mid", "mediaType": index}]},
                 "sha256:mid": {"manifests": [{"digest": "sha256:leaf"}]}}
    assert cl.ghcr_classify(versions, _fetcher(manifests))[2][0] == "keep"


# --------------------------------------------------------------- misc

def test_clean_url_strips_credentials():
    assert cl.clean_url(URL) == "https://github.com/acme/demo.git"
    assert cl.clean_url("https://github.com/a/b?token=x#y") == "https://github.com/a/b"
    assert cl.clean_url("git@github.com:a/b.git") == "git@github.com:a/b.git"
    assert cl.github_slug(URL) == "acme/demo"


def test_procs_finds_users_but_never_itself(tmp_path):
    d = tmp_path / "busy"
    d.mkdir()
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], cwd=d)
    try:
        time.sleep(0.3)
        procs = cl.Procs()
        assert any(f"pid {proc.pid}" in u for u in procs.users(d))
        assert all(p.pid != os.getpid() for p in procs.items)
    finally:
        proc.kill()
        proc.wait()


def test_old_versions_keep_newest_and_in_use(env, capsys):
    vers = env.home / ".local" / "share" / "claude" / "versions"
    vers.mkdir(parents=True)
    for v in ("1.0.9", "1.0.10", "1.0.2"):
        (vers / v).write_bytes(b"x" * 2 * 1024 * 1024)
    (env.home / ".local" / "bin").mkdir()
    (env.home / ".local" / "bin" / "claude").symlink_to(vers / "1.0.2")
    _, _, plan = env.scan(capsys, "--only", "versions")
    titles = {i["title"] for i in items(plan, category="old-versions")}
    assert titles == {"Claude CLI version 1.0.9"}


def _vscode(env: Env, lru: str | None) -> dict:
    base = env.home / ".vscode-server"
    servers = base / "cli" / "servers"
    old_t = time.time() - 50 * 86400
    builds = {"a" * 40: servers / ("Stable-" + "a" * 40),     # newest by time
              "b" * 40: servers / ("Stable-" + "b" * 40),     # first in lru.json
              "c" * 40: base / "bin" / ("c" * 40),            # old layout
              "d" * 40: base / "bin" / ("Insiders-" + "d" * 40)}
    for n, d in enumerate(builds.values()):
        (d / "server").mkdir(parents=True)
        (d / "server" / "node").write_bytes(b"x" * 2 * 1024 * 1024)
        age_tree(d, time.time() if n == 0 else old_t - n * 86400)
    if lru is not None:
        (servers / "lru.json").write_text(lru)
    plan = cl.Ctx(cl.build_parser().parse_args(["report"]))
    return {c["key"]: c["keep"] for c in cl.vscode_builds(plan)}


def test_vscode_keeps_newest_and_most_recently_used(env):
    keep = _vscode(env, json.dumps(["Stable-" + "b" * 40, "Stable-" + "c" * 40]))
    assert keep["a" * 40] == "newest build"
    assert "lru.json" in keep["b" * 40]
    assert keep["c" * 40] is None and keep["d" * 40] is None  # both bin layouts found


@pytest.mark.parametrize("lru", [None, "{not json", "[]", '{"a": 1}', "[1, 2]"])
def test_vscode_missing_or_malformed_lru_is_ignored(env, lru):
    keep = _vscode(env, lru)
    assert keep["a" * 40] == "newest build"
    assert keep["b" * 40] is None and len(keep) == 4


def test_vscode_lru_build_is_not_offered_by_scan(env, capsys):
    _vscode(env, json.dumps(["Stable-" + "b" * 40]))
    _, _, plan = env.scan(capsys, "--only", "versions")
    titles = {i["title"] for i in items(plan, category="old-versions")}
    assert titles == {"VS Code server build cccccccccccc", "VS Code server build dddddddddddd"}


def test_usage_walk_stays_on_one_filesystem(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "big").write_bytes(b"x" * 300000)
    (tmp_path / "small").write_bytes(b"x" * 10)
    res = cl.usage_walk(str(tmp_path), depth=2, nfiles=1)
    assert res["files"][0][1].endswith("big")
    assert res["dirs"][0][0] == str(tmp_path / "a")


def test_parse_size():
    assert cl.parse_size("356MB") == 356_000_000
    assert cl.parse_size("430.8M") == int(430.8 * 1024 ** 2)
    assert cl.parse_size("1.5GiB") == int(1.5 * 1024 ** 3)
    assert cl.parse_size("0B") == 0


# ------------------------------------------------ safety review fixes

def _scan_stale(env, capsys):
    _, _, plan = env.scan(capsys, "--only", "git", "--root", env.home / "src")
    return items(plan, category="stale-repos")[0]


def test_stale_repo_with_detached_head_commit_is_kept(env, capsys):
    repo = _stale(env)
    g(repo, "switch", "-q", "--detach")
    (repo / "x.txt").write_text("x")
    g(repo, "add", ".")
    g(repo, "commit", "-qm", "detached work", env=OLD_DATE)
    age_tree(repo)
    it = _scan_stale(env, capsys)
    assert it["mark"] == "keep" and "not on origin" in it["reason"]


def test_stale_repo_with_local_tag_is_kept(env, capsys):
    repo = _stale(env)
    g(repo, "tag", "-a", "v9", "-m", "local only", env=OLD_DATE)
    age_tree(repo)
    it = _scan_stale(env, capsys)
    assert it["mark"] == "keep" and "v9" in it["reason"]


def test_stale_repo_with_commits_only_on_another_remote_is_kept(env, capsys):
    repo = _stale(env)
    fork = env.tmp / "fork.git"
    subprocess.run(["git", "init", "-q", "--bare", str(fork)], check=True)
    g(repo, "remote", "add", "fork", str(fork))
    g(repo, "switch", "-qc", "side")
    (repo / "s.txt").write_text("s")
    g(repo, "add", ".")
    g(repo, "commit", "-qm", "side", env=OLD_DATE)
    g(repo, "push", "-q", "fork", "side")
    g(repo, "switch", "-q", "main")
    g(repo, "branch", "-qD", "side")
    age_tree(repo)
    it = _scan_stale(env, capsys)
    assert it["mark"] == "keep" and "not on origin" in it["reason"]


def test_stale_repo_tag_added_after_scan_is_refused(env, capsys):
    repo = _stale(env)
    it = _scan_stale(env, capsys)
    assert it["mark"] == "ask", it["reason"]
    g(repo, "tag", "v1")  # lightweight tag on a pushed commit, unknown to origin
    code, out, _ = env.apply(capsys, "--ids", it["id"], "--yes")
    assert code == 1 and "v1" in out and repo.exists()


def test_detached_worktree_with_local_commit_is_kept(env, capsys):
    repo, _ = make_repo(env)
    wt = env.home / "src" / "demo-wt"
    g(repo, "worktree", "add", "-q", "--detach", str(wt))
    (wt / "w.txt").write_text("w")
    g(wt, "add", ".")
    g(wt, "commit", "-qm", "detached in worktree")
    age_tree(wt)
    _, _, plan = env.scan(capsys, "--only", "git", "--root", env.home / "src")
    it = next(i for i in items(plan, category="git-worktrees") if i["params"].get("path") == str(wt))
    assert it["mark"] == "keep" and "not merged" in it["reason"]


class _FakeProcs:
    def __init__(self, busy=()):
        self.busy = {str(b) for b in busy}

    def users(self, path):
        return ["mysqld (pid 1, open file)"] if str(path) in self.busy else []


def test_binlogs_and_open_files_are_not_rotated_logs(tmp_path):
    logs = tmp_path / "var" / "log"
    (logs / "mysql").mkdir(parents=True)
    (logs / "mysql" / "mysql-bin.000123").write_text("binlog")
    (logs / "mysql" / "mysql-bin.index").write_text("idx")
    (logs / "syslog").write_text("live")
    (logs / "syslog.1").write_text("old")
    (logs / "kern.log").write_text("live")
    (logs / "kern.log.1").write_text("open")
    found = {Path(p).name for p, _, _ in cl.rotated_logs(str(logs), _FakeProcs([logs / "kern.log.1"]))}
    assert found == {"syslog.1"}
    binlog = str(logs / "mysql" / "mysql-bin.000123")
    assert "no live" in cl.root_delete_refusal(binlog, str(tmp_path))
    res = cl.root_delete([binlog, str(logs / "kern.log.1")], str(tmp_path),
                         _FakeProcs([logs / "kern.log.1"]))
    assert res["freed"] == 0 and len(res["errors"]) == 2
    assert (logs / "mysql" / "mysql-bin.000123").exists() and (logs / "kern.log.1").exists()


def test_root_helper_refuses_a_symlinked_folder(tmp_path):
    logs = tmp_path / "var" / "log"
    logs.mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "app.log").write_text("live")
    (elsewhere / "app.log.1").write_text("old")
    (logs / "app").symlink_to(elsewhere)
    target = str(logs / "app" / "app.log.1")
    assert "without following links" in cl.root_delete_refusal(target, str(tmp_path))
    res = cl.root_delete([target], str(tmp_path), _FakeProcs())
    assert res["errors"] and (elsewhere / "app.log.1").exists()


@pytest.mark.parametrize("where", ["home", "outside"])
def test_bad_cache_base_is_refused(env, capsys, monkeypatch, where):
    docs = env.home / "Documents"
    docs.mkdir()
    (docs / "thesis.bin").write_bytes(b"x" * (51 * 1024 * 1024))
    base = env.home if where == "home" else env.tmp / "elsewhere"
    base.mkdir(exist_ok=True)
    monkeypatch.setenv("XDG_CACHE_HOME", str(base))
    _, out, plan = env.scan(capsys, "--only", "caches")
    assert not items(plan, category="pkg-cache")
    assert "its contents are not offered" in out


def _uv_cache(env: Env) -> Path:
    cache = env.home / ".cache" / "uv"
    cache.mkdir(parents=True)
    (cache / "blob").write_bytes(b"x" * 2 * 1024 * 1024)
    env.rules("uv", [{"match": "cache dir", "out": str(cache) + "\n"}])
    return cache


def test_keep_list_path_stops_cache_commands(env, capsys):
    _uv_cache(env)
    keep = env.home / ".config" / "claude-cleanup" / "keep"
    keep.parent.mkdir(parents=True)
    keep.write_text("~/.cache/uv\n")
    _, _, plan = env.scan(capsys, "--only", "caches")
    uv = [i for i in items(plan, category="pkg-cache") if i["title"].startswith("uv cache")]
    assert len(uv) == 2 and all(i["mark"] == "keep" for i in uv)
    uv[0]["mark"] = "safe"  # edited plan: still refused at apply
    cl.write_private(env.plan, json.dumps(plan))
    code, out, _ = env.apply(capsys, "--ids", uv[0]["id"], "--yes")
    assert code == 1 and "keep list" in out
    assert not any(c.startswith("cache clean") or c.startswith("cache prune") for c in env.calls("uv"))


def test_edited_plan_cannot_run_other_commands(env, capsys):
    _uv_cache(env)
    _, _, plan = env.scan(capsys, "--only", "caches")
    it = next(i for i in items(plan, category="pkg-cache") if i["title"] == "uv cache: everything")
    it["params"]["argv"] = ["uv", "cache", "clean", "--everything-else"]
    it["params"]["sudo"] = True
    cl.write_private(env.plan, json.dumps(plan))
    code, out, _ = env.apply(capsys, "--ids", it["id"], "--yes")
    assert code == 1 and "allow-list" in out
    assert not any("uv" in c for c in env.calls("sudo"))
    assert not any("clean" in c for c in env.calls("uv"))
    assert cl.cmd_allowed({"argv": ["uv", "cache", "clean"]})
    assert not cl.cmd_allowed({"argv": ["uv", "cache", "clean"], "sudo": True})
    assert not cl.cmd_allowed({"argv": ["rustup", "toolchain", "uninstall", "-x"]})


def test_category_skips_items_with_warnings(env, capsys):
    _docker_rules(env)
    rules = json.loads((env.fake / "docker.json").read_text())
    df = json.loads(next(r for r in rules if r["match"] == "system df -v")["out"])
    df["Images"][0]["CreatedAt"] = time.strftime("%Y-%m-%d %H:%M:%S +0000 UTC")
    next(r for r in rules if r["match"] == "system df -v")["out"] = json.dumps(df) + "\n"
    env.rules("docker", rules)
    _, _, plan = env.scan(capsys, "--only", "docker")
    item = next(i for i in plan["items"] if i["title"] == "docker system prune -af --volumes")
    assert item["warnings"]
    code, out, _ = env.apply(capsys, "--category", "docker")
    assert "Skipped 1 item(s) with warnings" in out and item["id"] in out
    assert f"[{item['id']}]" not in out
    code, out, _ = env.apply(capsys, "--ids", item["id"])
    assert f"[{item['id']}]" in out


# ------------------------------------------- remote branches, AI worktrees

def _remote_branches(env: Env, login: str | None = "acme"):
    repo, origin = make_repo(env, old=True)
    seed = env.tmp / "demo-seed"
    g(seed, "push", "-q", str(origin), "main:old-merged", "main:renovate/foo")
    (seed / "n.txt").write_text("new")
    g(seed, "add", ".")
    g(seed, "commit", "-qm", "recent main commit")
    g(seed, "push", "-q", str(origin), "main", "main:new-merged")
    g(seed, "switch", "-qc", "squashed", "HEAD~1")
    (seed / "q.txt").write_text("q")
    g(seed, "add", ".")
    g(seed, "commit", "-qm", "squash me")
    g(seed, "push", "-q", str(origin), "squashed")
    sq = g(seed, "rev-parse", "HEAD")
    rules = [{"match": "pr list --head squashed ", "out": json.dumps([{"number": 7, "headRefOid": sq}])},
             {"match": "pr list", "out": "[]"}]
    rules.insert(0, {"match": "api user", "out": f"{login}\n"} if login else {"match": "api user", "rc": 1})
    env.rules("gh", rules)
    return repo


def _rb(plan):
    return {i["params"]["branch"]: i for i in items(plan, category="remote-branches")}


def test_remote_branches_rules_for_own_repo(env, capsys):
    _remote_branches(env)
    _, _, plan = env.scan(capsys, "--only", "git", "--root", env.home / "src")
    rb = _rb(plan)
    assert rb["old-merged"]["mark"] == "ask"
    assert rb["squashed"]["mark"] == "ask" and "PR #7" in rb["squashed"]["reason"]
    assert rb["new-merged"]["mark"] == "keep" and "new branch" in rb["new-merged"]["reason"]
    assert rb["renovate/foo"]["mark"] == "keep" and "bot" in rb["renovate/foo"]["reason"]
    assert "main" not in rb


def test_remote_branches_not_offered_for_other_owners(env, capsys):
    _remote_branches(env, login="someone-else")
    _, out, plan = env.scan(capsys, "--only", "git", "--root", env.home / "src")
    assert not _rb(plan) and "not owned by your gh login" in out


def test_remote_branches_keep_when_ownership_unknown(env, capsys):
    _remote_branches(env, login=None)
    _, _, plan = env.scan(capsys, "--only", "git", "--root", env.home / "src")
    rb = _rb(plan)
    assert rb and all(i["mark"] == "keep" for i in rb.values())
    assert "cannot check" in rb["old-merged"]["reason"]


def test_remote_branch_ownership_rechecked_at_apply(env, capsys):
    _remote_branches(env)
    _, _, plan = env.scan(capsys, "--only", "git", "--root", env.home / "src")
    iid = _rb(plan)["old-merged"]["id"]
    rules = json.loads((env.fake / "gh.json").read_text())
    rules[0] = {"match": "api user", "out": "someone-else\n"}
    env.rules("gh", rules)
    code, out, _ = env.apply(capsys, "--ids", iid, "--yes")
    assert code == 1 and "not owned" in out
    assert g(env.tmp / "demo-origin.git", "branch", "--list", "old-merged")


def test_ai_session_worktrees_are_ask_and_skipped_by_category(env, capsys):
    repo, _ = make_repo(env)
    wt = repo / ".claude" / "worktrees" / "session-1"
    g(repo, "worktree", "add", "-q", "-b", "ai-branch", str(wt))
    age_tree(wt)
    _, _, plan = env.scan(capsys, "--only", "git", "--root", env.home / "src")
    it = next(i for i in items(plan, category="git-worktrees") if i["params"].get("path") == str(wt))
    assert it["mark"] == "ask" and any("AI app session" in w for w in it["warnings"])
    code, out, _ = env.apply(capsys, "--category", "git-worktrees", "--yes")
    assert "Skipped" in out and it["id"] in out and wt.exists()


# -------------------------------------------- system prune, snap command

def test_system_prune_runs_and_warns_about_stopped_containers(env, capsys):
    _docker_rules(env)
    rules = json.loads((env.fake / "docker.json").read_text())
    env.rules("docker", [{"match": "inspect --format {{.Id}}", "out": "c1|sha256:bbb|false|2020\n"},
                         {"match": "system prune", "out": ""}] + rules)
    _, _, plan = env.scan(capsys, "--only", "docker")
    item = next(i for i in plan["items"] if i["title"] == "docker system prune -af --volumes")
    assert any("webapp" in w for w in item["warnings"])
    code, out, _ = env.apply(capsys, "--ids", item["id"], "--yes")
    assert code == 0, out
    assert "system prune -af --volumes" in env.calls("docker")


@pytest.mark.parametrize("entry", ["image:app:1", "image:app", "container:webapp", "volume:db"])
def test_system_prune_is_kept_when_the_keep_list_names_an_object(env, capsys, entry):
    _docker_rules(env)
    keep = env.home / ".config" / "claude-cleanup" / "keep"
    keep.parent.mkdir(parents=True, exist_ok=True)
    keep.write_text(entry + "\n")
    _, _, plan = env.scan(capsys, "--only", "docker")
    item = next(i for i in plan["items"] if i["title"] == "docker system prune -af --volumes")
    assert item["mark"] == "keep"


@pytest.mark.parametrize("rule", [{"match": "info", "out": "20.10.24\n"},
                                  {"match": "system df -v", "rc": 1},
                                  {"match": "image ls", "rc": 1},
                                  {"match": "ps -a --no-trunc", "rc": 1},
                                  {"match": "inspect --format {{.Id}}", "rc": 1}])
def test_system_prune_is_kept_when_unsafe(env, capsys, rule):
    _docker_rules(env)
    env.rules("docker", [rule] + json.loads((env.fake / "docker.json").read_text()))
    _, _, plan = env.scan(capsys, "--only", "docker")
    item = next(i for i in plan["items"] if i["title"] == "docker system prune -af --volumes")
    assert item["mark"] == "keep"


@pytest.mark.parametrize("rule, why", [
    ({"match": "inspect --format {{.Id}}", "out": "c1|sha256:bbb|false|2020\n"}, "stopped since"),
    ({"match": "ps -a --no-trunc", "out": '{"ID": "c1", "Names": "other"}\n'}, "new container"),
    ({"match": "system df -v", "rc": 1}, "cannot list")])
def test_system_prune_refuses_changes_since_the_scan(env, capsys, rule, why):
    _docker_rules(env)
    _, _, plan = env.scan(capsys, "--only", "docker")
    item = next(i for i in plan["items"] if i["title"] == "docker system prune -af --volumes")
    env.rules("docker", [rule] + json.loads((env.fake / "docker.json").read_text()))
    code, out, _ = env.apply(capsys, "--ids", item["id"], "--yes")
    assert code == 1 and why in out
    assert not any(c.startswith("system prune") for c in env.calls("docker"))


def test_system_prune_is_kept_for_a_second_tag(env, capsys):
    _docker_rules(env)
    rows = [{"ID": "sha256:aaa", "Repository": "app", "Tag": t} for t in ("1", "stable")]
    env.rules("docker", [{"match": "image ls", "out": "".join(json.dumps(r) + "\n" for r in rows)}]
              + json.loads((env.fake / "docker.json").read_text()))
    keep = env.home / ".config" / "claude-cleanup" / "keep"
    keep.parent.mkdir(parents=True, exist_ok=True)
    keep.write_text("image:app:stable\n")
    _, _, plan = env.scan(capsys, "--only", "docker")
    item = next(i for i in plan["items"] if i["title"] == "docker system prune -af --volumes")
    assert item["mark"] == "keep"


def test_snap_check_uses_the_command_not_the_labels(env, monkeypatch):
    ctx = cl.Ctx(cl.build_parser().parse_args(["report"]))
    monkeypatch.setattr(cl, "snap_disabled", lambda: [("core", "100")])
    snap = env.bin / "snap"
    snap.write_text("#!/bin/sh\nexit 0\n")
    snap.chmod(0o755)
    monkeypatch.setattr(cl.Ctx, "sudo_ok", property(lambda self: True))
    it = cl.Item("packages-x", "packages", "ask", "snap", kind="cmd", params={
        "argv": ["snap", "remove", "firefox", "--revision=200"], "sudo": True,
        "check": "snap-rev", "name": "core", "rev": "100"})
    assert "firefox revision 200" in cl.v_cmd(ctx, it)
    it.params["argv"] = ["snap", "remove", "core", "--revision=100"]
    assert cl.v_cmd(ctx, it) is None
