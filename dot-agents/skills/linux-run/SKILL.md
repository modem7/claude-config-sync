---
name: linux-run
description: Use when a task needs Linux-only software (a Linux build, a package or tool that is not on this machine, a Docker image, a test suite that needs Linux) and this machine has no Linux of its own. Sends the project to a stateless worker over ssh, runs the command in a throwaway container and brings the output back. Needs LINUX_RUN_HOST set.
---

# linux-run

Run Linux-only work on a disposable worker. Claude, its memory and its settings stay on this machine; the worker only gets a project directory and a script, and keeps nothing afterwards.

## When to use

- The command needs Linux (a package, a toolchain, a service, a Docker image) and the local OS cannot run it.
- Not for work that runs locally (a `project-lead` run is the exception: it uses the worker first, and follows its own rules for non-Docker work when there is no worker or it does not answer), and never for anything that needs secrets: the worker has none and gets none. Never put a token or password in a script or file you send.

If `LINUX_RUN_HOST` is not set, say so and stop (except for non-Docker work in a `project-lead` run, as above; Docker never runs locally); do not guess a host. If the user names another Linux host to test on, use that instead.

## How

```bash
S=~/.agents/skills/linux-run/linux_run.py
ID=$(python3 $S begin)                       # prints a session id
python3 $S put "$ID" --src .                 # tracked and untracked-not-ignored files
python3 $S exec "$ID" -- make test           # runs in `docker run --rm`, output streams back
python3 $S get "$ID" --dest ./linux-out      # fetch the workdir (build output, logs)
python3 $S end "$ID"                         # always: removes containers and workdir
python3 $S doctor                            # is the worker set up and healthy? (read-only)
```

Docker work (on a machine with no Docker): without `--id`, one call does all five steps and always ends the session, which removes the images it made.

```bash
python3 $S docker --src . -- build .                             # build check only
```

To run what you built, keep one session and pass `--id` to each `docker` call:

```bash
ID=$(python3 $S begin)
python3 $S put "$ID" --src .
python3 $S docker --id "$ID" -- build -t app .
python3 $S docker --id "$ID" -- run --rm app
python3 $S end "$ID"                                             # always
```

The args after `--` go to the worker's own rootless Docker through its `docker` verb, with the sent project as the working directory. Only `build`, `run`, `images`, `ps` and `logs` are accepted, and options that give a container the worker itself (`--privileged`, `-v`/`--mount`, `--network host`, `--device`, `--cap-add`, `--security-opt`, `-H`) are refused, here and on the worker; a `build` may only use relative paths inside the sent project. `end` removes the session's containers and images. A `docker run -d` container stays only as long as its session. Needs a worker that has the `docker` verb (`status` `version=5` or later); an older one answers "unknown verb".

To test a commit, commit it, then `put --src .` with a clean `git status` (`put` also sends untracked files). Do not make a scratch copy of the source first, unless the repo's own skill says to. If you must remove a temporary folder, delete it by its literal path, in a command of its own.

On Windows use `py -3` in place of `python3`.

| Option | Default | Effect |
|---|---|---|
| `--host` | `$LINUX_RUN_HOST` | Worker ssh alias |
| `--image` | `$LINUX_RUN_IMAGE`, else `ubuntu:24.04` | Image for `put` and `exec`; must contain `tar` (put) and `sh` (exec). The bare default has almost no tools: point `LINUX_RUN_IMAGE` at a job image with your toolchain |
| `--timeout` | `$LINUX_RUN_TIMEOUT`, else 600 | Seconds for `put`, `exec` and `get`. For `exec` it is also sent to the worker as the job limit (at most 7200); the worker kills the container and exits 124 |
| `docker --src DIR --dest DIR --id ID` | `.`, none, none | Options of the `docker` verb, given after it. `--id` uses a session you `put` to and does not end it; not with `--src`. `--image` only picks the image that unpacks the project (needs `tar`) |
| `--backend` | `$LINUX_RUN_BACKEND`, else `static-vm` | Only `static-vm` exists |
| `exec -f FILE` | | Run a script from a file (`-` for stdin) instead of a command after `--` |

Put options before the verb (except `--src`, `--dest` and `--id` of `docker`) (`linux_run.py --image debian:12 exec ID -- cmd`); `exec` takes only `-f` after it.

`exec` exits with the command's exit code; ssh's own failure is also 255, so a 255 can be either. `get` has no size limit and `put` holds the archive in memory: keep projects and outputs small. Outside a git tree `put` sends every file except `.git` and warns. The workdir is `/work` in the container and is the only thing it can see.

## Node

The general worker images have no Node. Run a job that needs it through `uv`, on an image that has `uv` (`ghcr.io/modem7/tooling-linux-worker` does, the bare `ubuntu:24.04` default does not):

```bash
python3 $S --image ghcr.io/modem7/tooling-linux-worker exec "$ID" -- uv run --no-project --with nodejs-wheel sh -c 'node --version && npm --version'
```

Use `nodejs-wheel`, not `nodejs-wheel-binaries`, which gave no `npm`.

## Browser tests

Browser or Playwright tests need `--image ghcr.io/modem7/tooling-linux-worker-browser`; without its libraries Chromium does not start (exit 127). Install the browser for the project's own Playwright version in the same job as the tests:

```bash
python3 $S --image ghcr.io/modem7/tooling-linux-worker-browser exec "$ID" -f browser-test.sh
```

```sh
# browser-test.sh: put the project's Playwright version and test command here
export PLAYWRIGHT_HOST_PLATFORM_OVERRIDE=ubuntu24.04-x64
uv run --no-project --python 3.12 --with 'playwright==1.55.0' sh -c 'playwright install chromium && python tests/browser.py'
```

- The override is for older releases (1.52 to 1.57 tested), which otherwise refuse to install on the image's Ubuntu 26.04 (`does not support chromium on ubuntu26.04-x64`).
- `--python 3.12` is for older releases too: 1.48 does not install on the image's own Python 3.14.
- Do not add `--with-deps`: it needs `apt-get`, which does not work in a job.
- The image has no Node, so this covers Python Playwright only.

## Rules

- Always run `end` when done, including after a failure. A crashed session is also removed by the worker's reaper after a number of hours, but do not rely on it.
- Each `exec` is a fresh container and runs with no capabilities, so `apt-get install` does not work (downloads succeed, then `dpkg` fails on packages that need `chown`). Do not try to install system packages in a job: use an image that already has the tools, and add a missing one to that image. A tool with a plain binary or user-space installer (for example `uv` or `pip` into a venv) can still be installed in the same script. The workdir carries over between calls.
- The container has network access, the LAN included: the worker does not filter it. Keeping jobs off the LAN is a Proxmox or UniFi firewall decision, not something this skill enforces. The worker has no secrets. Treat the worker as untrusted for output you bring back: read `get` results before running anything from them.
- On a current worker an expired `exec` is killed and removed by the worker (exit 124). If the worker itself does not answer, the container may keep running until `end` or the reaper removes it. Run `end`.
- If a call fails or `LINUX_RUN_HOST` looks wrong, run `doctor` before anything else: it names the failing check. `doctor --line` is the quiet form the SessionStart hook uses.
- If the task needs a tool that is not installed on this machine, do not install it silently: ask the user whether to install it here or run the task on the worker.
- Do not use this to reach other machines, and do not edit the worker's own config; it accepts only the five verbs, `docker` and the read-only `status`.
