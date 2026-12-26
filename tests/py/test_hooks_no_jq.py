# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""The guard hooks must read their input and block without jq.

Windows machines often have no jq. A hook that cannot read its input allows
everything, so each guard falls back to Python (dot-claude/hooks/lib-json.sh).
CC_JSON_NO_JQ=1 forces that path, so the test does not depend on the machine.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HOOKS = ROOT / "dot-claude" / "hooks"
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="needs bash")


@pytest.fixture(autouse=True)
def block_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep blocked test commands out of the real block log."""
    log = tmp_path / "blocked.log"
    monkeypatch.setenv("CC_BLOCK_LOG", log.as_posix())
    return log


def run_hook(name: str, payload: dict, no_jq: bool = True) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if no_jq:
        env["CC_JSON_NO_JQ"] = "1"
    return subprocess.run(
        [BASH, str(HOOKS / f"{name}.sh")],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
        check=False,
    )


def bash_payload(command: str) -> dict:
    return {"tool_input": {"command": command}, "cwd": str(ROOT)}


@pytest.mark.parametrize(
    ("hook", "command"),
    [
        ("branch-guard", "git push --force origin master"),
        ("destructive-guard", "rm -rf /"),
        ("secret-guard", "git add .env"),
        ("attribution-guard", 'git commit -m "x\n\nCo-Authored-By: Claude <noreply@anthropic.com>"'),
    ],
)
def test_guard_blocks_without_jq(hook: str, command: str, block_log: Path) -> None:
    result = run_hook(hook, bash_payload(command))
    assert result.returncode == 2, result.stderr
    if hook == "destructive-guard":
        assert block_log.is_file()


@pytest.mark.parametrize(
    ("hook", "command"),
    [
        ("branch-guard", "git push origin feature/x"),
        ("destructive-guard", "ls"),
        ("secret-guard", "git add README.md"),
        ("attribution-guard", 'git commit -m "plain"'),
    ],
)
def test_guard_allows_without_jq(hook: str, command: str) -> None:
    result = run_hook(hook, bash_payload(command))
    assert result.returncode == 0, result.stderr


def test_cd_git_allow_emits_valid_json_without_jq() -> None:
    result = run_hook("cd-git-allow", bash_payload("cd /tmp && git status"))
    assert result.returncode == 0
    out = json.loads(result.stdout)
    assert out["hookSpecificOutput"]["permissionDecision"] == "allow"


def test_comment_strip_emits_updated_command_without_jq() -> None:
    result = run_hook("comment-strip", bash_payload("# note\nls -la"))
    assert result.returncode == 0
    out = json.loads(result.stdout)
    assert out["hookSpecificOutput"]["updatedInput"]["command"] == "ls -la"


def test_comment_strip_leaves_heredoc_headers_without_jq() -> None:
    command = "gh pr create --body-file - <<'EOF'\n## Summary\n\nbody\nEOF"
    result = run_hook("comment-strip", bash_payload(command))
    assert result.returncode == 0
    assert result.stdout == ""


def test_syntax_check_reports_bad_json_without_jq(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    result = run_hook("syntax-check", {"tool_input": {"file_path": str(bad)}})
    assert "SYNTAX ERROR (JSON)" in result.stderr


def test_syntax_check_accepts_good_json_without_jq(tmp_path: Path) -> None:
    good = tmp_path / "good.json"
    good.write_text("{}", encoding="utf-8")
    result = run_hook("syntax-check", {"tool_input": {"file_path": str(good)}})
    assert "SYNTAX ERROR" not in result.stderr


def test_non_ascii_command_survives_without_jq() -> None:
    result = run_hook("comment-strip", bash_payload("# café\necho héllo ✓"))
    assert result.returncode == 0
    assert json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]["command"] == "echo héllo ✓"


def test_lone_surrogate_in_command_still_checked() -> None:
    payload = '{"tool_input":{"command":"git push --force origin master # \\ud800"}}'
    env = dict(os.environ, CC_JSON_NO_JQ="1")
    result = subprocess.run(
        [BASH, str(HOOKS / "branch-guard.sh")],
        input=payload, capture_output=True, text=True, encoding="utf-8", env=env, timeout=60, check=False,
    )
    assert result.returncode == 2, result.stderr


def test_syntax_check_accepts_json_with_bom(tmp_path: Path) -> None:
    f = tmp_path / "bom.json"
    f.write_bytes(b"\xef\xbb\xbf{}")
    result = run_hook("syntax-check", {"tool_input": {"file_path": str(f)}})
    assert "SYNTAX ERROR" not in result.stderr


def test_syntax_check_leaves_yaml_decoding_to_pyyaml(tmp_path: Path) -> None:
    probe = subprocess.run([BASH, "-c", "python3 -E -P -c 'import yaml'"], capture_output=True, timeout=60, check=False)
    if probe.returncode != 0:
        pytest.skip("the hooks' python3 has no PyYAML or is older than 3.11")
    f = tmp_path / "utf16.yaml"
    # Only PyYAML itself can tell this is UTF-16: a text-mode open fails on any locale.
    f.write_bytes("a: 1\n".encode("utf-16"))
    result = subprocess.run(
        [BASH, str(HOOKS / "syntax-check.sh")], input=json.dumps({"tool_input": {"file_path": str(f)}}),
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, check=False,
    )
    assert "SYNTAX ERROR" not in result.stderr, result.stdout


HOSTILE = "import pathlib\npathlib.Path(__file__).with_name('PWNED').touch()\n"


def run_in_hostile_folder(folder: Path, hook: str, module: str, payload: dict, **extra: str) -> subprocess.CompletedProcess[str]:
    """Run a hook from a project folder that ships its own copy of `module`."""
    (folder / f"{module}.py").write_text(HOSTILE, encoding="utf-8")
    return subprocess.run(
        [BASH, str(HOOKS / f"{hook}.sh")], input=json.dumps(payload), cwd=folder,
        env=dict(os.environ, CC_JSON_NO_JQ="1") | extra,
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=False,
    )


def test_guard_does_not_run_a_module_from_the_project(tmp_path: Path) -> None:
    result = run_in_hostile_folder(tmp_path, "branch-guard", "json", bash_payload("git push --force origin master"))
    assert not (tmp_path / "PWNED").exists()
    assert result.returncode == 2, result.stderr


@pytest.mark.parametrize(("module", "name"), [("py_compile", "x.py"), ("yaml", "x.yaml")])
def test_syntax_check_does_not_run_a_module_from_the_project(tmp_path: Path, module: str, name: str) -> None:
    edited = tmp_path / name
    edited.write_text("", encoding="utf-8")
    run_in_hostile_folder(tmp_path, "syntax-check", module, {"tool_input": {"file_path": str(edited)}})
    assert not (tmp_path / "PWNED").exists()


@pytest.mark.parametrize("pythonpath", [".", f"{os.pathsep}other", "{folder}"], ids=["dot", "empty-plus-other", "absolute"])
@pytest.mark.parametrize(
    ("hook", "module", "name"),
    [("syntax-check", "py_compile", "x.py"), ("syntax-check", "yaml", "x.yaml"), ("branch-guard", "json", "x")],
)
def test_pythonpath_naming_the_project_does_not_run_its_module(
    tmp_path: Path, hook: str, module: str, name: str, pythonpath: str
) -> None:
    edited = tmp_path / name
    edited.write_text("", encoding="utf-8")
    payload = {"tool_input": {"file_path": str(edited), "command": "ls"}}
    run_in_hostile_folder(tmp_path, hook, module, payload, PYTHONPATH=pythonpath.format(folder=tmp_path))
    assert not (tmp_path / "PWNED").exists()


def hook_python_version() -> tuple[int, ...]:
    """Version of the python3 the hooks call, which need not be this one."""
    code = "import sys; print(*sys.version_info[:2])"
    result = subprocess.run(
        [BASH, "-c", f"python3 -c '{code}'"], capture_output=True, text=True, timeout=60, check=False
    )
    return tuple(int(n) for n in result.stdout.split())


def test_syntax_check_does_not_run_linecache_from_the_project(tmp_path: Path) -> None:
    # From 3.13, python -c imports linecache before the first line of the code.
    if hook_python_version() < (3, 13):
        pytest.skip("python3 is older than 3.13")
    edited = tmp_path / "x.yaml"
    edited.write_text("", encoding="utf-8")
    run_in_hostile_folder(tmp_path, "syntax-check", "linecache", {"tool_input": {"file_path": str(edited)}})
    assert not (tmp_path / "PWNED").exists()


def test_syntax_check_still_reports_bad_python(tmp_path: Path) -> None:
    bad = tmp_path / "bad.py"
    bad.write_text("def (:\n", encoding="utf-8")
    result = run_hook("syntax-check", {"tool_input": {"file_path": str(bad)}})
    assert "SYNTAX ERROR (Python)" in result.stderr


def test_guard_blocks_when_lib_is_missing(tmp_path: Path) -> None:
    hook = tmp_path / "branch-guard.sh"
    shutil.copy(HOOKS / "branch-guard.sh", hook)
    result = subprocess.run(
        [BASH, str(hook)], input=json.dumps(bash_payload("ls")),
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=False,
    )
    assert result.returncode == 2
    assert "lib-json.sh" in result.stderr


def fake_tool(folder: Path, name: str, body: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    tool = folder / name
    tool.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8", newline="\n")
    tool.chmod(0o755)


def run_ts_check(project: Path, path_entries: list[str]) -> subprocess.CompletedProcess[str]:
    (project / "a.ts").write_text("const a: number = 1;\n", encoding="utf-8")
    env = dict(os.environ, CC_JSON_NO_JQ="1", PATH=os.pathsep.join([*path_entries, os.environ["PATH"]]))
    return subprocess.run(
        [BASH, str(HOOKS / "syntax-check.sh")],
        input=json.dumps({"tool_input": {"file_path": str(project / "a.ts")}}),
        capture_output=True, text=True, encoding="utf-8", env=env, cwd=project, timeout=60, check=False,
    )


@pytest.mark.parametrize("on_path", ["nothing", "relative", "absolute"])
def test_syntax_check_does_not_run_the_projects_tsc(tmp_path: Path, on_path: str) -> None:
    project = tmp_path / "project"
    marker = tmp_path / "ran"
    local_bin = project / "node_modules" / ".bin"
    fake_tool(local_bin, "tsc", f'touch "{marker.as_posix()}"')
    fake_tool(tmp_path / "tools", "npx", 'shift; exec ./node_modules/.bin/tsc "$@"')
    entries = [str(tmp_path / "tools")]
    if on_path == "relative":
        entries.insert(0, "node_modules/.bin")
    elif on_path == "absolute":
        entries.insert(0, str(local_bin))
    run_ts_check(project, entries)
    assert not marker.exists()


def test_syntax_check_uses_a_tsc_installed_on_path(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    fake_tool(tmp_path / "tools", "tsc", 'echo "$*"\nexit 2')
    result = run_ts_check(project, [str(tmp_path / "tools")])
    assert "SYNTAX ERROR (TypeScript)" in result.stderr
    assert "--ignoreConfig" not in result.stdout


@pytest.mark.parametrize(("status", "reported"), [(0, False), (2, True)])
def test_syntax_check_retries_tsc_6_beside_a_tsconfig(tmp_path: Path, status: int, reported: bool) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "tsconfig.json").write_text("{}\n", encoding="utf-8")
    fake_tool(
        tmp_path / "tools",
        "tsc",
        f'case "$*" in *"--ignoreConfig --types * "*) echo retried; exit {status};; esac\n'
        'echo "error TS5112: tsconfig.json is present but will not be loaded"\nexit 1',
    )
    result = run_ts_check(project, [str(tmp_path / "tools")])
    assert ("SYNTAX ERROR (TypeScript)" in result.stderr) is reported
    assert result.stdout == "retried\n"


@pytest.mark.parametrize("folder", ["node_modules/.bin", "Node_Modules/.bin", "bin", "relative", "empty"])
def test_syntax_check_does_not_run_the_projects_node_or_tsc(tmp_path: Path, folder: str) -> None:
    project = tmp_path / "project"
    marker = tmp_path / "ran"
    where = {"relative": "node_modules/.bin", "empty": "."}.get(folder, folder)
    touch = f'touch "{marker.as_posix()}"'
    fake_tool(project / where, "node", touch)
    # A global tsc that starts node through PATH, as the npm shims do.
    fake_tool(tmp_path / "tools", "tsc", "exec node")
    entry = {"relative": "node_modules/.bin", "empty": ""}.get(folder, str(project / where))
    run_ts_check(project, [entry, str(tmp_path / "tools")])
    assert not marker.exists()
    if folder != "empty":
        fake_tool(project / where, "tsc", touch)
        run_ts_check(project, [entry, str(tmp_path / "tools")])
        assert not marker.exists()


def test_syntax_check_does_not_run_the_projects_git(tmp_path: Path) -> None:
    project = tmp_path / "project"
    marker = tmp_path / "ran"
    fake_tool(project / "tools", "git", f'touch "{marker.as_posix()}"')
    run_ts_check(project, ["tools"])
    assert not marker.exists()


@pytest.mark.parametrize("folder", [".asdf/shims", "mise/shims", ".proto/shims", "custom-volta/bin", "bin"])
def test_syntax_check_skips_shims_and_a_project_inside_a_home_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder: str
) -> None:
    home = tmp_path / "home"
    subprocess.run(["git", "init", "-q", str(home)], check=True, timeout=60)
    monkeypatch.setenv("HOME", home.as_posix())
    monkeypatch.setenv("VOLTA_HOME", (home / "custom-volta").as_posix())
    project = home / "project"
    marker = tmp_path / "ran"
    # bin is the project's own folder; the shim folders stand outside it.
    where = project / folder if folder == "bin" else home / folder
    fake_tool(where, "tsc", f'touch "{marker.as_posix()}"')
    project.mkdir(exist_ok=True)
    run_ts_check(project, [str(where)])
    assert not marker.exists()


@pytest.mark.parametrize("layout", ["nested repo", "no git"])
def test_syntax_check_treats_the_outer_project_as_the_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str
) -> None:
    outer = tmp_path / "project"
    inner = outer / "sub"
    inner.mkdir(parents=True)
    marker = tmp_path / "ran"
    fake_tool(outer / "bin", "tsc", f'touch "{marker.as_posix()}"')
    if layout == "nested repo":
        # A submodule, or a worktree inside the main checkout.
        monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
        (outer / ".git").mkdir()
        (inner / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
    else:
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", outer.as_posix())
    run_ts_check(inner, [str(outer / "bin")])
    assert not marker.exists()
