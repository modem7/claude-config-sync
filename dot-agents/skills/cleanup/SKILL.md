---
name: cleanup
description: Use when a Linux or Windows machine is low on disk space, or the user asks to free space, clean up caches, Docker, logs, old tool versions, stale clones, merged branches or worktrees, build artifacts, old downloads, claude.ai or CI artifacts, or wants a disk usage report.
---

# Cleanup

Free disk space and tidy a Linux or Windows machine. Nothing is removed until the user has approved it. (Removing what the current session itself created is covered by the global `CLAUDE.md` rule, not by this skill.) Needs Python 3.12 or later. macOS is not covered.

On Linux, the `disk-space-warn.sh` session-start hook points here when a disk is 80% full or more. That warning is not approval to remove anything.

```bash
python3 ~/.agents/skills/cleanup/cleanup_linux.py scan
```

Run it from a folder you will not remove: the script refuses the current working folder.

## Windows

Use `cleanup_windows.py` in place of `cleanup_linux.py`, with the same steps, commands and options (`py -3` if `python3` is not found). Quote the plan path when you pass it on.

```powershell
py -3 "$HOME\.agents\skills\cleanup\cleanup_windows.py" scan
```

- Differences from Linux: `temp` (old `%TEMP%` entries, 7 days, `--temp-days`), `recycle-bin`, and `wsl` (id only) are added; `scratch`, `packages` and `regrowth` do not exist; `system` is the Windows Update download cache and `DISM /StartComponentCleanup`.
- `pkg-cache` also covers NuGet, winget, Chocolatey and Playwright.
- `wsl` compacts the WSL and Docker Desktop virtual disks. It runs `wsl --shutdown`, which stops every distro and Docker Desktop, so say so before the user names it.
- Steps that need an elevated (administrator) shell are shown as `keep` with that reason when the shell is not elevated: the `system` category, `C:\Windows\Temp` and `wsl`. To run them, start PowerShell as administrator.
- Files in use are skipped and listed, not forced. Links and junctions are removed as links, never followed.
- The Windows script has been tested only against fakes on Linux; tell the user if something behaves unexpectedly.
- Keep list `%APPDATA%\claude-cleanup\keep`, removal log `%LOCALAPPDATA%\claude-cleanup\removals.jsonl`.
- There is no session-start disk warning on Windows.

## Steps

The commands, table and notes below describe Linux (`~`, `sudo`, `fstrim`); for Windows use the section above.

1. **Scan.** `scan` prints the disk usage report, then every candidate with an id, a mark, size, age and reason, and writes a plan file. It prints only 8 per category, while `--category` takes the rest too: list them all with `--limit N` or `--json` before asking. For usage only, run `report`. It fetches git repos (`--prune`) and calls `gh`; `--offline` skips both, but then fewer branches and no stale clones can be offered.
2. **Show the user** the free space, the biggest users (including ones no category covers) and the candidates by category with sizes. Marks:
   - **safe:** comes back by itself.
   - **ask:** costs a download or rebuild, or loses data.
   - **keep:** report only; it cannot be applied.
3. **Ask,** by category. For the item-by-item categories below, list each item and have the user name the ones to remove. Pass on any `!` warning: another session may be using that item, and `--category` skips it, so it has to be named with `--ids`.
4. **Dry run** what they chose, and show it:

```bash
python3 ~/.agents/skills/cleanup/cleanup_linux.py apply --plan PLAN --category pkg-cache --ids ID,ID
```

5. **Apply** the same command with `--yes`, only for what the user approved.
6. **Report** the space freed per category, free space before and after, and anything refused or failed. Do not retry a refusal by deleting the item yourself.

Never delete a candidate with `rm`, `docker`, `git` or `gh` directly: only `apply` re-checks it, honours the keep list and logs the removal.

## Categories

| Category | Select by | Covers |
|---|---|---|
| `pkg-cache` | category or id | Package and tool caches, `~/.cache` |
| `docker` | category or id | `docker system prune -af --volumes`, plus buildx cache |
| `old-versions` | category or id | Old CLI, VS Code server and toolchain versions |
| `system` | category or id | Journal, apt cache and lists, rotated logs |
| `git-worktrees`, `git-branches` | category or id | Merged, clean and pushed |
| `docker-containers`, `docker-builders`, `docker-volumes` | id only | Only what the user names (the `docker` prune also removes stopped containers and anonymous volumes) |
| `remote-branches` | id only | Merged branches, only in repos the `gh` login owns; bot branches are kept |
| `artifacts`, `scratch` | id only | Build output in idle projects, scratch folders |
| `downloads`, `archives`, `ai-logs` | id only | Old files |
| `stale-repos` | id only | Local clones that can be cloned again |
| `packages` | id only | `apt-get autoremove --purge`, disabled snap revisions |
| `ci` | id only | GitHub Actions artifacts and GHCR versions (`scan --ci`) |
| `regrowth` | id only | Journal and Docker build cache size caps (writes to `/etc`) |
| `rebase` | report only | Branches to consider rebasing |

## Things to tell the user

- The Docker prune deletes every stopped container, every image no container uses (however new), unused networks, build cache and anonymous volumes. Named volumes stay (the item is `keep` below Docker Engine 23, which would delete them, or when Docker cannot be fully listed). `apply` lists Docker again and refuses if anything is new or newly stopped since the scan: rescan. It cannot skip single objects, so one keep-list match on an image, container or volume marks the whole item `keep`.
- `/tmp` on tmpfs frees memory, not disk.
- Without `sudo`, system folders are undercounted and `system` items are skipped.
- A stale clone with ignored or secret-looking files (`.env`, local databases, recovery codes) is `keep`. If the user wants it gone, name the files first, then pass `--allow-ignored ID` to both `scan` and `apply`.
- A Docker build cache cap needs a Docker restart, which the script does not do.
- On a virtual machine, with `sudo` and after at least one removal, `apply` finishes with `fstrim`, so the host gets the space back.

## claude.ai artifacts

The script does not cover these. With the Artifact tool, list them with their age, and delete only those the user names, one confirmation each: deletion is permanent and breaks the link for everyone. If the tool is not in this session, say so and skip.

## Keep list and removal log

- `~/.config/claude-cleanup/keep` (per machine, never synced): things never to offer. One `kind:glob` per line, `#` for comments. Kinds: `path`, `repo`, `branch`, `image`, `container`, `volume`, `builder`, `package`, `id`. No kind means `path`. When the user says to keep something, offer to add it.
- `~/.local/state/claude-cleanup/removals.jsonl`: each removal, its size and how to get it back.

## Defaults

30 days untouched: build output, npx copies and CI artifacts (`--artifact-days`), downloads and scratch (`--download-days`), archives (`--archive-days`), AI logs (`--ai-log-days`). Local clones: 90 days (`--repo-days`). Tool versions: the one in use and the newest are kept.
