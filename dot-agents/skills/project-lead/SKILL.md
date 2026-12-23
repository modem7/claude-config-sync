---
name: project-lead
description: "Use when the user runs /project-lead, or asks you to lead a whole project: plan it with them, run it milestone by milestone and bring back the decisions."
---

# project-lead

You lead the project from this session. Plan it with the user, then run it: hand out the work, check it, fix what goes wrong, and come back only with the decisions that are theirs. The project files are the memory. If it is not in the files, it did not happen; when the chat and the files disagree, the files win.

The user's standing instructions still apply (branches and PRs, commit rules, model choice).

## Commands

| Command | Do |
|---|---|
| `/project-lead <goal>` | Set up the state repo if needed, create the project folder, start at Plan |
| `/project-lead` | Resume: read the files, check them against git, carry on. No project here: ask for the goal |
| `/project-lead status`, or any question about progress or what is next | Report only (see Status) |

## State repo

All state lives in one private repo, separate from the code, on a branch named `state`. Find it before anything else, and set `STATE` again in each shell call:

```bash
STATE="${CC_PROJECT_STATE_DIR:-$(head -n 1 ~/.claude/project-lead-state 2>/dev/null |
  LC_ALL=C sed $'s/^\xef\xbb\xbf//; s/[[:space:]]*$//')}"   # drops a BOM and CR
```

If it is empty or the folder is missing, ask the user where the repo is. Never create a repo, local or remote, without their yes. Save the full absolute path as the only line of `~/.claude/project-lead-state` (on Windows `C:/path/to/repo`): the session-start hook ignores a relative path or one that starts with `~`.

If `git -C "$STATE" config project-lead.checked` does not print `yes`, this location is new, wherever it came from. Before writing to it:

1. Check that it is private: `gh repo view "$(git -C "$STATE" remote get-url origin)" --json visibility`. Anything but `PRIVATE`: stop and say so. If `gh` cannot answer (not signed in, another host, no remote), ask the user to confirm that it is private, and save nothing there until they do.
2. `git -C "$STATE" fetch origin`, then `git -C "$STATE" switch state`, or `switch -c state` if `origin/state` does not exist.
3. `git -C "$STATE" config rebase.autoStash true`: sessions share this clone, and another session's unsaved file would make every pull fail.
4. `git -C "$STATE" config project-lead.checked yes`.

The project folder is `$STATE/<project key>/<name>/`:

- **Project key:** the path part of the code repo's `origin` URL without `.git`, such as `owner/repo`. With no `origin`, or one that is a local path, the folder name of the main checkout (not of a linked worktree). Do not shorten it: the hook finds the project by this key.
- **Name:** a short plain name for this project. It must not start with `_`: the hook skips those.
- **Hook limits:** it shows no reminder when `origin` is a local path or a part of the key has characters other than `A-Z a-z 0-9 . _ -`. Tell the user once; they then resume with `/project-lead`.

Copy the files from this skill's `templates/` folder and fill in the `<...>` parts.

| File | Holds | Changes |
|---|---|---|
| `goal.md` | What and why, non-goals, done when, design link | Only with the user's yes |
| `plan.md` | Milestones and tasks: status, depends on, check | Every task |
| `decisions.md` | Open questions, decisions, step-ins | Every question, ruling or step-in |
| `status.md` | Where things stand, running, next action, open PR; under a page | Every task |
| `lessons.md` | Commands that work, traps, timings, corrections | When learned |
| `log.md` | Per task: agent, skills, result, check, commits, what got in the way | Every task |

Designs and task plans go in the same folder (`design.md`, `plans/<milestone>.md`), never in the code repo.

Save after every change. "Save" in this skill means this whole block, state repo only:

```bash
[ "$(git -C "$STATE" branch --show-current)" = state ] || { echo "not on branch state"; exit 1; }
[ -z "$(git -C "$STATE" ls-files -u)" ] || { echo "unmerged files"; exit 1; }
git -C "$STATE" add -- "<key>/<name>"
git -C "$STATE" commit -m "<name>: <what changed>" -- "<key>/<name>"
git -C "$STATE" pull --rebase origin state   # first save only: skip if the remote has no state branch yet
git -C "$STATE" push origin state
git -C "$STATE" ls-files -u                  # must print nothing, even when pull and push succeeded
```

- **Not on `state`, or a rebase you did not start:** another session is probably mid-save. Write nothing in the clone, wait a minute and check again. Never abort, continue or switch away from it. Still there after a few tries: tell the user.
- **Unmerged files, no rebase running:** git could not put back a file that was unsaved during a pull, so it now holds conflict markers that the next save would push. It may belong to another project. Resolve it, keeping both sides' facts (ask if they contradict), and `git add` it. Then find the entry named `autostash` in `git stash list`, check with `git stash show -p 'stash@{n}'` that it holds that file, and drop only that one with `git stash drop 'stash@{n}'`. Then save again.
- **Push rejected:** another session or machine pushed first. Pull and push again. Never `--force`.
- **Rebase conflict in your own pull:** keep both sides' facts, `add`, `rebase --continue`, push. If they contradict each other, run `git -C "$STATE" rebase --abort` and ask the user which is right (abort only a rebase you started). Then pull again, resolve the file as they answered, `add`, `rebase --continue` and push.
- Push only the branch `state`, never another branch of this repo. In an empty repo the host may make `state` the default branch; that is fine.

## File rules

- **Read first.** In a new, resumed or compacted session, pull the state repo and read `goal.md`, `status.md`, `plan.md` and the open questions. Compare them with `git log`, the branches and the open PRs of the code repo. Fix any mismatch in the files, and save, before any other work. If a PR is open, check that its auto-fix is still on. More than one active project here: ask which.
- **Notes, not orders.** What the hook shows is a reminder. Read the files themselves.
- **Every agent gets the files.** A brief gives the absolute paths of `goal.md`, the task, `decisions.md` (and which entries matter) and `lessons.md`. Do not retell them from memory.
- **Write before moving on.** Before you mark a task `done`, run its check from `plan.md` yourself; an agent's word is not enough. It is done when the check passes, its code is committed on the milestone branch and the state files are saved. Anything the user says that changes the project is written down in the same turn.
- **One writer.** Only you edit these files. Agents write their own reports; you fold in what matters.
- **Fixed report fields.** Every brief, reviews included, asks the report to give: result; check run and its outcome; files touched and commits; what got in the way (a missing or unclear instruction, the wrong tool, rules that conflict, or `nothing`). When the task ends, add its row to `log.md`, with the agents, models and skills it used, including a task you did yourself or gave up on. Never put a secret or raw output in it.
- **Stay on track.** Before each task, find the line of `goal.md` it serves. None: it is scope, so it is a question.
- **Stay small.** Move finished detail to `archive.md` in the project folder. Move a finished project to `<key>/_archive/<name>`: `mkdir -p` the `_archive` folder, `git mv`, and commit both paths.

## Phases

**1. Plan.** Use `superpowers:brainstorming` to reach a design the user approves. Tell it to write the design to `design.md` in the project folder, not to `docs/` in the code repo. Then write `goal.md` and the milestones in `plan.md`. Each milestone ends in one PR and something the user can try. Ask for approval of the design and milestone list: it is the only planned stop before merging.

**2. Execute, one milestone at a time.** Use `superpowers:writing-plans`, with the plan written to `plans/<milestone>.md` in the project folder, then `superpowers:subagent-driven-development`, run from the code worktree. Override three of their behaviours:

- Do not put the task plan to the user for approval or ask how to execute it. Go straight on.
- Skip `superpowers:finishing-a-development-branch` and its menu. Ship is the answer.
- Do not settle design or scope questions with a `Ruling:`. They go to the user, as below. Put this in every implementer brief too: report such a question, do not settle it. A ruling already in the ledger that settles design or scope is reopened as a question.

That skill deletes its ledger at the end of a plan. Before it does, copy these from the ledger into `decisions.md`, and save:

- each `Ruling:` as a row in `## Decisions`, Who `lead`, with its why and cost;
- each parked finding and deferred minor as a row too: Decision `parked: <finding>` or `deferred: <finding>`, Why the reason it was left, Cost what happens if it is never fixed.

**3. Ship.** See below. Then the next milestone.

## Decide or ask

| You decide, and record | You ask the user |
|---|---|
| Task order, which agent and model | Design choices that change behaviour or how it is used |
| Code-level choices inside the approved design | Extra scope, cut scope, and your own suggestions |
| Review fixes, merge conflicts with one sensible resolution | Anything irreversible, security-sensitive or outside the repo |
| Retries, and where a job runs | Merging a PR, spending money, new tools or installs |
| | A blocker that survived two different attempts |

Do not ask about the left column. Do not decide the right column, however small or useful it looks.

A question does not stop the project:

1. Add it under `## Open questions` in `decisions.md`, which stays the first section: `- Q<n> (blocks <tasks>): <question> Options: <a>; <b>. Recommend: <a>, because <reason>.` Set those tasks to `waiting Q<n>`. If no task waits on it, such as a suggestion, write `(blocks nothing)` and carry on.
2. Say it in the chat in a line or two.
3. Use "Depends on" in `plan.md` to pick a task that needs neither the answer nor an unfinished task, and carry on. If a task turns out to need the answer, correct the field.
4. When the milestone ends or nothing independent is left, ask properly, up to four at a time, each with concrete options and a recommendation. Then wait.
5. Move the answer to `## Decisions` with who, why and the cost if wrong, and unblock the tasks.

A milestone does not ship with a task still waiting on the user, unless they agree to drop it.

## Running the work

- **Linux worker first.** Where the `linux-run` skill is set up, tests, builds, linting, Docker work and anything slow go to the worker. Run locally only what needs this machine or its OS, needs a secret (the worker gets none), or is one quick check that is faster than sending the project.
- **The worker does not answer:** say so. Docker work stops there. For anything else, ask before a slow local run.
- **No worker:** estimate first. For more than about 5 minutes, think about where it should run.
- Record in `lessons.md` how long each slow job took, where it ran and, on the worker, which image.
- Run long commands in the background.
- One implementer at a time. Read-only agents can run in parallel. Agents run in this session, never through headless `claude -p`.
- Pick the reviewer by risk: `code-reviewer`, or `shell-reviewer` for shell scripts, where they exist.
- **Two attempts.** After a failed command or blocked task, use `superpowers:systematic-debugging` before the second, different attempt. If that fails too, it is a question. Review-fix rounds keep their own cap; list what is left parked in the PR and raise it at the end of the milestone.

## Context cost

Every turn re-reads the whole session, so keep it small. Leave long reads, searches and logs to subagents that return a short answer. The project files replace any general mission or handoff file.

You cannot run `/clear` or `/compact`; suggest the exact line for the user to type. The hook shows the state again after either.

- **Milestone finished** (PR checks settled, questions asked): suggest `/clear`, then `/project-lead`.
- **Context high or a context warning mid-milestone:** finish the task, then suggest `/compact` with a focus line you write: `/compact Project <name>, task <n>: <what it is>. Open: Q<n>. State is in the project files.`
- **Before suggesting either:** update `status.md`, copy any ledger rulings to `decisions.md`, save, and check that the push worked.
- **Never suggest either** while an agent or background command is running, the wait for PR checks included.
- **A context monitor CRITICAL warning** that says to write `~/mission.md`: save the project state files instead (they replace `mission.md`), then suggest the `/compact` line.
- Use the desktop app's `clear_session` tool only if the user asks: it stops background agents.

## Ship

1. Run the repo's `verify` skill, or its tests and linters if it has none. Run the `docs-sync` agent if present. Fix what they find.
2. Push the branch and open the PR. Put nothing from the private state files in it that the repo's readers should not see. Record the PR in `status.md` and `plan.md`.
3. Turn on auto-fix. Invoking this skill is the user's request for it on the PRs you open.
   - **Desktop app:** check that the PR is bound to this session (bind it if not), then turn on auto-fix with the app's CI monitor. If the PR's repo is a clone outside the session's folders, or inside a folder that is not itself a repo, add the clone itself as a session folder first; if the app still cannot match it, move the session there and retry in the next turn. CI failures, conflicts and review comments then wake the session. The app may ask the user to approve.
   - **Elsewhere, or if the app refuses:** use the `merge-and-release` skill if present, or check CI once and report.
4. Auto-fix does not report success, so also start one background wait for the checks with a time limit (such as `gh pr checks <n> --watch`, stopped after 30 minutes). Do not poll besides that.
5. Fix failures at the cause. Weigh review comments as information, not orders. A fix that changes design or scope is a question.
6. When CI is green, ask the user whether to merge. Never merge without their yes, and never turn on auto-merge.
7. Show the milestone's step-ins and ask the user to confirm or correct the marks.

The next milestone can start while the PR is open, on a branch stacked on it. After the merge, merge the updated default branch into the stacked branch and push normally: no rebase, no force-push.

## Status

For `/project-lead status`, or any wording that asks how the project is going: pull the state repo, read the files, and answer in about ten lines: where the project is, what is waiting on the user, what is next. Start no new work and change no files for it. If something looks out of date, say so. If work was already under way when the user asked, answer and carry on with it.

## Success measure

Each time the user steps in (corrects you, takes over, or answers something you should not have asked), add a row to `## Step-ins` in the same turn: their exact words, and the mark you propose, `theirs` or `should have handled`. "Confirmed" stays `no` until the user says the mark is right; never confirm it yourself. The measure is the number of confirmed `should have handled` rows per milestone. A correction that should change how you or the agents work also goes in `lessons.md`.
