# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""The installer: `python -m claude_sync.install [--repair|--reinstall]
[--profile NAME] [--project-path PATH] [--tier basic|full] [--skip-python-deps]`.

Port of install.sh. It clones the sync repo (CLAUDE_SYNC_REPO_URL, else a
prompt on a terminal) into CLAUDE_SYNC_REPO_DIR (default ~/claude-config),
provisions the companion tools the tier needs (claude_sync.tools), writes
machines/<hostname>.conf on a new machine, then hands over to the sync
tool: `bootstrap` for a new machine, `sync` when the conf already existed.
Just before that it puts the claude-sync, claude-integration and
claude-list-disabled commands in ~/.local/bin (claude_sync.commands).
That first sync goes out on sync/<hostname> with its PR, like any other;
nothing is ever pushed to the default branch.

--profile NAME (or CLAUDE_SYNC_PROFILE) makes a new machine follow
machines/NAME/: PROFILE=NAME goes into the new conf. --project-path PATH
(else CLAUDE_SYNC_PROJECT_PATH, else a prompt that defaults to
~/project) is the project whose memory is synced. On Windows it is stored
in the native drive form (`Z:\\projects`; a Git Bash `/z/projects` is
converted), and a project path that does not exist is first offered for
creation (a terminal asks `Create it? [y/N]`), then falls back to the home
directory (resolve_project_path).
That fallback is Windows-only on purpose: elsewhere the path is stored as
given, as install.sh did, even when it does not exist yet.

--tier basic|full (or CLAUDE_SYNC_TIER; default full) picks what a new
machine syncs: TIER=basic goes into the new conf. basic syncs CLAUDE.md,
settings.json, agents, hooks and skills, installs only gh, and needs no
project path (none is asked for; one given by flag or env is still
stored). full adds the memory folder, the python packages and the npm
tools. An existing conf keeps its tier; 'claude-sync.sh tier' changes it.

--repair (alias --reinstall) resets this machine's own sync bookkeeping:
the local clone, its machines/<hostname>.conf (rewritten; the change goes
out through this machine's sync PR) and the skill links this tool made.
Live config (~/.claude, ~/.agents/skills, memory), profiles and settings
overrides are kept. It refuses while the clone holds a pending sync PR's
changes or commits that are not on origin.

--skip-python-deps leaves out the python tool step (the `python` alias and
the agent-memory plugin's pip packages), for a machine with no pip. The
npm and gh steps still run. It works with --repair too.

CLAUDE_SYNC_BACKUPS=N reaches the sync it hands over to: apply copies each
local file it overwrites or deletes to ~/.claude/.claude-sync-backups/ and
keeps the newest N folders (default 10; 0 makes none). A bad value is
refused before anything is cloned or installed.

Line endings: the clone is made with `git clone -c core.autocrlf=false`,
which stays in the clone's config, so git never adds CRLF to synced files
(Git for Windows usually sets autocrlf=true system-wide). A clone made
before this, by hand or by install.sh, keeps the CRLF it was checked out
with: on Windows, re-check it out once (`git -C <clone> config
core.autocrlf false`; then, only when `git -C <clone> status --porcelain`
prints nothing, i.e. its sync PR is merged and synced, since a pending PR's
changes sit unstaged in the working tree, remove its files and
`git checkout -- .`), or simply run `install --repair` once that PR is
merged, which checks this for you.
"""

from __future__ import annotations

import sys

if __name__ == "__main__" and sys.version_info < (3, 12):
    # Before the package imports: they use 3.12 APIs.
    print("claude-sync needs Python 3.12 or newer.", file=sys.stderr)
    sys.exit(1)

import os
import shutil
import socket
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from claude_sync import cli, commands, machineconf, profile, skilllinks, syncfiles, tools
from claude_sync.gitflow import _git
from claude_sync.syncfiles import _remove
from claude_sync.util import Fail, check_real_dir, is_remote, printable, redact, run

IS_WINDOWS = os.name == "nt"

USAGE = (
    "Usage: install.sh [--repair|--reinstall] [--profile NAME] [--project-path PATH]"
    " [--tier basic|full] [--skip-python-deps]\n"
    "  CLAUDE_SYNC_BACKUPS=N: apply keeps the newest N backup folders of local files it"
    " replaced, in ~/.claude/.claude-sync-backups/ (default 10; 0: none).\n"
    "  On an installed machine, 'claude-sync.sh diff' or 'claude-sync.sh pull --dry-run' first shows"
    " what applying the clone would change.\n"
    "  In a throwaway cloud session (CLAUDE_CODE_REMOTE=true, or CLAUDE_SYNC_REMOTE=1) the installer is refused:"
    " use 'claude-sync.sh remote' from the environment's setup script. CLAUDE_SYNC_REMOTE=0 turns that off."
)
_TOOL_STEPS = ("install_npm_tools", "install_gh_tools", "install_python_tools")


@dataclass
class _Args:
    repair: bool = False
    profile: str = ""
    project_path: str | None = None
    tier: str = ""
    skip_python_deps: bool = False


def resolve_project_path(preferred: str | None, home: Path) -> str:
    """`preferred` when it is an existing directory, else the home directory."""
    if preferred and Path(preferred).is_dir():
        return preferred
    return str(home)


def main(argv: list[str], env: Mapping[str, str]) -> int:
    """Runs the installer; returns its exit code. Every failure prints what
    to do on stderr; no traceback."""
    try:
        return _main(list(argv), env)
    except Fail as err:
        print(err.message, file=sys.stderr)
        if err.hint:
            print(err.hint, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("install: stopped by Ctrl-C (exit 130). Re-run it to finish.", file=sys.stderr)
        return 130
    except SystemExit as exc:  # the SIGTERM / SIGHUP handlers, or a signal during apply
        if exc.code is None or isinstance(exc.code, int):
            if exc.code:
                print(f"install: stopped (exit {exc.code}). Re-run it to finish.", file=sys.stderr)
            return exc.code or 0
        print(f"install: {exc.code}", file=sys.stderr)
        return 1
    except OSError as err:
        print(f"install: {err}", file=sys.stderr)
        print("Check the path named above exists and is readable and writable, then re-run.", file=sys.stderr)
        return 1
    except Exception as err:  # noqa: BLE001 - the last line of defence: no traceback
        print(f"install: unexpected error: {type(err).__name__}: {err}", file=sys.stderr)
        print("This is a bug in claude-sync. Report it with the command you ran and this message.", file=sys.stderr)
        return 1


def _parse(argv: list[str], env: Mapping[str, str]) -> _Args:
    args = _Args(profile=env.get("CLAUDE_SYNC_PROFILE", ""), tier=env.get("CLAUDE_SYNC_TIER", ""))
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("--repair", "--reinstall"):
            args.repair = True
        elif arg == "--skip-python-deps":
            args.skip_python_deps = True
        elif arg in ("--profile", "--project-path", "--tier"):
            if i + 1 >= len(argv):
                what = {"--profile": "a profile name", "--project-path": "a path"}.get(
                    arg, "a tier (basic or full)"
                )
                raise Fail(f"{arg} needs {what}.", hint=USAGE)
            i += 1
            if arg == "--profile":
                args.profile = argv[i]
            elif arg == "--tier":
                args.tier = argv[i]
            else:
                args.project_path = argv[i]
        elif arg.startswith("--profile="):
            args.profile = arg.removeprefix("--profile=")
        elif arg.startswith("--project-path="):
            args.project_path = arg.removeprefix("--project-path=")
        elif arg.startswith("--tier="):
            args.tier = arg.removeprefix("--tier=")
        else:
            raise Fail(f"Unknown option: {arg}", hint=USAGE)
        i += 1
    if args.profile and not profile.profile_valid_name(args.profile):
        raise Fail(
            f"Not a valid profile name: {args.profile}",
            hint=f"Use only {profile.NAME_RULE}.",
        )
    if args.tier:
        machineconf.check_tier(
            args.tier, hint="Use --tier basic or --tier full (or CLAUDE_SYNC_TIER), then re-run."
        )
    return args


def _home(env: Mapping[str, str]) -> Path:
    keys = ("USERPROFILE", "HOME") if IS_WINDOWS else ("HOME",)
    for key in keys:
        if env.get(key):
            return Path(env[key])
    return Path.home()


def _ask(prompt: str) -> str:
    """One line from stdin; "" at end of input. The prompt shows only on a
    terminal, as bash `read -p` does."""
    if sys.stdin.isatty():
        print(prompt, end="", file=sys.stderr, flush=True)
    return sys.stdin.readline().rstrip("\r\n")


def _repo_url(env: Mapping[str, str]) -> str:
    if env.get("CLAUDE_SYNC_REPO_URL"):
        return env["CLAUDE_SYNC_REPO_URL"]
    if sys.stdin.isatty():
        url = _ask(
            "Git URL of your claude-config sync repo (create an empty one on GitHub/GitLab/etc first): "
        ).strip()
        if url:
            return url
        raise Fail("A repo URL is required. Re-run with CLAUDE_SYNC_REPO_URL=<url> set.")
    raise Fail(
        "CLAUDE_SYNC_REPO_URL is not set and no terminal is attached to prompt for it.",
        hint="Re-run with: CLAUDE_SYNC_REPO_URL=<your sync repo url> set in the environment.",
    )


def _clone(url: str, repo: Path) -> None:
    # `clone -c` writes the setting into the new clone's config before the
    # checkout, so it holds for every later git command too. `--` keeps a
    # URL that starts with "-" from being read as an option.
    result = run(["git", "clone", "-q", "-c", "core.autocrlf=false", "--", url, str(repo)])
    if result.returncode != 0:
        raise Fail(
            f"Could not clone the sync repo into {repo}.",
            hint=(redact(result.stderr).rstrip("\n") + "\n" if result.stderr.strip() else "")
            + "  Check CLAUDE_SYNC_REPO_URL and that you can reach it (for GitHub: 'gh auth login'"
            " or an SSH key), then re-run.",
        )


def _leave(repo: Path, home: Path) -> None:
    """Deleting the clone would pull the folder out from under a process
    whose working directory is inside it (and Windows cannot delete it)."""
    try:
        cwd = Path.cwd().resolve()
    except OSError:
        cwd = None
    if cwd is None or cwd.is_relative_to(repo.resolve()):
        os.chdir(home if home.is_dir() else Path(home.anchor or os.sep))


def _check_removable(repo: Path, home: Path, live: tuple[Path, ...]) -> None:
    if repo.is_symlink() or repo.is_junction():
        raise Fail(
            f"Refusing to repair: {repo} is a link.",
            hint="Point CLAUDE_SYNC_REPO_DIR at the clone itself, then re-run.",
        )
    real = repo.resolve()
    if real == home.resolve() or any(p.resolve().is_relative_to(real) for p in live):
        raise Fail(
            f"Refusing to repair: {repo} is your home folder or holds your live config.",
            hint="Point CLAUDE_SYNC_REPO_DIR at the claude-config clone, then re-run.",
        )
    if not (repo / ".git").exists():
        if repo.is_dir() and any(repo.iterdir()):
            raise Fail(
                f"Refusing to repair: {repo} is not a git clone, and it is not empty.",
                hint="Point CLAUDE_SYNC_REPO_DIR at the clone, or move this folder out of the way, then re-run.",
            )
        return
    status = _git(repo, "status", "--porcelain")
    if status.returncode != 0 or status.stdout.strip():
        raise Fail(
            f"Refusing to repair: {repo} has changes that are not on its default branch.",
            hint="  The usual cause is this machine's pending sync PR (sync/<hostname>): the clone holds its changes.\n"
            "  Merge that PR (or close it and delete the branch), run 'claude-sync.sh sync', then re-run this.\n"
            "  Do not use git stash or git reset --hard in the clone: that hides or loses those changes.",
        )
    upstream = _git(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if upstream.returncode == 0 and _git(repo, "log", "@{u}..HEAD", "--oneline").stdout.strip():
        raise Fail(
            f"Refusing to repair: {repo} has commits on its default branch that are not on origin.",
            hint="  Run 'claude-sync.sh sync' to move them onto sync/<hostname> and open a PR (never push them\n"
            "  to the default branch), then merge or close that PR and re-run this.",
        )


def _repair(url: str, repo: Path, host: str, home: Path, claude: Path, agents: Path) -> None:
    print(f"Repairing: resetting local sync state for {host}...")
    _leave(repo, home)
    if os.path.lexists(repo):
        _check_removable(repo, home, (claude, agents))
        _remove(repo)
    _clone(url, repo)
    # Only from the working tree: the new conf written later goes out with
    # this machine's sync PR, so nothing is pushed to the default branch.
    check_real_dir(repo / "machines")
    machineconf.machine_conf_path(repo, host).unlink(missing_ok=True)
    skilllinks.remove_skill_links(claude, agents)


def _tool_steps(tier: str, skip_python_deps: bool = False) -> tuple[str, ...]:
    """The tool steps this run makes. The one place that decides it: a flag
    that skips the python or npm tools belongs here too. gh is always in,
    since every sync needs it for its PR. Nothing is ever uninstalled."""
    if tier == machineconf.TIER_BASIC:
        return ("install_gh_tools",)
    if skip_python_deps:
        print("python tools step skipped (--skip-python-deps): no python alias or agent-memory pip packages.")
        return tuple(name for name in _TOOL_STEPS if name != "install_python_tools")
    return _TOOL_STEPS


def _run_tools(tier: str = machineconf.DEFAULT_TIER, skip_python_deps: bool = False) -> None:
    """Every step of the tier, every run; a failing one never stops the install."""
    for name in _tool_steps(tier, skip_python_deps):
        try:
            getattr(tools, name)()
        except Exception as err:  # noqa: BLE001 - bash `step || true`
            print(f"{name.removeprefix('install_')} step failed: {err} — continuing.", file=sys.stderr)


def _gh_notes(env: Mapping[str, str], host: str) -> None:
    """Only a hint: without gh, syncs refuse to push (they cannot check origin is private)."""
    gh = env.get("CLAUDE_SYNC_GH") or "gh"
    has_sep = os.sep in gh or (os.altsep and os.altsep in gh)
    if not (Path(gh).is_file() if has_sep else shutil.which(gh)):
        print(
            "Note: the GitHub CLI (gh) is not installed. claude-sync.sh needs it to open its sync PRs;\n"
            f"  without it every sync refuses to push sync/{host}. Install gh, then run 'gh auth login'.",
            file=sys.stderr,
        )
    elif run([gh, "auth", "status"], env={"GH_PROMPT_DISABLED": "1"}).returncode != 0:
        print("Note: gh is not logged in, so claude-sync.sh can't open its sync PRs. Run 'gh auth login'.", file=sys.stderr)


def _check_project(value: str) -> None:
    """The path goes into one line of the conf: a line break would add lines."""
    if any(c in value for c in "\r\n\0"):
        raise Fail(
            "The project path has a line break or NUL character in it.",
            hint="Give the path on one line (--project-path or CLAUDE_SYNC_PROJECT_PATH), then re-run.",
        )


def _offer_to_create(path: str) -> None:
    """On a terminal, offers to create a project folder that does not exist
    yet, so the machine gets the path it asked for and not the home folder.
    A refusal, no terminal, or a folder that cannot be made all leave it to
    resolve_project_path, which falls back to the home folder."""
    if not path or os.path.lexists(path) or not sys.stdin.isatty():
        return
    answer = _ask(f"The project path {printable(path)} does not exist. Create it? [y/N]: ")
    if answer.strip().lower() not in ("y", "yes"):
        return
    try:
        Path(path).mkdir(parents=True, exist_ok=True)
    except OSError as err:
        print(f"Could not create {printable(path)}: {printable(err.strerror or str(err))}")
        return
    print(f"Created {printable(path)}.")


def _project_path(args: _Args, env: Mapping[str, str], home: Path, tier: str) -> str | None:
    """The project path for a new conf. None on the basic tier when none was
    given: basic syncs no memory, so it neither asks nor falls back."""
    default = str(home / "project")
    chosen = args.project_path or env.get("CLAUDE_SYNC_PROJECT_PATH") or ""
    if not chosen and tier == machineconf.TIER_BASIC:
        return None
    if not chosen:
        chosen = _ask(f"Primary Claude Code working directory on this machine [{default}]: ") or default
    _check_project(chosen)
    if IS_WINDOWS:
        # Stored in the native form; a Git Bash `/z/...` is converted first,
        # or is_dir() would look on the current drive.
        chosen = machineconf.windows_native_path(chosen)
        _offer_to_create(chosen)
        resolved = resolve_project_path(chosen, home)
        if resolved != chosen:
            print(
                f"The project path {printable(chosen)} does not exist;"
                f" using your home folder {printable(resolved)} instead."
            )
        chosen = resolved
    return chosen


def _main(argv: list[str], env: Mapping[str, str]) -> int:
    args = _parse(argv, env)
    if is_remote(env):
        raise Fail(
            "install: this is a throwaway cloud session, and installing would push a sync branch from it.",
            hint="Use 'claude-sync.sh remote' from the environment's setup script instead"
            " (README, \"Claude Code on the web\"). To override, set CLAUDE_SYNC_REMOTE=0.",
        )
    syncfiles.backups_from_env(env)  # refuse a bad value before any change
    url = _repo_url(env)
    home = _home(env)
    repo = Path(env.get("CLAUDE_SYNC_REPO_DIR") or home / "claude-config")
    host = env.get("CLAUDE_SYNC_HOSTNAME") or socket.gethostname()
    claude = Path(env.get("CLAUDE_SYNC_CLAUDE_HOME") or home / ".claude")
    agents = Path(env.get("CLAUDE_SYNC_AGENTS_HOME") or home / ".agents")
    if not profile.profile_valid_name(host):
        raise Fail(
            f"Not a valid hostname: {host}",
            hint=f"Set CLAUDE_SYNC_HOSTNAME to a name of {profile.NAME_RULE}, then re-run.",
        )

    _check_project(args.project_path or env.get("CLAUDE_SYNC_PROJECT_PATH") or "")

    if args.repair:
        _repair(url, repo, host, home, claude, agents)
    if not (repo / ".git").exists():
        _clone(url, repo)

    check_real_dir(repo / "machines")
    conf = machineconf.machine_conf_path(repo, host)
    existed = conf.is_file()
    # An existing conf keeps its tier, as it keeps its profile.
    tier = (
        machineconf.read_machine_tier(repo, host)
        if existed
        else args.tier or machineconf.DEFAULT_TIER
    )

    _run_tools(tier, args.skip_python_deps)
    _gh_notes(env, host)

    if args.profile and existed:
        print(
            f"machines/{host}.conf already exists, so --profile is ignored."
            f" Use: claude-sync.sh profile use {args.profile}",
            file=sys.stderr,
        )
    elif args.profile and args.profile != host and not profile.profile_dir(repo, args.profile).is_dir():
        raise Fail(f"No profile called '{args.profile}': machines/{args.profile}/ does not exist in the repo.")
    if args.tier and existed:
        print(
            f"machines/{host}.conf already exists, so --tier is ignored (this machine uses"
            f" '{tier}'). Use: claude-sync.sh tier {args.tier}",
            file=sys.stderr,
        )

    if not existed:
        project = _project_path(args, env, home, tier)
        if project is None:
            machineconf.write_machine_tier(repo, host, tier)
        else:
            machineconf.write_machine_conf(repo, host, project)
            machineconf.write_machine_tier(repo, host, tier)
        if args.profile and args.profile != host:
            machineconf.write_machine_profile(repo, host, args.profile)

    commands.install_commands(repo, home, env, windows=IS_WINDOWS)

    child = {
        **env,
        "CLAUDE_SYNC_REPO_DIR": str(repo),
        "CLAUDE_SYNC_HOSTNAME": host,
        "CLAUDE_SYNC_CLAUDE_HOME": str(claude),
        "CLAUDE_SYNC_AGENTS_HOME": str(agents),
    }
    return cli.main(["sync" if existed else "bootstrap"], child)


if __name__ == "__main__":
    from claude_sync.__main__ import install_signal_handlers

    install_signal_handlers()
    sys.exit(main(sys.argv[1:], os.environ))
