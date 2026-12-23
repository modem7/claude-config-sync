# Runbook

Procedures for the sync tool. Paths assume the clone is at `~/claude-config`.

## One-command setup

`get.sh` (Linux, macOS) and `get.ps1` (Windows) do the prerequisites, `gh` login, clone and install in one go. Fetch them from the public mirror, because they run before `gh` exists:

```bash
curl -fsSL https://raw.githubusercontent.com/modem7/claude-config-sync/main/get.sh | bash -s -- OWNER/REPO
```

```powershell
$env:CLAUDE_SYNC_REPO = 'OWNER/REPO'; irm https://raw.githubusercontent.com/modem7/claude-config-sync/main/get.ps1 | iex
```

Flags: `--yes`, `--dry-run`, `--dir`, `--project-path`, `--profile`, `--tier basic|full`, `--skip-python-deps` (PowerShell: `-Repo -Dir -ProjectPath -Profile -Tier -Yes -DryRun -SkipPythonDeps`). `--tier basic` runs only the `gh` step, and the script then skips its own pip check. `--skip-python-deps` only changes the `full` tier: it drops the python step while npm and `gh` still run. Environment: `CLAUDE_SYNC_REPO`, `CLAUDE_SYNC_DIR`. `--yes` does not cover the installer's own project-path question, so pass `--project-path` for a hands-off run. The script never overwrites an existing clone: it uses it as it is, and stops if the folder is not a git clone. A failure says what to do; fix it and re-run, the steps are safe to repeat. `--skip-python-deps` leaves out only the agent-memory plugin's pip packages and the `python` alias; use it when pip is unavailable. `get.ps1` has not been run on real Windows yet (`docs/risks.md`, row 42). The rest of this page is the manual route.

## Restore a machine on new infrastructure

First install the prerequisites: Python 3.12 or newer (the system one, not a venv), git 2.40 or newer, and the GitHub CLI (`gh`), logged in with `gh auth login`. `install.sh` prints a hint if `gh` is missing or not logged in; without it every sync refuses to push its branch (nothing is pushed), as it cannot check that `origin` is private.

Same hostname as before: nothing special. Clone the repo, run `install.sh`, and the machine's profile and settings override apply on the first sync.

```bash
git clone git@github.com:YOUR_USER/YOUR_REPO.git ~/claude-config
CLAUDE_SYNC_REPO_URL=git@github.com:YOUR_USER/YOUR_REPO.git ~/claude-config/install.sh
```

Different hostname, same behaviour as an existing machine (shared profile, edits go back to that profile):

```bash
~/claude-config/install.sh --profile host-a
```

`--tier basic|full` (or `CLAUDE_SYNC_TIER`) picks the sync tier; see "Choose or switch a sync tier" below. `--project-path /absolute/path` sets the primary project path without the prompt. On Windows it is stored as `Z:\path`; a Git Bash `/z/path` is converted. If the folder does not exist, the installer asks whether to create it (terminal only); otherwise it falls back to the home folder.

On Windows, clone with `-c core.autocrlf=false` and run the `.cmd` shim (it uses `py -3`, else `python`):

```bat
git clone -c core.autocrlf=false git@github.com:YOUR_USER/YOUR_REPO.git %USERPROFILE%\claude-config
set CLAUDE_SYNC_REPO_URL=git@github.com:YOUR_USER/YOUR_REPO.git
%USERPROFILE%\claude-config\install.cmd
```

or on a machine that is already set up:

```bash
~/claude-config/claude-sync.sh profile use host-a
```

Plugin code (`~/.claude/plugins/cache`) is never synced, only `settings.json`, so plugins can show as enabled and not be installed. Run `claude-sync.sh doctor` after the first sync and see "Install plugins that settings.json enables" below.

## Install plugins that settings.json enables

`claude-sync.sh doctor` compares `enabledPlugins` and `extraKnownMarketplaces` (or its alias `additionalMarketplaces`) in the live `~/.claude/settings.json` with `~/.claude/plugins/installed_plugins.json` and `known_marketplaces.json`. For each marketplace declared but not known, and each plugin enabled but not installed, it prints the command to run, marketplaces first:

```bash
claude plugin marketplace add example-org/example-marketplace
claude plugin install example-plugin@example-marketplace
```

- It never runs them. Read each one before you paste it: a plugin runs code on this machine.
- It prints nothing when everything matches, and never changes the exit code (`doctor remediate` does not install either, though its retry sync does when `PLUGINS=full`, and re-adds a moved marketplace pin in any case). It also names each marketplace that is not at the `ref` `settings.json` pins.
- The live file already has this machine's override applied, so a plugin an override turns off is not listed. To keep a plugin off one machine, set it to `false` in `~/.claude/settings.json` there and run `claude-sync.sh override add '.enabledPlugins["example-plugin@example-marketplace"]'`.
- `claude-plugins-official` is added by Claude Code itself on the first interactive session; doctor gives `claude plugin marketplace add anthropics/claude-plugins-official` when it is missing.
- A marketplace whose source the CLI would misread (a `git` URL without `.git` on a host other than GitHub or GitLab, an inline `settings` source) gets a note instead of a command. Claude Code clones declared marketplaces itself after a session starts.
- Plugins enabled as `<name>@synced` come from the claude.ai account and are not checked.
- If either plugin file is not JSON or not in a shape this tool knows (Claude Code can change it between versions), doctor prints one "Plugin check skipped" line and goes on.
- Inside a session, `/plugin marketplace add <source>` and `/plugin install <name>@<marketplace>` do the same.

To have the tool run them for you, opt in with `install-plugins`, or install them automatically on every sync with `PLUGINS=full` (below):

```bash
~/claude-config/claude-sync.sh doctor install-plugins        # shows the commands, asks y/N
~/claude-config/claude-sync.sh doctor install-plugins --yes  # no question; read the list first
```

- It works out the same list as `doctor`, prints the exact commands and the `claude` it found on `PATH`, then asks. Anything but `y` or `yes` stops with nothing run.
- Without a terminal (a hook, a pipe) it refuses unless you pass `--yes`.
- It runs every `marketplace add` first, then every `install`, one at a time, with no shell. At the first failure it stops, lists what succeeded and what was not run, and exits non-zero. Fix the cause and run it again; what is installed by then is no longer listed.
- It skips what `doctor` only notes (a marketplace with no add command, a plugin whose marketplace is not declared), `@synced` plugins, `claudeai-` marketplaces, and any name it could not run exactly as shown (control characters, a leading `-`, or characters the Windows shell would read). Each skip is listed; skips do not change the exit code.
- If `claude` is not on `PATH` it says so and exits non-zero. If a plugin file is in an unknown shape it installs nothing and exits non-zero.
- It does not take the sync lock and does not change the clone. Start a new Claude Code session afterwards to load the plugins.

### Install them automatically (`PLUGINS=full`)

Put `PLUGINS=full` in `machines/<hostname>.conf`, or from any machine run `claude-sync.sh machine NAME plugins full` (`off` turns it back off; `machine NAME show` prints it). Then `sync`, `pull` and the cloud `remote` run `install-plugins --yes` after applying, so every plugin and marketplace that `settings.json` enables is installed; nothing else is. It prints nothing when nothing is missing, and a failure (no `claude` on `PATH`, network) only prints one warning line and leaves the exit code alone: run `claude-sync.sh doctor install-plugins` to see why. A value other than `full` or `off` counts as off and prints one warning line on each sync and pull (never a failure, so a bad value that arrives by merge cannot stop the pull that fetches its fix); `doctor` and `machine NAME show` show it, and `machine NAME plugins full` (or `off`) rewrites it. The install runs after the sync lock is released, and also after a sync whose push or PR step failed (the config is applied by then; the run still fails). When `settings.json` enables a plugin this machine cannot install (its marketplace is not declared), it prints one note line pointing at `doctor`. This runs third-party code named by a synced file, so use it only where you trust the config repo. `doctor remediate`'s retry sync installs too when it is on. Start a new Claude Code session to load new plugins.

### Moved marketplace pins

Claude Code stops loading a marketplace whose `ref` in `settings.json` differs from the one it added. After `sync`, `pull` and `remote` apply, a marketplace already on the machine from the same repo or URL is re-added at the new `ref` and its installed, enabled plugins updated, with or without `PLUGINS=full`. A new or different source is never added.

- A failure prints one warning with the commands left to run. The commands share 30 seconds, then are killed.
- An unfinished re-add is recorded in `~/.claude/plugins/.claude-sync-repin.json` and tried again on the next run.
- `claude` comes from `PATH`, else from `CLAUDE_CODE_EXECPATH` (the desktop app's).
- Start a new Claude Code session to load the plugin.

## Clone a profile as an independent copy

The copy diverges from the original afterwards. It also copies the source's settings override.

```bash
~/claude-config/claude-sync.sh profile list
~/claude-config/claude-sync.sh profile show host-a
~/claude-config/claude-sync.sh profile copy host-a
```

`profile copy` lists the executable hooks it will copy and asks first (`--yes` skips). It refuses if this machine already has a profile or settings override (`--force` replaces them).

## Remove an exec bit

Sync never removes an exec bit: a `chmod -x` (or `update-index --chmod=-x`) on a machine is undone by its next sync, on purpose, so a bit lost by accident does not spread. To remove one on purpose, from any machine:

```bash
git -C <worktree> switch -c chore/drop-exec-bit origin/master
git -C <worktree> update-index --chmod=-x -- dot-claude/hooks/<name>
git -C <worktree> commit -m "chore: drop the exec bit of <name>"
```

Use a separate worktree or clone, not the live clone. Push the branch, open a PR and merge it. Each machine's next `sync` or `pull` then applies the mode (the live copy loses its bit on Linux and macOS) and does not add it back.

## Add a machine-only or replacement entry

Put the file under `machines/<profile>/agents/`, `hooks/` or `skills/`, or add `<entry>.disabled` to hide a shared one, then run `claude-sync.sh sync` on that machine. If you disable a hook that `settings.json` wires in, also remove the wiring with `override add`, or `doctor` will flag it.

## Share one skill between several profiles

For a skill that should reach some machines but not every one, and must not be published, keep one copy in `machines/_shared/skills/<name>/`. Each profile that wants it adds an empty marker `machines/<profile>/skills/<name>.use`. The next `claude-sync.sh sync` on that machine copies the skill into place and links it. A real `machines/<profile>/skills/<name>/` folder beats the pool copy, and `<name>.disabled` beats `.use`. Deleting the marker removes the skill from that machine. A local edit to the live skill is written back to the pool copy, so every machine that uses it gets the change. `_shared` is reserved and cannot be a profile name. Agents and hooks have no pool.

## See what a sync would do

Linux and macOS:

```bash
~/claude-config/claude-sync.sh status
~/claude-config/claude-sync.sh diff
~/claude-config/claude-sync.sh sync --dry-run
~/claude-config/claude-sync.sh pull --dry-run
```

Windows PowerShell:

```powershell
& "$HOME\claude-config\claude-sync.cmd" status
& "$HOME\claude-config\claude-sync.cmd" diff
& "$HOME\claude-config\claude-sync.cmd" sync --dry-run
& "$HOME\claude-config\claude-sync.cmd" pull --dry-run
```

Windows Command Prompt:

```bat
"%USERPROFILE%\claude-config\claude-sync.cmd" status
"%USERPROFILE%\claude-config\claude-sync.cmd" diff
"%USERPROFILE%\claude-config\claude-sync.cmd" sync --dry-run
"%USERPROFILE%\claude-config\claude-sync.cmd" pull --dry-run
```

All four run the real sync or apply code against a private temporary copy of the clone and the synced live files, then delete it. Nothing real is written: no fetch, lock, push or PR, and `gh` is not called. To preview against the newest remote state, run `git -C ~/claude-config fetch` first (that does change the clone's `origin/*` refs).

- A dry run lists repo paths it would `capture` (or `drop`) and live paths it would `add`, `change` or `delete`, with MCP servers by name. A file the secret scan would hold back is reported and the exit code is 1, as are local failures the real run would hit, such as a conflict (fetch, `gh` and push failures cannot show).
- `diff` shows what applying the clone as it is would change, without bringing in `origin` or capturing. `settings.json`, memory and MCP show names only; `--show-content` prints their values. Redaction only catches known secret shapes, so read the output before you share it.
- Off the default branch `sync --dry-run` prints "sync SKIPPED" like `sync`; `pull --dry-run` previews applying the checkout as it is (a real pull would fetch and rebase first if the branch has an upstream).
- Not previewed: plugin installs (`PLUGINS=full`), moved marketplace pin re-adds, the push, the PR and its flagged-file list. A deletion of `sync/<hostname>` on origin (a change set back) is predicted, not done.
- Run them when no sync is running. They take no lock, so one running beside a sync can show a wrong plan; run it again.
- A message may name a place inside your config, such as a memory backup folder, that only a real run creates.
- "could not remove the preview copy at …": delete the folder it names, which holds copies of your config.

## Share a machine's changes

`sync` puts this machine's changes on `sync/<hostname>` and opens a PR for it (it needs `gh`, logged in; `CLAUDE_SYNC_GH=<path>` picks the binary and `CLAUDE_SYNC_GH_REPO=owner/repo` the PR's repo when origin's URL doesn't show it (it must name the repo origin pushes to); `CLAUDE_SYNC_LOCK_WAIT=<seconds>` sets how long a second run waits for the lock; `CLAUDE_SYNC_BACKUPS=<n>` how many apply backups are kept, see "Restore a file from an apply backup"; `CLAUDE_SYNC_FLOCK` is gone, see `docs/python-port.md`). Review and merge the PR; every machine picks it up on its next `sync` or `pull`. Later syncs from the same machine update the same PR. If `gh` is missing or not logged in, or `origin` is public or a template, nothing is pushed: see "Sync refuses to push" below. (If the push worked but `gh pr create` failed, the error prints the command to run by hand.)

**Check the flagged files before merging.** While a branch is pending, `sync` prints the files it adds or changes (against the default branch) that can run or are binary, with the reason for each, and keeps the same list in the PR description between `<!-- claude-sync:flags -->` and `<!-- /claude-sync:flags -->`. The description is added or refreshed when the branch next changes, so a PR opened before this feature has no list until then. Text outside those two lines is left alone, so you can edit the rest of the description; anything between them is overwritten. The description shows at most 50 files. It is a prompt to look, not a safety scan: a clean list does not mean the change is safe (a `settings.json` hook command, for example, is not listed).

Two warnings can appear. Neither stops the sync:

- `could not update the file list in the description of <url> ('gh pr view' failed)` (or `'gh pr edit' failed`): the description is stale. Read the sync output instead. Fix the `gh` error printed above it; the next sync tries again.
- `could not list the new or changed executables and binaries on sync/<hostname>`: nothing was listed and the description was left as it was, so review the PR's file list yourself. The reason is in brackets, with any git error below.

If you undo a pending change on the machine itself (set the value back), the next command that pushes (`sync`, `push`, `bootstrap`, `override`, `profile`, `tier`, `machine`, or `doctor remediate`'s sync) finds nothing left to share and deletes this machine's `sync/<hostname>` on GitHub, which closes the PR. `sync --dry-run` and `status` say so beforehand. It prints the old tip. To share the change after all, push it back with `git -C ~/claude-config push origin <tip>:refs/heads/sync/<hostname>`, reopen the PR on GitHub, and run `sync`: it picks the branch up as pending again and applies it to this machine. Until the PR is reopened, `sync` leaves the pushed-back branch alone and says so. Without `gh` it picks it up anyway. Run that `sync` before you edit the live config again, or it refuses to capture. It only deletes the commit this machine last pushed and only after a run set the change back (a later run retries if that one failed or stopped before the push): a branch edited on GitHub or already merged, or one a new clone (or `install.sh --repair`) finds with its PR closed, is left alone. If the deletion fails, the run exits 1, the PR stays open (do not merge it), and the next run tries again.

To drop a machine's pending changes instead: close the PR, delete the branch on GitHub, then on that machine:

```bash
git -C ~/claude-config branch -D sync/<hostname>
git -C ~/claude-config reset -q --hard
~/claude-config/claude-sync.sh pull
```

## First sync after rules, commands and keybindings joined the sync

`~/.claude/rules/`, `~/.claude/commands/` and `~/.claude/keybindings.json` are synced, shared by every machine. A machine that has its own copies from before proposes them in its next sync PR. Check that PR: once merged, every machine mirrors the repo's `rules/` and `commands/`, so files only one machine had are removed on the others at their next apply.

A machine without them is fine: capture skips what is missing and the repo copy is kept.

If the clone moved while this machine had its own rules or commands, `sync` merges them with the moved clone and says "local edits were merged". If it says "refusing to capture" instead, the same file changed on both sides; see "the clone moved since the last apply" below.

## Sync refuses to push: origin is public, a template, or unchecked

`sync` and `push` ask GitHub, through `gh api --hostname <host>`, whether the repo `origin` pushes to is private and not a template before pushing `sync/<hostname>`. The repo is read from `git remote get-url --push --all origin`, so a `pushurl` or a `url.*.pushInsteadOf` rewrite is what is checked; the fetch URL and `CLAUDE_SYNC_GH_REPO` never are, and `GH_HOST` cannot send the check to another host. If it is public or a template, or it cannot be checked, it prints "refusing to push" and pushes nothing (`sync` has still applied the config; `push` never applies it). "Could not verify" covers: a push URL that names no `owner/repo` (a local path), push URLs naming more than one repo, `CLAUDE_SYNC_GH_REPO` set to a different repo than the push URL (unset it or make it match), and `gh` missing or not logged in to that host. `ssh.github.com` (SSH over port 443) counts as `github.com`; any other host is taken as GitHub Enterprise, so an SSH host alias such as `git@github-work:owner/repo.git` fails with "an unknown host (an SSH alias?)": use the real `git@github.com:owner/repo.git` as the push URL, with the alias's key set in `core.sshCommand` or `~/.ssh/config` for `github.com`. Fix the cause:

```bash
git -C ~/claude-config remote -v                                 # where does origin push? (the "(push)" lines)
git -C ~/claude-config remote set-url origin <your private repo> # then re-run sync
gh auth status --hostname github.com                             # "could not verify": install gh and log in
```

Use your own private repo that is not marked as a template (GitHub: Settings, "Template repository" off). There is no override. The public mirror export (`python3 -m claude_sync.publish`) is not affected.

## A sync seems stuck

```bash
~/claude-config/claude-sync.sh doctor
~/claude-config/claude-sync.sh doctor remediate
```

A real content conflict is reported, not guessed at: this machine's pending changes and a merged change edited the same lines. Either merge `origin/<default>` into `sync/<hostname>` in `~/claude-config`, fix the conflict and commit, then run `sync` again; or drop the pending changes as above. Other failures (fetch, push, `gh`, a git older than 2.40, a `git merge-tree` error) name the cause and the fix in their message, and the hooks log it to `~/.claude/claude-config-sync.log`.

"… is a hook script tracked without the exec bit": a hook was committed as `100644`, usually from Windows, so Linux and macOS get it non-executable. On Windows run `git -C ~/claude-config update-index --chmod=+x -- <path>`; on Linux or macOS run `chmod +x` on the file in `~/claude-config` and on its live copy under `~/.claude/hooks/`, if there is one. Then run `claude-sync.sh sync` and merge its PR.

"another claude-sync run is still working": another session's sync holds the lock. Wait and re-run. The lock frees itself when that run exits. `CLAUDE_SYNC_LOCK_WAIT=<seconds>` waits longer; it must be a number of seconds, 0 or more.

"the clone had moved on since the last apply; local edits were merged with it": the clone took in changes (a manual `git pull`, or a `push`, which never applies) while the live config also had edits. Each file changed in the clone is merged with the live copy: a file only the clone changed takes the clone's version, JSON files merge key by key, other text files line by line, and `memory/MEMORY.md` keeps the lines of both. Nothing to do; the next apply brings the clone's changes into the live config.

"refusing to capture. The clone moved since the last apply …": the merge above found a conflict, and the message lists each file and why: the same lines or keys changed on both sides, a file changed on one side and deleted on the other, a binary file, a link, a file/folder clash or invalid JSON. It also refuses when the move changed this machine's `machines/<hostname>.conf` or added or removed files under `machines/<profile>/` or `machines/_shared/`. Nothing was captured or changed. Copy your edits to those files somewhere safe, run `pull` (discards local edits, applies the repo), then make the edits again and run `sync`.

"the last applied commit ... is no longer in": the stamp in `~/.claude/.claude-sync-applied-commit` points at a commit the clone lost (re-cloned or garbage-collected; it is pinned as `refs/claude-sync/applied` now). Either `pull` (discards local edits), or copy your edits aside, delete the stamp and run `sync`.

"warning: the project path … may not be the folder Claude Code uses": the memory folder name for `PRIMARY_PROJECT_PATH` in `machines/<hostname>.conf` is over 200 characters. Claude Code shortens such names and adds a hash, so the synced `memory/` may come from a folder it no longer writes. Point the conf at a shorter project path (or `install.sh --repair --project-path <shorter>`) and check the next sync PR's `memory/` diff.

"Unable to create '….lock': File exists" (for example `.git/index.lock` or `.git/refs/remotes/origin/<branch>.lock`): a run stopped while git was writing left git's own lock behind. Since a SIGTERM, SIGHUP or Ctrl-C now lets git finish first (`docs/risks.md` row 35), this is mostly after a power loss, a SIGKILL, or the Windows hook timeout. Once no `claude-sync` and no other git command is running in the clone, delete that `.lock` file and re-run.

"… is a link or not a folder, so apply cannot keep backups there": `~/.claude/.claude-sync-backups` is a link, a junction or a file. Nothing was changed. Move it out of the way so the next apply can make a real folder (or set `CLAUDE_SYNC_BACKUPS=0` to make no backups), then re-run.

"warning: N backup folders in …, more than CLAUDE_SYNC_BACKUPS=…": pruning could not remove an old backup folder (usually a file in use on Windows). Close what holds it and delete the oldest folders by hand; the apply itself succeeded.

"sync SKIPPED": the clone is on a branch other than its default branch, so nothing was captured. Switch it back (`git -C ~/claude-config switch <default>`), or develop in a separate worktree.

A merged PR whose branch GitHub kept is ignored: the machine remembers the tip it last pushed, and a fresh clone checks with `gh` for a merged or closed PR at that tip. The next change replaces that branch and opens a new PR.

## A session starts with a `claude-config:` line

The third `SessionStart` hook runs `claude-sync.sh status --line --json`, which prints something only when this machine needs attention; a healthy machine prints nothing. Plain `SessionStart` stdout is added to the session's context for Claude only, so the hook prints one JSON object instead: `systemMessage` shows the line to you and `hookSpecificOutput.additionalContext` gives the same line to Claude. This was checked against the Claude Code hooks docs (https://code.claude.com/docs/en/hooks). Run `claude-sync.sh status --line` by hand for the plain line. It never fetches, never calls `gh`, never takes the lock and always exits 0, so it is safe beside a running sync. A session's hooks run side by side, so the line describes the state the previous run left, not this session's own sync (whose result shows as "Synced config loaded." or "claude-config sync failed").

What the line can say, most urgent first (with "N more" when there is more than one):

- "the last claude-config sync (SessionEnd) failed with exit N": read the end of `~/.claude/claude-config-sync.log`. Each hook run ends its entry with `claude-sync-hook: <event> exit=<code> <UTC time>`; exit 124 means the 50 s `timeout` stopped it. Fix the cause and run `claude-sync.sh sync`. The line goes when a later hook sync ends with `exit=0`. A sync you run by hand writes no result line. A secret-scan hold-back also shows here as exit 1; see "Secret scan at capture".
- "'claude-sync.sh doctor' reports a problem: …": the offline part of `doctor` (a stuck rebase, a hook that `settings.json` runs but that does not exist, a hook tracked without the exec bit, a too-long memory folder name). Run `doctor` for the details and the fix; see "A sync seems stuck". Drift between live files and the repo is left to `doctor`, since it can show mid-sync.
- "this machine's changes on sync/<hostname> have waited over N days for their PR": merge or close the PR on GitHub, then run `sync`. The age is that of the local branch (its oldest reflog entry), so rebuilding it on a newer default branch does not reset it. `CLAUDE_SYNC_PR_DAYS=<days>` sets N (default 3, a whole number; 0 turns this check off). If the PR is already merged, the next sync deletes the branch and the line goes.
- "the sync tier changed to basic" or "… to full": the `TIER=` line changed and the next sync switches (see "Choose or switch a sync tier"). After a switch to full, check the `memory/` diff of the next sync PR.
- "the status check failed: …" or "no git repo at …": the check itself could not run (for example a bad `CLAUDE_SYNC_PR_DAYS`). Fix what it names.

To turn the line off on one machine, delete that hook from the live `~/.claude/settings.json`, then run `claude-sync.sh override add '.hooks.SessionStart'`. That keeps this machine's whole `SessionStart` list as it is now, so later shared changes to that list no longer reach this machine.

## Restore a file from an apply backup

Before `sync`, `pull`, `bootstrap` or `doctor remediate` overwrites or deletes a local file whose bytes differ from what the apply ends up with, it copies the old file to `~/.claude/.claude-sync-backups/<UTC time>/` and prints `the old copies are in <folder>`. Paths inside a folder follow `~/.claude` (`CLAUDE.md`, `agents/x.md`, `projects/<encoded-path>/memory/x.md`); files from `~/.agents` go under `.agents/` (`.agents/skills/<name>/SKILL.md`). Folder names are UTC times (`20260101T120000.123456Z`), so the last one listed is the newest; `doctor` names it when it finds drift. Links are not backed up (removing a link loses no data).

The newest 10 folders are kept, pruned after each successful apply. `CLAUDE_SYNC_BACKUPS=N` keeps N; `0` makes no new ones and leaves existing ones alone. A bad value (not a whole number) stops the command before anything changes. The folder is local only, mode 0700 on Linux and macOS, and is never captured, committed or published, but it can hold copies of secrets that were in synced files: delete it when you no longer need it.

Copy a file back, then run `sync` if you want the edit shared (the next capture proposes it in this machine's PR):

```bash
ls ~/.claude/.claude-sync-backups/
cp -p ~/.claude/.claude-sync-backups/<time>/agents/x.md ~/.claude/agents/x.md
```

PowerShell:

```powershell
Get-ChildItem "$HOME\.claude\.claude-sync-backups" | Sort-Object Name
Copy-Item "$HOME\.claude\.claude-sync-backups\<time>\agents\x.md" "$HOME\.claude\agents\x.md"
```

Command Prompt:

```bat
dir /b /o:n "%USERPROFILE%\.claude\.claude-sync-backups"
copy /y "%USERPROFILE%\.claude\.claude-sync-backups\<time>\agents\x.md" "%USERPROFILE%\.claude\agents\x.md"
```

A file a profile owns (`machines/<profile>/...`) is put back by the next apply unless the edit goes into the profile: restore it, then run `sync`, which writes it back into the profile. For `settings.json`, the backup is the merged file (shared plus this machine's override); copying it back and syncing splits the override out as usual.

## Use the config in Claude Code on the web

Cloud sessions start from an empty container, so the environment's **Setup script** runs `claude-sync.sh remote` (apply the checkout as cloned, as machine `cloud` on the basic tier, with no fetch or push) instead of the installer. The script to paste, and a field-by-field guide to the **Edit environment** screen (Setup script, Network access, Environment variables, Save changes), are in the README, "Claude Code on the web (remote sessions)". Do not run `install.sh` there: it pushes a new `sync/<hostname>` branch per container.

Choose what the cloud machine gets from any machine you own, with `claude-sync.sh machine cloud ...` (README, "Give the cloud machine its own config"). Each change is a PR; merge it, and the next new cloud session has it. Check one with `claude-sync.sh machine cloud show`.

- Nothing was applied (`~/.claude` is empty): the session did not include the sync repo. The setup script looks for a checkout named after `SYNC_REPO` (or one with a `machines/` folder) and tries a clone only for a public sync repo; it cannot fetch a private one, so it leaves a `CONFIG NOT APPLIED` `CLAUDE.md` instead (next bullet). Look for a `WARNING:` line in the setup output. For a private sync repo, list it under the environment's **Repositories**, which checks it out in every session on that environment, or tick it in the repo picker when you start a session (the Default environment has no such list, so make a new environment).
- `~/.claude/CLAUDE.md` starts with "CONFIG NOT APPLIED", or the session has only built-in agent types and `~/.claude` holds only `skills/synced` and `plugins`: the session has no checkout of the sync repo. A session made by `create_session` with no `source_url` gets none of its parent's repos, so this is the usual cause. Start the child again with `source_url` for the sync repo and the same `environment_id`, or follow the file: `add_repo`, clone, run `CLAUDE_SYNC_REMOTE=1 CLAUDE_SYNC_HOSTNAME=cloud ./claude-sync.sh remote --plugins --tools` from the clone, and start a new session for agents and hooks. It also appears when `remote` itself failed and nothing was applied; its text then names the exit code and the folder. A failed clone or `remote` is also logged in `~/.claude/claude-config-sync.log` as `claude-sync-hook: SetupScript exit=<code>`, which `status` shows once the synced hooks are in place (a partial apply, such as a failed `--tools` step). The file only appears if the environment's setup script is the current one from the README (re-paste it and start a new session); `remote` removes it when it runs.
- "Unknown command" or the usage text: the checkout is older than the `remote` command. Merge the latest tool into the sync repo, then start a new session.
- A plugin is missing in the session: `remote` installs plugins only with `--plugins` or `PLUGINS=full` on the cloud machine (`machine cloud plugins full`), and `machine cloud plugin disable` removes one on purpose (`machine cloud show` lists the overrides). If it failed, the message names the step: the `claude` CLI not on `PATH`, or the marketplace host blocked by the environment's network (set Network access to Full, or allow it). The config was applied either way.
- The session will not start: the script exited non-zero. Keep the `exit 0` at its end, and `|| echo` after `remote`. The script prints `WARNING: could not clone ...` or `WARNING: claude-sync remote failed in <dir>`; a bad `remote` argument (`remote` takes only `--plugins` and `--tools`) shows only as that second line, because `exit 0` hides the failure.
- A `sync/<container name>` branch appeared in the repo: something pushed from a container, so `CLAUDE_CODE_REMOTE` was not seen (or `CLAUDE_SYNC_REMOTE=0` was set). Set `CLAUDE_SYNC_REMOTE=1` in the environment's variables, then delete the stray branch.
- `install`, `push`, `override`, `profile`, `tier` or `machine` says "throwaway cloud session": that is the guard working. Run them on a machine you own, or set `CLAUDE_SYNC_REMOTE=0` to override.
- `doctor` says "Cloud session: not checking the upstream": expected. It never fetches in a cloud session; run `doctor` on a machine you own to check the sync state.
- Config merged in a PR is missing: `remote` applies the checkout as cloned and never fetches, so it appears from the next new session, not a running one.
- `machine cloud plugin ...` says the machine follows a shared profile: the override file belongs to that profile, so a change would reach every machine on it. Run `machine PROFILE plugin ...` to do that on purpose, or `machine cloud profile use cloud` to give the cloud machine its own.
- `machine NAME ...` says it looks like a typo: only `cloud`, `cloud-...`, an existing `machines/NAME.conf` or an existing `machines/NAME/` profile are accepted.
- `remote` says it is for a throwaway cloud session: you ran it on a machine you own. Use `sync` or `pull` there; the setup script sets `CLAUDE_SYNC_REMOTE=1` itself.
- `machine cloud tier full` says the conf names no project path: memory is keyed to a project folder, so give it once, `machine cloud tier full /absolute/path`.

## Choose or switch a sync tier

A machine's tier is `TIER=` in `machines/<hostname>.conf` (no line means `full`). `basic` syncs `CLAUDE.md`, `settings.json`, agents, hooks and skills, with profiles and overrides as usual; `full` adds the primary project's memory folder, and the installer adds the Python packages and `ccusage`. `gh` is installed on both.

- New machine: `install.sh --tier basic` (or `CLAUDE_SYNC_TIER=basic`). No project path is asked for; one given with `--project-path` is still stored. An existing `.conf` wins: the flag is ignored with a hint.
- Show it: `claude-sync.sh tier` (works on any branch).
- Full to basic: `claude-sync.sh tier basic`. It captures first under `full`, so pending memory edits still go out, then the PR changes only the `.conf`. From then on `memory/` in the repo and the local memory folder are left exactly as they are, in both directions. Installed pip packages and `ccusage` stay installed; nothing is uninstalled. A local record, `~/.claude/.claude-sync-applied-tier`, notes that memory was left alone; do not delete it while on `basic`.
- Basic to full: `claude-sync.sh tier full`, or `claude-sync.sh tier full /absolute/project/path` when the `.conf` has no project path (the command refuses, changing nothing, without one; it never changes an existing path). The same happens if the `TIER=` change arrives from another machine or by hand. The first full-tier runs adopt memory as `bootstrap` does: the repo's memory is merged into the local folder without deleting (the repo's copy wins a same-named file; the local version is copied to `~/.claude/.claude-sync-memory-backup/<time>-*/` first, and the run says so), and the next capture adds local-only memory files without deleting shared ones (it merges the repo's memory in first only if no apply has done so yet, so memory edits made after the switch are kept). So the `tier full` PR carries only the `.conf`; the local memory files appear in the next sync's PR. After that capture the local record is removed and memory mirrors (with delete) again, as on every full machine. Check that PR's `memory/` diff.
- `doctor` prints the tier. On `basic` it warns (exit 0) when `settings.json` enables an agent-memory plugin, since its Python packages are not installed; on `full` it reports a too-long memory folder name as before.

## Reset a machine's sync state

```bash
~/claude-config/install.sh --repair
```

The machine's new `.conf` goes out through its sync PR; repair pushes nothing to the default branch. This keeps the machine's profile and settings override. Re-give the profile with `--profile <name>` if it followed another one. Re-give the tier with `--tier basic` if it was basic (the new `.conf` is full otherwise; that is safe, the next syncs adopt memory without deleting, see "Choose or switch a sync tier"). It refuses while this machine's sync PR is pending (the clone shows those changes as uncommitted), so merge or drop the PR and run `sync` first. Never `git stash` or `git reset --hard` the clone to get past it. A fresh clone picks up the machine's open `sync/<hostname>` from origin by itself.

On Windows, run `install.cmd --repair` from a prompt whose folder is outside the clone (for example `cd /d %USERPROFILE%` first): Windows cannot delete a folder a shell is using.

## Use claude-sync beside an account switcher

Account switchers such as [claude-swap](https://github.com/realiti4/claude-swap) work in two ways, and claude-sync copes with both.

- **Switching the default login** (`switch`, `auto`). The tool rewrites `~/.claude/.credentials.json` and the `oauthAccount` key in `~/.claude.json`. claude-sync never captures or applies either file: it copies only the items named in `claude_sync/syncfiles.py`, and `DENYLISTED_FILENAMES` in `claude_sync/safety.py` refuses them if one ever turns up, and the MCP merge (`MCP_SYNC=on`) touches only `mcpServers`. Nothing to do.
- **Per-terminal profiles** (`run`). Claude Code starts with `CLAUDE_CONFIG_DIR` set to a profile folder outside `~/.claude`. The profile holds symlinks to `settings.json`, `keybindings.json`, `CLAUDE.md`, `skills/`, `commands/`, `agents/` and `rules/` in `~/.claude`, and, when history sharing is on, to `projects/` and `history.jsonl`. It also keeps its own `.credentials.json` and `.claude.json`.

For the second way:

- claude-sync reads and writes only `~/.claude` and `~/.agents`, whatever `CLAUDE_CONFIG_DIR` says (`CLAUDE_SYNC_CLAUDE_HOME` is the only override). The `SessionStart` and `SessionEnd` hooks therefore sync the default home, and never the profile folder.
- Apply replaces files in place and mirrors folders in place, so the profile's links keep resolving and show the new content at once. It never opens the profile folder. A folder the repo has emptied stays a folder. `tests/py/test_claude_swap_coexistence.py` pins this.
- A change made inside a profile session through a link (`/config`, for example) lands in `~/.claude` and is captured by the next sync like any other edit.
- Anything else a profile session writes into a linked folder is a local-only file in `~/.claude`. The next apply deletes it, after copying it to the apply backups (`~/.claude/.claude-sync-backups/`).
- **Copied, not linked:** the user-scope `mcpServers` key is copied into each profile when it is set up, so a profile's copy goes stale until the tool refreshes it.
- **Not linked into a profile** (from the tool's source, version 1.6.0): `plugins/`, `hooks/` and the per-project settings. A profile session has no plugin skills or plugin hooks, and the hook scripts its `settings.json` names must be reachable by the absolute or `$HOME` path they use. If that matters, check `claude-swap` for a newer option before copying anything by hand: a copy in a profile folder is never synced and goes stale.
- Do not point `CLAUDE_SYNC_CLAUDE_HOME` at a profile folder. Apply would then replace its file links (`CLAUDE.md`, `settings.json`) with plain copies, and write through its folder links into `~/.claude`.

**Desktop app connected to this machine over SSH.** A desktop window on another computer, with its own sign-in (for example a second profile started with `--user-data-dir`), appears to be charged to that window's account, not to the account the switcher has active on this machine. Two readings agreed, so this is likely but not confirmed. The switcher then only decides the account for sessions started on this machine itself, such as `claude` in a terminal. Do not rely on a `switch` here to change which account a desktop window uses. The switcher's own `desktop` command does not work with the Windows MSIX install of the app. `--user-data-dir` is community-reported, not documented by Anthropic, and may change after an app update. The `claude://` sign-in link goes to whichever instance is running, so sign in each profile with the other closed.

To see that a switcher and a sync do not disagree, run `claude-sync.sh sync --dry-run` and `claude-sync.sh doctor` from a normal terminal; neither reads the switcher's folder.

## Use two Claude desktop accounts, including SSH sessions to a VM

Status: tested on 2026-12-12 with two real accounts.

- PC: Windows 10, Claude MSIX build, switcher 2.4.2.
- The switcher's author tested on Windows 11 only.
- See "Results" at the end for what was checked.

Using more than one account is subject to Anthropic's terms.

### What is shared and what is not

- The [Claude Profile Switcher](https://github.com/PriyanshuGeTRekT/Claude-Code-Desktop-Switcher) gives each desktop account its own app data folder.
- Each folder has its own sign-in. It is for the desktop app only, not the `claude` CLI.
- claude-sync keeps working. It only ever touches `~/.claude` and `~/.agents`.
- Both accounts share `~/.claude` on the PC, so one sync covers both.
- For SSH sessions, Claude Code runs on the VM and reads the VM's own `~/.claude`.
- Desktop does not copy your skills, hooks or `settings.json` to the VM. claude-sync on the VM supplies them for both accounts.
- Desktop keeps the session's sign-in renewed only while it is running and connected.
- An SSH session is charged to the account of the window you connect from.
- Tested both ways with `/status`. Each window showed its own account.
- So switching account in the switcher needs nothing on the VM.
- The VM has its own login in `~/.claude/.credentials.json`, for example from claude-swap.
- Only `claude` run on the VM itself (terminal, tmux) uses that login.
- The switcher does not change the VM's own login.

### Before you start

1. Close Claude on the PC.
2. Back up the app data and the chat history:

    ```powershell
    $dst = "$env:USERPROFILE\claude-backup-$(Get-Date -f yyyyMMdd)"
    New-Item -ItemType Directory $dst -Force | Out-Null
    $i = 0
    Get-Item "$env:LOCALAPPDATA\Packages\Claude_*\LocalCache\Roaming\Claude","$env:APPDATA\Claude","$env:LOCALAPPDATA\Claude-Data" -ErrorAction SilentlyContinue | ForEach-Object { $i++; robocopy $_.FullName "$dst\data$i" /E /NFL /NDL /NJH /NJS | Out-Null }
    robocopy "$env:USERPROFILE\.claude\projects" "$dst\claude-projects" /E /NFL /NDL /NJH /NJS | Out-Null
    Get-ChildItem $dst
    ```

### Add the second account

1. Skim the switcher script before running it. The install runs it with the execution policy bypassed.
2. Install it:

    ```powershell
    irm https://github.com/PriyanshuGeTRekT/Claude-Code-Desktop-Switcher/releases/latest/download/ClaudeSwitcher.ps1 -OutFile "$env:TEMP\ClaudeSwitcher.ps1"; powershell -ExecutionPolicy Bypass -File "$env:TEMP\ClaudeSwitcher.ps1" -Install
    ```

3. Click **Add account**. A new Claude window opens at the sign-in screen.
4. Say yes when it offers to send sign-ins to the right account.
5. On the Store (MSIX) build, set **CLAUDE** to **Claude Profile Router**.
    - On Windows 10 the page may not open for you, or may look different.
    - Open **Settings**, then **Apps**, then **Default apps**.
    - Open **Choose default apps by protocol**, or **Set defaults by app** and then **Claude Profile Router**.
    - Set **CLAUDE** (`URL:claude`) to **Claude Profile Router**.
    - Check it with the command below. It should say "sign-ins go to the account that asked".

    ```powershell
    powershell -ExecutionPolicy Bypass -File "$env:TEMP\ClaudeSwitcher.ps1" -Status
    ```

    - If it says "waiting for one step", this setting is not done yet.

6. Sign in with the second account.
7. Press F2 to give it a name and colour.
8. Open the **Code** tab once. Chat transfer needs this.

### Add the VM to the second account

1. In the second account's window, open the Code tab.
2. Open the environment selector under the prompt box and choose **New environment**.
3. Choose the **SSH** tab, then **Add SSH connection**.
4. Enter the same host, port and key as the first account.
5. Saved connections do not carry over between accounts. Add it again in each account.
6. Start a test session in a scratch folder.
7. Run `/status`. It should show the second account.
8. Claude Code is already under `~/.claude/remote/` on the VM, so it should not reinstall.

### Move Code chats between accounts

This moves local chats and SSH chats.

1. Finish the current turn in the source account.
2. Select the source account in the switcher and click **Transfer chats**.
3. Tick the chats and pick the target account.
4. Open the chat in the target account and send one message.
5. From then on use it in one account only.

How it works:

- Each chat has a small file, `claude-code-sessions\<account>\<organisation>\local_<id>.json`, in the app data folder.
- SSH chats use the same `local_` file name.
- An SSH chat file has `sshConfig` and `sshRemoteTranscriptPath` fields.
- Transfer copies the file into the other account's folder.
- The file is only a pointer. It holds no transcript.
- A local chat's transcript stays in `~/.claude/projects` on the PC. Both accounts share it.
- An SSH chat's transcript stays on the VM. Both accounts read the same one.
- Tested with two real accounts on Windows 10. Old VM chats opened with their history and replied.
- Test with a throwaway chat first.

### Check that SSH chats were transferred

1. Close Claude.
2. Count the chat files that mention your VM host in each account's folder.
3. The counts should be close. The target has one extra for each new chat you started in it.
4. Replace `<vm-host>` with the host from your SSH connection.

    ```powershell
    $p = "$env:LOCALAPPDATA\ClaudeProfile-Account 2\claude-code-sessions"
    (Get-ChildItem $p -Recurse -File -Filter 'local_*.json' | Select-String -SimpleMatch '<vm-host>' -List | Measure-Object).Count
    ```

5. Use your own account folder name in `$p`. The first account's folder is `$env:LOCALAPPDATA\Claude-Data\<id>\claude-code-sessions`.

### If an SSH chat does not open after transfer

1. Let the task in the old account finish.
2. Run `/amhandoff` in that session. Or ask Claude to write a handoff file into the repo on the VM.
3. In the second account, start an SSH session in the same folder.
4. Tell it to read the handoff file.
5. The old chat's history stays on the VM.

### Rules for two accounts on one VM

- One account per chat. Never have two windows in the same chat.
- Never run `claude --resume` on the VM for a chat that Desktop is still running. Both would write to the same history.
- For long tasks, keep that account's window open. Tick **Keep running** in the switcher.
- When both accounts work in one repo, give each SSH connection its own **Worktree folder**.
- Normal Chat-tab conversations live on Anthropic's servers. They cannot be moved.

### Results (2026-12-12, Windows 10, MSIX build)

- Transfer between two accounts works on this PC: yes
- SSH connection needs adding again in the second account: yes
- SSH chats appear in Transfer: yes
- Transferred SSH chats open with their history: yes
- `/status` shows the second account in an SSH session: yes
- `/status` shows the first account in an SSH session from its own window: yes
- The VM account follows the desktop window, with nothing changed on the VM: yes
- Windows 10: the Settings page was not found at first. Setting the `claude` protocol by hand worked

## Publish the public mirror by hand

Commit first; the tool refuses on a dirty tree.

```bash
cd ~/claude-config && python3 -m claude_sync.publish
```

The publish workflow runs the same command. It needs the public repo's URL set (it has no built-in default):

```bash
cd ~/claude-config && CLAUDE_CONFIG_PUBLIC_REPO_URL=git@github.com:<owner>/<repo>.git python3 -m claude_sync.publish
```

It aborts if `machines/`, `memory/`, `private/` or `weekly-review/` ended up in the generated tree. It also aborts on a `.credentials.json` or `.claude.json` anywhere in it, skips links instead of copying them, and exports only files committed at `HEAD`. `.github/settings.yml` is removed from the generated tree, and the publish aborts if `.github/settings.yml` or `.yaml` (any case) is still there: a repo made from the template would inherit it.

Published files keep the mode they have at HEAD, also when it is run on Windows (`_keep_modes` in `claude_sync/publish.py`).

Any path naming `project-lead`, `project-state`, `pentest-lead` or `pentest-log` is private and left out, along with the `settings.json` hook and the CI test entries that run it (`PRIVATE_MARKERS`).

The whitelist (`PATHS` in `claude_sync/publish.py`) includes the `claude_sync/` package, `pytest.ini` and the `.cmd` shims, so the mirror can run and test the Python. It leaves out `dot-claude/rules/`, `dot-claude/commands/` and `dot-claude/keybindings.json`: they sync between machines but may be personal, so the template never ships them (`test_synced_rules_commands_and_keybindings_are_not_published`). Keep the trigger paths in `.github/workflows/publish-public.yml` in step with it; `test_workflow_triggers_match_whitelist` checks.

## Re-check out a Windows clone after a line-ending change

A Windows clone made with `core.autocrlf` on has CRLF in its working tree, and turning it off later does not rewrite files git thinks are up to date. With no sync PR pending and nothing uncommitted:

```bat
git -C %USERPROFILE%\claude-config config core.autocrlf false
git -C %USERPROFILE%\claude-config rm -r -q --cached .
git -C %USERPROFILE%\claude-config reset -q --hard
```

Or run `install.cmd --repair`, which clones afresh with `-c core.autocrlf=false`. Since `.gitattributes` unsets `text` for `dot-claude/`, `dot-agents/` and `memory/`, git no longer rewrites those files. Re-checking out the clone does not change the live copies: a file that is CRLF in `~/.claude` only because an old clone wrote it that way goes into the next sync's PR as a line-ending-only change, since capture runs first. Before that sync, convert such live files back to LF by hand, or drop the line-ending change from the PR (see `docs/python-port.md`, "Line endings").

## Add an MCP server

Keep the tool surface small, because every tool definition costs tokens each session. Pin the 2 or 3 tools used every session and make the rest discoverable through a search tool, as cognee's MCP does. Default the server to off and enable it on request (see the on-request notes in `memory/`).

## MCP servers (opt-in sync)

`claude-sync.sh doctor` reads `~/.claude.json` (next to `~/.claude`) and lists each MCP server: its name, scope (`user`, or the project folder's name), transport (the `type` field: `stdio` when unset, `http`, `sse`, `ws` or `sdk`, else `unknown`) and its bucket in `integrations.json` (`unclassified` if none; "listed for other projects" if the entry names other projects). Project matching is the same as `scripts/list_disabled.py`: the exact path first, else the same folder name. An entry with a `machines` list that does not include this host (or its profile), matched as in `scripts/list_disabled.py`, is per-machine and shows as not syncing.

- It warns `WARNING: MCP server <name> (<scope>): literal credential in <env KEY | header KEY | arg #N | url | command>`. `arg #N` counts from 1. It names the place only, never the value.
- Allowed: an empty value, or only `${VAR}` / `${VAR:-default}` references (`Bearer ${VAR}` too). Flagged: a literal under a secret-like name (token, key, secret, password, auth, bearer, credential, cookie), a value shaped like a known token, a long random-looking string, `--token value` style args, and a url with a password or a secret-named query parameter.
- It warns if `~/.claude.json` can be read by group or others (not on Windows); `chmod 600 ~/.claude.json` fixes it.
- It ends with one summary line. Warnings are not issues and never change the exit code. If the file is missing or not valid JSON it prints one "MCP check skipped" line.
- `doctor` writes nothing. Literal credentials stay in `~/.claude.json` on this machine; to move one out, put it in an environment variable and use `${VAR}`.

**Claude Desktop profiles.** Desktop keeps its servers in `claude_desktop_config.json`, one per profile, not in `~/.claude.json`. `claude_sync/desktopmcp.py` handles them on the same `MCP_SYNC` switch (full tier). Profiles: the default data dirs under the home next to `~/.claude`, and, only for the real home, the `DESKTOP_PROFILES=` entries in `machines/<hostname>.conf` (`;` separated, a data dir or the file) and the `--user-data-dir` of running `claude.exe` processes (Windows, found through `Get-CimInstance`; a failure just finds none). A profile whose Desktop was never started has no file and is left alone.

- Repo leg: capture and apply use the `mcpsync` code with `mcp/desktop-servers.json`, so the same skips apply (literal credential, registry bucket, `machines` list, non-bare command).
- Local leg, after apply: any server another profile on this machine has and this one lacks is added, except those the registry excludes or lists for other machines. A literal credential does not stop it, since nothing leaves the machine. Names already present are never replaced or deleted, so a changed server is not pushed to a profile that has its own copy: edit it in each profile.
- Desktop rewrites its file while running: the write is atomic and retried if the file changed underneath; restart Desktop to see a new server.
- `doctor` prints "MCP servers in Claude Desktop profiles" with the repo status and `WARNING: Desktop MCP server ...: literal credential in ...` (place only, never the value).
- Not covered: previews (`--dry-run`, `status`, `diff`) never touch Desktop files; they work on a throwaway home that has none.

**Turning sync off.** Sync is on by default. Add `MCP_SYNC=off` to `machines/<hostname>.conf` to opt a machine out (remove the line to turn it back on). Full tier only: with `TIER=basic`, or with `MCP_SYNC=off`, sync never opens `~/.claude.json`. Run `doctor` on a new machine to see what would sync before its first `sync`.

- Capture reads only the top-level `mcpServers` of `~/.claude.json` (never `projects.*` or any other key) and merges the servers that pass the checks below into `mcp/servers.json` in the repo (live wins a name clash; nothing is removed from the repo file). The file is private: `mcp/` is in `PRIVATE_TOP_LEVEL`, so the public mirror refuses it.
- Apply merges the repo's servers into the live `mcpServers`. Every live server stays: refused ones, per-machine ones and ones the repo lacks. If a live entry of the same name would itself be refused (a literal token, a Windows path), it is kept as it is. Only `mcpServers` changes; every other key keeps its value and order.
- Skipped, with one line `mcp: skipped <server>: <reason>` (the place of a credential such as `env KEY` or `arg #2`, never its value; sync does not fail): a literal credential in env, headers, args, url or command; a registry entry in `off_until_asked` or `uninstalled` (matched by name, whatever its `projects`, because `integration.py` cannot switch user-scope servers); a registry entry whose `machines` list lacks this host or profile; a `command` that is not a bare program name (a path, a `~` form, `.cmd`, `.exe`, `.bat`, `.ps1`, `.com`; they are flagged, never rewritten, on every OS).
- The write goes through `claude_sync/safejson.py`: it re-checks size and mtime just before the swap (Claude Code rewrites this file; the step retries three times, then skips with one line), backs the file up to `~/.claude/.claude-sync-mcp-backups/` (newest 10 kept), keeps mode 0600, and does nothing when the merge equals the live file.
- Deletes do not propagate (there is no base snapshot to tell a removed server from a new one). To remove a server everywhere, remove it from `~/.claude.json` on each machine and from `mcp/servers.json` in the repo.
- A moved clone together with a local edit to `mcpServers` makes capture refuse, like any other local edit; run `pull` after saving your edit elsewhere.

## Secrets for sessions (SOPS + age)

Use this for env vars with secrets that a project needs (an API token, a database password). The secrets sit in one encrypted file that is safe to commit to a private repo. Each machine holds an age private key that opens it. Nothing here runs a server.

SOPS encrypts the values and leaves the variable names readable, so a diff still shows which secret changed.

Install `sops` and `age` (a release binary or the package manager), then on each machine:

```sh
mkdir -p ~/.config/sops/age
age-keygen -o ~/.config/sops/age/keys.txt   # prints the public key (age1...)
chmod 600 ~/.config/sops/age/keys.txt
```

Back up `keys.txt` in your password manager now (Bitwarden or Vaultwarden: attach the file to a secure note, then check that you can download it again, because a self-hosted proxy can block attachment downloads). Without it the encrypted file cannot be opened, and a lost key is the main way to lose the secrets. Make a second "recovery" key the same way, and list both public keys as recipients so either opens the file.

In the project, add `.sops.yaml`:

```yaml
creation_rules:
  - path_regex: \.sops\.env$
    age: >-
      age1machinekeyxxxxxxxx,
      age1recoverykeyxxxxxxx
```

Move an existing `.env` in (do this in your own terminal, not in a Claude session; the encrypted file plus the backed-up key is your backup, so do not keep a plaintext copy):

```sh
sops encrypt --filename-override secrets.sops.env --input-type dotenv --output-type dotenv .env > secrets.sops.env
sops exec-env secrets.sops.env 'env | grep -c "^NAME="'   # check one variable arrives
shred -u .env   # Linux; on macOS use rm -P .env. Then remove the plaintext copy everywhere
```

Use it:

```sh
sops exec-env secrets.sops.env './run-the-thing'   # secrets in that process only
sops edit secrets.sops.env                          # add or change a secret
```

Rules: commit only `*.sops.env`, only to a private repo; never commit `keys.txt`; add `.env` to `.gitignore`; rotate any secret that sat in plaintext or showed up in a transcript or commit. To add a machine, generate its key, add the public key to `.sops.yaml`, and run `sops updatekeys secrets.sops.env`. To retire a key, remove it and run `updatekeys`, then rotate the secrets, because the old key can still open old commits.

These steps are for Linux and macOS. The Windows (PowerShell) steps are below.

On Windows, install the tools with Chocolatey (`choco install sops age.portable -y`), then:

```powershell
New-Item -ItemType Directory -Force "$env:APPDATA\sops\age"
age-keygen -o "$env:APPDATA\sops\age\keys.txt"
icacls "$env:APPDATA\sops\age\keys.txt" /inheritance:r /grant:r "${env:USERNAME}:(R,W)"
[Environment]::SetEnvironmentVariable("SOPS_AGE_KEY_FILE", "$env:APPDATA\sops\age\keys.txt", "User")
```

Open a new terminal so the variable applies, then encrypt. Read the public key from the key file into a variable instead of pasting it, and let `sops` write the output file itself (redirecting with `Set-Content` can change the encoding):

```powershell
$pub = age-keygen -y "$env:APPDATA\sops\age\keys.txt"
sops encrypt --age $pub --input-type dotenv --output-type dotenv --output secrets.sops.env .env
sops exec-env secrets.sops.env "set NAME"
Remove-Item .env -Force
```

Two Windows quirks: do not write `cmd /c` inside the quoted command, because `sops` already runs it through `cmd` and a stray quote breaks the variable name; and a new `age-keygen` key is a post-quantum key with a very long public key, so every machine that uses the file needs a recent `age` and `sops`. Prefer one key per machine (add each machine's public key with `sops updatekeys`) over copying a private key between machines.

## Secret scan at capture

Capture scans what it is about to commit, so a token pasted into a chat and saved to memory does not land in git history. It is a net, not a guarantee: see `docs/risks.md`, row 51, for what it misses and what it can flag by mistake.

**What is scanned.** Only the files capture added or changed in this run (never deletions, never unchanged files), under `dot-claude/`, `dot-agents/`, `memory/`, `machines/<profile>/` and `mcp/servers.json`. Each line is checked (very long lines in overlapping windows of 10,000 characters) for GitHub, `sk-` style, AWS, Slack and JWT token shapes, private key blocks, `Authorization: Bearer ...`, and long mixed letter-and-digit values under a `password`, `secret`, `token`, `apikey` or `api_key` style name (or one ending in `accesstoken`, `authtoken`, `authkey`, `secretkey`, `signingkey` or `clientsecret`, joined or split). Binary files get the size check only. Links are never followed.

**Size cap.** A file over `CLAUDE_SYNC_WARN_FILE_MB` (default 1) gets a warning and is still captured. A file over `CLAUDE_SYNC_MAX_FILE_MB` (default 10) is held back like a secret hit. Both take a number of MiB; a bad value falls back to the default with a warning.

**What a refusal looks like.** On stderr, with the file, line and rule, never the value:

```text
claude-sync: held back 1 file(s) from capture (secret scan hit or over the size limit); they were not committed. Everything else was committed on sync/<hostname>.
  memory/note.md:3: github-token
  To fix: review each file above in the live config and remove the secret (or shrink it), or for a false positive add path:LINE:RULE to machines/<hostname>.secretscan-allow; then run 'claude-sync.sh sync' again. ...
```

**What happens on a refusal.**

- The held-back file stays live-only: it is never hashed into the clone's `.git`, and the clone keeps the version from the last commit (or none, for a new file).
- `sync` commits the clean files locally on `sync/<hostname>`, then stops with exit 1. It does **not** push, integrate or apply. Until the file is fixed or allow-listed, this machine neither shares its changes nor receives the other machines' changes.
- `push` and `bootstrap` still push the clean part and update the PR, then exit 1.
- `override add|remove`, `profile use|copy`, `tier` and `machine` capture first, so a refusal stops them before their own change; the refusal ends with a line saying the requested change was NOT made.
- An explicit `pull` still overwrites or deletes a held-back live file with the clone's version, keeping a backup in `~/.claude/.claude-sync-backups/`.
- If a run stops after capture copied the live files into the clone (Ctrl-C, a git error), it puts them back before it exits. `pull`, `push` and `bootstrap` also scan any uncommitted file under the scanned folders before their own 'clone edits' commit; a hit is held back the same way and nothing is committed, so the next `sync` refuses as usual.
- The session hooks always exit 0 (each ends in `; true`), so a refusal never breaks a session. It shows as "claude-config sync failed - see claude-config-sync.log", and in the log with `exit=1`.
- `claude-sync.sh doctor` lists the same hits as `WARNING: secret scan: ...` lines without changing its exit code. It checks the live files that are new or differ from the clone, reads only, and prints file, line and rule only. With a settings override, `doctor` scans the whole live `settings.json` (override values included), while capture scans only the shared part it commits, so `doctor` can warn about an override value that `sync` never holds back.

**How to fix.**

1. Open the named file in the live config (`~/.claude/...`, `~/.agents/skills/...`, or the memory folder for `memory/...`) and go to the line.
2. A real secret: remove it (for memory, rewrite the note without the value). Rotate the secret if it was ever committed or pushed before.
3. A false positive: add an entry to `machines/<hostname>.secretscan-allow` in the clone (`~/claude-config`). Do not commit it by hand: the next `sync` reads it, captures the file and commits the allow list with the rest, so it reaches the other machines through this machine's PR. One entry per line, `#` starts a comment:

   ```text
   # path:RULE allows that rule anywhere in the file
   dot-claude/rules/pem-notes.md:private-key-block
   # path:LINE:RULE allows it on one line only
   memory/note.md:3:password-assignment
   ```

   Paths are the repo paths shown in the report, `/`-separated. Rules are `github-token`, `openai-style-key`, `aws-access-key`, `private-key-block`, `bearer-header`, `slack-token`, `jwt` and `password-assignment`. A malformed line is ignored with a warning that names its line number only. A line entry stops matching if the file's lines move, so prefer `path:RULE` for a file you edit often. A `path:RULE` entry allows that rule on every line of the file, lines added later included, so a real secret of the same kind added to that file afterwards is not caught. The file is under `machines/`, so it is never published.
4. Run `claude-sync.sh sync` again.

## Claude confidence (trial)

The confidence rule (a file in `dot-claude/rules/`) makes Claude end a handover with `Confidence: high|medium|low. <evidence>. <open assumptions>`. Design and reasoning: `docs/superpowers/specs/2026-12-21-claude-confidence-design.md`. The rule syncs to every machine and is never published.

- **Handover points:** a done, fixed or working claim; a script, hook or config handed over to run; a decision you will act on. Reads, answers, tiny edits and chat are exempt.
- **Bands** are set by checks, not feeling. The caps (lowest wins): never run, an unchecked external claim, a skipped check or `verify` not run, or an unverified assumption caps at `medium`; a failed check left unfixed is `low`. The risky tier (data loss, security, hooks, sync capture and apply, concurrency, cross-platform, outward-facing actions) also needs an independent review (`code-reviewer`, `shell-reviewer`) with no open finding for `high`. A project adds risky paths in its own `CLAUDE.md`.
- **Below `high`:** list the gaps, resolve the cheapest first, re-score from new evidence, at most 2 rounds, then present the result with its band and ask the one question that unblocks it. No risky action below `high` unless you say go ahead.
- **`verify` skill:** its last step maps the checks that ran onto the caps and prints the `Confidence:` line.
- **Trial:** the first line of the rule reads "Trial until <date>". During the trial Claude states the score and does not rethink on it. Removing that line starts enforcement; there is no other switch. To change the threshold or the caps, edit the rule file only, and keep it at 250 words or fewer.
- **Measuring:** the baseline is tokens per task from the `usage-audit` skill, taken before the rule goes live. Taken 21 Dec 2026 (ccusage, this machine, 2 to 21 Dec, 20 active days): about $47 per active day at list price, $945 in total, 583 sessions with each subagent counted separately; ccusage has no per-task figure, so the trial compares cost per active day and the user judges tokens per task from the same skill. The calibration table (band by outcome) is built into the weekly review later (issue 277), and the keep, change or drop decision after four weeks is issue 278: keep it if compliance is at least 80% of handover points, `high` has a clearly lower rework rate than the other bands (at least 20 samples each), tokens per task rose by no more than 5%, and fewer scripts and hooks needed rework.

## Audit what a repo costs in tokens (repomix)

Use this when a repo's size matters, for example to find what an agent would read if it packed the repo. Nothing is installed: `npx` fetches a pinned version each time.

```bash
cd ~/some-repo
npx repomix@1.19.0 --token-count-tree --ignore '.git/**,private/**' -o "$(mktemp -d)/pack.xml"
```

- The tree lists tokens per file and folder (`o200k_base`, so an estimate, not a Claude count). Read the tree; the pack file is a by-product and can be deleted.
- Write the output to a scratch directory, never into the repo.
- Most of a repo is never loaded into a session. Only the global `CLAUDE.md`, the memory index and skill and agent descriptions are, so for session cost use the harness-context measurement in modem7/claude-config#86 and not this tree.
- The security check may flag test fixtures that hold fake tokens. Open the flagged files before trusting or ignoring them.

## Convert Office files and PDFs to Markdown (markitdown)

`markitdown` (MIT, Microsoft) converts docx, pptx, xlsx, EPUB, HTML, CSV, JSON and PDF to Markdown on this machine. Run it through `uvx` as a one-off, with no MCP server, so it costs no tokens per session:

```bash
uvx --from 'markitdown[pdf]' markitdown report.pdf > report.md
uvx --from 'markitdown[docx,pptx,xlsx]' markitdown deck.pptx > deck.md
```

- For a PDF alone, `pdftotext -layout` is as good. markitdown output is 15 to 18% smaller and keeps headings and ticked items, but it does not normalise ligatures (`oﬃcial`, `puriﬁcation`). Clean those up before searching or diffing, and do not feed its output to a diff of the source text.
- Prefer markitdown for Office formats, where it replaces a separate tool per format.
- Leave the Azure Document Intelligence, LLM caption and hosted transcription extras off. They send the file off the machine.

## List issues that are ready to work on

GitHub tracks "blocked by" links natively, so no label or convention is needed. In the issue sidebar, add the blocker under Relationships. Then list the open issues with no open blocker:

```bash
gh api 'repos/OWNER/REPO/issues?state=open&per_page=100' \
  --jq '.[] | select(.pull_request|not) | select(.issue_dependencies_summary.blocked_by==0) | "#\(.number)\t\(.title)"'
```

The API returns pull requests in the same list, so the filter drops them. `blocked_by` is the blocker count in the issue summary; check on a real blocked issue that it drops to 0 once the blocker closes. Past 100 open issues, add `--paginate`. This is the one idea taken from beads; the rest of beads was skipped (see modem7/claude-config#86).

## Check a smaller `.gitattributes` is safe

Before replacing a repo's `.gitattributes` with a shorter one, prove it changes nothing real:

```bash
python3 scripts/gitattributes_check.py ~/some-repo /path/to/new-gitattributes
```

It clones the repo to a temp directory, compares `git check-attr` (text, eol, diff, merge, binary) for every tracked file before and after, then runs `git add --renormalize .` in the clone. Your repo is not touched. Exit 0 means no real attribute change and no renormalize change; 1 means there is one (listed); 2 is a usage or git error. A `text` rule going from forced to `auto` is reported as a soft change and does not fail the check.

Carry each repo's own deliberate lines (for example `dot-claude/** -text`) into the new file, or the check fails. A repo that already has unnormalised files fails too, even if the swap is not the cause. Open the PR only on a pass, and never push to the default branch.

## List what is installed but switched off

Plugins, MCP servers, skills and agents that are not simply always on are recorded in `integrations.json` (repo root) in three buckets: **off until asked** (installed, disabled, enabled when you ask), **enabled per project**, and **uninstalled** (removed on purpose). Before anything is disabled, hidden or removed, Claude asks which bucket it belongs in and records it there. Entries whose note says they are switched in the app or claude.ai settings (such as connectors) cannot be toggled by `integration.py`, and `list_disabled.py` cannot confirm they are off. To see the state:

```bash
python3 ~/claude-config/scripts/list_disabled.py          # text, one section per bucket, with enable hints
python3 ~/claude-config/scripts/list_disabled.py --json   # same, as JSON
```

The report compares the registry with the live state and flags mismatches (for example an "off until asked" plugin that is enabled). Anything found disabled, hidden or installed-but-not-enabled that is not in the registry is listed as "Unclassified": decide its bucket and add it to `integrations.json`. It reads `~/.claude/settings.json`, `~/.claude/plugins/installed_plugins.json`, `~/.claude.json` (MCP server names, project paths and transport only; never commands, arguments, environment or URLs), `~/.claude/skills-disabled/`, `~/.claude/agents-disabled/` and the profile `.disabled` markers under `machines/`. It writes nothing. A disabled skill is moved to `~/.claude/skills-disabled/<name>`; move it back to enable it. `scripts/integration.py`, which switches one on or off, keeps `~/.claude.json` at mode 0600 and writes through the shared `claude_sync/safejson.py`.

## Agent work and the account that pays

A headless `claude -p` child bills the CLI's own login, not the account the desktop app is on, and the two can differ because accounts are switched in the app. So agent work runs as in-session subagents (the Agent tool, `general-purpose`, read-only instructions) and bills the session's account. The `security-scan` skill defaults to this: its in-session scan, and the Cloudflare security-audit skill's "In an agent session" route in `UNIT-REVIEW.md`. A headless run is opt-in for a machine whose CLI login is the intended account, and starts with `claude auth status` and a statement of the account to the user. Do not fix a limit hit by re-logging the CLI in: it only matches until the next switch. The worker cannot run agents either (it holds no model credentials).

## Send Linux-only work to a worker (linux-run)

For a machine with no Linux of its own (for example Windows with no WSL distro). Claude, its memory and settings stay on the machine; a disposable Linux worker only runs containers. The `linux-run` skill (`~/.agents/skills/linux-run/linux_run.py`) has five verbs, `begin`, `put`, `exec`, `get` and `end`, over ssh, plus `doctor` and `docker` (runs begin, put, the worker's `docker` verb, get and end in one call, or only the worker's verb and the optional get in a session you hold, with `--id ID`). It is generic: the worker is named only by `LINUX_RUN_HOST`.

The worker needs (the build of that VM is outside this repo):

- An ssh alias for the machine. Give the alias the worker's pinned host key and `StrictHostKeyChecking yes`; the script also passes `BatchMode=yes` and `StrictHostKeyChecking=yes`.
- The key bound to a forced command that accepts only `begin`, `put ID IMAGE`, `exec ID IMAGE [SECONDS]`, `docker ID [SECONDS]`, `get ID`, `end ID` and `status` (an id is 16 hex digits). `put` reads a tar stream on stdin; `exec` reads a shell script on stdin and runs it with `sh -s` in `docker run --rm`, killing it after SECONDS (default 600, at most 7200) with exit 124. `status` takes no arguments, changes nothing and prints `key=value` lines: `version`, `firstboot` (`done`, `incomplete`, `running` or `failed`), `docker` (`ok` or `down`), `disk_free_mb` and `work_dirs`.
- Rootless Docker, no Claude install and no secrets.
- A first boot that takes about 2 minutes on a fresh clone and is not re-run if interrupted, so do not reboot a new clone until `status` says `firstboot=done` (`running` while it works, `failed` if it stopped; the template shows a notice at the console and ssh login meanwhile).
- `ssh -tt HOST begin` is not refused. The `restrict` key makes sshd refuse the pty ("PTY allocation request failed"), so the forced command never sees a terminal and `begin` still creates a work directory nobody receives the id of. The client never uses `-t` (`RequestTTY=no`), so this only affects a hand-typed command; the id is not reliably shown, so `status` `work_dirs` just counts one more; the worker owner can clear it, or the worker's reaper removes it after some hours.
- No egress filtering is assumed: containers can reach the internet and the LAN (for example a CrowdSec LAPI). Whether to contain them is a Proxmox or UniFi firewall decision on the worker VM, outside this repo. `doctor` ignores an `egress` line in `status` (a worker built with the old nftables rules may still send `egress=ok` or `down`; it is never a failure on the client).

Limits, by design: the worker holds no secrets or model credentials and accepts only five verbs, `docker` and the read-only `status`, so it cannot run `claude -p` or any agent: those run on the machine, read-only on the target. A job runs in a container with no Docker socket, so a job cannot reach a Docker daemon; the worker runs jobs in containers, it does not offer Docker to them. For a build or smoke test the worker has a `docker` verb: `linux_run.py docker --src . -- build .` sends the project and runs `docker build` against the worker's own rootless Docker, in the session's workdir, then ends the session. To run an image you built, keep one session: `begin`, `put`, then `docker --id ID -- build -t app .` and `docker --id ID -- run --rm app`, then `end`. The verb reads the arguments NUL-separated from stdin, accepts only `build`, `run`, `images`, `ps` and `logs`, refuses options that give a container the worker, and for `build` any absolute or `..` path, `--secret`, `--ssh`, `--build-context`, `--allow` and `-o`/`--output` (`--privileged`, `-v`, `--volume`, `--mount`, `--device`, `--cap-add`, `--security-opt`, `--pid`, `--ipc`, `--uts`, `--userns`, `-H`, `--context`, `--network host`), labels what it creates with `claude-session=ID`, kills it after SECONDS (default 600, at most 7200, exit 124), and `end` removes everything with that label, images included. The client checks the same list first. The verb is in the worker build (`claude-worker-shell`), outside this repo, and a worker with it reports `version=5` or later in `status`. Never expose the Docker socket or `DOCKER_HOST=ssh://` on the worker: that breaks the forced-command isolation. A machine with no Docker of its own sends its Docker work here and stops if the worker is unreachable.

If `LINUX_RUN_HOST` is not set although the machine's override sets it, the override is not being merged: `doctor` reports a host override (`machines/<hostname>.settings.json`) that a `PROFILE=` line makes unused. Put the keys in `machines/<profile>.settings.json` or drop `PROFILE=`.

To switch it on for one machine, set the alias in that machine's settings override, so only that machine uses it:

```
claude-sync.sh override add '.env.LINUX_RUN_HOST'
```

Set `"env": {"LINUX_RUN_HOST": "<alias>"}` in the live `~/.claude/settings.json` first (`LINUX_RUN_IMAGE` is optional but you want it: the default `ubuntu:24.04` has almost no tools, and jobs run with no capabilities, so nothing can be installed with apt at job time. Build or pick a job image that has your toolchain and point `LINUX_RUN_IMAGE` at it; it must be public, because the worker holds no registry credentials. Also optional: `LINUX_RUN_TIMEOUT`, and `LINUX_RUN_BACKEND`, which has only `static-vm`), then run the `override` command. Bash is already allowed by `dot-claude/settings.json`, so no extra permission rule is needed. A new session reads the setting.

Check the setup and the worker with `doctor`:

```
py -3 ~/.agents/skills/linux-run/linux_run.py doctor
```

It checks, in order, that `LINUX_RUN_HOST` is set, that the ssh alias resolves (`ssh -G`), that the host key is pinned in `known_hosts` (a Git Bash `/c/Users/...` path from `ssh -G` is read as `C:/Users/...` on Windows), that the worker answers and accepts the key (`BatchMode`), and that `status` reports `firstboot=done`, `docker=ok` and at least 2048 MB free (less is a warning). It prints one `ok`, `warn` or `FAIL` row per check, stops at the first failure and exits 1 on a `FAIL`. Against a worker with no `status` verb it falls back to a throwaway session (`begin`, `exec` of an echo, `end`) and warns that the worker is old. `doctor --line` is the quiet form: nothing and exit 0 when healthy, otherwise one line, within 5 s; with `--json` that line is a SessionStart hook object.

A SessionStart hook in `dot-claude/settings.json` runs `doctor --line --json` only when `LINUX_RUN_HOST` is set, with an inner `timeout 5` (the hook's own timeout is 8 s), and always exits 0, so a down worker shows one line and never blocks a session. It is separate from the `status --line` hook, which reads only local state.

To rebuild a worker after a template change, rebuild the template and clone it again; `doctor` shows what is still wrong (a first boot that is running, incomplete or failed, Docker down).

Test without a worker: `python -m pytest tests/py/test_linux_run.py`. It uses a fake ssh (`tests/py/fake_worker_ssh.py`) and runs on Windows. The fake cannot show isolation; only a real worker run does.

## Checks for each machine

The hooks call `~/claude-config/claude-sync.sh`, a shim that runs the Python. On every machine, check:

- [ ] On every machine, check `python3 --version` is 3.12 or newer, in the shell the hooks run in (on Windows, Git Bash), not only in your own. `command -v python3` is not enough: the Windows Store stub is found on `PATH` but exits 9009 without running anything. Debian 12 ships 3.11, Ubuntu 22.04 3.10 and stock macOS 3.9; on those, every hook sync fails until a newer Python is installed.
- [ ] On every machine, check the hostname (or `CLAUDE_SYNC_HOSTNAME`, if set) uses only letters, digits, `.`, `_` and `-`, and is not `_shared` (reserved). The Python checks it on every command, so otherwise every hook sync fails with `Not a valid hostname`.
- [ ] Run `claude-sync.sh doctor` once. A hook committed from Windows shows as "tracked without the exec bit"; fix each as the hint says (see "A sync seems stuck") and merge that PR first.
- [ ] Check the Windows CI job is green, and walk the Windows checklist in `docs/python-port.md`, then run `docs/windows-manual-test.md`.
- [ ] On Windows, after the first Python sync, delete once any real folders under `~/.claude/skills` that Git Bash's `ln -sfn` left as copies of `~/.agents/skills/<name>`. The Python only replaces links and junctions there, never a real folder, so those copies would stay stale.
- [ ] Know that on Windows the hook timeout kills Python outright, with no handler run. Recover as after a power loss: run `claude-sync.sh doctor`, and remove a stale git `.lock` file as in "A sync seems stuck".

## The `claude-sync` command is not found

The installer puts `claude-sync`, `claude-integration` and `claude-list-disabled` in `~/.local/bin` (on Linux and macOS also `claude-sync.sh`). A machine installed before that gets them by re-running the installer from its clone (`install.sh`, or `install.cmd` on Windows).

- Still not found: check `~/.local/bin` is on `PATH`, then open a new terminal.
- "was not written by this installer, so it was left alone": a file of that name already exists. Remove or rename it, then re-run the installer.
- Moved the clone: re-run the installer so the commands point at the new folder.
