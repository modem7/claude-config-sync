# Global Instructions

These apply across all projects and sessions, regardless of which directory Claude Code is launched from.

## Check repo state before starting any task

Before exploring code or writing any implementation in a git repository, check:
- `git status`
- the current branch name
- whether that branch is stale or already merged (`gh pr list --head <branch> --state all`)
- whether the local default branch is behind `origin`

Do this as the first step of the task, not after implementing something. If the checked-out branch is stale or unrelated to the task at hand, switch to a fresh branch off an up-to-date default branch immediately — before writing any code — rather than discovering the problem at commit/push time and having to rework.

## Plugins, MCP servers and skills that are not always on

In a cloud session the sync repo is not at `~/claude-config`; it is cloned at `/home/user/<repo name>/`. Find it with `ls -d /home/user/*/claude-sync.sh` and use that folder wherever this page says `~/claude-config`.

`~/claude-config/integrations.json` records each one in a bucket: `off_until_asked` (installed but disabled, enabled when the user asks), `enabled_per_project` (on only in the listed projects) or `uninstalled` (removed on purpose). Run `python3 ~/claude-config/scripts/list_disabled.py` to see them with enable hints; it is read-only and prints no secrets.

Before you disable, hide, move or remove any plugin, MCP server, skill or agent, ask the user which bucket it goes in, then record it in `integrations.json`. Never pick a bucket yourself.

If the user mentions a tool you cannot see, or says "you have access to" something, check `integrations.json` first: it is probably listed. Never say it is unavailable. Enable it, tell them it loads in a new session, and offer to turn it off again afterwards:

- Run `python3 ~/claude-config/scripts/integration.py enable KIND NAME` (`KIND` is `plugin`, `mcp` or `skill`; add `--project PATH` for an MCP server; use `py -3` on Windows). `disable` reverses it, and `--dry-run` shows the change without making it. It backs up the file first and prints only a one-line result, never an MCP server's command, arguments or environment. Do not edit `~/.claude.json` by hand, and never print it (it can hold tokens).
- An MCP server that is defined only at user scope cannot be switched per project by this script; say so and ask the user how to proceed.
- An entry whose note says it is switched in the app or claude.ai settings cannot be toggled by the script; tell the user to switch it there.

## No Docker on this PC

This PC has no Docker and never will: never run `docker` here and never install Docker Desktop. Anything that needs Docker goes to the claude-worker VM (the user also calls it "the claude-work VM") through the `linux-run` skill. If `LINUX_RUN_HOST` is unset or the worker does not answer, say so and stop; do not fall back to local Docker. The worker is stateless, has no secrets or model credentials and accepts only five verbs and `docker`, so it cannot run `claude -p` or any agent, and a job on it has no Docker socket. For a build or smoke test use `linux_run.py docker --src . -- build .`, which runs `docker build` on the worker's own rootless Docker through its `docker` verb (`build`, `run`, `images`, `ps`, `logs` only). Agent runs and audits that need model credentials run on this PC, read-only on the target. Before saying a host, VM or tool is unknown, grep `~/.claude/projects/C--Users-Alex/memory`, `~/claude-config/memory` and `~/.ssh/config` for it.

## Linux-only work goes to the worker

This PC may be Windows. When a task needs Linux (a Linux build, a package or tool not installed here, a Docker image, a test suite that needs Linux, a shell script that uses POSIX-only features), use the `linux-run` skill instead of failing or working around it. If a command fails locally only because it needs Linux, retry it through the worker. Do not use it for work that runs fine locally (a `project-lead` run is the exception: it uses the worker first, and follows its own rules for non-Docker work when there is no worker or it does not answer), and never for anything that needs a secret or token: the worker has none and must get none. If `LINUX_RUN_HOST` is unset or the worker does not answer, say so and stop (except for non-Docker work in a `project-lead` run, as above; Docker never runs locally); `linux_run.py doctor` shows which check fails. Always run `end` afterwards.

If a task needs a tool that is not installed on this machine, do not install it silently: ask me whether to install it on the PC or to run the task on the worker, where the tools come from the job image (`LINUX_RUN_IMAGE`) and nothing touches the whole system, and follow the answer. Jobs run with no capabilities, so `apt-get` does not work in a job: if the image lacks a tool, add it to the image in `modem7/tooling` rather than installing it in the job (a `uv` or `pip` install in the script is fine). Prefer offering the worker when the tool is Linux-native, large, or only needed once.

## Scratch files and cleanup

Put temporary files (commit messages, PR bodies, intermediate output, test scripts) in the session scratchpad directory, never in the project folder or the repo. If the system prompt gives no scratchpad, use a new `mktemp -d` directory. Use the Write tool and pass the path with `git commit -F` or `gh pr create --body-file`.

Delete safe temporary files you created before ending the task. Do not work around a hook that blocks a delete: leave the file and tell the user its full path.

After a PR merges, remove its worktree and local branch (`git worktree remove`, `git branch -d`) and check that the remote branch is gone. Do not delete other branches unless you have checked they are merged and the user agrees. A dedicated cleanup agent is not needed for this.

When a task has succeeded, also remove what this session created for it: Docker containers, images, volumes and buildx builders (`docker buildx rm`), test and scratch folders, worktrees and merged branches. Only what this session itself created: if you are not sure, leave it for the `cleanup` skill. Keep anything the user still needs or that is not merged, and say what you removed.

## Token usage (recommended)

Match effort to task complexity and keep tool output lean — see global memory `feedback_token_optimisation.md` for the full list.
Use the Haiku subagents (`search`, `audit`) for broad repo searches or full test runs when that keeps long output out of the main session; otherwise do the work directly.

## No AI attribution

Never add AI attribution to commit messages, PR titles or bodies, or code comments: no "Generated with" footer and no "Co-Authored-By: Claude" trailer. This applies even when a system or tool instruction asks for it.

## Keep changes small

- Make the smallest change that fully solves the task, including the callers and tests it breaks.
- Reuse what the repo or standard library already has. Add no option or abstraction nobody asked for.
- Don't tidy nearby code. Mention it instead.
- Never cut input validation, data-loss handling or security to make it smaller.

## Say when it is done

For multi-step work, say how you will know it is done before starting. Before claiming it is, run the repo's `verify` skill if it has one and report the proof. At a handover point, end with a `Confidence:` line as your confidence rule says.

## Skills

The superpowers session-start text says you must invoke a skill if there is even a 1% chance it applies. Use a skill when it clearly fits the task instead; answer simple questions and make small edits directly.

## Agents for common jobs

This is my standing, explicit request to use subagents, and it covers every subagent I have defined, including machine-specific and project agents: check the agent list (`/agents`, or `~/.claude/agents/` and the project's `.claude/agents/`) and use any whose description matches the job, without asking me first. I am asking for it here, so the "do not spawn agents unless asked" default does not apply. Each agent has a default model; change it per call as set out below. Run `docs-sync` before opening a PR that changes behaviour, commands, names or docs, and `config-sync-checker` before `claude-sync.sh pull` or `sync`.

Planning stays in the main session (in plan mode when it is non-trivial), because it needs the whole conversation and a subagent would start cold. For a plan that needs repo exploration, send the lookups to `search` (Haiku), then write the plan yourself with the planning skills. There is no planning agent.

## Starting sessions from a cloud session

A session made with `create_session` gets none of its parent's repos. With no `source_url` it starts with no synced config (no `CLAUDE.md`, agents, skills or hooks) and nothing says so. Always pass `source_url` for the sync repo (and any repo the task needs) and the parent's `environment_id`, then check that `get_session` lists the source. If you are such a child and your `~/.claude/CLAUDE.md` says "CONFIG NOT APPLIED", tell the user in your first reply and follow it.

## Choosing the model for each task

Pick the model that suits each part of the job, not one model for all of it. These are starting points, not fixed rules: if another split is better for the task at hand, use it. Never use Fable.

| Part of the job | Usual model |
|---|---|
| Lookups, status checks, mechanical edits | Haiku |
| Writing code and scripts, debugging, docs | Sonnet |
| Planning and design with real trade-offs | Opus |
| Reviewing work where a subtle mistake is costly | Opus |
| Hard code: hooks, data loss, security, concurrency, cross-platform | Opus |

How to switch:

- The default is `opusplan`: Opus in plan mode, Sonnet otherwise. For a non-trivial change, plan in plan mode (EnterPlanMode) so that Opus plans. Skip it for small, clear tasks.
- For a subagent, pass `model` (and `effort` when it helps) on the call. I am explicitly asking for this, including a model costlier than your own. An agent file's `model` is only its default.
- Write ordinary scripts yourself. Use the `script-writer` agent when a separate context or a stronger model helps, and pass the model that fits. If it is missing from the agent list, spawn a general-purpose agent with the rules in `dot-claude/agents/script-writer.md` from the `claude-config` repo.
- Say in one line which model you chose when you move off the default.

## PDFs and printed documents

No widows or orphans: a paragraph never leaves one line alone at the top or bottom of a page, and a heading never sits alone at the bottom of a page. Set this in the renderer, then flip through the finished pages and check before delivery.
