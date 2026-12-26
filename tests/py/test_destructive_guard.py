# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""Two checks of destructive-guard.sh that must not match too widely or too narrowly.

The force-checkout check must stay inside the git command it belongs to, and the
delete check must ignore a delete command that is only quoted text for a reader.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[2] / "dot-claude" / "hooks" / "destructive-guard.sh"
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="needs bash")


def run_guard(command: str, log: Path) -> int:
    env = dict(os.environ, CC_BLOCK_LOG=log.as_posix(), CC_ALLOW_DESTRUCTIVE="0")
    return subprocess.run(
        [BASH, str(HOOK)],
        input=json.dumps({"tool_input": {"command": command}}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
        check=False,
    ).returncode


@pytest.mark.parametrize(
    "command",
    [
        "git checkout -f main",
        "git switch --force topic",
        "git switch topic --discard-changes",
        "git status && git switch -f topic",
        "git checkout main 2>&1 -f",
        "git checkout main >&2 --force",
        "git checkout main &>out.log -f",
        "git checkout main && git co -f x",
        "git checkout main; echo -f | xargs git checkout",
        'git checkout "feat;x" -f',
        "git switch 'a|b' --discard-changes",
        'git checkout a\\;b -f',
        'git checkout $(git rev-parse x | head -1) -f',
        'git checkout `echo a;echo b` -f',
        'git checkout ${B:-a|b} -f',
        'git checkout main >|out.log -f',
        'git checkout main > >(tee a | cat) -f',
        'git checkout main & git checkout -f x',
        'git checkout main | git checkout -f x',
        'git checkout main && (git checkout -f x)',
        'git checkout main; if true; then git checkout -f x; fi',
        'git checkout main && git -C repo checkout -f x',
        'git checkout main && sudo git switch --force x',
    ],
)
def test_force_checkout_is_blocked(command: str, tmp_path: Path) -> None:
    log = tmp_path / "blocked.log"
    assert run_guard(command, log) == 2
    assert "git checkout/switch --force" in log.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "command",
    [
        "git switch -q --detach origin/topic && rm -f note.txt",
        "git checkout main; rm -f note.txt",
        "git checkout main | grep -f patterns.txt",
        "git checkout main || cp -f a b",
        "git switch topic & tail -f out.log",
        "git switch topic 2>&1 && rm -f note.txt",
        'git switch "topic" && rm -f note.txt',
    ],
)
def test_force_flag_of_a_later_command_is_allowed(command: str, tmp_path: Path) -> None:
    assert run_guard(command, tmp_path / "blocked.log") == 0


@pytest.mark.parametrize(
    "command",
    [
        "grep -rn 'rm -rf /' docs",
        'grep -n "rm -rf /" hook.sh | head -5',
        'grep -E "rm\\s+-rf /" hook.sh 2>/dev/null',
        "echo 'never run rm -rf /'",
        "echo 'rm -rf ~/' >/dev/null; grep 'rm -rf /' f 2>/dev/null",
        'git commit -m "guard: stop rm -rf / in quotes from matching"',
        "git commit -m 'first line\nrm -rf / is only text here'",
        'echo "it\'s rm -rf / in text" 2>&1 | tail -1',
    ],
)
def test_delete_text_quoted_for_a_reader_is_allowed(command: str, tmp_path: Path) -> None:
    assert run_guard(command, tmp_path / "blocked.log") == 0


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf /",
        "bash -c 'rm -rf /'",
        "ssh host 'rm -rf /'",
        "eval 'rm -rf /'",
        "echo 'rm -rf /' | sh",
        "echo 'rm -rf /' | xargs -I{} sh -c {}",
        "echo 'rm -rf /' > run.sh; bash run.sh",
        "echo 'rm -rf /' >> ~/.bashrc",
        'echo "$(rm -rf /)"',
        'echo "`rm -rf /`"',
        "echo \\'; rm -rf / ; echo \\'",
        "echo \"it's\"; rm -rf / ; echo \"'\"",
        "echo a # '\nrm -rf /\n'",
        "echo ok\nrm -rf /",
        "echo ok & rm -rf /",
        "grep x <(rm -rf /)",
        "cat <<'EOF' | bash\nrm -rf /\nEOF",
        "rg --pre 'rm -rf /' x .",
        "printf -v 'a[$(rm -rf /)]' x",
        "printf -v GIT_EDITOR 'rm -rf / #'; git commit",
        "echo 'rm -rf / #' x2>&1run.sh",
        "echo 'rm -rf /' >/dev/nullx",
        "echo 'rm -rf / #' x2>&1\rrun.sh",
        "echo 'rm -rf / #' x2>&1\frun.sh",
        "echo 'rm -rf / #' >/dev/null\vx",
        "git -c core.editor=x commit -m 'rm -rf /'",
        "find . -exec sh -c 'rm -rf /' ';'",
    ],
)
def test_delete_that_could_run_is_blocked(command: str, tmp_path: Path) -> None:
    assert run_guard(command, tmp_path / "blocked.log") == 2


@pytest.mark.parametrize(
    "command",
    [
        'rm -rf "/"',
        'rm -rf "/home/x"; echo done',
        "rm -rf '/etc'",
        'rm -rf "~/"',
        'rm "-rf" /home/x',
        "'rm' -rf /",
        'rm -rf /ho""me/x',
        "rm -rf \\/etc",
        "rm -rf /ho\\me/x",
        "r\\m -rf /",
        "rm -rf \\\n/home/x",
        '/bin/"rm" -rf /',
    ],
)
def test_quoted_delete_of_a_sensitive_path_is_blocked(command: str, tmp_path: Path) -> None:
    assert run_guard(command, tmp_path / "blocked.log") == 2


@pytest.mark.parametrize(
    "command",
    [
        'rm -rf "node_modules"',
        'rm -rf "./dist/"',
        'rm -f "/tmp/x"',
        'rm -rf "/home/x/node_modules"',
        'rg "confirm" .',
        'rg "alarm" ../src',
        "cd src && grep -rn 'platform' .",
        'docker run --rm "/IMG"',
    ],
)
def test_quoted_delete_of_a_safe_path_is_allowed(command: str, tmp_path: Path) -> None:
    assert run_guard(command, tmp_path / "blocked.log") == 0


@pytest.mark.parametrize(
    "command",
    [
        # claude-config#353: a read-only chain with delete text in a pattern.
        'cd /c/x/cv; R=3580c66; git show $R:web/test.py | grep -nE "def |status" | head -120; '
        'grep -n "" /c/x/blocked.log | grep -vE "path \\| cmd: rm -rf /$" | tail -15 | cut -c1-200',
        "git log --oneline -5; git status; grep 'rm -rf /' f",
        'git diff HEAD | grep -E "(rm -rf /$|x)"',
        # A folder name ending in the delete command, then a parent path, in a
        # line that only reads.
        "cd /c/x/cv && git show --stat 5cccd62 | head -30; git show 5cccd62 -- 'web/*.css' | head; "
        "ls ../state/web-form ../state/web-form/plans; grep -n -i -E 'warn|page' ../state/web-form/design.md",
        "ls web-form ../project-state",
        "ls ../a/web-form ..",
        "cd x && grep -rn platform ../src",
        "git commit -m 'explain rm -rf / and --output'",
        "grep -rn 'rm -rf /' *.md",
    ],
)
def test_read_only_command_is_allowed(command: str, tmp_path: Path) -> None:
    assert run_guard(command, tmp_path / "blocked.log") == 0


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf ..",
        "rm -rf ../",
        "$1rm -rf /home/x",
        "env -Srm -rf /home/x",
        "grm -rf ../x",
        "safe_rm -rf ~/",
        "rm -rf web-form /",
        "printf 'a\\nrm -rf web-form /' | sh",
        "echo -e 'a\\0012rm -rf platform ../y' | sh",
        "$1rm -rf web-form /",
        "env -Srm -rf web-form /",
        "rm -rf web-form ~/",
        "r\\m -rf platform ../y",
        "find platform ../y -delete",
        "echo x; git log -1 $_:x --format='format:rm -rf /'",
        "git-rm -rf ../x",
        "git log -1 --o?tput=run.sh --format='format:rm -rf /'",
        "git log --format='format:rm -rf /' *",
        "printf '%srm -rf ../x' '' | sh",
        "sed '1erm -rf ../x' f",
        "printf 'a\\u000arm -rf ../x' | sh",
        "echo -e 'a\\0012rm -rf ../x' | sh",
        "R=output; git log --$R=run.sh --format='format:rm -rf /'",
        "git log --o$Z --format='format:rm -rf /'",
        "git show $R --format='format:rm -rf /'",
        "git log --$R:x --format='format:rm -rf /'",
        "/bin/rm -rf /",
        "sudo /bin/rm -rf /etc",
        "\\rm -rf ..",
        "ls web-form; rm -rf ../x",
        "true;rm -rf ..",
        "printf 'a\\nrm -rf ../x' | sh",
        "printf 'a\\x0arm -rf ../x' | sh",
        "printf 'a\\012rm -rf ../x' | sh",
        # The new readers must not carry quoted text to somewhere it can run.
        "git show --output=run.sh --format='format:rm -rf /'; echo done",
        "git log '--output=run.sh' --format='format:rm -rf /'",
        "git log --outp=run.sh --format='format:rm -rf /'",
        "git diff \"--o\\\nutput=run.sh\" 'rm -rf /'",
        "GIT_PAGER='rm -rf /'; git log",
        "GIT_EXTERNAL_DIFF=x; echo 'rm -rf /'",
        "R='rm -rf /'; echo $R",
        "R=x $R 'rm -rf /'",
        "$R 'rm -rf /'",
        "cd x; $R 'rm -rf /'",
        "echo $'\\''; rm -rf /; echo \\''",
        "echo \"rm -rf / $$\"",
        "echo \"$(rm -rf /)$\"",
        "echo \"$[1] rm -rf /\"",
        "cd x && sh -c 'rm -rf /'",
        "cut -c1 f | sh -c 'rm -rf /'",
    ],
)
def test_real_delete_stays_blocked(command: str, tmp_path: Path) -> None:
    assert run_guard(command, tmp_path / "blocked.log") == 2


@pytest.mark.parametrize(
    "command",
    [
        # claude-config#358: the target ends at shell syntax, not a space.
        "(rm -rf ..)",
        "(rm -rf ~)",
        "(cd x; rm -rf .)",
        "rm -rf ..; echo ok",
        "{ rm -rf ..;}",
        "echo $(rm -rf ..)",
        "echo `rm -rf ..`",
        "rm -rf .. && echo ok",
        "rm -rf ..|cat",
        "rm -rf .. 2>/dev/null",
        "rm -rf .. >log",
        "rm -rf .. # tidy",
        "echo 'rm -rf ..' | sh",
        "printf 'rm -rf ..\\n' | sh",
        # claude-config#358: the text "rm " does not appear as written.
        "env -S'rm' -rf /",
        "env -iS'rm' -rf ..",
        "$1'rm' -rf /",
        '"$1"\'rm\' -rf /',
        "${x}''rm -rf /",
        "rm.exe -rf /",
        "rm.exe -rf ..",
        "/usr/bin/rm.exe -rf ~/",
        "rm.EXE -rf /",
        "rM.exe -rf ..",
        "rm.exe --no-preserve-root -rf /",
        "$1$2'rm' -rf /",
        "$x$y'rm' -rf ..",
        "$1r'm' -rf /",
        "$1r\\m -rf /",
        'printf "rm -rf ..\\\\n" | sh',
        "printf 'rm -rf ..\\012' | sh",
        "printf 'rm -rf ..\\x0a' | sh",
        "printf 'rm -rf ..\\t' | sh",
        "printf 'rm -rf ..\\necho done' | sh",
        "echo 'rm -rf ..' $x | sh",
        "bash -c 'rm -rf ..' _",
        'bash -c \'rm -rf ".."\' _',
        "bash -c \"rm -rf '..'\" _",
        'bash -c \'"rm" -rf ..\' _',
        "printf 'rm -rf ..\\40' | sh",
        "$x$1r'm' -rf /",
        "rm -rf .. 2>/tmp/err",
        "rm -rf ..; ls dist/",
        "'rm' --no-preserve-root -rf /",
        "env -S'rm' --no-preserve-root -rf /",
    ],
)
def test_disguised_delete_is_blocked(command: str, tmp_path: Path) -> None:
    assert run_guard(command, tmp_path / "blocked.log") == 2


@pytest.mark.parametrize(
    "command",
    [
        "grep -rn '(rm -rf ..)' docs",
        "git commit -m 'guard: block (rm -rf ..) and rm.exe -rf /'",
        "rm.exe -rf node_modules",
        "(rm -rf dist)",
        "rm -f ..bak; echo ok",
        "rm -f .env; echo ok",
        'rm -f "$1/.env"',
        'rm -f "$1/$2"',
        "rm -rf $1/*",
        'rm -rf "$dir"/*',
        'rm -rf "${dir}"/*.log',
        'rm -f "$HOME"/.zcompdump',
        'rm -f ".env"',
        "echo $firm .; ls",
        "rm -f .'env'",
        'rm -f ."env"; echo ok',
        "(cd x && confirm .)",
    ],
)
def test_near_miss_of_a_disguised_delete_is_allowed(command: str, tmp_path: Path) -> None:
    assert run_guard(command, tmp_path / "blocked.log") == 0


@pytest.mark.parametrize(
    "command",
    [
        # Flags, extra operands, traversal, and a safe directory elsewhere on the line.
        'rm -rf /home/x/dist/../.ssh',
        'rm -Rf /etc/dist/../passwd',
        'rm -rf node_modules/../?*',
        'rm -rf "Old (x86)" ~',
        'rm -rf "a & b" /home/x',
        'rm -rf "#a#" /home/x',
        'rm -rf `cat l` /home/x',
        'rm -rf $((1+1)) /home/x',
        'rm -rf $(cat l |\n head -1) /home/x',
        'rm -rf $(echo $(cat l)) /home/x',
        'rm -rf {dist,..}',
        'rm -rf {dist,/etc}',
        'rm -rf /tmp/../etc',
        'rm -rf dist &>/dev/null /home/x',
        "bash -c 'rm -Rf /etc' --cached",
        'rm -Rf dist/../../x',
        'rm -Rf /',
        'rm --recursive --force /',
        'rm -rf -- ..',
        'rm -rf .. x',
        'rm -rf ~ foo',
        'rm -rf node_modules/..',
        'rm -rf / 2>/tmp/err',
        'rm -rf /; ls dist/',
        'rm -rf /home/x dist',
        'rm -rf /etc && ls node_modules/',
        "'rm' --no-preserve-root -rf /",
        'r\\m --no-preserve-root -rf /',
        'rm / -rf',
        'rm -r -v ~',
        'rm -rf dist/../..',
        'rm -Rf $(cat list) /',
        "bash -c 'rm -Rf /' _",
        "printf 'rm -Rf /\\n' | sh",
        "$x'rm' -Rf /",
        '# rm -rf dist\'s friends\nrm -rf "Old (x86)" /home/x',
        'rm -rf <(true) /home/x',
        'rm -rf {a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}',
        'rm -rf {a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b} /',
        'rm -Rf ../../dist/../x',
        'rm -rf $(echo ")") /home/x',
        'rm -rf $(echo "(") /home/x',
        "rm -rf ./../src",
        "rm -rf $'a\\' (b)' /home/x",
        # An apostrophe in a heredoc or comment inside $(...).
        "git commit -m \"$(cat <<'E'\ndon't do it\nE\n)\" && rm -rf \"Old (x86)\" /home/x",
        "git commit -m \"$(cat <<'E'\ndon't do it\nE\n)\" && rm -rf $(cat l) /home/x",
        "rm -rf dist $(cat l # don't\n) /home/x",
        # $$ before a quote, and readings that end with something still open.
        "rm -rf $$'a\\' \"Old (x86)\" /home/x",
        "rm -rf $(echo \")\" # don't\n) /home/x",
        "cat <<E\ndon't\nE\nrm -rf \"Old (x86)\" /home/x",
        # Inside $(...), a # is a comment only where a word starts.
        "rm -Rf $(echo a\\ #) /",
        "rm -Rf $(echo a\\ #x) dist /etc",
        "rm -Rf $(# :)\necho dist) /etc",
        "rm -Rf $(true;(# ))\n)\necho dist) /home/x",
        # Quoted separators when a heredoc or case upsets the reading.
        "cat <<E\ndon't\nE\nrm -Rf \"a;b\" /etc",
        "cat <<-'E'\n\tdon't\n\tE\nrm -Rf \"a #b\" /etc",
        "cat <<E\n'\nE\nrm -Rf \"a;b\" /etc\ncat <<E\n'\nE",
        "echo \"$(case a in a) echo '\"';; esac)\"\nrm -Rf \"a;b\" /etc",
        # A quoted << or > must not weaken that reading.
        "echo \"<<E\"\necho \"$(case a in a) echo '\"';; esac)\"\nrm -Rf \"a;b\" /etc",
        "echo \"$(case a in a) echo '\"';; esac)\"\nrm -Rf \"a>b\" /etc",
        # Nothing else on a whole line may switch that reading off.
        "echo \"$(case a in a) echo '\"';; esac)\"\nrm -- \"x;y\"; rm -Rf \"a;b\" /etc",
        "echo \"$(case a in a) echo '\"';; esac)\"\ngit log; rm -Rf \"a;b\" /etc; echo --cached",
        "echo \"$(case a in a) echo '\"';; esac)\"\nrm -Rf \"a;b>\" /etc",
        # A # inside ${...} is not a comment.
        "rm -Rf $(echo ${v:- #}) /etc $(true\n)",
    ],
)
def test_sensitive_target_of_a_recursive_delete_is_blocked(command: str, tmp_path: Path) -> None:
    log = tmp_path / "blocked.log"
    assert run_guard(command, log) == 2
    # On Linux a target of / gets the mounted-filesystem message instead.
    assert "BLOCKED: rm on " in log.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "command",
    [
        'rm -rf ../../node_modules',
        'rm -rf ../../build',
        'rm -rf "$ROOT/../../node_modules"',
        'rm -rf ../dist/assets',
        'rm -rf {dist,build}',
        'rm -rf "${dir}"/{a,b}',
        'rm -rf "Old (x86)" dist',
        'git -C repo rm -r --cached .',
        'rm -f "$1/$2"',
        'rm -rf "$dir"/*',
        'rm -rf ./dist',
        'rm -rf node_modules dist build',
        'rm -rf /home/x/proj/node_modules',
        'rm -rf ../build',
        'rm -rf "$SCRIPT_DIR/../build"',
        'rm -rf ~/.cache/pip',
        'git rm -r --cached .',
        'rm -rf dist # not ..',
        'rm -rf dist && cp -R / x',
        'rm -rf dist; ls ..',
        'rm -rf build 2>/dev/null; cd ..',
        'find . -name x -exec rm -rf {} +',
        'docker run --rm -v a:/b img ls -R /',
        "grep -rn 'rm -Rf /' docs",
        "git commit -m 'guard: block rm --recursive /'",
        'rm -rf "$(mktemp -d)"',
        'rm -rf ../../node_modules/foo',
        'rm -rf ../../dist/assets',
        'rm -rf "$ROOT/../../node_modules/.vite/deps"',
        'rm -rf "$D"/../*.tmp',
        'find . -name d -exec rm -rf {} \\; -o -path ../x -print',
        'git.exe rm -r --cached .',
        'rm -rf ../*/node_modules',
        'rm -rf "$(echo ")")/build"',
        "rm -rf ./node_modules/.cache",
        # Cleanup and commit on one line, with a heredoc message.
        "rm -rf dist && git add . && git commit -m \"$(cat <<'E'\ndon't do it\nE\n)\"",
        "rm -rf dist && git add . && git commit -m \"$(cat <<'E'\nfix: guard (#358)\nE\n)\"",
        "git commit -m \"$(cat <<'E'\ndon't do it\nE\n)\" && rm -rf \"$tmp\" && cd ..",
        "cat > n.md <<'E'\ndon't\nE\nrm -rf dist && cd ..",
        "rm -rf ./~",
        "rm -rf './~/x'",
        'rm -rf "$ROOT"/../*/dist',
        "rm -rf " + " ".join(f"f{i}" for i in range(300)),
        "git add . && rm -rf build && git commit -F - <<'EOF'\ndon't keep output\nEOF",
        "rm -rf build; cd ..; cat <<EOF\nit's done\nEOF",
        "rm -rf $(# old ones\ncat list) dist",
        "echo $((16#ff)) ${#x}; rm -rf dist; ls ..",
        "rm -rf build; x=$((1<<n)); cd ..",
        # One reading loses its place on a quoted ( or # inside $(...).
        "n=$(grep -c \"(\" f); rm -rf dist && cd ..",
        "rm -rf dist && git add . && git commit -m \"$(printf 'fix (#358)')\"",
        "v=$(awk -F'(' '{print $2}' f); rm -rf build; cp -r out .",
        "rm -rf dist; x=\"$(gh issue list --search \"see #12\")\"; cd ..",
    ],
)
def test_ordinary_cleanup_is_allowed(command: str, tmp_path: Path) -> None:
    assert run_guard(command, tmp_path / "blocked.log") == 0


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf /root",
        "rm -rf /root/",
        "rm -rf /root/.ssh",
        "rm -rf /opt",
        "rm -r /opt/*",
        "rm -rf /tmp/../opt",
        "rm -rf $HOME",
        'rm -rf "$HOME"',
        "rm -rf ${HOME}",
        'rm -rf "${HOME:?}"/*',
        "rm -rf $HOME/*",
        "rm -rf $HOME/Documents",
        "rm -rf $HOME/dist/..",
        "rm -rf build $HOME",
        "rm -rf {dist,$HOME}",
        "rm -rf $USERPROFILE",
        'rm -rf "$USERPROFILE"',
        "rm -rf ${USERPROFILE}",
        "rm -rf /c/Users",
        "rm -rf /d/users/",
        "rm -rf /C/Users/x",
        "rm -rf C:/Users",
        "rm -rf c:/Users/x",
        "rm -rf 'C:\\Users'",
        'rm -rf "D:\\\\Users"',
        "rm -rf C:\\\\Users",
        "rm -rf 'C:\\Users\\x\\dist\\..'",
        "rm -rf /c",
        "rm -rf /c/*",
        "rm -rf C:/",
        "bash -c 'rm -rf /opt'",
        "sudo rm -fr /root",
        # $IFS as the separator.
        "rm -rf${IFS}/root",
        "rm${IFS}-rf${IFS}/etc",
        "rm -rf$IFS$HOME",
        "rm$IFS-rf$IFS/",
        "rm$IFS$9-rf$IFS$9/etc",
        "rm${IFS:0:1}-rf${IFS}..",
        "rm -rf$IFS$IFS/opt",
        # A letter straight after the braces or $9 is not part of the name.
        "rm -rf${IFS}C:/Users",
        "rm -rf${IFS}c:/",
        "sudo${IFS}rm -rf /opt",
        "rm -rf$IFS$9C:/Users",
        # A safe name inside the expansion does not excuse the variable.
        "rm -rf ${HOME:-/tmp/x}",
        "rm -rf ${USERPROFILE:-/build/}",
        "rm -rf ${HOME:-${X}/tmp/}",
        # Braces around the name must not hide it from brace expansion.
        "rm -rf {dist,${HOME}}",
        "rm -rf {dist,${USERPROFILE}}",
        # Globs that take the protected folder with them.
        "rm -rf /c/*/",
        "rm -rf C:/*/",
        "rm -rf /c/U*",
        "rm -rf /c/?*",
        "rm -rf /c/[U]sers",
        "rm -rf /roo?",
        "rm -rf /op*",
        "rm -rf /c/?sers",
        "rm -rf D:/*sers",
        "rm -rf ${HOME:-/tmp/a b}",
        "rm -rf ${HOME:-/tmp/{a}/x}",
        "rm -rf {dist,${HOME:-/tmp/a b}}",
    ],
)
def test_recursive_delete_of_a_protected_root_is_blocked(command: str, tmp_path: Path) -> None:
    log = tmp_path / "blocked.log"
    assert run_guard(command, log) == 2
    assert "BLOCKED: rm on " in log.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf $HOME/project/node_modules",
        'rm -rf "${HOME}/.cache/pip"',
        "rm -rf $USERPROFILE/project/dist",
        "rm -rf /c/Users/x/project/build",
        "rm -rf C:/Users/x/project/node_modules",
        "rm -rf 'C:\\Users\\x\\project\\dist'",
        "rm -rf /opt/app/dist",
        "rm -rf /optimus-cache-dir/dist",
        "rm -rf $HOMEDIR",
        'rm -rf "$dir"/*',
        "rm -rf ./opt ./root",
        "rm -rf${IFS}dist",
        'rm -rf "${HOME:?}/.cache/pip"',
        "rm -rf {dist,${HOME}/project/build}",
        "rm -rf /c/dev*/app/node_modules",
        "rm -rf /opt/app*/dist",
        "rm -rf D:/build-*",
        "rm -rf /d/backup-2025*",
        'rm -rf "${XDG_CACHE_HOME:-$HOME/.cache}/pip"',
        'rm -f "$HOME"/.zcompdump',
        "grep -rn 'rm -rf $HOME' docs",
    ],
)
def test_cleanup_near_a_protected_root_is_allowed(command: str, tmp_path: Path) -> None:
    assert run_guard(command, tmp_path / "blocked.log") == 0


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf foo # \\\nrm -rf /root",
        "rm -rf foo # \\\r\nrm -rf /opt",
        "ls # \\\nrm -rf $HOME",
        "rm -rf dist # a \\\nrm -rf /c/Users",
        "rm -rf foo # a\\\\\nrm -rf /root",
        "echo b\\\\\nrm -rf /root",
        "ls # x \\\nrm \\\n  ~/x \"tmp\"/a",
        "ls # x \\\nrm \\\n  ../x \"dist\"",
        "echo b\\\\\\\\\nrm -rf /root",
        "echo b\\\\\r\nrm -rf /root",
        "rm -rf foo # a\\\\\\\nrm -rf /root",
        "rm -rf foo # \\\nrm -rf \\\n  /root",
        "rm -rf foo # \\\nr\\\nm -rf /root",
        "rm -rf foo # \\\nrm -rf${IFS}/root",
        "ls # a\\\nr'm' -f /etc/passwd",
        "ls # a\\\r\nr'm' -f /etc/passwd",
        "ls # a\\\nrm -f \"/etc/passwd\"",
        "ls # a\\\nrm.exe -f /etc/passwd",
        "ls # a\\\nr\\m -f /home/x/f",
    ],
)
def test_delete_after_a_comment_that_ends_in_a_backslash_is_blocked(
    command: str, tmp_path: Path
) -> None:
    assert run_guard(command, tmp_path / "blocked.log") == 2


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf \\\n  dist # old output",
        "ls # list \\\nrm -rf node_modules",
        "# deploy\ncp -r platform \\\n  /home/x/app",
        "# sync\nrsync -a src/form \\\n  ../out/",
        "echo b\\\\\nrm -rf node_modules",
        "echo a\\\\\ncp -r platform \\\n  /home/x/app",
        "echo a\\\\\nrsync -a src/form \\\n  ../out/",
    ],
)
def test_cleanup_beside_a_comment_and_a_backslash_is_allowed(command: str, tmp_path: Path) -> None:
    assert run_guard(command, tmp_path / "blocked.log") == 0


SCRATCH = "C:/Users/x/AppData/Local/Temp/claude/s/1a2b/scratchpad"
SCRATCH_MSYS = "/c/Users/x/AppData/Local/Temp/claude/s/1a2b/scratchpad"
SCRATCH_WIN = SCRATCH.replace("/", "\\")


@pytest.mark.parametrize(
    "command",
    [
        f"rm -rf {SCRATCH}/work",
        f"rm -r {SCRATCH_MSYS}/a/b.txt",
        f'rm -rf "{SCRATCH}/work"',
        f"rm -rf '{SCRATCH_WIN}\\work'",
        f'rm -rf "{SCRATCH_WIN}\\work"',
        f"rm -rf {SCRATCH}/one {SCRATCH}/two",
        f"cd /c/repo && rm -rf {SCRATCH}/work; ls",
        f"rm -rf {SCRATCH}/.cache-1 2>/dev/null",
        f"rm -rf {SCRATCH}/work\nls",
    ],
)
def test_delete_inside_the_scratchpad_is_allowed(command: str, tmp_path: Path) -> None:
    assert run_guard(command, tmp_path / "blocked.log") == 0


@pytest.mark.parametrize(
    "command",
    [
        f"rm -rf {SCRATCH}",
        f"rm -rf {SCRATCH}/",
        f"rm -rf {SCRATCH}/work/",
        f"rm -rf {SCRATCH}/..",
        f"rm -rf {SCRATCH}/../x",
        f"rm -rf {SCRATCH}/a/../..",
        f"rm -rf {SCRATCH}/./..",
        f"rm -rf {SCRATCH}/...",
        f"rm -rf {SCRATCH}/*",
        f"rm -rf {SCRATCH}/a*",
        f"rm -rf {SCRATCH}/a?",
        f"rm -rf {SCRATCH}/[ab]",
        f"rm -rf {SCRATCH}/{{a,..}}",
        f"rm -rf {SCRATCH}/$x",
        f'rm -rf "{SCRATCH}/$x"',
        f"rm -rf {SCRATCH}/$(echo ..)",
        f"rm -rf {SCRATCH}/`echo ..`",
        f'rm -rf {SCRATCH}/a"/../../.."',
        f"rm -rf {SCRATCH}/a\\\n/../../..",
        f"rm -rf {SCRATCH}/a /etc",
        f"rm -rf {SCRATCH}/a ~/",
        f"rm -rf /etc {SCRATCH}/a",
        f"rm -rf {SCRATCH}/a; rm -rf /c/Users",
        f"rm -rf {SCRATCH_WIN}\\a",
        "rm -rf C:/Users/x/AppData/Local/Temp/claude",
        "rm -rf C:/Users/x/AppData/Local/Temp",
        "rm -rf C:/Users/x/Documents/scratchpad/a",
        f"ln -s /c/Users {SCRATCH}/l && rm -rf {SCRATCH}/l/x",
        f"rm -rf ~ {SCRATCH}/a",
        f"rm -rf . {SCRATCH}/a",
        f"rm -rf /root {SCRATCH}/a",
        f"rm -rf /c/Users {SCRATCH}/a",
        f"rm -rf $HOME {SCRATCH}/a",
        f"rm {SCRATCH}/a -rf /root",
        f"l\\\n -s /c/Users {SCRATCH}/l && rm -rf {SCRATCH}/l/x",
        f"'l'n -s /c/Users {SCRATCH}/l && rm -rf {SCRATCH}/l/x",
        f"cp -as /c/Users {SCRATCH}/l && rm -rf {SCRATCH}/l/x",
        f"mv /c/lnk {SCRATCH}/l && rm -rf {SCRATCH}/l/x",
        f"tar xf a.tar -C {SCRATCH} && rm -rf {SCRATCH}/l/x",
        f"New-Item -ItemType junction x; rm -rf {SCRATCH}/l/x",
        f"rm -rf {SCRATCH}/a # \\\nrm -rf /c/Users/x/Documents",
        f'rm -rf {SCRATCH}/a ";" /etc',
        f"echo x | xargs rm -rf {SCRATCH}/a /etc",
        f"rm -rf {SCRATCH}/a\\rb/../..",
    ],
)
def test_delete_that_could_leave_the_scratchpad_is_blocked(command: str, tmp_path: Path) -> None:
    assert run_guard(command, tmp_path / "blocked.log") == 2


def test_delete_through_a_link_in_the_scratchpad_is_blocked(tmp_path: Path) -> None:
    # Calls the function: on Linux a tmp_path is not a path the guard blocks anyway.
    scratch = tmp_path / "AppData/Local/Temp/claude/s/1/scratchpad"
    scratch.mkdir(parents=True)
    try:
        (scratch / "link").symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        pytest.skip("cannot create a symlink here")
    script = 'eval "$(sed -n "/^scratch_path_is_safe()/,/^}/p" "$1")"; scratch_path_is_safe "$2"'

    def is_safe(path: str) -> int:
        args = [BASH, "-c", script, "_", HOOK.as_posix(), path]
        return subprocess.run(args, timeout=60, check=False).returncode

    assert is_safe(f"{scratch.as_posix()}/plain") == 0
    assert is_safe(f"{scratch.as_posix()}/link") == 1
    assert is_safe(f"{scratch.as_posix()}/link/x") == 1
    (tmp_path / "up").symlink_to(tmp_path / "AppData", target_is_directory=True)
    above = f"{tmp_path.as_posix()}/up/Local/Temp/claude/s/1/scratchpad/plain"
    assert is_safe(above) == 1


@pytest.mark.parametrize(
    "command",
    ["rm -rf /etc", "rm -rf / --no-preserve-root", "chmod 777 /", "find / -delete"],
)
def test_block_message_is_all_that_reaches_stderr(command: str, tmp_path: Path) -> None:
    result = subprocess.run(
        [BASH, str(HOOK)],
        input=json.dumps({"tool_input": {"command": command}}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=dict(os.environ, CC_BLOCK_LOG=(tmp_path / "b.log").as_posix(), CC_ALLOW_DESTRUCTIVE="0"),
        timeout=60,
        check=False,
    )
    assert result.returncode == 2
    assert result.stderr.startswith("BLOCKED:"), result.stderr
    assert "warning" not in result.stderr


@pytest.mark.parametrize(
    "command",
    [
        f"rm -rf {SCRATCH}/work && git status",
        "Remove-Item -Recurse -Force C:/Users/x/Documents",
    ],
)
def test_block_message_names_the_allowed_route(command: str, tmp_path: Path) -> None:
    env = dict(os.environ, CC_BLOCK_LOG=(tmp_path / "blocked.log").as_posix(), CC_ALLOW_DESTRUCTIVE="0")
    result = subprocess.run(
        [BASH, str(HOOK)],
        input=json.dumps({"tool_input": {"command": command}}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
        check=False,
    )
    assert result.returncode == 2
    assert "Scratchpad files: run rm on its own" in result.stderr
    assert "use the Write tool (Grep to search)" in result.stderr
