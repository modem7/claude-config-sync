# Contributing

## Issues

- Search existing issues before opening a new one.
- Use the provided templates for bug reports and feature requests.

## Pull Requests

- Fork the repo and create your branch from `master`.
- Develop in a separate `git worktree` cut from `origin/master`, not in the live clone: while a sync PR is pending, the live clone's working tree carries that pending state.
- Keep PRs focused — one change per PR.
- Ensure your changes don't break existing functionality.
- Run `python -m pytest tests/py` before opening the PR (on Windows the full suite is very slow, because each test starts many processes: run it on Linux or in WSL, and locally only the files you changed), and `bats tests` too if you touched the provisioning scripts, hooks or `weekly-review/`. CI runs pytest on Linux only when a `.py`, `.sh`, `.cmd` or `.bats` file or `pytest.ini` changes, and a Windows smoke subset on PRs that touch those paths (on a public repo: links, install, shims, lock); it does not run bats. On a public repo that is the full suite. On a private repo, where Actions minutes are metered, pull requests run only a guard subset on Linux and a short subset on Windows, and the full suite runs when started by hand (Run workflow), so run the full suite locally before opening the PR.
- Update documentation if needed.

## Code Style

- Follow the `.editorconfig` settings (LF line endings, UTF-8, trailing newline).
- Shell scripts should be POSIX-compatible where possible, or explicitly target bash.
