# Linux worker: phases 4 and 5 (plan only)

Status: plan, nothing built. Context: the `linux-run` skill (five verbs over ssh to one static worker, `static-vm` backend), the `doctor` verb and the worker `status` verb. Phase 4 and 5 are independent; each could ship without the other.

## Phase 4: an MCP server wrapping the verbs

### Why

`linux-run` is a script a model calls through Bash, so every use needs the Bash permission, the right Python launcher per OS and the model remembering `end`. An MCP server gives typed tools, one place for cleanup, and results the client can show.

### Design

- A small stdio MCP server, standard library only (Python 3.12+), living next to the skill and importing `linux_run` rather than reimplementing it. Same environment (`LINUX_RUN_HOST`, `LINUX_RUN_IMAGE`, `LINUX_RUN_TIMEOUT`), same checks, same ssh options.
- Tools: `linux_begin`, `linux_put(id, src)`, `linux_exec(id, command|script, image?, seconds?)`, `linux_get(id, dest)`, `linux_end(id)`, `linux_doctor()`, and one convenience `linux_run_job(src, command, fetch?)` that does begin, put, exec, optional get and always end.
- Session tracking inside the server: it remembers the ids it opened and ends them on shutdown or when a call fails. This is the main gain over the script.
- Output: exec streams are returned as text with a size cap; the exit code is a field, not parsed from text.
- Registered through the sync's MCP mechanism only if the user opts in (`MCP_SYNC=on`, `mcp/servers.json`), and listed in `integrations.json` in a bucket the user picks. It is not enabled by default.
- The skill stays: it is the fallback and what the server calls.

### Open questions

1. Does the MCP server hold sessions across a Claude session restart? Default: no, end them on exit; the worker reaper covers a crash.
2. Does `linux_run_job` return large outputs, or write them to a local file and return the path? Default: path.
3. Permission model: tools that write local files (`get`) need a `dest` inside the project. Default: refuse a `dest` outside the working directory.
4. Windows: stdio servers launched through `py -3`; confirm the app starts it without a console window.

### Tasks

| # | Task | Size |
|---|---|---|
| 4.1 | Refactor `linux_run.py` so the verbs are importable functions that raise `Failure` (already close) | S |
| 4.2 | MCP stdio server: initialise, `tools/list`, `tools/call`, errors as tool results | M |
| 4.3 | Tools for the six verbs plus `linux_run_job`, session registry and cleanup on exit | M |
| 4.4 | Tests with the fake ssh: lifecycle, cleanup after failure, size caps, bad input never reaches ssh | M |
| 4.5 | Opt-in registration (`mcp/servers.json`, `integrations.json`), docs, risk row | S |
| 4.6 | Real-worker run on a disposable VM | S |

### Acceptance

- A model can run a build on the worker with one tool call and nothing is left on the worker afterwards, including after a failed exec.
- With the server disabled, `linux-run` behaves exactly as today.
- The tests need no ssh, docker or network; a risk row names the guard and test.

## Phase 5: per-session Proxmox VM backend (`--backend proxmox`)

### Why

One static worker is shared by every session, so a hostile job could affect the next one, and its Docker cache and disk are shared. A VM per session gives real isolation and a clean machine each time, at the cost of clone time (the first-boot is about 2 minutes today).

### Design

- A new backend class beside `StaticVm` behind the existing `make_backend` seam. `begin` clones the worker template (6003) to a new VMID, starts it, waits for ssh and `status`, and returns an id that encodes the VM; `end` stops and destroys it. `put`, `exec`, `get` reuse the static ssh path against that VM's address.
- Talking to Proxmox: the API with a token limited to one pool (clone, start, stop, destroy inside that pool only), called with `urllib` (stdlib). The token is a secret and the repo holds none: it comes from an environment variable or a file path outside the repo, set per machine. The worker VMs never get it.
- Isolation: each clone gets a fresh host key and the user's public key through cloud-init, not baked into the template; the host key is pinned from the Proxmox API (guest agent or console) or trust-on-first-use is refused. This is the hard part and drives the open questions.
- Cost controls: a maximum number of concurrent VMs, a hard lifetime (the reaper equivalent: a Proxmox-side job that destroys pool VMs older than N hours), and a pool quota.
- Addressing: the VM IP from the guest agent, or a reserved address range per pool; no DNS needed.

### Open questions

1. Clone time. Is about 2 minutes per `begin` acceptable? Alternative: a warm pool of one pre-cloned VM, replaced after use.
2. How does the client learn a new VM's host key without trusting the first connection? Options: guest-agent file read, cloud-init writes the key to a Proxmox-visible place, or a per-template key shared by all clones (weaker).
3. Where does the API token live on the PC, and who rotates it? Default: a file path in the machine's env, mode 600.
4. Network: which VLAN or firewall group the clones join (the egress rules in the template already drop LAN traffic for the worker user; the VM-level firewall is the stronger layer).
5. Does it replace `static-vm` or sit beside it? Default: beside, chosen by `--backend`.
6. Terraform versus the API: the repo does not apply Terraform without a go-ahead; the API path avoids a state file but needs the token.

### Tasks

| # | Task | Size |
|---|---|---|
| 5.1 | Decide the host-key and token questions (a short spec amendment) | S |
| 5.2 | Proxmox pool, API token and role, firewall group (user does, Proxmox side) | S |
| 5.3 | Backend class with an injectable API client; fake client for tests | M |
| 5.4 | `begin` and `end` with clone, wait, destroy; destroy on every failure path | L |
| 5.5 | Lifetime reaper and concurrency cap | M |
| 5.6 | `doctor` support for the backend (token present, pool reachable, template exists) | S |
| 5.7 | Tests with the fake API: success, clone failure, timeout, destroy after failure, cap reached | M |
| 5.8 | Docs, runbook, risk rows (secret handling, leaked VMs) | M |
| 5.9 | End-to-end on a real Proxmox host, then a cost and time check | M |

### Acceptance

- `linux-run --backend proxmox begin` returns an id, the five verbs work, and `end` leaves no VM, disk or pool entry behind, including after a crash (the reaper removes it within its lifetime).
- No Proxmox token or ssh key exists on any worker VM or in the repo.
- A second session gets a different machine; nothing from the first is visible.
- With the backend unset, nothing changes.

## Order

Phase 4 first (small, no new infrastructure, improves every use). Phase 5 only if shared-worker isolation or a clean machine per job becomes a real need; start with 5.1.
