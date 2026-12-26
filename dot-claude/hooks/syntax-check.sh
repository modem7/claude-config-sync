#!/bin/bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)

# ================================================================
# syntax-check.sh — Automatic Syntax Validation After Edits
# ================================================================
# PURPOSE:
#   Runs syntax checks immediately after Claude Code edits or
#   writes a file. Catches syntax errors before they propagate
#   into downstream failures.
#
# SUPPORTED LANGUAGES:
#   .py    — python -m py_compile
#   .sh    — bash -n
#   .bash  — bash -n
#   .json  — jq empty (or Python's json when jq is missing)
#   .yaml  — python3 yaml.safe_load (needs PyYAML and Python 3.11+)
#   .yml   — python3 yaml.safe_load (needs PyYAML and Python 3.11+)
#   .js    — node --check (if node installed)
#   .ts    — tsc --noEmit (an installed tsc, never the project's) [EXPERIMENTAL]
#
# TRIGGER: PostToolUse
# MATCHER: "Edit|Write"
#
# DESIGN PHILOSOPHY:
#   - Never blocks (always exit 0) — reports errors but doesn't
#     prevent the edit from completing
#   - Silent on success — only speaks up when something is wrong
#   - Fails open — if a checker isn't installed, silently skips
#
# BORN FROM:
#   Countless sessions where Claude Code introduced a syntax error,
#   continued working for 10+ tool calls, then hit a wall when
#   trying to run the broken file. Catching it immediately saves
#   context window and frustration.
# ================================================================

. "$(dirname "${BASH_SOURCE[0]}")/lib-json.sh" 2>/dev/null || { echo "$(basename "$0"): lib-json.sh missing, check skipped" >&2; exit 0; }
INPUT=$(cat)
FILE_PATH=$(json_get tool_input.file_path "$INPUT")

# No file path = nothing to check
if [[ -z "$FILE_PATH" || ! -f "$FILE_PATH" ]]; then
    exit 0
fi

EXT="${FILE_PATH##*.}"

# PATH without anything the project could have put there, for node and tsc (and
# whatever their launchers look up): no empty or relative entry, nothing under a
# node_modules, no version manager's shim (it can run the project's choice), and
# nothing inside the project. That is the outermost folder with a .git around the
# session, the file and CLAUDE_PROJECT_DIR (a submodule or a nested worktree is
# part of it), or the folder itself. A .git in HOME or above does not count, or a
# global install under HOME would be lost.
# Builtins only: an external command here would be found on the unfiltered PATH.
# It moves between folders, so call it only inside $( ).
safe_path() {
    local start=$PWD dir file walk root entry home manager out="" roots=() CDPATH=
    shopt -s nocasematch
    cd -P "$HOME" 2>/dev/null && home=$PWD
    file=${FILE_PATH//\\//}
    [[ "$file" == */* ]] || file="./$file"
    for dir in . "${file%/*}/" "${CLAUDE_PROJECT_DIR:-.}"; do
        cd "$start" && cd -P "$dir" 2>/dev/null || continue
        root=$PWD walk=$PWD
        while [[ -n "$walk" && "$home/" != "${walk%/}/"* ]]; do
            [[ -e "$walk/.git" ]] && root=$walk
            walk=${walk%/*}
        done
        [[ "$home/" == "${root%/}/"* ]] || roots+=("$root")
    done
    # A version manager moved from its usual folder is left out like a project.
    for manager in "${VOLTA_HOME:-}" "${ASDF_DATA_DIR:-}" "${MISE_DATA_DIR:-}" "${PROTO_HOME:-}"; do
        [[ -n "$manager" ]] && cd "$start" && cd -P "$manager" 2>/dev/null || continue
        [[ "$home/" == "${PWD%/}/"* ]] || roots+=("$PWD")
    done
    while IFS= read -r -d : entry; do
        [[ "$entry" == /* ]] || continue
        cd -P "$entry" 2>/dev/null || continue
        case "$PWD/" in
            */node_modules/*|*/shims/*|*/volta/*|*/.volta/*|*/.asdf/*) continue ;;
        esac
        for root in ${roots[@]+"${roots[@]}"}; do
            [[ "$PWD/" == "${root%/}/"* ]] && continue 2
        done
        out="${out:+$out:}$entry"
    done <<<"$PATH:"
    printf '%s' "$out"
}

case "$EXT" in
    py)
        # -I: do not import modules from the project's folder
        if python3 -I -m py_compile "$FILE_PATH" 2>&1; then
            :  # silent on success
        else
            echo "SYNTAX ERROR (Python): $FILE_PATH" >&2
        fi
        ;;
    sh|bash)
        if bash -n "$FILE_PATH" 2>&1; then
            :
        else
            echo "SYNTAX ERROR (Shell): $FILE_PATH" >&2
        fi
        ;;
    json)
        if ! JSON_ERR=$(json_file_valid "$FILE_PATH"); then
            echo "SYNTAX ERROR (JSON): $FILE_PATH" >&2
            [[ -n "$JSON_ERR" ]] && printf '%s\n' "$JSON_ERR" | tail -1 >&2
        fi
        ;;
    yaml|yml)
        # -P keeps the project's folder off the import path and -E ignores a
        # PYTHONPATH that names it, so a yaml.py there does not run. Not -I: that
        # would also hide a PyYAML from pip install --user. Filtering sys.path in
        # the code is too late: Python 3.13+ imports linecache before it runs.
        # -P needs Python 3.11; an older python3 skips the check.
        if python3 -E -P -c "import yaml" 2>/dev/null; then
            if python3 -E -P -c "
import yaml, sys
with open(sys.argv[1], \"rb\") as f:
    yaml.safe_load(f)
" "$FILE_PATH" 2>&1; then
                :
            else
                echo "SYNTAX ERROR (YAML): $FILE_PATH" >&2
            fi
        fi
        ;;
    js)
        SAFE=$(safe_path)
        if NODE=$(PATH="$SAFE" command -v node); then
            if PATH="$SAFE" "$NODE" --check "$FILE_PATH" 2>&1; then
                :
            else
                echo "SYNTAX ERROR (JavaScript): $FILE_PATH" >&2
            fi
        fi
        ;;
    ts)
        # EXPERIMENTAL. Only a tsc installed outside the project: npx would run the
        # one in its node_modules, which is the project's own code.
        SAFE=$(safe_path)
        if TSC=$(PATH="$SAFE" command -v tsc); then
            rc=0
            out=$(PATH="$SAFE" "$TSC" --noEmit "$FILE_PATH" 2>&1) || rc=$?
            # TypeScript 6 refuses a named file beside a tsconfig.json (TS5112).
            # Older releases do not know --ignoreConfig, so pass it only then. 6 also
            # loads no @types unless asked, which would flag valid Node code.
            if [[ "$out" == *"error TS5112:"* ]]; then
                rc=0
                out=$(PATH="$SAFE" "$TSC" --noEmit --ignoreConfig --types '*' "$FILE_PATH" 2>&1) || rc=$?
            fi
            if [[ -n "$out" ]]; then
                printf '%s\n' "$out"
            fi
            if ((rc != 0)); then
                echo "SYNTAX ERROR (TypeScript) [experimental]: $FILE_PATH" >&2
            fi
        fi
        ;;
    *)
        # Unknown extension — skip silently
        ;;
esac

exit 0
