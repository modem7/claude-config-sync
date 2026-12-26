# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""dot-agents/skills/cleanup/cleanup_windows.py: the Windows cleanup script.

The script is loaded by path and main() runs in process. It runs on Linux
too: every test uses a fake profile (USERPROFILE, LOCALAPPDATA, APPDATA,
TEMP, SystemRoot under tmp_path), fakes the elevation check, the process
runner (_spawn), the PowerShell wrapper, the Recycle Bin and the WSL
registry, so no test touches the real system, tools or network.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

SKILL = Path(__file__).resolve().parents[2] / "dot-agents" / "skills" / "cleanup"
SCRIPT = SKILL / "cleanup_windows.py"
OLD = time.time() - 400 * 86400


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses look the module up
    spec.loader.exec_module(mod)
    return mod


cw = _load(SCRIPT, "cleanup_windows_for_test")
REAL_POWERSHELL = cw.powershell


class Env:
    def __init__(self, tmp: Path, monkeypatch):
        self.tmp = tmp
        self.mp = monkeypatch
        self.home = tmp / "Users" / "me"
        self.local = self.home / "AppData" / "Local"
        self.roaming = self.home / "AppData" / "Roaming"
        self.temp = self.local / "Temp"
        self.windir = tmp / "Windows"
        self.downloads = self.home / "Downloads"
        self.work = tmp / "w" / "work"
        self.bin = tmp / "bin"
        self.plan = tmp / "state" / "plan.json"
        for d in (self.local, self.roaming, self.temp, self.downloads, self.work, self.bin,
                  self.windir / "Temp", self.windir / "System32"):
            d.mkdir(parents=True, exist_ok=True)
        env = {"USERPROFILE": self.home, "HOME": self.home, "LOCALAPPDATA": self.local,
               "APPDATA": self.roaming, "TEMP": self.temp, "TMP": self.temp,
               "SystemRoot": self.windir, "windir": self.windir, "PATH": self.bin}
        for k, v in env.items():
            monkeypatch.setenv(k, str(v))
        for var in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial", "ProgramFiles",
                    "ProgramFiles(x86)", "ProgramW6432", "ProgramData", "CARGO_HOME", "RUSTUP_HOME",
                    "PLAYWRIGHT_BROWSERS_PATH", "SystemDrive", "XDG_CONFIG_HOME", "XDG_STATE_HOME",
                    "XDG_CACHE_HOME", "XDG_RUNTIME_DIR"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.chdir(self.work)
        self.admin = False
        self.calls: list[list[str]] = []
        self.envs: list[dict | None] = []
        self.rules: dict = {}
        self.ps_calls: list[tuple[str, dict | None]] = []
        self.ps_out = {"processes": (0, "[]"), "has-optimize-vhd": (0, "yes")}
        self.bins: list[Path] = []
        self.lxss: list[tuple[str, str, str]] = []
        monkeypatch.setattr(cw, "is_windows", lambda: True)
        monkeypatch.setattr(cw, "is_admin", lambda: self.admin)
        monkeypatch.setattr(cw, "_spawn", self._spawn)
        monkeypatch.setattr(cw, "powershell", self._ps)
        monkeypatch.setattr(cw, "recycle_bin_dirs", lambda: list(self.bins))
        monkeypatch.setattr(cw, "_lxss_entries", lambda: list(self.lxss))

    def tool(self, *names: str) -> None:
        for n in names:
            # Windows finds a program only with a PATHEXT suffix.
            for name in (n, n + ".exe") if os.name == "nt" and "." not in n else (n,):
                p = self.bin / name
                p.write_text("fake")
                p.chmod(0o755)

    def _spawn(self, argv, cwd, env, timeout):
        name = os.path.basename(argv[0]).split(".")[0].lower()
        self.calls.append([name, *argv[1:]])
        self.envs.append(env)
        rule = self.rules.get(name)
        rc, out = rule(argv[1:]) if rule else (0, "")
        return subprocess.CompletedProcess(argv, rc, out, "" if rc == 0 else "boom")

    def _ps(self, name, *, env=None, timeout=None):
        assert name in cw.PS_SCRIPTS
        self.ps_calls.append((name, env))
        rc, out = self.ps_out.get(name, (0, ""))
        return subprocess.CompletedProcess(["powershell"], rc, out, "")

    def ran(self, name: str) -> list[list[str]]:
        return [c for c in self.calls if c[0] == name]

    def main(self, capsys, *argv) -> tuple[int, str, str]:
        code = cw.main([str(a) for a in argv])
        out, err = capsys.readouterr()
        return code, out, err

    def scan(self, capsys, *argv) -> dict:
        code, _out, err = self.main(capsys, "scan", "--no-usage", "--offline", "--plan", self.plan,
                                    "--min-size", "1K", *argv)
        assert code == 0, err
        return json.loads(self.plan.read_text())

    def apply(self, capsys, *argv) -> tuple[int, str, str]:
        return self.main(capsys, "apply", "--plan", self.plan, *argv)

    def ctx(self):
        return cw.Ctx(cw.build_parser().parse_args(["report"]))


@pytest.fixture
def env(tmp_path, monkeypatch) -> Env:
    return Env(tmp_path, monkeypatch)


def old_file(path: Path, text: str = "x" * 5000, when: float = OLD) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    os.utime(path, (when, when))
    return path


def _touch(path, when: float) -> None:
    # Windows cannot set the time of a link itself; skip links there.
    if os.utime in os.supports_follow_symlinks:
        os.utime(path, (when, when), follow_symlinks=False)
    elif not os.path.islink(path):
        os.utime(path, (when, when))


def age_tree(path: Path, when: float = OLD) -> None:
    for dirpath, dirnames, filenames in os.walk(path):
        for n in dirnames + filenames:
            _touch(os.path.join(dirpath, n), when)
    _touch(path, when)


def items(plan: dict, **match) -> list[dict]:
    return [i for i in plan["items"] if all(i.get(k) == v for k, v in match.items())]


def one(plan: dict, **match) -> dict:
    found = items(plan, **match)
    assert len(found) == 1, (match, [i["title"] for i in plan["items"]])
    return found[0]


def by_title(plan: dict, text: str) -> dict:
    found = [i for i in plan["items"] if text in i["title"]]
    assert len(found) == 1, (text, [i["title"] for i in plan["items"]])
    return found[0]


# ---------------------------------------------------------- loading

def test_importing_needs_no_posix_only_calls(monkeypatch):
    for name in ("geteuid", "statvfs", "fchmod", "getuid"):
        monkeypatch.delattr(os, name, raising=False)
    monkeypatch.setitem(sys.modules, "fcntl", None)
    _load(SKILL / "cleanup_linux.py", "cleanup_linux_import_check")
    mod = _load(SCRIPT, "cleanup_windows_import_check")
    assert mod.core.inspect_tree is mod.inspect_tree


def test_windows_helpers_replace_the_core_ones():
    for name, value in cw.OVERRIDES.items():
        assert getattr(cw.core, name) is value, name
    assert "root-delete" not in cw.KINDS and "regrow-journald" not in cw.KINDS
    assert {"temp", "ps", "wsl-compact"} <= set(cw.KINDS)


def test_main_refuses_to_run_off_windows(env, capsys, monkeypatch):
    monkeypatch.setattr(cw, "is_windows", lambda: False)
    code, _, err = env.main(capsys, "report")
    assert code == 2 and "Windows only" in err


# --------------------------------------------------------- refusals

def test_refusals_for_roots_profile_cwd_system_and_secrets(env):
    ctx = env.ctx()
    claude = env.home / ".claude"
    for rel in ("projects/p/t.jsonl", "remote/x", "memory/m.md"):
        (claude / rel).parent.mkdir(parents=True, exist_ok=True)
        (claude / rel).write_text("x")
    (claude / "settings.json").write_text("{}")
    (env.roaming / "app").mkdir()
    (env.local / "Docker" / "wsl").mkdir(parents=True)
    (env.local / "Docker" / "wsl" / "disk.vhdx").write_text("x")
    (env.windir / "System32" / "drivers").mkdir()
    (env.home / ".gitconfig").write_text("x")
    proj = env.home / "proj"
    proj.mkdir()
    for n in (".env", "recovery-codes.txt", "disk.vhdx"):
        (proj / n).write_text("x")
    cases = {
        os.path.abspath(os.sep): "drive root",
        env.home: "profile folder itself",
        env.home.parent: "contains the user profile",
        env.work: "current working folder",
        env.work.parent: "current working folder",
        claude / "projects" / "p": "protected",
        claude / "remote" / "x": "protected",
        claude / "memory": "protected",
        claude / "settings.json": "protected file",
        env.roaming / "app": "protected",
        env.local / "Docker" / "wsl" / "disk.vhdx": "protected",
        env.windir / "System32" / "drivers": "Windows system folder",
        env.windir / "Temp": "Windows system folder",
        env.home / ".gitconfig": "dotfile",
        proj / ".env": "secret-looking",
        proj / "recovery-codes.txt": "secret-looking",
        proj / "disk.vhdx": "virtual disk",
    }
    for path, why in cases.items():
        freed, err = cw.remove_path(path, ctx)
        assert freed == 0 and err and why in err, (path, err)
        assert os.path.lexists(path)
    ok = old_file(env.windir / "Temp" / "old.log")
    assert cw.path_refusal(ok, ctx) is None


def test_reparse_points_are_classed_as_links_or_special():
    d = stat.S_IFDIR | 0o755
    junction = SimpleNamespace(st_mode=d, st_file_attributes=cw.REPARSE | cw.DIRECTORY,
                               st_reparse_tag=cw.TAG_JUNCTION)
    dirlink = SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_file_attributes=cw.REPARSE | cw.DIRECTORY,
                              st_reparse_tag=cw.TAG_SYMLINK)
    cloud = SimpleNamespace(st_mode=stat.S_IFREG | 0o644, st_file_attributes=cw.REPARSE,
                            st_reparse_tag=0x9000001A)
    plain = SimpleNamespace(st_mode=d)
    assert cw.link_kind(junction) == "link"
    assert cw.link_kind(dirlink) == "link"
    assert cw.link_kind(cloud) == "special"
    assert cw.link_kind(plain) is None


def test_folder_links_go_with_rmdir_on_windows_and_are_never_chmodded(monkeypatch):
    done = []
    monkeypatch.setattr(cw, "_rm_dir", lambda p: done.append(("rmdir", p)))
    monkeypatch.setattr(cw, "_rm_file", lambda p: done.append(("unlink", p)))
    monkeypatch.setattr(cw, "_make_writable", lambda p, st: done.append(("chmod", p)))
    monkeypatch.setattr(cw.os, "name", "nt")
    junction = SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=cw.REPARSE | cw.DIRECTORY,
                               st_reparse_tag=cw.TAG_JUNCTION)
    filelink = SimpleNamespace(st_mode=stat.S_IFLNK, st_file_attributes=cw.REPARSE,
                               st_reparse_tag=cw.TAG_SYMLINK)
    cw._remove_one("j", junction, is_dir=False, link=True)
    cw._remove_one("f", filelink, is_dir=False, link=True)
    assert done == [("rmdir", "j"), ("unlink", "f")]


@pytest.mark.skipif(sys.platform != "win32", reason="needs real NTFS junctions")
def test_real_junction_is_removed_as_a_link(env):
    import _winapi
    precious = env.tmp / "precious"
    precious.mkdir()
    (precious / "data").write_text("keep me")
    junk = env.downloads / "junk"
    junk.mkdir()
    _winapi.CreateJunction(str(precious), str(junk / "j"))
    assert cw.link_kind(os.lstat(junk / "j")) == "link"
    _, err = cw.remove_path(junk, env.ctx())
    assert err is None and not junk.exists()
    assert (precious / "data").read_text() == "keep me"


def test_special_reparse_points_are_never_deleted(env, monkeypatch):
    ctx = env.ctx()
    real = cw.link_kind
    f = old_file(env.downloads / "cloud.txt")
    monkeypatch.setattr(cw, "link_kind", lambda st: "special" if st.st_ino == f.stat().st_ino else real(st))
    _, err = cw.remove_path(f, ctx)
    assert "special reparse point" in err and f.exists()
    d = env.downloads / "synced"
    old_file(d / "cloud.txt")
    f = d / "cloud.txt"
    _, err = cw.remove_path(d, ctx)
    assert "special reparse point" in err and f.exists()


def test_links_are_removed_never_followed(env, capsys, monkeypatch):
    if os.utime not in os.supports_follow_symlinks:
        # A link's own time cannot be set here, so move the clock instead.
        real = time.time
        monkeypatch.setattr(time, "time", lambda: real() + 100 * 86400)
    precious = env.tmp / "precious"
    precious.mkdir()
    (precious / "data").write_text("keep me")
    try:
        (env.downloads / "dirlink").symlink_to(precious, target_is_directory=True)
    except OSError:
        pytest.skip("cannot create symlinks here")
    junk = env.downloads / "junk"
    junk.mkdir()
    (junk / "inner").symlink_to(precious, target_is_directory=True)
    old_file(junk / "f.bin")
    age_tree(env.downloads)
    plan = env.scan(capsys, "--only", "files")
    ids = [i["id"] for i in items(plan, category="downloads") if i["mark"] == "ask"]
    assert len(ids) == 2
    code, out, _ = env.apply(capsys, "--ids", ",".join(ids), "--yes")
    assert code == 0, out
    assert not os.path.lexists(env.downloads / "dirlink") and not junk.exists()
    assert (precious / "data").read_text() == "keep me"


# ------------------------------------------------------------- scan

def test_scan_finds_caches_temp_downloads_with_marks(env, capsys):
    env.tool("npm", "dism", "powershell.exe")
    npm_cache = env.local / "npm-cache"
    old_file(npm_cache / "_cacache" / "blob")
    env.rules["npm"] = lambda a: (0, str(npm_cache) + "\n") if a[:2] == ["config", "get"] else (0, "")
    old_file(env.home / ".cargo" / "registry" / "cache" / "crate")
    old_file(env.local / "ms-playwright" / "chromium" / "chrome.exe")
    old_file(env.temp / "WinGet" / "setup.msi")
    old_file(env.temp / "old.txt")
    old_file(env.temp / "olddir" / "f.txt")
    age_tree(env.temp / "olddir")
    (env.temp / "new.txt").write_text("x" * 5000)
    old_file(env.downloads / "tool-setup.exe")
    old_file(env.downloads / "desktop.ini")
    old_file(env.downloads / "recovery-codes.txt")
    rb = env.tmp / "rb" / "S-1-5-21-1"
    old_file(rb / "$RABC.txt")
    env.bins = [rb]
    plan = env.scan(capsys, "--only", "caches,files,system")
    npm = by_title(plan, "npm cache")
    assert npm["mark"] == "safe" and npm["kind"] == "cmd"
    assert npm["params"]["argv"] == ["npm", "cache", "clean", "--force"]
    assert by_title(plan, "cargo")["mark"] == "safe"
    assert by_title(plan, "Playwright")["mark"] == "ask"
    assert by_title(plan, "winget")["mark"] == "safe"
    temp = one(plan, category="temp", kind="temp")
    names = sorted(os.path.basename(p) for p in temp["params"]["paths"])
    assert names == ["old.txt", "olddir"]  # WinGet is a cache item; new.txt is recent
    assert by_title(plan, "tool-setup.exe")["mark"] == "ask"
    assert by_title(plan, "recovery-codes.txt")["mark"] == "keep"
    assert not [i for i in plan["items"] if "desktop.ini" in i["title"]]
    assert one(plan, category="recycle-bin")["kind"] == "ps"
    assert not env.ran("dism")  # scan never runs a cleanup command
    assert any("NOT elevated" in n for n in plan["notes"])


def test_plan_round_trip_and_dry_run_deletes_nothing(env, capsys):
    f = old_file(env.temp / "old.txt")
    dl = old_file(env.downloads / "a.zip")
    plan = env.scan(capsys, "--only", "files")
    assert cw.load_plan(env.plan) == plan
    assert env.plan.parent == env.tmp / "state"
    ids = [i["id"] for i in items(plan, category="downloads")]
    code, out, _ = env.apply(capsys, "--category", "temp", "--ids", ",".join(ids))
    assert code == 0 and "DRY RUN" in out and "would apply" in out
    assert f.exists() and dl.exists()
    assert not (env.local / "claude-cleanup" / "removals.jsonl").exists()


def test_default_plan_and_log_live_under_localappdata(env, capsys):
    old_file(env.downloads / "a.zip")
    code, out, err = env.main(capsys, "scan", "--no-usage", "--offline", "--only", "files", "--min-size", "1K")
    assert code == 0, err
    plan_path = env.local / "claude-cleanup" / "plan.json"
    assert plan_path.is_file() and f"Plan: {plan_path}" in out
    pid = one(json.loads(plan_path.read_text()), category="downloads")["id"]
    code, out, _ = env.main(capsys, "apply", "--plan", plan_path, "--ids", pid, "--yes")
    assert code == 0, out
    log = (env.local / "claude-cleanup" / "removals.jsonl").read_text().splitlines()
    assert json.loads(log[0])["id"] == pid


def test_yes_removes_only_named_ids(env, capsys):
    a = old_file(env.downloads / "a.zip")
    b = old_file(env.downloads / "b.zip")
    plan = env.scan(capsys, "--only", "files")
    aid = by_title(plan, "a.zip")["id"]
    code, out, _ = env.apply(capsys, "--ids", aid, "--yes")
    assert code == 0, out
    assert not a.exists() and b.exists()
    assert "freed about" in out


def test_read_only_tree_is_removed(env, capsys):
    d = env.downloads / "ro"
    f = old_file(d / "f.txt")
    f.chmod(0o444)
    d.chmod(0o555)
    os.utime(d, (OLD, OLD))
    plan = env.scan(capsys, "--only", "files")
    code, out, _ = env.apply(capsys, "--ids", by_title(plan, "ro")["id"], "--yes")
    assert code == 0, out
    assert not d.exists()


def test_read_only_attribute_is_cleared_then_the_file_removed(env, capsys, monkeypatch):
    f = old_file(env.downloads / "ro.txt")
    f.chmod(0o444)

    def windows_like_unlink(p):  # Windows refuses to delete a read-only file
        if not os.stat(p).st_mode & stat.S_IWRITE:
            raise PermissionError(13, "Access is denied", p)
        os.unlink(p)

    monkeypatch.setattr(cw, "_rm_file", windows_like_unlink)
    plan = env.scan(capsys, "--only", "files")
    code, out, _ = env.apply(capsys, "--ids", by_title(plan, "ro.txt")["id"], "--yes")
    assert code == 0, out
    assert not f.exists()


def test_locked_files_are_skipped_not_fatal(env, capsys, monkeypatch):
    a = old_file(env.temp / "a.log")
    locked = old_file(env.temp / "locked.log")
    lone = old_file(env.downloads / "busy.zip")

    def unlink(p):
        if os.path.basename(p) in ("locked.log", "busy.zip"):
            raise PermissionError(32, "The process cannot access the file", p)
        os.unlink(p)

    monkeypatch.setattr(cw, "_rm_file", unlink)
    plan = env.scan(capsys, "--only", "files")
    code, out, _ = env.apply(capsys, "--category", "temp", "--yes")
    assert code == 0, out
    assert "skipped: locked, in use or access denied" in out
    assert not a.exists() and locked.exists()
    code, out, _ = env.apply(capsys, "--ids", by_title(plan, "busy.zip")["id"], "--yes")
    assert code == 1 and "skipped: locked or in use" in out and lone.exists()


def test_elevated_steps_are_keep_when_not_elevated(env, capsys):
    env.tool("dism")
    old_file(env.windir / "Temp" / "old.tmp")
    plan = env.scan(capsys, "--only", "system")
    wt = by_title(plan, str(env.windir / "Temp"))
    assert wt["mark"] == "keep" and "elevated" in wt["reason"]
    wu = by_title(plan, "Windows Update")
    assert wu["mark"] == "keep" and wu["category"] == "system"
    assert by_title(plan, "DISM")["mark"] == "keep"
    code, _, err = env.apply(capsys, "--ids", wt["id"])
    assert code == 2 and "marked keep" in err


def test_elevated_items_are_refused_when_apply_is_not_elevated(env, capsys):
    env.tool("dism")
    f = old_file(env.windir / "Temp" / "old.tmp")
    env.admin = True
    plan = env.scan(capsys, "--only", "system")
    wt = one(plan, category="temp")
    dism = by_title(plan, "DISM")
    assert wt["mark"] == "ask" and dism["mark"] == "ask"
    env.admin = False
    code, out, _ = env.apply(capsys, "--ids", f"{wt['id']},{dism['id']}", "--yes")
    assert code == 1 and out.count("REFUSED: needs an elevated") == 2
    assert f.exists() and not env.ran("dism")
    env.admin = True
    code, out, _ = env.apply(capsys, "--ids", f"{wt['id']},{dism['id']}", "--yes")
    assert code == 0, out
    assert not f.exists()
    assert env.ran("dism") == [["dism", "/Online", "/Cleanup-Image", "/StartComponentCleanup"]]


def test_keep_list_is_honoured(env, capsys):
    keep = env.roaming / "claude-cleanup" / "keep"
    keep.parent.mkdir(parents=True)
    keep.write_text("path:~/Downloads/keep-me.zip\n" + f"path:{env.temp / 'mine'}\n")
    k = old_file(env.downloads / "keep-me.zip")
    old_file(env.temp / "mine" / "x.txt")
    age_tree(env.temp / "mine")
    old_file(env.temp / "other.txt")
    plan = env.scan(capsys, "--only", "files")
    kept = by_title(plan, "keep-me.zip")
    assert kept["mark"] == "keep" and "keep list" in kept["reason"]
    temp = one(plan, category="temp")
    assert [os.path.basename(p) for p in temp["params"]["paths"]] == ["other.txt"]
    code, _, err = env.apply(capsys, "--ids", kept["id"], "--yes")
    assert code == 2 and "marked keep" in err and k.exists()


def test_secret_like_names_are_keep(env, capsys):
    old_file(env.downloads / "github-recovery-codes.txt")
    old_file(env.downloads / "proj" / ".env")
    age_tree(env.downloads / "proj")
    plan = env.scan(capsys, "--only", "files")
    for name in ("github-recovery-codes.txt", "proj"):
        it = by_title(plan, name)
        assert it["mark"] == "keep" and "secret-looking" in it["reason"], it


def test_current_working_folder_is_refused(env, capsys, monkeypatch):
    proj = env.downloads / "oldproj"
    old_file(proj / "f.txt")
    age_tree(proj)
    monkeypatch.chdir(proj)
    plan = env.scan(capsys, "--only", "files")
    it = by_title(plan, "oldproj")
    assert it["mark"] == "keep" and "current working folder" in it["reason"]
    _, err = cw.remove_path(proj, env.ctx())
    assert "current working folder" in err and proj.exists()


def test_edited_plan_cannot_escape_the_temp_folder_or_the_allow_list(env, capsys):
    env.tool("npm")
    victim = old_file(env.home / "Documents" / "thesis.docx")
    old_file(env.temp / "old.txt")
    npm_cache = env.local / "npm-cache"
    old_file(npm_cache / "_cacache" / "blob")
    env.rules["npm"] = lambda a: (0, str(npm_cache)) if a[:2] == ["config", "get"] else (0, "")
    plan = env.scan(capsys, "--only", "caches,files")
    for it in plan["items"]:
        if it["category"] == "temp":
            it["params"]["paths"].append(str(victim))
        if it["kind"] == "cmd":
            it["params"]["argv"] = ["npm", "exec", "evil"]
    env.plan.write_text(json.dumps(plan))
    code, out, _ = env.apply(capsys, "--category", "temp,pkg-cache", "--yes")
    assert code == 1
    assert "not directly inside the temp folder" in out and "allow-list" in out
    assert victim.exists() and not [c for c in env.ran("npm") if "exec" in c]


def test_in_use_warning_comes_from_process_command_lines(env, capsys):
    busy = env.downloads / "busy"
    old_file(busy / "f.txt")
    age_tree(busy)
    old_file(env.downloads / "busy2.zip")
    rows = [{"ProcessId": 4242, "Name": "Code.exe", "ExecutablePath": "C:\\Program Files\\Code.exe",
             "CommandLine": f'"Code.exe" "{busy}"'},
            {"ProcessId": os.getpid(), "Name": "python.exe", "CommandLine": str(env.downloads)}]
    env.ps_out["processes"] = (0, json.dumps(rows))
    plan = env.scan(capsys, "--only", "files")
    assert any("Code.exe (pid 4242" in w for w in one(plan, title=os.path.join("~", "Downloads", "busy"))["warnings"])
    assert not by_title(plan, "busy2.zip")["warnings"]  # a longer name is not the same path


# ------------------------------------------------------ recycle bin

def test_recycle_bin_is_emptied_through_the_powershell_wrapper(env, capsys):
    env.tool("powershell.exe")
    rb = env.tmp / "rb" / "S-1-5-21-1"
    old_file(rb / "$RABC.txt")
    env.bins = [rb]
    plan = env.scan(capsys, "--only", "system")
    it = one(plan, category="recycle-bin")
    code, out, _ = env.apply(capsys, "--category", "recycle-bin")
    assert code == 0 and not [c for c in env.ps_calls if c[0] == "clear-recycle-bin"]
    code, out, _ = env.apply(capsys, "--ids", it["id"], "--yes")
    assert code == 0, out
    assert [c[0] for c in env.ps_calls].count("clear-recycle-bin") == 1


def test_powershell_wrapper_runs_only_fixed_encoded_scripts(env):
    env.tool("powershell.exe")
    r = REAL_POWERSHELL("optimize-vhd", env={"CLEANUP_VHD": "C:\\d\\ext4.vhdx"})
    assert r.returncode == 0
    assert env.envs[-1]["PYTHONUTF8"] == "1"
    argv = env.calls[-1]
    assert argv[:-1] == ["powershell", "-NoLogo", "-NoProfile", "-NonInteractive",
                         "-OutputFormat", "Text", "-EncodedCommand"]
    script = base64.b64decode(argv[-1]).decode("utf-16-le")
    assert "Optimize-VHD -Path $env:CLEANUP_VHD -Mode Full" in script
    assert "ext4.vhdx" not in script  # the value travels in the environment
    assert env.envs[-1]["CLEANUP_VHD"] == "C:\\d\\ext4.vhdx"
    with pytest.raises(KeyError):
        REAL_POWERSHELL("Remove-Item C:\\")


def test_batch_files_never_get_cmd_special_characters(env):
    env.tool("npm.cmd")
    assert cw.run(["npm.cmd", "cache", "x&calc"]).returncode == 126
    assert cw.run(["npm.cmd", "cache", "clean", "--force"]).returncode == 0
    assert env.ran("npm") == [["npm", "cache", "clean", "--force"]]
    assert cw.run(["not-installed"]).returncode == 127


# ------------------------------------------------- Docker and WSL

def _wsl_setup(env: Env) -> tuple[Path, Path]:
    env.tool("wsl", "diskpart")
    distro = env.local / "Packages" / "Ubuntu" / "LocalState"
    vhd = distro / "ext4.vhdx"
    vhd.parent.mkdir(parents=True)
    vhd.write_bytes(b"\0" * 4096)
    env.lxss = [("Ubuntu", "\\\\?\\" + str(distro) if os.name == "nt" else str(distro), "ext4.vhdx")]
    docker = env.local / "Docker" / "wsl" / "disk" / "docker_data.vhdx"
    docker.parent.mkdir(parents=True)
    docker.write_bytes(b"\0" * 4096)
    env.rules["wsl"] = lambda a: (0, "Ubuntu\n") if "--running" in a else (0, "")
    return vhd, docker


def test_wsl_disks_are_keep_when_not_elevated(env, capsys):
    _wsl_setup(env)
    plan = env.scan(capsys, "--only", "wsl")
    wsl = items(plan, category="wsl")
    assert len(wsl) == 2 and all(i["mark"] == "keep" and "elevated" in i["reason"] for i in wsl)
    assert any("virtual disks:" in n and "Ubuntu 4.0 KiB" in n for n in plan["notes"])


def test_docker_and_wsl_items_are_id_only(env, capsys):
    vhd, _docker = _wsl_setup(env)
    env.admin = True
    plan = env.scan(capsys, "--only", "wsl")
    it = by_title(plan, "Ubuntu")
    assert it["mark"] == "ask" and it["kind"] == "wsl-compact"
    assert cw.WSL_WARNING in it["warnings"] and any("running now: Ubuntu" in w for w in it["warnings"])
    for cat in ("wsl", "docker-volumes", "docker-containers", "docker-builders"):
        code, _, err = env.apply(capsys, "--category", cat)
        assert code == 2 and "item by item" in err, cat
    n = len(env.ran("wsl"))
    code, out, _ = env.apply(capsys, "--ids", it["id"])
    assert code == 0 and "would apply" in out and "wsl --shutdown" in out
    assert [c for c in env.ran("wsl")[n:] if "--shutdown" in c] == []
    code, out, _ = env.apply(capsys, "--ids", it["id"], "--yes")
    assert code == 0, out
    assert ["wsl", "--shutdown"] in env.ran("wsl")
    assert ("optimize-vhd", {"CLEANUP_VHD": str(vhd)}) in env.ps_calls
    assert not env.ran("diskpart")


def test_wsl_compaction_falls_back_to_diskpart(env, capsys):
    vhd, _ = _wsl_setup(env)
    env.admin = True
    env.ps_out["has-optimize-vhd"] = (0, "no")
    seen = []

    def diskpart(args):
        seen.append(Path(args[1]).read_text())
        return 0, "DiskPart successfully compacted the virtual disk file."

    env.rules["diskpart"] = diskpart
    plan = env.scan(capsys, "--only", "wsl")
    code, out, _ = env.apply(capsys, "--ids", by_title(plan, "Ubuntu")["id"], "--yes")
    assert code == 0, out
    assert f'select vdisk file="{vhd}"' in seen[0] and "compact vdisk" in seen[0]
    assert "attach vdisk readonly" in seen[0]
    assert not list((env.local / "claude-cleanup").glob("diskpart-*"))  # script removed


def test_wsl_compaction_refused_for_an_unknown_disk(env, capsys):
    _wsl_setup(env)
    env.admin = True
    plan = env.scan(capsys, "--only", "wsl")
    it = by_title(plan, "Ubuntu")
    env.lxss = []
    code, out, _ = env.apply(capsys, "--ids", it["id"], "--yes")
    assert code == 1 and "no longer a known WSL" in out
    assert ["wsl", "--shutdown"] not in env.ran("wsl")


# -------------------------------------------------------------- git

def test_find_repos_skips_links_appdata_and_protected(env):
    (env.home / "src" / "a" / ".git").mkdir(parents=True)
    (env.local / "tool" / "b" / ".git").mkdir(parents=True)
    other = env.tmp / "elsewhere" / "c"
    (other / ".git").mkdir(parents=True)
    try:
        (env.home / "linked").symlink_to(other.parent, target_is_directory=True)
    except OSError:
        pass
    found = cw.find_repos(env.ctx(), [env.home], 5)
    assert [p.name for p in found] == ["a"]
