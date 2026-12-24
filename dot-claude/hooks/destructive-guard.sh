#!/bin/bash
# ================================================================
# destructive-guard.sh — Destructive Command Blocker
# ================================================================
# PURPOSE:
#   Blocks dangerous shell commands that can cause irreversible damage.
#   Catches rm -rf on sensitive paths, git reset --hard, git clean -fd,
#   and other destructive operations before they execute.
#
#   Built after a real incident where rm -rf on a pnpm project
#   followed NTFS junctions and deleted an entire C:\Users directory.
#   (GitHub Issue #36339)
#
# TRIGGER: PreToolUse
# MATCHER: "Bash"
#
# WHAT IT BLOCKS (exit 2):
#   - rm -rf / rm -r on root, home, or parent paths (/, ~, .., /home, /etc)
#   - git reset --hard
#   - git checkout / git switch with --force, -f or --discard-changes
#   - git clean -fd / git clean -fdx
#   - chmod -R 777 on sensitive paths
#   - find ... -delete on broad patterns
#
# WHAT IT ALLOWS (exit 0):
#   - rm -rf on specific project subdirectories (node_modules, dist, build)
#   - git reset --soft, git reset HEAD
#   - rm -rf written inside quotes for a command that only reads or prints
#   - All non-destructive commands
#
# CONFIGURATION:
#   CC_ALLOW_DESTRUCTIVE=1 — disable this guard (not recommended)
#   CC_SAFE_DELETE_DIRS — colon-separated list of safe-to-delete dirs
#     default: "node_modules:dist:build:.cache:__pycache__:coverage"
#
# NOTE: On Windows/WSL2, rm -rf can follow NTFS junctions (symlinks)
# and delete far more than intended. This guard is especially critical
# on WSL2 environments.
# ================================================================

. "$(dirname "${BASH_SOURCE[0]}")/lib-json.sh" || { echo "BLOCKED: $(basename "$0") cannot load lib-json.sh, so it cannot read the command. Run claude-sync.sh sync or restore dot-claude/hooks/lib-json.sh." >&2; exit 2; }
INPUT=$(cat)
COMMAND=$(json_get tool_input.command "$INPUT")

if [[ -z "$COMMAND" ]]; then
    exit 0
fi

# Allow override (not recommended)
if [[ "${CC_ALLOW_DESTRUCTIVE:-0}" == "1" ]]; then
    exit 0
fi

# Log function — records blocked commands for audit
log_block() {
    local reason="$1"
    local logfile="${CC_BLOCK_LOG:-$HOME/.claude/blocked-commands.log}"
    mkdir -p "$(dirname "$logfile")" 2>/dev/null
    echo "[$(date -Iseconds)] BLOCKED: $reason | cmd: $COMMAND" >> "$logfile" 2>/dev/null
}

# Safe directories that can be deleted
SAFE_DIRS="${CC_SAFE_DELETE_DIRS:-node_modules:dist:build:.cache:__pycache__:coverage:.next:.nuxt:tmp}"

# --- Check 0: --no-preserve-root ---
if printf '%s' "$COMMAND" | grep -qE "[rR][mM](\\.[eE][xX][eE])?\\s.*\\-\\-no-preserve-root"; then
    echo "BLOCKED: --no-preserve-root detected." >&2
    exit 2
fi

# A delete command that is only quoted text (a search pattern, a commit message)
# never runs. Allow that only when every command on the line just reads or prints
# its arguments, and nothing is left that could hide or execute one.
delete_is_only_quoted_text() {
    local bare segment plain
    # A quoted string becomes %, which cannot continue a variable name, so $'..'
    # stays visible. Inside double quotes a $ is literal before | ) or the quote.
    bare=$(printf '%s' "$COMMAND" |
        LC_ALL=C sed -z -E "s/'[^']*'|\"([^\"\$\`\\\\]|\\\\[^\`]|\\\$[|)])*\\\$?\"/%/g") || return 1
    bare=$(printf '%s' "$bare" |
        LC_ALL=C sed -E 's@(2>&1|2?>/dev/null)([[:blank:];&|]|$)@ \2@g') || return 1
    [[ -n "$bare" ]] || return 1
    # Only the $rev:path form of a variable: elsewhere it could build an option.
    printf '%s' "$bare" | LC_ALL=C sed -E 's/(^|[[:blank:]])\$[A-Za-z][A-Za-z0-9_]*:/\1V:/g' |
        LC_ALL=C grep -aqE '[][\\`$(){}<>#!"'\'']|\brm\b'
    # Only "no match" (1) continues: a match or a grep failure both block.
    (( $? == 1 )) || return 1
    # git log, show and diff can write their output, quoted text included, to a
    # file (--output, or a prefix of it).
    plain=${COMMAND//$'\r'/}
    plain=${plain//$'\\\n'/}
    plain=${plain//[\"\'\\]/}
    [[ "$plain" =~ git[[:space:]]+(log|show|diff) && "$plain" == *--ou* ]] && return 1
    # printf is not a reader: printf -v can run code and overwrite variables.
    while IFS= read -r segment; do
        [[ "$segment" =~ ^[[:space:]]*$ ]] && continue
        # An unquoted glob can expand to --output=<file>.
        [[ "$segment" =~ git[[:space:]]+(log|show|diff).*[*?] ]] && return 1
        # A one-letter variable set to a plain word cannot redirect any program.
        [[ "$segment" =~ ^[[:space:]]*[A-Za-z]=[A-Za-z0-9][A-Za-z0-9._]*[[:space:]]*$ ]] && continue
        [[ "$segment" =~ ^[[:space:]]*(cd|ls|cut|grep|egrep|fgrep|echo|head|tail|wc|git[[:space:]]+(commit|diff|log|show|status))([[:space:]]|$) ]] || return 1
    done <<< "${bare//[;&|]/$'\n'}" || return 1
    return 0
}

# --- Check 1: rm -rf on dangerous paths ---
# The shell drops quotes and backslashes, so "/home/x" and /ho\me/x are both
# /home/x. Check the command as written first, then without them, so this can
# only block more than the raw check. The second pass needs rm to start a word,
# or "confirm" . would read as confirm .
DELETE_TARGET='\/$|\/\s|\/[^a-z]|\/home|\/etc|\/usr|\/var|\/mnt|~\/|~\s*$|\.\.\/|\.\.\s*$|\.\s*$|\.\/\s*$'
DELETE_RE="rm\s+(-[rf]+\s+)*($DELETE_TARGET)"

# Spellings the two checks below miss (#358), checked only after them, so this
# can only block more:
#   - the target ends at shell syntax: (rm -rf ..), ..; or .. 2>/dev/null
#   - a quoted "rm" after an expansion or env -S: $1'rm', env -S'rm'
#   - rm.exe, in any case
# Prints the form that matched.
RM_WORD='[rR][mM](\.[eE][xX][eE])?'
disguised_delete() {
    local kept text re form end quote="[\"']"
    end='\s*[]);&|<>`]|\s+(#|[0-9]+[<>])|\\+[nrtfv0-4x]'
    end="$quote*(~|\.\.?)\/?($end|$quote+(\s|[;&|)]|$))"
    re="(^|[^[:alnum:]_-]|-[[:alnum:]]*S)$RM_WORD$quote*\s+(-[rf]+\s+|--no-preserve-root\s+)*($DELETE_TARGET|$end)"
    # An unset variable expands to nothing: $1r'm' and $x$y'rm' both run rm.
    # Only directly before rm, so that "$dir"/* keeps its target.
    kept=$(printf '%s' "$1" |
        LC_ALL=C sed -E 's/(\$([0-9@*#?!$-]|[A-Za-z_][A-Za-z0-9_]*|\{[^}]*\})["'\''\\]*)*(\$[0-9@*#?!$-]["'\''\\]*|\$([A-Za-z_][A-Za-z0-9_]*|\{[^}]*\})["'\''\\]+)([rR]["'\''\\]*[mM])/\5/g')
    text=${kept//[\"\']/}
    # Quotes kept for bash -c '..' _, backslashes kept for printf's \n, and
    # without either for r\m.
    for form in "$kept" "$text" "${text//\\/}"; do
        if printf '%s' "$form" | LC_ALL=C grep -aqE "$re"; then
            printf '%s' "$form"
            return 0
        fi
    done
    return 1
}

DELETE_CMD=""
DISGUISED=0
if ! delete_is_only_quoted_text; then
    continuation=$'\\\n'
    # Quoted, so the backslash is literal and not a pattern escape.
    # jq on Windows returns CRLF, so drop CR before looking for continuations.
    stripped=${COMMAND//$'\r'/}
    stripped=${stripped//"$continuation"/}
    joined=$stripped
    stripped=${stripped//[\"\'\\]/}
    if printf '%s' "$COMMAND" | grep -qE "$DELETE_RE"; then
        DELETE_CMD=$COMMAND
    elif printf '%s' "$stripped" | grep -qE "(^|[^[:alnum:]_-])$DELETE_RE"; then
        DELETE_CMD=$stripped
    else
        DELETE_CMD=$(disguised_delete "$joined") && DISGUISED=1
    fi
fi
if [[ -n "$DELETE_CMD" ]]; then
    # Exception: safe directories
    SAFE=0
    # The exception matches anywhere on the line, so a disguised delete of ..
    # would pass with 2>/tmp/err after it: those never get it.
    IFS=':' read -ra DIRS <<< "$SAFE_DIRS"
    (( DISGUISED )) && DIRS=()
    for dir in "${DIRS[@]}"; do
        if printf '%s' "$DELETE_CMD" | grep -qE "rm\s+.*${dir}\s*$|rm\s+.*${dir}/"; then
            SAFE=1
            break
        fi
    done

    # Check for mounted filesystems inside the target (NFS, Docker, bind mounts)
    # Why: GitHub #36640 — rm -rf on a dir with NFS mount deleted production data
    if (( SAFE == 0 )); then
        # Extract the target path from the rm command
        TARGET_PATH=$(printf '%s' "$DELETE_CMD" | grep -oP 'rm\s+(-[rf]+\s+)*\K\S+')
        if [ -n "$TARGET_PATH" ] && command -v findmnt &>/dev/null; then
            if findmnt -n -o TARGET --submounts "$TARGET_PATH" 2>/dev/null | grep -q .; then
                log_block "rm on path with mounted filesystem"
                echo "BLOCKED: Target contains a mounted filesystem (NFS, Docker, bind)." >&2
                echo "" >&2
                echo "Command: $COMMAND" >&2
                echo "" >&2
                echo "Unmount the filesystem first, then retry." >&2
                exit 2
            fi
        fi
    fi

    if (( SAFE == 0 )); then
        log_block "rm on sensitive path"
        echo "BLOCKED: rm on sensitive path detected." >&2
        echo "" >&2
        echo "Command: $COMMAND" >&2
        echo "" >&2
        echo "This command targets a sensitive directory that could cause" >&2
        echo "irreversible data loss. On WSL2, rm -rf can follow NTFS" >&2
        echo "junctions and delete far beyond the target directory." >&2
        echo "" >&2
        echo "If you need to delete a specific subdirectory, target it directly:" >&2
        echo "  rm -rf ./specific-folder" >&2
        exit 2
    fi
fi

# --- Check 2: git reset --hard ---
# Only match when git is the actual command, not inside strings/arguments
if printf '%s' "$COMMAND" | grep -qE '^\s*git\s+reset\s+--hard|;\s*git\s+reset\s+--hard|&&\s*git\s+reset\s+--hard|\|\|\s*git\s+reset\s+--hard'; then
    log_block "git reset --hard"
    echo "BLOCKED: git reset --hard discards all uncommitted changes." >&2
    echo "" >&2
    echo "Command: $COMMAND" >&2
    echo "" >&2
    echo "Consider: git stash, or git reset --soft to keep changes staged." >&2
    exit 2
fi

# --- Check 3: git clean -fd ---
if printf '%s' "$COMMAND" | grep -qE '^\s*git\s+clean\s+-[a-z]*[fd]|;\s*git\s+clean|&&\s*git\s+clean|\|\|\s*git\s+clean'; then
    log_block "git clean"
    echo "BLOCKED: git clean removes untracked files permanently." >&2
    echo "" >&2
    echo "Command: $COMMAND" >&2
    echo "" >&2
    echo "Consider: git clean -n (dry run) first to see what would be deleted." >&2
    exit 2
fi

# --- Check 4: chmod 777 on broad paths ---
if printf '%s' "$COMMAND" | grep -qE 'chmod\s+(-R\s+)?777\s+(\/|~|\.)'; then
    echo "BLOCKED: chmod 777 on broad path is a security risk." >&2
    echo "" >&2
    echo "Command: $COMMAND" >&2
    exit 2
fi

# --- Check 5: find -delete on broad patterns ---
if printf '%s' "$COMMAND" | grep -qE 'find\s+(\/|~|\.\.)\s.*-delete'; then
    echo "BLOCKED: find -delete on broad path risks mass deletion." >&2
    echo "" >&2
    echo "Command: $COMMAND" >&2
    echo "" >&2
    echo "Consider: find ... -print first to verify what matches." >&2
    exit 2
fi

# --- Check 6: sudo with dangerous commands ---
if printf '%s' "$COMMAND" | grep -qE '^\s*sudo\s+(rm\s+-[rf]|chmod\s+(-R\s+)?777|dd\s+if=|mkfs)'; then
    log_block "sudo with dangerous command"
    echo "BLOCKED: sudo with dangerous command detected." >&2
    echo "" >&2
    echo "Command: $COMMAND" >&2
    echo "" >&2
    echo "Running destructive commands with sudo amplifies the damage." >&2
    echo "Review the command carefully before proceeding." >&2
    exit 2
fi


# --- Check 7: PowerShell Remove-Item (Windows/WSL2) ---
# Real incident: GitHub #37331 — destroyed entire repo
# Skip if command is git commit (message text triggers false positive)
if printf '%s' "$COMMAND" | grep -qE '^\s*(git\s+commit|echo\s|printf\s|cat\s)'; then
    :  # string output commands mentioning PS commands are not destructive
elif printf '%s' "$COMMAND" | grep -qiE 'Remove-Item.*-Recurse.*-Force|Remove-Item.*-Force.*-Recurse|del\s+/s\s+/q|rd\s+/s\s+/q|rmdir\s+/s\s+/q'; then
    log_block "PowerShell destructive command"
    echo "BLOCKED: Destructive PowerShell command detected." >&2
    echo "" >&2
    echo "Command: $COMMAND" >&2
    echo "" >&2
    echo "Remove-Item with recursive force-delete can destroy entire directories" >&2
    echo "irreversibly. Target specific files instead." >&2
    exit 2
fi
# A force flag that belongs to a later command (git switch x && rm -f y) is not
# a forced checkout. Allow that only for a plain command line: anything that can
# hide a separator inside an argument stays blocked.
force_flag_is_elsewhere() {
    local quoted
    if printf '%s' "$COMMAND" | grep -aqE '[\\`$({]|>\||\bxargs\b'; then return 1; fi
    quoted=$(printf '%s' "$COMMAND" | grep -oE "\"[^\"]*\"|'[^']*'")
    if printf '%s' "$quoted" | grep -qE '[;&|]'; then return 1; fi
    ! printf '%s' "$COMMAND" | sed -E 's/[<>]&/>/g; s/&>/>/g' | tr ';&|' '\n\n\n' |
        LC_ALL=C grep -aE '(checkout|switch|\bco\b)' | LC_ALL=C grep -aqE -e '(--force\b|-f\b|--discard-changes\b)'
}

if printf '%s' "$COMMAND" | grep -qE '(^|;|&&|\|\|)\s*git\s+(checkout|switch)\s+.*(--force\b|-f\b|--discard-changes\b)' && ! force_flag_is_elsewhere; then
    log_block "git checkout/switch --force"
    echo "BLOCKED: git checkout/switch with --force discards uncommitted changes." >&2
    echo "" >&2
    echo "Command: $COMMAND" >&2
    echo "" >&2
    echo "Consider: git stash before switching, or use git switch without --force." >&2
    exit 2
fi

if printf '%s' "$COMMAND" | grep -qE '(sh|bash|zsh)\s+-c\s+'; then
    INNER=$(printf '%s' "$COMMAND" | sed -E "s/.*(sh|bash|zsh)\s+-c\s+['\"]//" | sed "s/['\"]*$//" )
    if echo "$INNER" | grep -qE 'rm\s+-[rf]*\s+[/~]|git\s+reset\s+--hard|git\s+clean\s+-[fd]+|mkfs\.|dd\s+if='; then
        echo "BLOCKED: Destructive command hidden in shell wrapper" >&2
        echo "" >&2
        echo "Detected: $INNER" >&2
        exit 2
    fi
fi
if printf '%s' "$COMMAND" | grep -qE '\|\s*(sh|bash)\s*$'; then
    if printf '%s' "$COMMAND" | grep -qE 'rm\s+-[rf]*\s+[/~]|git\s+reset\s+--hard|git\s+clean\s+-[fd]+'; then
        echo "BLOCKED: Destructive command piped to shell" >&2
        exit 2
    fi
fi
exit 0