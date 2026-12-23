# project-lead: a skill that runs a project for you

Status: approved, 2026-12-23.

## Intent

You talk to one agent in a loose, conversational way to plan something (the first real use: rebuilding the pilot project). After you approve the plan, that agent runs it: it hands out the work, watches it, fixes what goes wrong, and comes back to you only with questions and decisions that are yours. You should not have to issue the commands, notice that a test run will take hours, or remember to keep PRs green.

## Goals

- One conversation for planning, then hands-off execution.
- Questions and decisions come to you, with options and a recommendation.
- Files are the shared memory of the project. The lead, every agent and you work from the same files, and they keep the project on track.
- Work that can run on the Linux worker runs there.
- Slow or wrong-place work is noticed before it starts.
- Every PR the lead opens is watched and fixed until it is merged or closed.
- It improves itself: each milestone ends with a retro that can create or fix skills, agents, hooks and rules.

## Non-goals and anti-goals

- Not a replacement for superpowers or your agents: the lead calls them.
- No agent teams, no dynamic workflows and no Claude Projects in the first version.
- No running while the PC is asleep or the session is closed.
- One new hook in the first version (session start, below), no more.
- Failure even if it "works": it stops to ask trivial things, or it makes a design or scope decision without you.

## Constraints

- Subagents cannot ask you questions, so the lead is a skill in the main session.
- The skill lives in `dot-agents/skills/`, which is published to the public template, so it stays generic: no hosts, paths or names. Machine-specific routing (the Linux worker, no Docker) comes from your `CLAUDE.md` and skills.
- Your standing rules apply unchanged: branches and PRs, no push to the default branch, no auto-merge, no AI attribution, agent work in-session.

## Approaches

1. **Thin lead skill (chosen).** One skill that sets policy and calls what you already have. Small to maintain. It follows its rules only as well as any instructions are followed.
2. **Claude Projects.** A built-in coordinator. Threads run in the cloud, do not pick up local setup by default, and use plan limits faster.
3. **Adopt a framework** (BMAD, compound-engineering, ccpm, beads). Broad, but overlaps superpowers and your agents.

## Stages

**Stage one**, built first: the shared files and session-start hook, planning and execution, what it decides and asks, PR auto-fix, worker-first, the status command and the success measure.

**Stage two**, after at least one real milestone has shown where stage one struggles: loop mode, the milestone budget, and retro and self-improvement. Its details may change with what the pilot shows.

## Design

Invoke with `/project-lead <goal>` to start, or `/project-lead` in a project that already has state, to resume.

### Status command

`/project-lead status` gives about ten lines from the files: where the project is, what is waiting on you, and what is next. It starts no work.

### Success measure

The lead records in `decisions.md` each time you step in, in your own words, marked as either yours to make or something it should have handled. You confirm or correct the marks at the end of the milestone, so it does not grade itself. The pilot is judged on the count of the second kind, per milestone.

### Milestone budget (stage two)

Each milestone has a limit on agent runs, proposed by the lead with the plan and changeable by you, so loops cannot run away. When the milestone reaches it, or plan usage is running high, the lead stops starting new work and tells you, with what is left. It does not carry on by itself.

### The core: files as shared memory

If it is not written in the project files, it did not happen. The chat is for talking; the files are the truth, and they win when the two disagree.

Project state lives in one private state repo, separate from the code, at `<state repo>/<project repo>/<name>/`. You set its location once; the lead asks on first use and never creates a repo without your yes. One place means every session, branch and worktree reads the same copy, stacked branches cannot conflict over it, and nothing about a public project (the pilot project is one) can leak through its repo. Design docs and task plans go there too, not into a public repo.

| File | Holds | Changes |
|---|---|---|
| `goal.md` | What you want and why, non-goals, what done looks like, design link | Only with your yes |
| `plan.md` | Milestones and tasks, each with its status and how it is checked | Every task |
| `decisions.md` | Open questions at the top, then each decision: who, why, what it costs if wrong | Every question or ruling |
| `status.md` | Where things stand, what is running, the next action; under a page | Every task |
| `lessons.md` | What agents need to know: commands that work, traps, timings, your corrections | When learned |
| `log.md` | Per task: agent, skills, result, check, commits, what got in the way (added 2026-12-23 at the user's request, as evidence for retros) | Every task |

Rules:

- **Read first.** A new or compacted session pulls the state repo, reads `goal.md`, `status.md` and the open questions, then checks them against `git log` and the open PRs. If the project repo has more than one active project, it asks which. A mismatch is fixed in the files before any other work.
- **Every agent gets the files.** A brief gives the absolute paths of the goal, its task, the relevant decisions and `lessons.md`. It does not retell them from the lead's memory.
- **Write before moving on.** A task is not done until its result is in the files, committed and pushed to the state repo. Anything you say that changes the project is written down in the same turn.
- **One writer.** Only the lead edits these files. Agents write their own report files, and the lead folds in what matters, so two agents never overwrite each other.
- **Stay on track.** Before each task the lead checks it against `goal.md`. Work that serves no line of it is scope, and is a question for you.
- **Stay small.** Finished detail moves to an archive file, so reading the state stays cheap.

The state repo holds the history and the backup. Its commits go to a branch named `state`, without pull requests: it holds notes, not code. That is the one push this design makes without a PR, and it never touches a default branch.

A small session-start hook backs the "read first" rule. When the current repo has a project in the state repo, it puts `status.md` and the open questions in front of the session, including after compaction. It reads only your state repo, so a cloned project cannot feed it text. It labels what it shows as notes, not instructions, stays under 8,000 characters, and handles Windows paths.

The project files replace `~/mission.md` for a project. On a context warning from the existing monitor, the lead saves the state, finishes the task and suggests `/compact`, or `/clear` then `/project-lead` at the end of a milestone (see "Context cost" below); nothing is lost, because nothing lives only in the chat.

The ledger of `subagent-driven-development` is scratch, and that skill deletes it at the end of a plan. Before it does, the lead copies every ruling and deferred finding into `decisions.md`.

### Phases

1. **Plan.** Casual discussion through `superpowers:brainstorming`, ending in a design you approve. The lead then writes a milestone list. Each milestone ends in one PR and something you can try. That approval is the only planned stop before merging.
2. **Execute, one milestone at a time.** `superpowers:writing-plans`, then `superpowers:subagent-driven-development`, which gives a fresh implementer and a review per task. The lead overrides three of their behaviours: the milestone plan is not put to you for approval, the finishing menu is skipped (the next phase is the answer), and design and scope questions are not decided by ruling but go to you (below). Reviews use `code-reviewer` or `shell-reviewer` as the risk calls for.
3. **Retro** (stage two). See below. It runs before shipping, so its notes are part of the PR.
4. **Ship.** Run the repo's `verify` skill, run `docs-sync`, open the PR, and turn on auto-fix (below). Then the next milestone.

### Loop mode (the Ralph Wiggum pattern, stage two)

For work with a check a machine can run (make the tests pass, clear the lint errors, migrate every file of one kind), the lead loops instead of planning each step: a fresh subagent gets the same brief, does the most important remaining item, and records it on disk; repeat until the check passes.

- The lead runs the check itself, on the worker where it can. An agent saying it is done does not end the loop.
- It stops at 5 passes, or when two passes in a row do not improve the result. Then it is a blocker and comes to you.
- Never for design or scope questions, security-sensitive work or anything without a check.

The pattern is borrowed, not the tools. The [external bash runner](https://github.com/fstandhartinger/ralph-wiggum) starts headless `claude -p` runs, skips permission prompts by default and pushes after every pass. Anthropic's `ralph-loop` plugin keeps one growing context.

### What it decides and what it asks

| Lead decides, and records | Lead asks you |
|---|---|
| Task order, which agent and model | Design choices that change behaviour or how you use it |
| Code-level choices inside the approved design | Extra scope, cut scope, and its own suggestions |
| Review fixes, merge conflicts with one sensible resolution | Anything irreversible, security-sensitive or outside the repo |
| Retries and where a job runs | Merging a PR; spending money; new tools or installs |
| | A blocker that survived two different attempts |

A question does not stop the whole project. The lead logs it, says it in the chat, and carries on with work that does not depend on it. When a milestone ends, or nothing independent is left, it asks properly, in batches of up to four, and waits. A milestone does not ship with a task still waiting on you unless you agree to drop that task from it. Each question has concrete options and a recommendation.

### PR auto-fix

Invoking the skill is your request for auto-fix on the PRs it opens.

- In the desktop app: confirm the PR is bound, turn on auto-fix with the app's CI monitor, and do not poll. CI failures, merge conflicts and review comments wake the session. The app may ask you to approve the switch.
- Elsewhere, or if the app refuses: use the `merge-and-release` skill if present, or check CI once and report.
- A fix that changes design or scope is a question for you, as above. Review comments are information to weigh, not orders.
- Auto-fix does not report success, so the lead also waits for the checks with one bounded background watch. Never auto-merge: when CI is green the lead asks you.
- The next milestone can start while a PR is open, on a branch stacked on it. After the merge the updated default branch is merged into it and pushed normally: no rebase and no force-push, which your branch guard blocks.

### Running the work well

- **Linux worker first.** Tests, builds, linting, Docker work and anything slow go to the worker through `linux-run` wherever it exists. Local runs are for things that need Windows or this machine, need a secret (the worker gets none), or are a single quick check where sending the project would take longer than running it.
- If the worker does not answer, the lead says so. Docker work stops there; for anything else it asks before falling back to a slow local run.
- Where there is no worker (the public template), it decides by likely duration: more than about 5 minutes means think about where it should run. Timings go in `lessons.md`.
- Long commands run in the background.
- One implementer at a time, as `subagent-driven-development` requires. Read-only work can fan out freely.
- A failure goes to `superpowers:systematic-debugging` before a second attempt. The two-attempt limit counts blocked tasks and failed commands, not review-fix rounds: those keep their own cap, and anything left parked there is listed in the PR and raised with you at the end of the milestone.

### Context cost: /clear and /compact

Added 2026-12-23 at the user's request. Part of stage one.

Neither the model nor a hook can run `/clear` or `/compact`, so the lead suggests them and the user types them. The session-start hook runs again after both, so the state comes back.

- Heavy reading stays in subagents.
- At each milestone end it suggests `/clear`, then `/project-lead`.
- Mid-milestone, when context is high, it suggests `/compact` with a one-line focus text it writes: the project, the current task, the open questions, and that the state is in files.
- Before suggesting either, it saves, commits and pushes the state, and copies any ledger rulings into `decisions.md`.
- It never suggests either while agents or background commands run.
- It uses the desktop `clear_session` tool only if the user asks, because that stops background agents.

### Retro and self-improvement (stage two)

Superseded in part by `2026-12-23-project-lead-retro-design.md` (runs after Ship; output stays in the state repo; duplicates are caught by the ticket search, not by reading the weekly review).

At the end of each milestone the lead looks for two things:

- **Gaps:** a prompt used for the third time, a manual step, a correction you keep making. These suggest a new skill, agent, hook, rule or memory.
- **Poor performers:** an existing skill that did not trigger or gave weak results, an agent on the wrong model or whose output was redone, a hook that blocked good work or missed bad work, a rule that was ignored. These suggest fixing, shortening or removing it.

It reports at most ten lines, each with its evidence and one proposed change. Nothing changes without your yes. An approved proposal becomes a ticket in your config repo, or, if small, a PR there. It searches open and closed tickets first and adds to an existing one.

New and changed skills and agents must pass the repo's keep-or-drop test (`docs/agents.md`): real tasks with and without it, compared. Skills are written with `superpowers:writing-skills`. Hooks come with tests. Removing or disabling anything follows `integrations.json` and asks you which bucket.

This is the per-project loop. The weekly transcript review stays the cross-project one; the retro reads its open proposals first so the two do not propose the same thing.

## Deliverables

All in this repo, through PRs.

Stage one:

- `dot-agents/skills/project-lead/SKILL.md` with the status command, plus templates for the state files.
- The session-start hook in `dot-claude/hooks/`, wired in `dot-claude/settings.json` (and its header comment), with tests.
- The worker-first exception in both places that now forbid it: "Linux-only work goes to the worker" in `dot-claude/CLAUDE.md` (and the live copy) and `dot-agents/skills/linux-run/SKILL.md`.
- Docs per `docs/doc-map.md`: the skills lists in `README.md` and `README.public.md`, a `docs/risks.md` row for the hook and the state repo, and a check of `weekly-review/rules.example.toml`. The publish whitelist already covers `dot-agents` and the hooks.
- The keep-or-drop test in `docs/agents.md`, run for this skill.

Stage two: loop mode, the milestone budget and the retro, added to the same skill.

## Done when

Scenario tests (`superpowers:writing-skills`, subagents and a throwaway repo and state repo) show the lead:

- Stage one: asks about a scope change instead of deciding it; keeps working while a question is open; resumes from the state files alone, and corrects them when they disagree with git; answers a status request without starting work; records a step-in; copies rulings out before the ledger goes; sends a test run to the worker.
- Stage two: stops a loop that makes no progress; stops at the milestone budget; proposes a change in the retro without making it.

Subagents cannot show some things, so these are checked once in a real desktop session with a test PR: auto-fix is turned on and nothing is merged; the hook speaks after compaction; a second session resumes from a different branch.

The pilot on the first milestone of the pilot project sits between the two stages. It is its own project, not part of either build.

## Calls made for you (check these)

- Name `project-lead`; state in a private state repo, pushed to a `state` branch without PRs.
- One session-start hook, because an instruction alone can be forgotten after compaction.
- One session and subagents, not a new desktop session per task.
- You approve the design and milestone list, not each milestone's task plan.
- One milestone at a time, stacked if the last PR is still open.
- Worker-first applies to `project-lead` runs, not to all sessions.
- Retro proposals become tickets or PRs only after your yes.
- Loop mode stops at 5 passes, or 2 without progress.
- Two attempts before a blocker reaches you.

## Left to the builder

The wording of the skill and templates, and how the scenario tests are set up.
