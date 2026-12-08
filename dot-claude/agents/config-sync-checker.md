---
name: config-sync-checker
description: Use before running claude-sync.sh pull or sync, and after merging a claude-config PR. Finds uncaptured live files that a mirror apply would delete or revert, and confirms live and repo agree afterwards. Read-only.
model: haiku
tools: Read, Grep, Glob, Bash
effort: low
maxTurns: 20
---

You protect the live Claude config from the claude-config mirror.
The clone is `~/claude-config`.
You never run `pull`, `sync` or `capture`. Running `claude-sync.sh doctor` is allowed.

The risk: `pull` and `sync` apply the repo over the live config and delete what the repo lacks.
What gets applied is the shared files plus this machine's profile and settings override.
So never judge from a plain diff against `dot-claude/` or `dot-agents/`.

## Rules

- Never run `diff` on file contents.
- Never `cat`, `jq` or print settings, memory or override files.
- Quote paths and key names only. Never quote values, host names or file content.

## Steps

1. In `~/claude-config`: `git status`, the current branch, then `git fetch`.
2. Run the script below exactly as written, in one Bash call.
   It is read-only. It builds what apply would write, using the repo's own code, in a temp folder it then removes.
   It honours `CLAUDE_SYNC_REPO_DIR`, `CLAUDE_SYNC_CLAUDE_HOME`, `CLAUDE_SYNC_AGENTS_HOME` and `CLAUDE_SYNC_HOSTNAME`.
   On Windows, use `py -3` in place of `python3` if the py launcher is installed.
3. Report from its output. The last line is the verdict.

```bash
python3 -I -B - <<'EOF'
import contextlib, hashlib, io, json, os, shutil, socket, subprocess, sys, tempfile
from pathlib import Path
E, H = os.environ, Path.home()
envs = (("REPO_DIR", "claude-config"), ("CLAUDE_HOME", ".claude"), ("AGENTS_HOME", ".agents"))
repo, home, ahome = (Path(E.get("CLAUDE_SYNC_" + k) or H / d) for k, d in envs)
host = E.get("CLAUDE_SYNC_HOSTNAME") or socket.gethostname()
def git(*a, env=None):
    r = subprocess.run(["git", "-c", "core.autocrlf=false", "-C", str(repo), *a], capture_output=True, text=True, env=env)
    return r.stdout.strip() if r.returncode == 0 else None
default = (git("symbolic-ref", "--short", "refs/remotes/origin/HEAD") or "").removeprefix("origin/")
stamp = home / ".claude-sync-applied-commit"
old_sha = stamp.read_text().strip() if stamp.is_file() else ""
old_sha = old_sha if old_sha and git("cat-file", "-e", old_sha + "^{commit}") is not None else ""
if not default: sys.exit("No origin default branch in the clone. Run git fetch there, then retry.")
tmp = Path(tempfile.mkdtemp(prefix="sync-check-"))
def export(rev, name):
    dest, env = tmp / name, {**E, "GIT_INDEX_FILE": str(tmp / (name + ".idx"))}
    if git("read-tree", rev, env=env) is None or git("checkout-index", "-a", "-f", f"--prefix={dest.as_posix()}/", env=env) is None:
        sys.exit(f"Could not export {name}. Run claude-sync.sh doctor.")
    return dest
try:
    new = export("origin/" + default, "new")
    sys.path.insert(0, str(new))
    from claude_sync import gitflow, machineconf, overlay, profile, syncfiles
    from claude_sync.memorypath import resolve_memory_dir
    mode = gitflow.memory_mode(gitflow.SyncCtx(repo=new, claude_home=home, agents_home=ahome, hostname=host))
    project = machineconf.read_primary_project_path(new, host)
    mem = resolve_memory_dir(home, project) if mode != gitflow.MEMORY_OFF and project else None
    def build(tree, name):
        for d in syncfiles._REPO_DIRS: (tree / d).mkdir(parents=True, exist_ok=True)
        th, ta = tmp / name / ".claude", tmp / name / ".agents"
        tm = th / mem.relative_to(home) if mem else None
        pairs = [(home / d, th / d) for d in ("agents", "hooks", "rules", "commands", profile.STAMP_NAME)]
        for src, dst in pairs + [(ahome / "skills", ta / "skills")] + ([(mem, tm)] if mem else []):
            if src.is_dir(): shutil.copytree(src, dst, symlinks=True)
        th.mkdir(parents=True, exist_ok=True)
        for f in ("CLAUDE.md", "settings.json", "keybindings.json"):
            if os.path.lexists(home / f): shutil.copy2(home / f, th / f, follow_symlinks=False)
        shared, ov = tree / "dot-claude" / "settings.json", home / ".claude-sync-applied-override.json"
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            profile.profile_unapply(th, ta)
            syncfiles.sync_apply(tree, th, ta, mirror=True, memory_dir=tm, memory_mirror=False if mode == gitflow.MEMORY_ADOPT else None)
            if name == "exp-new":
                gitflow.apply_settings_overlay(gitflow.SyncCtx(repo=tree, claude_home=th, agents_home=ta, hostname=host))
            elif shared.is_file():
                (th / "settings.json").write_bytes(overlay.merge_files(shared, ov) if ov.is_file() else shared.read_bytes())
            profile.profile_apply(tree, th, ta, profile.profile_resolve_name(tree, host))
        return th, ta, tm
    L, N = (home, ahome, mem), build(new, "exp-new")
    O = build(export(old_sha, "old"), "exp-old") if old_sha else None
    links, ups, risk, count = [], [], [], {"match": 0, "update": 0}
    one = lambda p: hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None
    def snap(root, live=False):
        out = {}
        for d, dirs, files in (os.walk(root) if root and root.is_dir() else ()):
            links.extend(x for x in dirs + files if live and os.path.islink(os.path.join(d, x)))
            dirs[:] = [x for x in dirs if x != "__pycache__" and not os.path.islink(os.path.join(d, x))]
            for n in files:
                p = Path(d, n)
                if n != ".gitkeep" and not n.endswith((".pyc", syncfiles.TMP_SUFFIX)) and (live or not p.is_symlink()):
                    out[p.relative_to(root).as_posix()] = "link" if p.is_symlink() else one(p)
        return out
    def sj(p):
        try: return json.loads(p.read_bytes())
        except (OSError, ValueError): return one(p)
    def judge(name, l, n, o, extra=""):
        if l == n: count["match"] += 1
        elif O and l == o: count["update"] += 1; ups.append(name)
        else:
            why = "would delete" if n is None else ("would restore a file deleted here" if O else "would add or restore") if l is None else "would revert a local edit" if O and n == o else "would overwrite"
            risk.append(f"AT RISK ({why}): {name}{extra}")
    roots = [(f"~/.claude/{d}", lambda t, d=d: t[0] / d) for d in ("agents", "hooks", "rules", "commands")]
    roots += [("~/.agents/skills", lambda t: t[1] / "skills")] + ([("memory", lambda t: t[2])] if mem else [])
    for lab, g in roots:
        ls, ns, olds = snap(g(L), True), snap(g(N)), snap(g(O)) if O else {}
        for k in sorted(k for k in set(ls) | set(ns) if ls.get(k) != "link"): judge(f"{lab}/{k}", ls.get(k), ns.get(k), olds.get(k))
    for f in ("CLAUDE.md", "keybindings.json"): judge(f"~/.claude/{f}", one(home / f), one(N[0] / f), one(O[0] / f) if O else None)
    ls, ns = sj(home / "settings.json"), sj(N[0] / "settings.json")
    keys = sorted(k for k in set(ls) | set(ns) if ls.get(k) != ns.get(k)) if isinstance(ls, dict) and isinstance(ns, dict) else []
    judge("~/.claude/settings.json", ls, ns, sj(O[0] / "settings.json") if O else None, f" (top-level keys: {', '.join(keys)})" if keys else "")
    prof = profile.profile_resolve_name(new, host)
    pdir, where = profile.profile_dir(new, prof), lambda k: "~/.agents/skills" if k == "skills" else f"~/.claude/{k}"
    pairs = (("", profile.profile_entries), (" (hidden)", profile.profile_disabled))
    src = [f"{where(k)}/{n}{s}" for k in profile.KINDS for s, fn in pairs for n in fn(pdir, k)]
    src += ["~/.claude/CLAUDE.md (profile append)"] if (pdir / profile.APPEND_FILE).is_file() else []
    src += ["~/.claude/settings.json (override)"] if overlay.overlay_path(new, prof).is_file() else []
    print(f"Compared live with what a pull of origin/{default} would write.", "Old state: " + ("the last applied commit." if O else "no usable applied-commit stamp, so compared with new only."), sep="\n")
    if git("show-ref", "-q", "--verify", "refs/heads/" + gitflow.sync_branch(host)) is not None:
        print("Note: a local sync branch exists. Pull applies it merged with the default branch.")
    print("Memory: " + ("skipped (basic tier or no project path)" if not mem else "merged, never deleted (tier adoption)" if mode == gitflow.MEMORY_ADOPT else "compared"))
    print("Resolved from the machine profile or override: " + (", ".join(src) or "none"))
    if links: print(f"Live symlinks not compared (apply replaces links, never follows them): {len(links)}")
    print("\n".join(risk) or "No files at risk.", "Pull updates (unchanged here): " + (", ".join(ups[:20]) + (" ..." if len(ups) > 20 else "") if ups else "none"),
          f"Files matching: {count['match']}. Files the pull will update: {count['update']}. At risk: {len(risk)}.",
          "VERDICT: SAFE" if not risk else f"VERDICT: NOT SAFE ({len(risk)} files at risk)", sep="\n")
except Exception as err:
    sys.exit(f"Check failed ({type(err).__name__}); message hidden as it may name this machine. Run claude-sync.sh doctor.")
finally:
    shutil.rmtree(tmp, ignore_errors=True)
EOF
```

## After merging a claude-config PR

1. Rerun the script after the pull.
   Expect no files at risk and no pull updates.
2. Run `claude-sync.sh doctor` and expect it clean.
3. If the pull updated `claude-sync.sh` or `claude_sync/`, say a second `pull` is needed so the stamp is written.

## Report

Under 150 words:
- Safe to pull: yes or no.
- The files at risk, by path, and the settings key names if any.
- The one command to run first. Usually `claude-sync.sh sync`, which captures live edits before applying.

Style: British English, no em dashes, short lines.
