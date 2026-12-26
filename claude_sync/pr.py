# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""The PR step of a sync: push sync/<hostname> and make sure a PR is open.

Port of gh_repo_slug, gh_sync_pr_state, pr_fail, ensure_pr and do_push in
claude-sync.sh. Only the sync branch is ever pushed (with a lease), the
default branch is never touched, and a PR is never merged or set to
auto-merge: a human merges. When a pending change is set back before its
PR is merged, origin's sync branch is deleted (with a lease), which closes
the PR (withdraw_remote_branch, not in the bash).

`CLAUDE_SYNC_GH` picks the gh binary, `CLAUDE_SYNC_GH_REPO` (owner/repo)
sets the repo the PR is opened in when origin's URL does not show it. The
push guard never takes the repo from it: it checks the repo origin's push
URL names, and refuses when CLAUDE_SYNC_GH_REPO names another. Nothing gh
or git prints is shown without `redact` first, so a token never reaches
the terminal.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

from claude_sync.gitflow import (
    WITHDRAWING,
    WITHDRAWN,
    SyncCtx,
    _git,
    _hint,
    _out,
    changes_contained,
    flagged_files,
    has_origin,
    has_sync_branch,
    sync_branch,
)
from claude_sync.util import Fail, redact, run

_GH_ENV = {"GH_PROMPT_DISABLED": "1"}


def _show(text: str) -> None:
    """gh's or git's own error, passed on to stderr (redacted)."""
    if text:
        sys.stderr.write(redact(text) if text.endswith("\n") else redact(text) + "\n")


def gh_bin() -> str:
    return os.environ.get("CLAUDE_SYNC_GH") or "gh"


def gh_installed() -> bool:
    """bash `command -v`: a path is checked as a file, a bare name on PATH."""
    binary = gh_bin()
    if os.sep in binary or (os.altsep and os.altsep in binary):
        return Path(binary).is_file()
    return shutil.which(binary) is not None


def _gh(*args: str):
    return run([gh_bin(), *args], env=_GH_ENV)


def _slug_from_url(url: str) -> str | None:
    """owner/repo from a remote URL (git@host:owner/repo.git,
    ssh://git@host/owner/repo.git, https://host/owner/repo). A host other
    than github.com is prefixed; ssh.github.com (SSH over port 443) is
    github.com. None when the URL names no owner/repo (a local path)."""
    if "://" in url:
        rest = url.split("://", 1)[1]
        host, _, path = rest.partition("/")
        host = host.rpartition("@")[2].split(":", 1)[0]
    elif "@" in url and ":" in url.split("@", 1)[1]:
        after = url.split("@", 1)[1]
        host = after.split(":", 1)[0]
        path = url.split(":", 1)[1]
    else:
        return None
    path = path.rstrip("/")
    path = path.removesuffix(".git")
    if not re.fullmatch(r"[^/]+/[^/]+", path):
        return None
    host = host.lower()
    return path if host in ("github.com", "ssh.github.com") else f"{host}/{path}"


def gh_repo_slug(repo: Path) -> str | None:
    """owner/repo for gh's PR calls, from CLAUDE_SYNC_GH_REPO or origin's
    (fetch) URL. None when it cannot be worked out. Not for the push guard:
    see push_repo_slug."""
    forced = os.environ.get("CLAUDE_SYNC_GH_REPO", "")
    if forced:
        return forced
    result = _git(repo, "remote", "get-url", "origin")
    if result.returncode != 0:
        return None
    return _slug_from_url(result.stdout.strip())


def push_repo_slug(repo: Path) -> tuple[str | None, str]:
    """(slug, reason) for the repo a push to origin really goes to: from
    every URL `git remote get-url --push --all origin` gives (pushurl and
    pushInsteadOf applied), never from CLAUDE_SYNC_GH_REPO. The slug is None,
    with the reason, when there is no push URL, when one names no
    owner/repo, or when they name more than one repo."""
    result = _git(repo, "remote", "get-url", "--push", "--all", "origin")
    urls = [u.strip() for u in result.stdout.splitlines() if u.strip()] if result.returncode == 0 else []
    if not urls:
        return None, "origin has no push URL"
    slugs = []
    for url in urls:
        slug = _slug_from_url(url)
        if slug is None or not _split_slug(slug):
            return None, f"could not work out owner/repo from origin's push URL {redact(url)}"
        slugs.append(slug)
    if len({s.lower() for s in slugs}) > 1:
        return None, f"origin pushes to more than one repo ({', '.join(slugs)})"
    return slugs[0], ""


def _same_repo(a: str, b: str) -> bool:
    """Whether two slugs name one repo: GitHub names ignore case, and
    github.com/owner/repo is owner/repo."""

    def norm(slug: str) -> str:
        slug = slug.strip().strip("/").lower()
        return slug.removeprefix("github.com/")

    return norm(a) == norm(b)


def gh_sync_pr_state(slug: str | None, branch: str, tip: str) -> str:
    """What GitHub knows about head branch `branch` at `tip`: "open" (a PR
    is open), "done" (no open PR, and a merged or closed one has exactly
    that tip), "nopr" (neither: e.g. pushed while gh was missing) or
    "unknown" (gh missing, not logged in, no slug, or failing)."""
    if not slug or not gh_installed() or not re.fullmatch(r"[0-9a-fA-F]{40,64}", tip):
        return "unknown"
    if _gh("auth", "status").returncode != 0:
        return "unknown"
    jq = (
        'if any(.[]; .state == "OPEN") then "open" '
        f'elif any(.[]; .headRefOid == "{tip}") then "done" else "nopr" end'
    )
    result = _gh(
        "pr", "list", "--repo", slug, "--head", branch, "--state", "all",
        "--json", "state,headRefOid", "--jq", jq,
    )  # fmt: skip
    state = result.stdout.strip() if result.returncode == 0 else ""
    return state if state in ("open", "done", "nopr") else "unknown"


def pr_state_for(repo: Path):
    """A `SyncCtx.pr_state` callable (branch, tip) -> state for this clone.
    The slug is worked out on each call, as the bash did."""

    def pr_state(branch: str, tip: str) -> str:
        return gh_sync_pr_state(gh_repo_slug(repo), branch, tip)

    return pr_state


def bind_pr_state(ctx: SyncCtx) -> None:
    """Makes ctx.pr_state answer from GitHub."""
    ctx.pr_state = pr_state_for(ctx.repo)


def _split_slug(slug: str) -> tuple[str, str] | None:
    """(hostname or "", owner/repo) from gh_repo_slug's answer, None if odd."""
    parts = slug.split("/")
    if any(not p for p in parts):
        return None
    if len(parts) == 2:
        return "", slug
    if len(parts) == 3:
        return parts[0], f"{parts[1]}/{parts[2]}"
    return None


def origin_visibility_problem(ctx: SyncCtx) -> str | None:
    """None when GitHub says the repo origin's push URL names is private and
    not a template, else why it is refused. Fails closed: when it cannot be
    checked (no slug, CLAUDE_SYNC_GH_REPO naming another repo, gh missing or
    logged out, the API failing or answering oddly) the reason starts "could
    not verify origin is private". Every gh call names the host with
    --hostname, so GH_HOST cannot send it elsewhere. gh's own error,
    redacted, goes to stderr. Guards the sync push only (publish.py is
    separate)."""
    unverified = "could not verify origin is private"
    slug, why = push_repo_slug(ctx.repo)
    split = _split_slug(slug) if slug else None
    if not slug or not split:
        return f"{unverified}: {why or 'could not work out owner/repo from origin push URL'}"
    forced = os.environ.get("CLAUDE_SYNC_GH_REPO", "")
    if forced and not _same_repo(forced, slug):
        return (
            f"{unverified}: CLAUDE_SYNC_GH_REPO is {forced}, but origin pushes to {slug};"
            " unset it or make it match"
        )
    host, name = split
    host = host or "github.com"
    if not gh_installed():
        return f"{unverified} ({slug}): the GitHub CLI (gh) is not installed"
    auth = _gh("auth", "status", "--hostname", host)
    if auth.returncode != 0:
        _show((auth.stdout + auth.stderr).rstrip("\n"))
        if host != "github.com":
            return (
                f"{unverified} ({slug}): gh is not logged in to {host}, an unknown host (an SSH alias?"
                " If so, use git@github.com:OWNER/REPO.git as origin's push URL)"
            )
        return f"{unverified} ({slug}): gh is not logged in"
    jq = '[.private, .is_template, .visibility] | map(tostring) | join(" ")'
    result = _gh("api", "--hostname", host, f"repos/{name}", "--jq", jq)
    if result.returncode != 0:
        _show(result.stderr)
        return f"{unverified} ({slug}): 'gh api repos/{name}' failed (see the gh error above)"
    fields = result.stdout.split()
    if len(fields) != 3 or fields[0] not in ("true", "false") or fields[1] not in ("true", "false"):
        return f"{unverified} ({slug}): gh gave an answer that could not be read"
    private, template, visibility = fields
    if private != "true" or visibility == "public":
        return f"origin ({slug}) is a public repo"
    if template == "true":
        return f"origin ({slug}) is a GitHub template repo"
    return None


def _config_get(ctx: SyncCtx, key: str) -> str:
    result = _git(ctx, "config", "--get", key)
    return result.stdout.strip() if result.returncode == 0 else ""


def _pr_fail(ctx: SyncCtx, tip: str, message: str, *lines: str) -> Fail:
    """The PR step's failure. The branch is already pushed by now."""
    return Fail(
        message,
        hint=_hint(
            *lines,
            "  This repeats on every sync until a PR is open. If you open it by hand, silence it with:",
            f"  git -C {ctx.repo} config claude-sync.prVerified {tip}",
        ),
    )


_BODY = """\
Config changes captured on machine `{host}` by claude-sync.sh.

Every later sync from that machine updates this same PR. Merge it to share the changes; each machine picks them up on its next sync or pull.

To drop the changes instead, close this PR and delete the `{branch}` branch, then on that machine run `git -C <clone> branch -D {branch} && git -C <clone> reset --hard && claude-sync.sh pull`.
"""

# The PR body's list of new or changed executables and binaries (issue 125).
FLAGS_START = "<!-- claude-sync:flags -->"
FLAGS_END = "<!-- /claude-sync:flags -->"
FLAGS_CAP = 50  # bullets in the body; the sync output lists them all
_SHOWN_PATH_MAX = 200  # characters of one path in the body


def show_path(path: str) -> str:
    """A path safe to print or put in the PR body, on one line: redacted,
    backslash, control characters and `<` escaped (\\\\, \\n, \\x1b, \\x3c),
    so it cannot move the cursor, start a new line or spell a marker."""
    out = []
    for ch in redact(path):
        if ch == "\\":
            out.append("\\\\")
        elif ch == "<":
            out.append("\\x3c")
        elif ch.isprintable():
            out.append(ch)
        else:
            out.append(ch.encode("unicode_escape").decode("ascii"))
    return "".join(out)


def _code_span(text: str) -> str:
    """`text` as one markdown code span: the fence is longer than any run
    of backticks in it, so mentions, #N and markup inside stay literal."""
    fence = "`" * (max((len(r) for r in re.findall(r"`+", text)), default=0) + 1)
    pad = " " if text[:1] in ("`", " ") or text[-1:] in ("`", " ") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def flag_block(flags: list[tuple[str, str]]) -> str:
    """The PR body block listing `flags` ((path, reason) from
    gitflow.flagged_files), "" when there are none. At most FLAGS_CAP
    bullets, each path cut to _SHOWN_PATH_MAX characters."""
    if not flags:
        return ""
    lines = [
        FLAGS_START,
        "### Files that can run, or are binary",
        "",
        "This sync adds or changes these files. Merging sends them to every machine, so check them first.",
        "",
    ]
    for path, reason in flags[:FLAGS_CAP]:
        shown = show_path(path)
        if len(shown) > _SHOWN_PATH_MAX:
            shown = shown[:_SHOWN_PATH_MAX] + "..."
        lines.append(f"- {_code_span(shown)} ({reason})")
    if len(flags) > FLAGS_CAP:
        lines.append(f"- and {len(flags) - FLAGS_CAP} more (the sync output lists them all)")
    lines.append(FLAGS_END)
    return "\n".join(lines) + "\n"


def splice_flag_block(body: str, block: str) -> str:
    """`body` with its flags block replaced by `block` ("" removes it), or
    `block` appended when it has none. Only a start marker line followed by
    an end marker line (the nearest start before the first end that has
    one) counts as the block, so a marker on its own, left after an edit,
    never makes the text after it look like part of the block. Everything
    else is kept as it is; the block takes the body's line endings (CRLF
    once the body was edited on the web)."""
    nl = "\r\n" if "\r\n" in body else "\n"
    lines = body.split("\n")
    start = found = None
    for i, line in enumerate(lines):
        mark = line.rstrip("\r").strip()
        if mark == FLAGS_START:
            start = i
        elif mark == FLAGS_END and start is not None:
            found = (start, i)
            break
    new = block.rstrip("\n").split("\n") if block else []
    if found is None:
        if not new:
            return body
        kept = body.rstrip("\r\n")
        return (kept + nl + nl if kept else "") + nl.join(new) + nl
    s, e = found
    head, tail = lines[:s], lines[e + 1 :]
    if not new:
        if "\n".join(tail).strip() == "":
            kept = "\n".join(head).rstrip("\r\n")
            return kept + nl if kept else ""
        return "\n".join(head + tail)
    cr = "\r" if nl == "\r\n" else ""
    # The last line keeps what the old end marker line had (no \r when the
    # body ends right after it).
    new = [ln + cr for ln in new[:-1]] + [new[-1] + ("\r" if lines[e].endswith("\r") else "")]
    return "\n".join(head + new + tail)


def _warn(message: str) -> None:
    print(f"claude-sync: warning: {message}", file=sys.stderr)


def _update_flag_block(slug: str, url: str, flags: list[tuple[str, str]]) -> bool:
    """Makes the open PR's flags block match `flags`, editing the body only
    when it changes. False (after a warning) when gh could not read or edit
    it; the caller then leaves claude-sync.prVerified unset, so the next
    sync tries again. Never raises for gh's sake: flag only, never block."""
    retry = "the next sync tries again"
    viewed = _gh("pr", "view", url, "--repo", slug, "--json", "body")
    old = None
    if viewed.returncode == 0:
        try:
            old = json.loads(viewed.stdout).get("body") or ""
        except (ValueError, AttributeError):
            old = None
    if not isinstance(old, str):
        _show(viewed.stderr)
        _warn(f"could not update the file list in the description of {url} ('gh pr view' failed); {retry}.")
        return False
    new = splice_flag_block(old, flag_block(flags))
    if new == old:
        return True
    fd, path = tempfile.mkstemp(prefix="claude-sync-pr.", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(new)
        edited = _gh("pr", "edit", url, "--repo", slug, "--body-file", path)
    finally:
        Path(path).unlink(missing_ok=True)
    if edited.returncode != 0:
        _show(edited.stderr)
        _warn(f"could not update the file list in the description of {url} ('gh pr edit' failed); {retry}.")
        return False
    return True


def ensure_pr(ctx: SyncCtx, flags: list[tuple[str, str]] | None) -> None:
    """Opens a PR for the sync branch unless one is open. Never enables
    auto-merge. Needs ctx.default (set by begin_sync). Raises Fail, with the
    command to run by hand, when gh is missing, not logged in or failing;
    the branch is already pushed then. do_push only pushes after gh answered,
    so the gh-missing and logged-out cases here mean gh changed in between,
    or the branch was pushed by an earlier run.

    `flags` (gitflow.flagged_files) goes in the body's flags block: in the
    new PR's body, or spliced into the open PR's. None means it could not
    be worked out: a new PR gets no block, an open PR's body is left alone.
    claude-sync.prVerified is only recorded once the block is right, so a
    None or a failed gh view/edit is retried on the next sync."""
    sb = sync_branch(ctx.hostname)
    tip = _out(ctx, "rev-parse", f"refs/heads/{sb}")
    if tip == _config_get(ctx, "claude-sync.prVerified"):
        return
    manual = (
        f"gh pr create --repo <owner/repo> --base {ctx.default} --head {sb} "
        f"--title 'sync: {ctx.hostname}' --body 'Config sync from {ctx.hostname}.'"
    )
    slug = gh_repo_slug(ctx.repo)
    if not slug:
        raise _pr_fail(
            ctx, tip,
            f"pushed {sb}, but could not work out owner/repo from origin's URL, so no PR was opened.",
            "  Set CLAUDE_SYNC_GH_REPO=owner/repo (the repo origin pushes to), or open it by hand:", f"  {manual}",
        )  # fmt: skip
    manual = manual.replace("<owner/repo>", slug, 1)
    if not gh_installed():
        raise _pr_fail(
            ctx, tip,
            f"pushed {sb}, but the GitHub CLI (gh) is not installed, so no PR was opened.",
            "  Install gh and run 'gh auth login', then re-run 'claude-sync.sh sync', or open it by hand:",
            f"  {manual}",
        )  # fmt: skip
    auth = _gh("auth", "status")
    if auth.returncode != 0:
        shown = redact((auth.stdout + auth.stderr).rstrip("\n"))
        raise _pr_fail(
            ctx, tip,
            f"pushed {sb}, but gh is not logged in, so no PR was opened.",
            "\n".join("    " + ln for ln in shown.split("\n")),
            "  Run 'gh auth login', then re-run 'claude-sync.sh sync', or open it by hand:",
            f"  {manual}",
        )  # fmt: skip
    listed = _gh(
        "pr", "list", "--repo", slug, "--head", sb, "--state", "open",
        "--json", "url", "--jq", '.[0].url // ""',
    )  # fmt: skip
    if listed.returncode != 0:
        _show(listed.stderr)
        raise _pr_fail(
            ctx, tip,
            f"pushed {sb}, but 'gh pr list' failed, so it is unknown whether a PR is open.",
            "  Check the gh error above and re-run, or open it by hand:", f"  {manual}",
        )  # fmt: skip
    url = listed.stdout.strip()
    if url:
        print(f"claude-sync: updated the open PR {url}")
        if flags is None or not _update_flag_block(slug, url, flags):
            return
    else:
        fd, body = tempfile.mkstemp(prefix="claude-sync-pr.", suffix=".md")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(splice_flag_block(_BODY.format(host=ctx.hostname, branch=sb), flag_block(flags or [])))
            created = _gh(
                "pr", "create", "--repo", slug, "--base", ctx.default, "--head", sb,
                "--title", f"sync: {ctx.hostname}", "--body-file", body,
            )  # fmt: skip
        finally:
            Path(body).unlink(missing_ok=True)
        if created.returncode != 0:
            _show(created.stderr)
            raise _pr_fail(
                ctx, tip,
                f"pushed {sb}, but 'gh pr create' failed (see the gh error above).",
                "  Fix it and re-run 'claude-sync.sh sync', or open it by hand:", f"  {manual}",
            )  # fmt: skip
        print(f"claude-sync: opened PR {created.stdout.strip()}")
        if flags is None:
            return
    result = _git(ctx, "config", "claude-sync.prVerified", tip)
    if result.returncode != 0:
        raise Fail(f"could not record claude-sync.prVerified in {ctx.repo}.", hint=redact(result.stderr.strip()))


def _remote_gone(ctx: SyncCtx, sb: str) -> bool:
    """True only when origin answers that it has no branch `sb`."""
    result = _git(ctx, "ls-remote", "--exit-code", "origin", f"refs/heads/{sb}")
    return result.returncode == 2


def _unset(ctx: SyncCtx, key: str) -> None:
    if _config_get(ctx, key):
        _git(ctx, "config", "--unset", key)


def withdraw_tip(ctx: SyncCtx) -> str:
    """The tip of origin's sync branch that do_push would delete now, else
    "". Reads only, so the previews ask it too. Only this machine's own
    change set back: no local sync branch, origin's tip is the one this
    machine last pushed (not edited on GitHub since), origin's default
    branch lacks its changes, and the run that dropped the local sync branch
    recorded this tip as set back (WITHDRAWING, see
    gitflow._note_withdrawal; kept until the deletion works). So a merged
    PR's kept branch, or a closed PR's branch a fresh clone found, is never
    deleted. Needs ctx.default."""
    sb = sync_branch(ctx.hostname)
    if has_sync_branch(ctx):
        return ""
    remote = _git(ctx, "rev-parse", "-q", "--verify", f"refs/remotes/origin/{sb}")
    remote_tip = remote.stdout.strip() if remote.returncode == 0 else ""
    if not remote_tip or remote_tip != _config_get(ctx, "claude-sync.lastPushed"):
        return ""
    if remote_tip != _config_get(ctx, WITHDRAWING):
        return ""
    # changes_contained says False when it cannot tell (no merge base), which
    # here would mean "delete": so make sure the comparison is real first.
    default_ref = f"refs/remotes/origin/{ctx.default}" if ctx.default else ""
    if not default_ref or _git(ctx, "merge-base", default_ref, remote_tip).returncode != 0:
        return ""
    if changes_contained(ctx, default_ref, remote_tip):
        return ""
    return remote_tip


def withdraw_remote_branch(ctx: SyncCtx) -> None:
    """Deletes origin's sync branch (with a lease) when withdraw_tip names
    it, which closes its PR, so a set-back change can never be merged by
    mistake. Anything else is left alone."""
    sb = sync_branch(ctx.hostname)
    remote_tip = withdraw_tip(ctx)
    if not remote_tip:
        _unset(ctx, WITHDRAWING)
        return
    deleted = _git(
        ctx, "push", "-q", f"--force-with-lease=refs/heads/{sb}:{remote_tip}",
        "origin", f":refs/heads/{sb}",
    )  # fmt: skip
    if deleted.returncode != 0:
        if not _remote_gone(ctx, sb):
            _show(deleted.stderr)
            raise Fail(
                f"nothing is pending on this machine any more, but deleting origin's {sb}"
                f" (tip {remote_tip}) failed (see the git error above), so its PR is still open."
                " Do not merge it.",
                hint=_hint(
                    f"  Fix the cause (network, auth, or {sb} changed on origin since the fetch) and"
                    " re-run 'claude-sync.sh sync',",
                    f"  or close the PR and delete {sb} on GitHub.",
                ),
            )
        # Already gone on origin (deleted after the fetch): same outcome.
        _git(ctx, "update-ref", "-d", f"refs/remotes/origin/{sb}", remote_tip)
    _unset(ctx, WITHDRAWING)
    _git(ctx, "config", WITHDRAWN, remote_tip)
    _unset(ctx, "claude-sync.prVerified")
    print(
        f"claude-sync: nothing is pending any more (the change was set back on this machine), so"
        f" origin's {sb} was deleted, which closes its PR. Old tip: {remote_tip}. To share it after"
        f" all, push it back (git -C {ctx.repo} push origin {remote_tip}:refs/heads/{sb}), reopen"
        " the PR and sync, or make the change again."
    )


def do_push(ctx: SyncCtx) -> None:
    """Pushes the sync branch (never the default branch) and makes sure its
    PR is open. Does nothing when there is nothing new. With no local sync
    branch (nothing pending), origin's branch is deleted when this run set
    back the change it holds (see withdraw_tip), else nothing is done.
    Overwriting origin's branch is fine when it holds what this machine last
    pushed, or nothing it lacks; anything else (an edit made on GitHub) is
    kept and refused.
    Needs ctx.default (set by begin_sync)."""
    sb = sync_branch(ctx.hostname)
    if not has_sync_branch(ctx):
        withdraw_remote_branch(ctx)
        return
    if not has_origin(ctx.repo):
        raise Fail(
            f"{ctx.repo} has no remote named 'origin', so {sb} was not pushed.",
            hint=f"  Add it: git -C {ctx.repo} remote add origin <url>, then re-run 'claude-sync.sh sync'.",
        )
    flags = _list_flagged(ctx)
    tip = _out(ctx, "rev-parse", f"refs/heads/{sb}")
    remote = _git(ctx, "rev-parse", "-q", "--verify", f"refs/remotes/origin/{sb}")
    remote_tip = remote.stdout.strip() if remote.returncode == 0 else ""
    if tip != remote_tip:
        problem = origin_visibility_problem(ctx)
        if problem:
            raise Fail(
                f"refusing to push {sb}: {problem}. Nothing was pushed.",
                hint=_hint(
                    "  claude-sync only pushes to a PRIVATE repo that is not a template, as your config can hold private notes and memory.",
                    f"  Point origin at one: git -C {ctx.repo} remote set-url origin <url>, then re-run 'claude-sync.sh sync'.",
                    "  If gh could not check it, install gh, run 'gh auth login' and re-run.",
                ),
            )
        last = _config_get(ctx, "claude-sync.lastPushed")
        if (
            remote_tip
            and remote_tip != last
            and not changes_contained(ctx, tip, remote_tip)
            and not changes_contained(ctx, f"refs/remotes/origin/{ctx.default}", remote_tip)
        ):
            raise Fail(
                f"origin's {sb} has commits this machine did not push (edited on GitHub?), so it was not overwritten.",
                hint=_hint(
                    "  Merge or close that PR first. To keep its changes, merge it, then re-run 'claude-sync.sh sync'.",
                    f"  To discard them: git -C {ctx.repo} push --force-with-lease=refs/heads/{sb}:{remote_tip} origin {sb}",
                ),
            )
        pushed = _git(
            ctx, "push", "-q", f"--force-with-lease=refs/heads/{sb}:{remote_tip}",
            "origin", f"{tip}:refs/heads/{sb}",
        )  # fmt: skip
        if pushed.returncode != 0:
            _show(pushed.stderr)
            raise Fail(
                f"git push of {sb} failed (see the git error above). Nothing on {ctx.default} was touched.",
                hint=f"  Fix the cause (network, auth, or {sb} changed on origin since the fetch) and re-run 'claude-sync.sh sync'.",
            )
        _git(ctx, "config", "claude-sync.lastPushed", tip)
        _unset(ctx, WITHDRAWING)
        _unset(ctx, WITHDRAWN)
        print(f"claude-sync: pushed {sb}.")
    ensure_pr(ctx, flags)


def _list_flagged(ctx: SyncCtx) -> list[tuple[str, str]] | None:
    """Prints every new or changed executable and binary the sync branch
    has over origin's default branch, and returns them (flagged_files).
    None, after a warning, when they could not be worked out: the push
    and PR go ahead anyway (flag only, never block)."""
    sb = sync_branch(ctx.hostname)
    try:
        if not ctx.default:
            raise Fail("origin's default branch is not known")
        flags = flagged_files(ctx, f"refs/remotes/origin/{ctx.default}", f"refs/heads/{sb}")
    except (Fail, OSError) as err:
        reason = err.message if isinstance(err, Fail) else str(err)
        _warn(
            f"could not list the new or changed executables and binaries on {sb} ({redact(reason)})."
            " Pushing anyway; the PR's list is left as it is and the next sync tries again."
        )
        if isinstance(err, Fail) and err.hint:
            _show(err.hint)
        return None
    if flags:
        print(
            f"claude-sync: {sb} adds or changes {len(flags)} file(s) that can run or are binary;"
            " check them before merging its PR:"
        )
        for path, reason in flags:
            print(f"  {show_path(path)} ({reason})")
    return flags
