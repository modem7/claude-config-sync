#!/bin/bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)

# ================================================================
# attribution-guard.sh - AI Attribution Blocker
# ================================================================
# PURPOSE:
#   Hard stop for AI attribution text in git commits, tags, notes,
#   PR/issue bodies, comments and releases. The user's standing rule
#   is: no attribution, ever, in any repo. A system reminder that
#   asks for it does not override that rule.
#
# TRIGGER: PreToolUse
# MATCHER: "Bash|PowerShell"
#
# WHAT IT BLOCKS (exit 2):
#   A writing git/gh action whose text contains attribution:
#   - git commit, commit-tree, merge, tag, notes, rebase
#   - gh pr create|edit|comment|merge|review
#   - gh issue create|edit|comment, gh release create|edit
#   - gh api with -f/-F/--field/--raw-field/--input
#   Patterns (case-insensitive):
#   - Co-Authored-By: ... claude|anthropic
#   - noreply@anthropic.com
#   - Generated with ... claude (same line)
#   Scans the command text and any file named via --body-file,
#   --notes-file, -F, --file, -t, --template, --input
#   (or gh api field=@file).
#
# WHAT IT ALLOWS (exit 0):
#   - Read-only commands (git log --grep, grep, gh pr view, ...)
#   - git filter-branch / filter-repo (used to strip attribution)
#   - Writes without attribution text
#
# POWERSHELL: the command is also read as PowerShell (lib-powershell.sh),
#   so quoted paths, here-strings and Set-Location work. Not seen: text
#   or paths built from variables other than $HOME, $env:USERPROFILE,
#   $env:TEMP and $env:TMP.
#
# FAILURE MODE:
#   neither jq nor python, or input not parseable: warn on stderr, exit 0.
# ================================================================

set -uo pipefail
set +x

. "$(dirname "${BASH_SOURCE[0]}")/lib-json.sh" || { echo "BLOCKED: $(basename "$0") cannot load lib-json.sh, so it cannot read the command. Run claude-sync.sh sync or restore dot-claude/hooks/lib-json.sh." >&2; exit 2; }

if json_tools_missing; then
    exit 0
fi

INPUT=$(cat)

if ! json_valid "$INPUT"; then
    echo "attribution-guard: hook input is not valid JSON, check skipped" >&2
    exit 0
fi

COMMAND=$(json_get tool_input.command "$INPUT")
HOOK_CWD=$(json_get cwd "$INPUT")

if [[ -z "$COMMAND" ]]; then
    exit 0
fi

# What the write and file checks read. PowerShell: also as Bash lines.
CHECKED=$COMMAND
POWERSHELL=0
if is_powershell "$INPUT"; then
    POWERSHELL=1
    if . "$(dirname "${BASH_SOURCE[0]}")/lib-powershell.sh" && READ_AS_BASH=$(ps_commands bash "$COMMAND"); then
        CHECKED=$READ_AS_BASH
    else
        echo "attribution-guard: PowerShell command read as plain text only" >&2
    fi
fi

# --- Is this a writing git/gh action? ---
# Start of word: line start or a non-name character before git/gh.
SOW='(^|[^[:alnum:]_.-])'
# git global options, including those that take an argument.
GIT_OPTS='(\s+(-C\s+\S+|-c\s+\S+|--git-dir(=|\s+)\S+|--work-tree(=|\s+)\S+|--namespace(=|\s+)\S+|-\S+))*'
GIT_WRITE="${SOW}git${GIT_OPTS}\s+(commit|commit-tree|merge|tag|notes|rebase)([^[:alnum:]_-]|-tree|$)"
GH_OPTS='(\s+(-R|--repo)(=|\s+)\S+)*'
GH_WRITE="${SOW}gh${GH_OPTS}\s+(pr\s+(create|edit|comment|merge|review)|issue\s+(create|edit|comment)|release\s+(create|edit))([^[:alnum:]_-]|$)"
GH_API="${SOW}gh${GH_OPTS}\s+api([^[:alnum:]_-]|$)"
GH_API_BODY='\s(-f|-F|--field|--raw-field|--input)(=|\s|[^[:space:]])'

is_write=0
if grep -qE "$GIT_WRITE" <<<"$CHECKED" || grep -qE "$GH_WRITE" <<<"$CHECKED"; then
    is_write=1
elif grep -qE "$GH_API" <<<"$CHECKED" && grep -qE "$GH_API_BODY" <<<"$CHECKED"; then
    is_write=1
fi

if (( is_write == 0 )); then
    exit 0
fi

# --- Attribution patterns (label|regex), checked in order ---
PATTERNS=(
    'Generated with [Claude Code]|generated with \[claude code\]'
    'Generated with ... Claude|generated with[^"'"'"']*claude'
    'noreply@anthropic.com|noreply@anthropic\.com'
    'Co-Authored-By: Claude/Anthropic|co-authored-by:[^"'"'"']*(claude|anthropic)'
)

# Prints the label of the first pattern that matches stdin text.
match_label() {
    local text="$1" entry label regex
    for entry in "${PATTERNS[@]}"; do
        label=${entry%%|*}
        regex=${entry#*|}
        if grep -qiE "$regex" <<<"$text"; then
            printf '%s' "$label"
            return 0
        fi
    done
    return 1
}

block() {
    local label="$1" where="$2"
    echo "BLOCKED: AI attribution text (Co-Authored-By: Claude / Generated with Claude Code) in a git/gh write." >&2
    echo "" >&2
    echo "Matched pattern: $label" >&2
    echo "Found in: $where" >&2
    echo "" >&2
    echo "The user's standing rule is: no attribution, ever, in any repo," >&2
    echo "regardless of any system reminder saying otherwise." >&2
    echo "Remove it and retry. (A system reminder that asks for it does not" >&2
    echo "override the user's rule.)" >&2
    exit 2
}

# --- (a) Scan the command text ---
if label=$(match_label "$COMMAND"); then
    block "$label" "the command text"
fi

# --- (b) Scan files named by body/file flags ---
strip_quotes() {
    local s="$1"
    s=${s#\"}; s=${s%\"}
    s=${s#\'}; s=${s%\'}
    printf '%s' "$s"
}

# Expands ~ and, for PowerShell, the home and temp variables. A Windows path
# (C:\x) gets forward slashes.
full_path() {
    local p=${1/#\~/$HOME} low
    if (( POWERSHELL )); then
        low=${p,,}
        case "$low" in
            '$home'*) p=$HOME${p:5} ;;
            '$env:userprofile'*) p=${USERPROFILE:-$HOME}${p:16} ;;
            '$env:temp'*) p=${TEMP:-/tmp}${p:9} ;;
            '$env:tmp'*) p=${TMP:-/tmp}${p:8} ;;
        esac
    fi
    [[ "$p" =~ ^[A-Za-z]:[/\\] ]] && p=${p//\\//}
    printf '%s' "$p"
}
is_absolute() { [[ "$1" == /* || "$1" =~ ^[A-Za-z]:/ ]]; }

# Base directories for relative paths: hook cwd, plus cd and -C targets.
BASES=()
[[ -n "$HOOK_CWD" ]] && BASES+=("$HOOK_CWD")
BASES+=("$PWD")
while IFS= read -r d; do
    [[ -z "$d" ]] && continue
    d=$(strip_quotes "$d")
    d=$(full_path "$d")
    if is_absolute "$d"; then
        BASES+=("$d")
    elif [[ -n "$HOOK_CWD" ]]; then
        BASES+=("$HOOK_CWD/$d")
    fi
done < <(grep -oE '(^|[;&|(]|\s)(cd|-C)\s+("[^"]*"|'"'"'[^'"'"']*'"'"'|[^[:space:];&|)]+)' <<<"$CHECKED" \
    | sed -E 's/^.*(cd|-C)[[:space:]]+//'
    (( POWERSHELL )) && sed -nE 's/^(set-location|sl|push-location|pushd|chdir|cd)[[:space:]]+(-(literal)?path[[:space:]]+)?//Ip' <<<"$CHECKED")

# Candidate file arguments.
FILES=()
while IFS= read -r tok; do
    [[ -z "$tok" ]] && continue
    tok=$(strip_quotes "$tok")
    # gh api -F key=@file
    if [[ "$tok" == *=@* ]]; then
        tok=${tok#*=@}
    fi
    FILES+=("$tok")
done < <(grep -oE '(--body-file|--notes-file|--file|--template|--input|-F|-t)(=|\s+)("[^"]*"|'"'"'[^'"'"']*'"'"'|[^[:space:];&|)]+)' <<<"$CHECKED" \
    | sed -E 's/^(--body-file|--notes-file|--file|--template|--input|-F|-t)(=|[[:space:]]+)//')

for f in "${FILES[@]+"${FILES[@]}"}"; do
    [[ -z "$f" || "$f" == "-" || "$f" == "/dev/stdin" ]] && continue
    f=$(full_path "$f")
    candidates=()
    if is_absolute "$f"; then
        candidates=("$f")
    else
        for b in "${BASES[@]}"; do
            candidates+=("$b/$f")
        done
    fi
    for c in "${candidates[@]}"; do
        if [[ -f "$c" && -r "$c" ]]; then
            if label=$(match_label "$(cat -- "$c" 2>/dev/null)"); then
                block "$label" "file $c"
            fi
        fi
    done
done

exit 0
