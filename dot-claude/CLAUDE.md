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

`~/claude-config/integrations.json` records each one in a bucket: `off_until_asked` (installed but disabled, enabled when the user asks), `enabled_per_project` (on only in the listed projects) or `uninstalled` (removed on purpose). Run `python3 ~/claude-config/scripts/list_disabled.py` to see them with enable hints; it is read-only and prints no secrets.

Before you disable, hide, move or remove any plugin, MCP server, skill or agent, ask the user which bucket it goes in, then record it in `integrations.json`. Never pick a bucket yourself.

If the user mentions a tool you cannot see, or says "you have access to" something, check `integrations.json` first: it is probably listed. Never say it is unavailable. Enable it, tell them it loads in a new session, and offer to turn it off again afterwards:

- Run `python3 ~/claude-config/scripts/integration.py enable KIND NAME` (`KIND` is `plugin`, `mcp` or `skill`; add `--project PATH` for an MCP server; use `py -3` on Windows). `disable` reverses it, and `--dry-run` shows the change without making it. It backs up the file first and prints only a one-line result, never an MCP server's command, arguments or environment. Do not edit `~/.claude.json` by hand, and never print it (it can hold tokens).
- An MCP server that is defined only at user scope cannot be switched per project by this script; say so and ask the user how to proceed.

## Scratch files and cleanup

Put temporary files (commit messages, PR bodies, intermediate output, test scripts) in the session scratchpad directory, never in the project folder or the repo. If the system prompt gives no scratchpad, use a new `mktemp -d` directory. Use the Write tool and pass the path with `git commit -F` or `gh pr create --body-file`.

Delete safe temporary files you created before ending the task. Do not work around a hook that blocks a delete: leave the file and tell the user its full path.

After a PR merges, remove its worktree and local branch (`git worktree remove`, `git branch -d`) and check that the remote branch is gone. Do not delete other branches unless you have checked they are merged and the user agrees. A dedicated cleanup agent is not needed for this.

## Token usage (recommended)

Match effort to task complexity and keep tool output lean — see global memory `feedback_token_optimisation.md` for the full list.
Delegate broad repo searches and full test runs to the Haiku subagents (`search`, `audit`); do small lookups directly.

## Agents for common jobs

This is my standing, explicit request to use subagents, and it covers every subagent I have defined, not only the ones listed below. Machine-specific and project agents count too: check the agent list (`/agents`, or `~/.claude/agents/` and the project's `.claude/agents/`) and use any whose description matches the job, without asking me first. I am asking for it here, so the "do not spawn agents unless asked" default does not apply. Each agent runs on the cheapest model that does the job well.

- `search` (Haiku): broad repo lookups, returns paths and `file:line` only.
- `audit` (Haiku): check a diff and run tests before a commit or PR.
- `script-writer` (Opus): new scripts, rewrites and hook scripts.
- `code-reviewer` (Opus): careful review of a diff or PR before merge. Review only.
- `pr-shepherd` (Haiku): branch to open PR, then CI state.
- `ci-debugger` (Sonnet): root cause of a failed pipeline. Read-only.
- `renovate-triage` (Sonnet): sort Renovate PRs into safe or needs a look.
- `shell-reviewer` (Sonnet): review bash and hook scripts. Review only.
- `docs-sync` (Sonnet): after a change, check every README, instructions file and doc in the repo agrees. Works on any repo. Run before opening a PR.
- `config-sync-checker` (Haiku): run before `claude-sync.sh pull` or `sync`.
- `research` (Sonnet): sourced web and GET-only API lookups.

Machine-specific agents live in the machine profile and are not listed here, but the standing request above covers them.

Planning stays in the main session, because it needs the whole conversation and a subagent would start cold. For a plan that needs repo exploration, send the lookups to `search` (Haiku), then write the plan yourself with the planning skills. There is no planning agent.

## Scripts are written by Opus

The default model is Sonnet. When a task needs a new script, a full rewrite, or a non-trivial change to a script (bash, Python, PowerShell, hook scripts), hand that part to the `script-writer` agent, which runs on Opus. Give it the real files and the goal. Then check what it wrote. Do not write scripts yourself on Sonnet. Single-line edits and config files stay with the main session.

Say so before you write the first script, not after. If `script-writer` is missing from the agent list (a cloud session whose environment did not apply this config), do not fall back to writing it yourself. Read `~/.claude/agents/script-writer.md` or `dot-claude/agents/script-writer.md` in the `claude-config` repo, then spawn a general-purpose agent with `model: opus` and give it those rules in the prompt.

## PDFs and printed documents

No widows or orphans: a paragraph never leaves one line alone at the top or bottom of a page, and a heading never sits alone at the bottom of a page. Set this in the renderer, then flip through the finished pages and check before delivery.
