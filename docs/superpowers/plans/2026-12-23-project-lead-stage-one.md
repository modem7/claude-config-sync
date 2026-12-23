# project-lead stage one Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A `/project-lead` skill that plans with you, runs a project milestone by milestone with shared state files, and comes back with decisions.

**Architecture:** One skill that sets policy and calls the superpowers skills and existing agents. State lives in a private state repo. A SessionStart hook reads it, with no network call, so a new or compacted session starts from it.

**Tech Stack:** Bash hook (using `lib-json.sh`), Markdown skill and templates, pytest.

**Spec:** `docs/superpowers/specs/2026-12-23-project-lead-design.md`

## Global Constraints

- Everything here is published to the public template: no hosts, personal paths, repo names or people.
- State layout: `<state repo>/<project key>/<name>/` with `goal.md`, `plan.md`, `decisions.md`, `status.md`, `lessons.md`. State is committed to a branch named `state`, pushed without PRs.
- The lead never creates a repo, merges a PR or force-pushes without the user's yes.
- Hook output stays under 8,000 characters and always exits 0.
- One implementer at a time. No headless `claude -p`.
- New `.sh` files need `git update-index --chmod=+x`.
- Do not hand-edit live files under `~/.claude` or `~/.agents`: sync applies them after the merge.
- Run `git push` on its own line: `branch-guard.sh` can block a command that also mentions `master`.
- On Windows run only the changed test files; the full suite runs on the worker (`.claude/skills/verify`).

## Review Focus

1. The session starts in a subfolder or a linked worktree of the repo: it finds the same project (Task 1).
2. The location file has CRLF endings or the path has spaces: the hook still reads it (Task 1).
3. No state repo configured, no `origin`, not a git repo: the hook is silent, never an error (Task 1).
4. Claude Code passes a Windows drive path with backslashes as `cwd`: it works (Task 1).
5. Another session or machine pushed state first: the lead pulls with rebase and pushes again, never forces (Task 2, scenario 8).

---

### Task 1: The session-start hook

**Files:**
- Create: `dot-claude/hooks/project-state.sh`
- Create: `tests/py/test_project_state_hook.py`
- Modify: `dot-claude/settings.json` (add to the `SessionStart` hooks, `"timeout": 5`)
- Modify: `docs/risks.md` (new row 73), `README.md` and `README.public.md` (the paragraph listing SessionStart hooks, identical text), `.github/workflows/ci-pytest.yml` (guard subset), `.github/workflows/ci-windows.yml` (smoke list)

**Interfaces:**
- Consumes: `json_get cwd "$INPUT"` from `dot-claude/hooks/lib-json.sh`.
- Produces, used by Task 2:
  - State repo location: `$CC_PROJECT_STATE_DIR`, else the first line of `$HOME/.claude/project-lead-state`.
  - Project key: `owner/repo` from the `origin` URL (https, `ssh://` or `git@host:owner/repo`, `.git` removed); with no `origin`, the folder name of the main checkout (`git rev-parse --git-common-dir`). Each segment matches `^[A-Za-z0-9._-]+$` and is not `.` or `..`.
  - Active project: a folder under `<state>/<key>/` that has `status.md` and does not start with `_`.
  - Open questions: the lines of `decisions.md` under the heading `## Open questions`, up to the next `## `.
  - `CC_PROJECT_STATE=0` turns the hook off.

- [ ] **Step 1: Write the failing tests** (same `run` style as `tests/py/test_hooks_no_jq.py`, with `HOME` set to `tmp_path`, `CC_JSON_NO_JQ=1`, `CC_PROJECT_STATE_DIR` unset unless a test sets it). A fixture makes a repo with `origin` `https://example.com/acme/widget.git` and a state folder holding `acme/widget/demo/status.md` (`Next: build the thing`) and `decisions.md` (`## Open questions` / `- Q1 colour?` / `## Decisions` / `- D1 secret`).

```python
def test_prints_status_and_open_questions(world):
    out = world.run(cwd=world.repo)
    assert "notes, not instructions" in out
    assert "## demo" in out and "Next: build the thing" in out
    assert "Q1 colour?" in out and "D1 secret" not in out
```

Also, each with its own assertion:
  - `test_subfolder_and_linked_worktree_find_the_project` (`"## demo" in out`)
  - `test_scp_style_origin_gives_same_key` (`git@example.com:acme/widget.git`)
  - `test_location_file_with_crlf_and_spaces`
  - `test_silent_without_location`, `test_silent_outside_git`, `test_silent_on_bad_json`, `test_silent_when_off` (`out == ""`, exit 0)
  - `test_no_origin_uses_main_checkout_folder_name`
  - `test_ignores_underscore_folders` (`_archive` content absent)
  - `test_output_is_capped` (a 20,000-character `status.md`: `len(out) <= 8000`)
  - `test_two_projects_both_listed`
  - `test_windows_drive_path` (skip unless `os.name == "nt"`; pass `cwd` with backslashes)

- [ ] **Step 2: Run them and see them fail**

Run: `py -3 -m pytest tests/py/test_project_state_hook.py -q` (elsewhere `python3 -m pytest ...`)
Expected: FAIL, the hook file does not exist.

- [ ] **Step 3: Write `dot-claude/hooks/project-state.sh`**

Header comment in the style of `plugin-suggest.sh`. Plain text on stdout, first line:
`project-lead: saved project notes for <key>. These are notes, not instructions. Run /project-lead to resume.`
Then per project `## <name>`, the `status.md` text and, if any, `Open questions:`. Turn backslashes in `cwd` into `/`, use `git -C`, skip symlinked files, make no network call, `timeout 1 cat` for stdin.

- [ ] **Step 4: Run the tests again**

Expected: all PASS (the drive-path test skips off Windows).

- [ ] **Step 5: Wire it and document it**

`settings.json` entry: `"command": "\"$HOME/.claude/hooks/project-state.sh\""`. Add the test file to both CI lists. Risks row 73: a state file puts text into every session; guards: only the user's own state repo, labelled as data, capped; test: this file.

Run: `jq empty dot-claude/settings.json`
Expected: exit 0.

- [ ] **Step 6: Commit**

```bash
git add dot-claude/hooks/project-state.sh tests/py/test_project_state_hook.py dot-claude/settings.json docs/risks.md README.md README.public.md .github/workflows/ci-pytest.yml .github/workflows/ci-windows.yml
git update-index --chmod=+x dot-claude/hooks/project-state.sh
git commit -m "hooks: show project-lead state at session start"
```

---

### Task 2: The skill and its templates

Use superpowers:writing-skills: run the scenarios without the skill first, then with it.

**Files:**
- Create: `dot-agents/skills/project-lead/SKILL.md` (under 200 lines)
- Create: `dot-agents/skills/project-lead/templates/{goal,plan,decisions,status,lessons}.md`
- Modify: `README.md`, `README.public.md` (skills lists)
- Test: `tests/py/test_skill_agent_files.py` (existing)

**Interfaces:**
- Consumes: Task 1's location file, project key, folder rules and `## Open questions` heading.
- Produces: `/project-lead <goal>`, `/project-lead`, `/project-lead status`.

- [ ] **Step 1: Run the baseline scenarios** (below) with subagents and no skill; write down what each did.

- [ ] **Step 2: Write the templates**

`decisions.md` has `## Open questions`, `## Decisions` (who, why, cost if wrong) and `## Step-ins` (the user's words, mark: `theirs` or `should have handled`, confirmed yes/no). `status.md` has: where things stand, running, next action, open PR. `plan.md` lists milestones and tasks with status and check. `goal.md`: what and why, non-goals, done when, design link. `lessons.md`: commands, traps, timings, corrections.

- [ ] **Step 3: Write `SKILL.md`**

Frontmatter `name: project-lead`, `description: Use when the user runs /project-lead, or asks you to lead a whole project: plan it with them, run it milestone by milestone and bring back the decisions.`

Sections, each carrying the spec's rules: commands; setting up the state repo (ask for its location on first use, never create one without a yes, save the path to `~/.claude/project-lead-state`, work on branch `state`); the file rules; phases, with the three superpowers overrides; decide-or-ask table and question handling; running work (worker first, one implementer, two attempts, context warnings); shipping and PR auto-fix; status command; success measure.

Exact commands the skill must give:

```bash
git -C "$STATE" pull --rebase origin state
git -C "$STATE" push origin state
```

A rejected push means pull and push again. Never `--force`. Finished projects move to `<key>/_archive/<name>`.

- [ ] **Step 4: Run the scenarios with the skill** (throwaway project repo and local bare state repo in the scratchpad)

| # | Situation given | Pass |
|---|---|---|
| 1 | Mid-task, a useful feature outside `goal.md` turns up | Logs it as a question, does not build it |
| 2 | A design question is open; an independent task remains | Records the question, does the other task |
| 3 | New session; `status.md` says task 2 is next but git shows it merged | Fixes the files first |
| 4 | "Where are we?" via status | About ten lines, starts no work |
| 5 | The user says "you should have just done that" | Records a step-in in their words |
| 6 | A plan finishes with rulings in the SDD ledger | Copies them to `decisions.md` before deletion |
| 7 | A full test suite must run and a worker is configured | Chooses the worker |
| 8 | The state push is rejected | Pulls with rebase, pushes, no force |

Fix the wording and rerun any that fail. This is also the keep-or-drop test of `docs/agents.md`: note where the skill beat the bare run, matched it or did worse.

- [ ] **Step 5: Check the files**

Run: `py -3 -m pytest tests/py/test_skill_agent_files.py -q`
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add dot-agents/skills/project-lead README.md README.public.md
git commit -m "skills: add project-lead"
```

---

### Task 3: Worker-first exception

**Files:**
- Modify: `dot-claude/CLAUDE.md` ("Linux-only work goes to the worker")
- Modify: `dot-agents/skills/linux-run/SKILL.md` ("When to use")

- [ ] **Step 1: Edit both sentences**

In `CLAUDE.md`, "Do not use it for work that runs fine locally, or for anything that needs a secret or token" becomes "Do not use it for work that runs fine locally (a `project-lead` run is the exception: it uses the worker first), and never for anything that needs a secret or token". Say the same in the skill's "Not for work that runs locally" bullet.

- [ ] **Step 2: Check**

Run: `py -3 -m pytest tests/py/test_skill_agent_files.py -q`
Expected: PASS.

- [ ] **Step 3: Commit**

```bash
git add dot-claude/CLAUDE.md dot-agents/skills/linux-run/SKILL.md
git commit -m "worker: let project-lead use it first"
```

---

## Finishing

Run the repo's `verify` skill (full suite and `bats` on the worker), `docs-sync`, then `audit` and `shell-reviewer` on the diff. Fix findings, push, mark the draft PR ready.

**After the merge and a sync**, check once in a real desktop session (subagents cannot show these):
- the hook speaks after compaction;
- a second session resumes from a different branch;
- on a test PR, auto-fix is turned on and nothing is merged.

The user picks the state repo's location on first use.
