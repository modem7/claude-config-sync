#!/bin/bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)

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
# MATCHER: "Bash|PowerShell"
#
# WHAT IT BLOCKS (exit 2):
#   - rm -rf / rm -r on root, home, or parent paths (/, ~, .., /home, /etc)
#   - recursive delete of /root, /opt, $HOME, $USERPROFILE, a drive root or the
#     Windows Users folder (/c/Users, C:/Users), also with $IFS as the separator
#   - a recursive delete on the line after a comment that ends in a backslash,
#     or after a line that ends in an even number of them
#   - git reset --hard
#   - git checkout / git switch with --force, -f or --discard-changes
#   - git clean -fd / git clean -fdx
#   - chmod -R 777 on sensitive paths
#   - find ... -delete on broad patterns
#   PowerShell tool: a recursive Remove-Item (any alias, cmd rd /s, del /s) of a
#   drive root, home, the Users folder, the current folder or a parent; one with
#   -Force unless every target is a safe directory or a literal scratchpad path;
#   and the git commands above.
#
# WHAT IT ALLOWS (exit 0):
#   - rm -rf on specific project subdirectories (node_modules, dist, build)
#   - deleting a literal path below the session scratchpad
#     (.../Temp/claude/<...>/scratchpad/<name>), when every other command on the
#     line only reads or makes folders
#   - git reset --soft, git reset HEAD
#   - rm -rf written inside quotes for a command that only reads or prints
#   - All non-destructive commands
#   The safe-directory exception applies to each target of a recursive delete:
#   one sensitive target blocks the whole command.
#
# LIMITS (PowerShell): a recursive delete without -Force of a target it cannot
#   work out (a variable, pipeline input) passes, as do Get-ChildItem -Recurse |
#   Remove-Item -Force and [IO.Directory]::Delete. See also lib-powershell.sh.
#
# CONFIGURATION:
#   CC_ALLOW_DESTRUCTIVE=1 — disable this guard (not recommended)
#   CC_SAFE_DELETE_DIRS — colon-separated list of safe-to-delete dirs
#     default: "node_modules:dist:build:.cache:__pycache__:coverage:.next:.nuxt:tmp"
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
if printf '%s' "$COMMAND" | grep -qE "[rR][mM](\\.[eE][xX][eE])?\\s.*--no-preserve-root"; then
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
DELETE_TARGET='/$|/\s|/[^a-z]|/home|/etc|/usr|/var|/mnt|~/|~\s*$|\.\./|\.\.\s*$|\.\s*$|\./\s*$'
DELETE_RE="rm\s+(-[rf]+\s+)*($DELETE_TARGET)"

# Spellings the two checks below miss (#358), checked only after them, so this
# can only block more:
#   - the target ends at shell syntax: (rm -rf ..), ..; or .. 2>/dev/null
#   - a quoted "rm" after an expansion or env -S: $1'rm', env -S'rm'
#   - rm.exe, in any case
# Prints the form that matched.
#
# An unset variable expands to nothing: $1r'm' and $x$y'rm' both run rm.
# Only directly before rm, so that "$dir"/* keeps its target.
strip_empty_expansions() {
    printf '%s' "$1" |
        LC_ALL=C sed -E 's/(\$([0-9@*#?!$-]|[A-Za-z_][A-Za-z0-9_]*|\{[^}]*\})["'\''\\]*)*(\$[0-9@*#?!$-]["'\''\\]*|\$([A-Za-z_][A-Za-z0-9_]*|\{[^}]*\})["'\''\\]+)([rR]["'\''\\]*[mM])/\5/g'
}
RM_WORD='[rR][mM](\.[eE][xX][eE])?'
disguised_delete() {
    local kept text re form end quote="[\"']"
    end='\s*[]);&|<>`]|\s+(#|[0-9]+[<>])|\\+[nrtfv0-4x]'
    end="$quote*(~|\.\.?)/?($end|$quote+(\s|[;&|)]|$))"
    re="(^|[^[:alnum:]_-]|-[[:alnum:]]*S)$RM_WORD$quote*\s+(-[rf]+\s+|--no-preserve-root\s+)*($DELETE_TARGET|$end)"
    kept=$(strip_empty_expansions "$1")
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

# The checks above read only the first target, know only -r and -f, and apply the
# safe-directory exception to the whole line. This one reads every word after each
# recursive delete and applies the exception to each target on its own. It runs
# besides them, so it can only block more.
# Reads one simple command per line. Exit 0 means a sensitive target was found.
# With $1 set to 1, --cached and -- are not honoured.
sensitive_target_in_segments() {
    LC_ALL=C awk -v safe="$SAFE_DIRS" -v strict="${1:-0}" '
    function is_safe(name,    i, n, dir) {
        n = split(safe, dir, ":")
        for (i = 1; i <= n; i++) {
            sub(/^\//, "", dir[i])
            sub(/\/$/, "", dir[i])
            if (dir[i] != "" && index("/" name "/", "/" dir[i] "/")) return 1
        }
        return 0
    }
    function rooted(path) {
        return path ~ /^\/($|[^a-z])/ || path ~ /^\/(home|etc|usr|var|mnt)/ || path ~ /^~($|\/)/ || path ~ /^\.\.\//
    }
    # /root, /opt, the home variables, a drive root and the Windows Users folder.
    function protected_root(path,    low) {
        low = tolower(path)
        return path ~ /^\/(root|opt)($|[^A-Za-z0-9_-])/ ||
            path ~ /^[$][{]?(HOME|USERPROFILE)($|[^A-Za-z0-9_])/ ||
            low ~ /^\/[a-z](\/\**)?$/ || low ~ /^\/[a-z]\/users($|[^a-z0-9_-])/ ||
            low ~ /^[a-z]:(\/*\**$|\/*users($|[^a-z0-9_-]))/ ||
            # A glob that can take the protected folder with it.
            low ~ /^([a-z]:|\/[a-z]\/)\/*(u(s(e(rs?)?)?)?)?[*?[]/ || path ~ /^\/(r[o?]?[o?]?|o[p?]?)[*?[]/
    }
    # ${HOME:-x} is $HOME: a safe name or a brace inside it must not count.
    function bare(path,    var) {
        while (match(path, /[$][{][^{}]*[}]/)) {
            var = substr(path, RSTART, RLENGTH) ~ /^[$][{](HOME|USERPROFILE)[^A-Za-z0-9_]/ ? "$HOME" : "$V"
            path = substr(path, 1, RSTART - 1) var substr(path, RSTART + RLENGTH)
        }
        return path
    }
    # Its own check beside the rules in sensitive(), so it can only add blocks.
    function protected_target(path,    real, tail) {
        # The same cut in the middle of a word, as in {dist,${HOME:-a b}}.
        if (match(path, /[$][{](HOME|USERPROFILE)[^A-Za-z0-9_}]/) && substr(path, RSTART) !~ /[}]/) return 1
        gsub(/\\+/, "/", path)
        gsub(/\/\/+/, "/", path)
        while (sub(/\/\.\//, "/", path)) {}
        real = landing(path)
        if (!protected_root(path) && !protected_root(real)) return 0
        if (path ~ /(^|\/)\.\.(\/\*?)?$/) return 1
        # ${HOME:-a b} unquoted is cut at the space: with no clean end, no name excuses it.
        if (path ~ /^[$][{](HOME|USERPROFILE)[^A-Za-z0-9_}]/ && path !~ /^[$][{][A-Z]+[^{}]*[}]/) return 1
        tail = path
        sub(/^.*\.\.\//, "", tail)
        return !is_safe(tail)
    }
    # Where the path lands once each name/.. pair is taken out.
    function landing(path) {
        while (match(path, /[^\/]+\/\.\.\//)) {
            if (substr(path, RSTART, RLENGTH) == "../../") break
            path = substr(path, 1, RSTART - 1) substr(path, RSTART + RLENGTH)
        }
        return path
    }
    function sensitive(path,    real, tail) {
        if (protected_target(path)) return 1
        gsub(/\/\/+/, "/", path)
        while (sub(/\/\.\//, "/", path)) {}
        # ./../x is ../x. Only before a dot name: ./~ is a folder called ~.
        while (path ~ /^\.\/\.\.?(\/|$)/) sub(/^\.\//, "", path)
        # Ends at . or .. , or takes everything beside it with a glob straight
        # after .. : no safe name excuses that.
        if (path ~ /^\.(\/\*?)?$/ || path ~ /(^|\/)\.\.(\/\*?)?$/ ||
            path ~ /(^|\/)\.\.\/\.?(\*|\?|\[[^]\/]*\])[*?]*(\/\*)*\/?$/)
            return 1
        # After a .. only what follows the last one can excuse the path.
        tail = path
        sub(/^.*\.\.\//, "", tail)
        if (path ~ /(^|\/)\.\.\/\.\.\// && !is_safe(tail)) return 1
        real = landing(path)
        if (!rooted(path) && !rooted(real)) return 0
        return !is_safe(tail)
    }
    # The shell makes one word per alternative of {a,b}.
    # Braces multiply, so past a budget no real cleanup needs, call it sensitive.
    function any_sensitive(path,    pre, post, alt, i, n) {
        if (!match(path, /\{[^{}]*,[^{}]*\}/) || substr(path, RSTART - 1, 1) == "$")
            return sensitive(path)
        pre = substr(path, 1, RSTART - 1)
        post = substr(path, RSTART + RLENGTH)
        n = split(substr(path, RSTART + 1, RLENGTH - 2), alt, ",")
        for (i = 1; i <= n; i++) if (--budget < 0 || any_sensitive(pre alt[i] post)) return 1
        return 0
    }
    {
        seen = 0; recursive = 0; options_done = 0; cached = 0; git = 0; count = 0
        budget = 256
        for (i = 1; i <= NF; i++) {
            word = $i
            if (!seen) {
                sub(/^-[A-Za-z]*S/, "", word)
                sub(/.*\//, "", word)
                if (tolower(word) ~ /^git(\.exe)?$/) git = 1
                if (tolower(word) ~ /^rm(\.exe)?$/) seen = 1
                continue
            }
            if (word ~ /^#/) break
            if (!strict && !options_done && word == "--") { options_done = 1; continue }
            if (!options_done && word ~ /^-./) {
                if (word ~ /^-[A-Za-z]*[rR]/ || word ~ /^--r/ || word == "--no-preserve-root") recursive = 1
                if (word == "--cached") cached = 1
                continue
            }
            target[++count] = word
        }
        # git rm --cached leaves the files on disk.
        if (!recursive || (git && cached && !strict)) next
        for (i = 1; i <= count; i++) {
            short = bare(target[i])
            if (any_sensitive(target[i]) || (short != target[i] && any_sensitive(short))) { found = 1; exit }
        }
    }
    END { exit !found }'
}

# The words as the shell would group them: a quoted string stays one word, and a
# command substitution becomes X, so neither can hide the targets after it.
# With $2 set to 1, quotes inside a substitution are read. An apostrophe in a
# heredoc there never closes, so the caller checks both readings. With $3 set
# to 1, a # there is never a comment: ${x:- #} is not one.
shell_words() {
    printf '%s' "$1" | LC_ALL=C awk -v single="'" -v aware="$2" -v literal="${3:-0}" '
    { text = text $0 "\n" }
    END {
        length_of = length(text)
        starts_word = 1
        for (i = 1; i <= length_of; i++) {
            c = substr(text, i, 1)
            if (quote != single) {
                word_start = at_start
                at_start = 0
                escaped = 0
                if (c == "\\") { c = substr(text, ++i, 1); escaped = 1 }
                # In $'\''..'\'' a backslash escapes, unlike in other single quotes.
                if (quote == "ansi") {
                    if (!escaped && c == single) { quote = ""; continue }
                    if (c ~ /[[:space:]();&|<>#`]/) c = "_"
                    printf "%s", c
                    continue
                }
                if (!escaped && backtick) { if (c == "`") backtick = 0; continue }
                # A quoted bracket does not open or close a substitution.
                if (depth) {
                    # A line continuation vanishes, so it changes no state.
                    if (escaped && c == "\n") { at_start = word_start; continue }
                    if (inner != "") { if (c == inner && (!escaped || inner == single)) inner = "" }
                    else if (aware == 1 && !escaped && (c == "\"" || c == single)) inner = c
                    # A # is a comment only where a word starts: not in a\ #, but in (#.
                    else if (!escaped && c == "#" && word_start && !literal) {
                        while (i < length_of && substr(text, i + 1, 1) != "\n") i++
                    }
                    else {
                        if (!escaped && c == "(") depth++
                        else if (!escaped && c == ")") depth--
                        at_start = !escaped && c ~ /[[:space:];&|()<>]/
                    }
                    continue
                }
                # $$ is one word, so the quote after it is an ordinary one.
                if (!escaped && c == "$" && substr(text, i + 1, 1) == "$") { printf "$$"; i++; starts_word = 0; continue }
                if (!escaped && quote == "" && c == "$" && substr(text, i + 1, 1) == single) { quote = "ansi"; i++; continue }
                if (!escaped && quote == "" && c == "#" && starts_word) {
                    while (i < length_of && substr(text, i + 1, 1) != "\n") i++
                    continue
                }
                starts_word = !escaped && quote == "" && c ~ /[[:space:];&|()]/
                if (!escaped && c == "`") { backtick = 1; printf "X"; continue }
                if (!escaped && substr(text, i + 1, 1) == "(" && (c == "$" || (quote == "" && (c == "<" || c == ">")))) {
                    depth = 1; at_start = 1; i++; printf "X"; continue
                }
                if (!escaped && c == "\"") { quote = quote == c ? "" : c; continue }
                if (!escaped && quote == "" && c == single) { quote = c; continue }
                # A lone \; ends the command that find -exec runs.
                if (escaped && c == ";" && substr(text, i - 2, 1) == " ") escaped = 0
                if ((escaped || quote != "") && c ~ /[[:space:]();&|<>#`]/) c = "_"
            } else {
                if (c == single) { quote = ""; continue }
                if (c ~ /[[:space:]();&|<>#`]/) c = "_"
            }
            printf "%s", c
        }
        # Something left open means the words above cannot be trusted.
        exit (quote != "" || depth > 0 || backtick > 0)
    }'
}

# A heredoc body is data: an apostrophe or bracket in it must not change how the
# lines around it are read. Only an extra reading, so a wrong guess hides nothing.
without_heredoc_bodies() {
    printf '%s\n' "$1" | LC_ALL=C awk -v single="'" '
    {
        line = $0
        sub(/\r$/, "", line)
        if (first < last) {
            if (dash[first + 1]) sub(/^\t+/, "", line)
            if (line == end[first + 1]) first++
            next
        }
        print
        gsub(/<<</, " ", line)
        while (match(line, /<<-?[[:blank:]]*[^[:space:];&|<>()0-9=-][^[:space:];&|<>()]*/)) {
            word = substr(line, RSTART + 2, RLENGTH - 2)
            line = substr(line, RSTART + RLENGTH)
            tabs = sub(/^-/, "", word)
            sub(/^[[:blank:]]+/, "", word)
            gsub(/["\\]/, "", word)
            gsub(single, "", word)
            end[++last] = word
            dash[last] = tabs
        }
    }
    # A terminator never seen: the << was probably not a heredoc.
    END { exit first < last }'
}

drop_redirects() {
    LC_ALL=C sed -E 's/&?[0-9]*[<>]+[&|]?[[:blank:]]*[^][:blank:];&|()<>`]*/ /g'
}

recursive_delete_of_sensitive_target() {
    local text bare form quoted unquoted body open=0 lost=0 q=0 u=0 trusted=1
    local body_quoted="" body_unquoted="" flat="" joined="" literal
    # Most commands name no delete at all: spare them the processes below.
    [[ "$1" =~ [rR][\"\'\\]*[mM] ]] || return 1
    text=$(strip_empty_expansions "$1")
    quoted=$(shell_words "$text" 1) || q=1
    unquoted=$(shell_words "$text" 0) || u=1
    open=$((q | u))
    # Lost only when both readings fail: a quoted ( or # inside $(...) upsets one.
    lost=$((q & u))
    literal=$(shell_words "$text" 1 1) || true
    if [[ "$text" == *'<<'* ]]; then
        body=$(without_heredoc_bodies "$text") || trusted=0
        q=0 u=0
        body_quoted=$(shell_words "$body" 1) || q=1
        body_unquoted=$(shell_words "$body" 0) || u=1
        (( trusted )) && lost=$((q & u))
    fi
    text=${text//[\"\']/}
    bare=${text//\\/}
    # When a reading ran off the end, fail closed: read on past brackets to the
    # end of each command.
    (( open )) && flat=$(printf '%s' "$bare" | LC_ALL=C tr '()<>`' '     ')
    # Both still lost without the heredoc bodies: a ; & | or # may be quoted, so also
    # read each whole line as one command.
    (( lost )) && joined=$(printf '%s' "$bare" | LC_ALL=C tr '();&|<>`#' '         ')
    # The last form turns the escapes printf reads as line ends into line ends.
    for form in "$quoted" "$unquoted" "$body_quoted" "$body_unquoted" "$literal" "$flat" "$text" "$bare" \
        "$(printf '%s' "$text" | LC_ALL=C sed -E 's/\\+(n|r|012|x0[aA])/\n/g')"; do
        printf '%s\n' "$form" |
            drop_redirects |
            LC_ALL=C tr ';&|()<>`' '\n\n\n\n\n\n\n\n' |
            sensitive_target_in_segments && return 0
    done
    [[ -n "$joined" ]] && printf '%s\n' "$joined" | sensitive_target_in_segments 1 && return 0
    return 1
}

# rm -rf${IFS}/root is three words to the shell. Prints the command with each
# $IFS, and a $9 or $@ glued after it, as a space.
split_on_ifs() {
    printf '%s' "$1" |
        LC_ALL=C sed -E ':a
s/\$\{IFS([^A-Za-z0-9_}][^}]*)?\}(\$([0-9@*]|\{[0-9@*]\}))*/ /
ta
s/\$IFS(\$([0-9@*]|\{[0-9@*]\}))+/ /
ta
s/\$IFS([^A-Za-z0-9_]|$)/ \1/
ta'
}

# A session's own temporary files are safe to delete. A safe path is a literal
# absolute one below .../Temp/claude/<...>/scratchpad/, with no link along it.
scratch_path_is_safe() {
    local path=${1//\\//} current i
    local -a parts
    # No segment ends with a dot: that covers . and .. and names Windows trims.
    [[ "$path" =~ \.(/|$) ]] && return 1
    IFS=/ read -ra parts <<< "$path"
    current=${parts[0]}
    for (( i = 1; i < ${#parts[@]}; i++ )); do
        current+="/${parts[i]}"
        [[ -L "$current" ]] && return 1
    done
    return 0
}

# True only when the whole line is a plain cleanup of scratchpad files: every
# command on it is an rm of safe paths, or one that only reads or makes folders.
# Anything else, including a command that could make a link, is checked as usual.
delete_is_only_scratchpad() {
    local text segment word found=0 targets
    local seg='[A-Za-z0-9._~+-]+' plain quoted root
    local -a words
    text=${COMMAND//$'\r\n'/$'\n'}
    [[ "$text" == *$'\\\n'* ]] && return 1
    text=$(printf '%s' "$text" |
        LC_ALL=C sed -E 's@(^|[[:blank:]])(2>&1|2?>/dev/null)([[:blank:];&|]|$)@\1\3@g') || return 1
    # No expansion, substitution, glob, redirect or comment anywhere.
    case $text in
        *[\$\`\(\)\{\}\<\>\#\*\?\[]*) return 1 ;;
    esac
    root="([A-Za-z]:)?(/$seg)*/AppData/Local/Temp/claude"
    plain="^$root(/$seg)+/scratchpad(/$seg)+\$"
    # Only a quoted path may use backslashes: unquoted, the shell drops them.
    quoted=${plain//\//[\\/]}
    # Splitting inside quotes only splits more, and each piece must still pass.
    while IFS= read -r segment; do
        IFS=$' \t' read -ra words <<< "$segment"
        (( ${#words[@]} )) || continue
        case ${words[0]} in
            cd | ls | pwd | echo | mkdir | grep | head | tail | wc) continue ;;
            rm) ;;
            *) return 1 ;;
        esac
        targets=0
        for word in "${words[@]:1}"; do
            [[ "$word" =~ ^(-[rRfv]+|--)$ ]] && continue
            if [[ ! "$word" =~ $plain ]]; then
                [[ "$word" == \"*\" || "$word" == \'*\' ]] && (( ${#word} > 2 )) || return 1
                word=${word:1:${#word}-2}
                [[ "$word" =~ $quoted ]] || return 1
            fi
            scratch_path_is_safe "$word" || return 1
            targets=1
            found=1
        done
        (( targets )) || return 1
    done <<< "${text//[;&|]/$'\n'}"
    (( found ))
}

# Says what would pass, so a blocked command is not retried or worked around.
allowed_routes() {
    echo "" >&2
    echo "Scratchpad files: run rm on its own, with literal absolute paths, forward slashes and no trailing slash." >&2
    echo "Only writing or mentioning a delete: use the Write tool (Grep to search) instead." >&2
}

block_sensitive_delete() {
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
    allowed_routes
    exit 2
}

# A line does not continue when its backslash ends a comment, or when it ends in
# an even number of them: the next line runs. Prints the command with those lines
# apart and every other continuation joined, and fails when there is no such
# line. A # inside quotes is taken for a comment too, which can only block more.
split_false_continuations() {
    local line current="" trail split=1 comment='(^|[[:blank:];&|()])#'
    while IFS= read -r line || [[ -n "$line" ]]; do
        current+=$line
        if [[ "$current" == *\\ ]]; then
            trail=${current##*[!\\]}
            if (( ${#trail} % 2 == 1 )) && [[ ! "$current" =~ $comment ]]; then
                current=${current%\\}
                continue
            fi
            # All of them: one left behind would join the lines again.
            current=${current%"$trail"}
            split=0
        fi
        printf '%s\n' "$current"
        current=""
    done <<< "${1//$'\r'/}"
    printf '%s' "$current"
    return "$split"
}

# Every delete check, on one reading of the command. Exits 2 on a block.
check_deletes() {
    local COMMAND=$1
    DELETE_CMD=""
    DISGUISED=0
    QUOTED_ONLY=1
    if ! delete_is_only_quoted_text && ! delete_is_only_scratchpad; then
        QUOTED_ONLY=0
        continuation=$'\\\n'
        # Quoted, so the backslash is literal and not a pattern escape.
        # jq on Windows returns CRLF, so drop CR before looking for continuations.
        stripped=${COMMAND//$'\r'/}
        stripped=${stripped//"$continuation"/}
        joined=$stripped
        stripped=${stripped//[\"\'\\]/}
        # The unbounded match also hits "platform /home", and a reread has its
        # continued lines joined already, so there it needs a word boundary.
        if printf '%s' "$COMMAND" | grep -qE "${2:+(^|[^[:alnum:]_-])}$DELETE_RE"; then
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

        (( SAFE == 0 )) && block_sensitive_delete
    fi
    if (( QUOTED_ONLY == 0 )) && recursive_delete_of_sensitive_target "$joined"; then
        block_sensitive_delete
    fi
    # A second reading, so it can only block more.
    if (( QUOTED_ONLY == 0 )) && [[ "$joined" == *IFS* ]] &&
        recursive_delete_of_sensitive_target "$(split_on_ifs "$joined")"; then
        block_sensitive_delete
    fi
}

# --- The PowerShell tool ---
# Its commands are read by lib-powershell.sh, not by the Bash checks below. Only
# text handed to bash, wsl, ssh, docker or podman goes on to those.
PS_DRIVE='([a-z]:|/[a-z]|/mnt/[a-z]|%(systemdrive|homedrive)%|\$env:(systemdrive|homedrive))'
PS_HOME_RE="^(~|\\\$home|\\\$env:(userprofile|home)|%userprofile%|$PS_DRIVE?(\\\$env:homepath|%homepath%)|$PS_DRIVE?/(users|home)(/[^/]+)?|/(root|etc|usr|var|opt|mnt))\$"
PS_CWD_RE='^(\.|\$pwd|\$\((pwd|gl|get-location)\))(\.path)?$'

# Sets PATH_NORM: lower case, forward slashes, and . and name/.. taken out.
ps_normalise() {
    local p=${1,,} part i
    local -a parts=() out=()
    p=${p//\\//}
    p=${p#*filesystem::}
    p=${p#//[?.]/}
    IFS=/ read -ra parts <<< "$p"
    for i in "${!parts[@]}"; do
        part=${parts[i]}
        [[ -z "$part" && $i -gt 0 || "$part" == . ]] && continue
        if [[ "$part" == .. ]] && (( ${#out[@]} )) && [[ "${out[-1]}" != .. ]]; then
            # The parent of a drive root is the root.
            [[ -z "${out[-1]}" || "${out[-1]}" == ?: ]] || unset 'out[-1]'
            continue
        fi
        out+=("$part")
    done
    PATH_NORM=$(IFS=/; printf '%s' "${out[*]}")
    [[ -n "$PATH_NORM" ]] || { [[ "$p" == /* ]] && PATH_NORM=/ || PATH_NORM=.; }
}

ps_is_safe_dir() {
    local dir
    local -a dirs
    IFS=: read -ra dirs <<< "${SAFE_DIRS,,}"
    for dir in "${dirs[@]}"; do
        dir=${dir#/}; dir=${dir%/}
        [[ -n "$dir" && "/$1/" == *"/$dir/"* ]] && return 0
    done
    return 1
}

# A drive root, home, the Users folder, the current folder or a parent.
ps_is_protected() {
    local p=$1 last=${1##*/}
    if [[ "$last" == *[*?[]* ]]; then
        if [[ "$p" != */* ]]; then
            [[ "$last" =~ ^[*?.]+$ ]] && return 0
        else
            # A glob takes what is in the folder above it.
            p=${p%/*}
            [[ "$last" =~ ^[*?.]+$ || "$p" != .* ]] || return 1
        fi
    fi
    [[ -z "$p" || "$p" == / || "$p" =~ ^$PS_DRIVE$ || "$p" =~ $PS_HOME_RE || "$p" =~ $PS_CWD_RE ]] && return 0
    # C:\U*\name
    [[ "$p" =~ ^$PS_DRIVE/[^/]*[*?[][^/]*(/[^/]+)?$ ]] && return 0
    [[ "$p" == .. || "$p" == ../* ]] && ! ps_is_safe_dir "${p##*../}" && return 0
    return 1
}

# May be deleted with -Recurse -Force: a safe directory or a scratchpad path,
# written out in full.
ps_is_expendable() {
    local seg='[A-Za-z0-9._~+-]+' raw=${1//\\//}
    [[ "$raw" == *[\$%@\(\{]* ]] && return 1
    ps_is_safe_dir "$PATH_NORM" && return 0
    raw=${raw%/}
    [[ "$raw" =~ ^([A-Za-z]:)?(/$seg)*/AppData/Local/Temp/claude(/$seg)+/scratchpad(/$seg)+$ ]] &&
        scratch_path_is_safe "$raw"
}

ps_block() {
    log_block "$1"
    echo "BLOCKED: $2" >&2
    echo "" >&2
    echo "Command: $COMMAND" >&2
    echo "" >&2
    echo "$3" >&2
    exit 2
}

# The arguments of Remove-Item, one of its aliases, or cmd's rd and del.
ps_check_delete() {
    local word low recurse=0 force=0 skip=0 value=0 expendable=1 target
    local -a targets=()
    for word in "$@"; do
        if (( skip )); then skip=0; value=1; continue; fi
        # After a comma: more of the option's value, or one more target.
        if [[ "$word" == $'\x1e'* ]]; then
            (( value )) && continue
            word=${word:1}
        fi
        value=0
        low=${word,,}
        case "$low" in
            -r*:\$false | -fo*:\$false) ;;
            # rm.exe -rf
            -rf* | -fr*) recurse=1; force=1 ;;
            -r | -r[e:]* | --recursive) recurse=1 ;;
            -f | -fo* | --force) force=1 ;;
            -pa*:* | -l*:* | -ps*:*) targets+=("${word#*:}") ;;
            -*:*) value=1 ;;
            -fi* | -i | -in* | -ex* | -e | -ea | -er* | -ev | -wa | -warn* | -wv | -ov | -ob | -out* | -pv | -cr* | -s | -st*) skip=1 ;;
            -*) ;;
            # Splatted options cannot be seen.
            @*) recurse=1; force=1; targets+=("$word") ;;
            *)
                # The switches of rd and del, also run together: /s/q
                if [[ "$low" =~ ^(/[sqfpa](:[a-z-]*)?)+$ ]]; then
                    [[ "$low" == */s* ]] && recurse=1
                    [[ "$low" == */q* ]] && force=1
                else
                    targets+=("$word")
                fi ;;
        esac
    done
    (( recurse )) || return 0
    # No target: it comes down the pipeline.
    (( ${#targets[@]} )) || expendable=0
    for target in ${targets[@]+"${targets[@]}"}; do
        ps_normalise "$target"
        ps_is_protected "$PATH_NORM" && ps_block "rm on sensitive path" \
            "recursive delete of a drive root, home, the current folder or a parent." \
            "Name the specific folder to delete instead."
        ps_is_expendable "$target" || expendable=0
    done
    (( force && ! expendable )) && ps_block "PowerShell destructive command" \
        "Remove-Item with -Recurse and -Force." \
        "Allowed targets: a build folder (${SAFE_DIRS//:/, }) or a full literal path below the session scratchpad, with no variable. Otherwise drop -Force or name single files."
    return 0
}

# git clean with -n or --dry-run deletes nothing, even with -f. Only when every
# word is a form known here: another option could take the -n as its value.
ps_is_dry_clean() {
    local word dry=0
    for word in "$@"; do
        case "$word" in
            --) break ;;
            --dry-run) dry=1 ;;
            -*)
                [[ "$word" =~ ^-[dfiqxXn]+$ ]] || return 1
                [[ "$word" == *n* ]] && dry=1 ;;
            *[\$@%\(\)\{\}]*) return 1 ;;
        esac
    done
    (( dry ))
}

ps_check_git() {
    local sub word listed=0
    # The words of a comma list. lib-powershell.sh also prints it as one word.
    [[ "$*" == *$'\x1e'* ]] && listed=1
    set -- "${@#$'\x1e'}"
    while (( $# )); do
        case "$1" in
            -C | -c | --git-dir | --work-tree | --namespace) shift; (( $# )) && shift ;;
            -*) shift ;;
            *) break ;;
        esac
    done
    (( $# )) || return 0
    sub=$1; shift
    [[ "$sub" == clean ]] && (( ! listed )) && ps_is_dry_clean "$@" && return 0
    for word in "$@"; do
        [[ "$word" == -- ]] && (( ! listed )) && return 0
        case "$sub:$word" in
            reset:--hard) ps_block "git reset --hard" "git reset --hard discards all uncommitted changes." \
                "Consider: git stash, or git reset --soft to keep changes staged." ;;
            clean:--f* | clean:-[!-]*[fd]* | clean:-[fd]*) ps_block "git clean" "git clean removes untracked files permanently." \
                "Consider: git clean -n (dry run) first to see what would be deleted." ;;
            checkout:--force | switch:--force | checkout:-f | switch:-f | checkout:--discard-changes | switch:--discard-changes)
                ps_block "git checkout/switch --force" "git checkout/switch with --force discards uncommitted changes." \
                    "Consider: git stash before switching, or use git switch without --force." ;;
        esac
    done
    return 0
}

# Leaves in BASH_TEXT what bash, wsl, ssh, docker or podman would run.
ps_check() {
    local lines line name text
    local -a words
    BASH_TEXT=""
    lines=$(ps_commands words "$COMMAND") || return 1
    while IFS= read -r line; do
        IFS=$'\x1f' read -ra words <<< "$line"
        name=${words[0],,}
        case "$name" in
            remove-item | ri | rm | rmdir | rd | del | erase) ps_check_delete "${words[@]:1}" ;;
            rd/* | rmdir/* | del/* | erase/*) ps_check_delete "/${name#*/}" "${words[@]:1}" ;;
            git) ps_check_git "${words[@]:1}" ;;
            bash | sh | zsh)
                text="${words[*]:1}"
                [[ "$text" =~ ^(-[a-z-]+\ )*-[a-z]*c\ (.*)$ ]] && text=${BASH_REMATCH[2]}
                BASH_TEXT+=$text$'\n' ;;
            ssh | docker | podman) BASH_TEXT+="$name ${words[*]:1}"$'\n' ;;
        esac
    done <<< "$lines"
}

if is_powershell "$INPUT"; then
    { . "$(dirname "${BASH_SOURCE[0]}")/lib-powershell.sh" && ps_check; } ||
        { echo "BLOCKED: $(basename "$0") cannot read this PowerShell command (lib-powershell.sh or awk failed)." >&2; exit 2; }
    [[ -n "$BASH_TEXT" ]] || exit 0
    COMMAND=$BASH_TEXT
fi

check_deletes "$COMMAND"
# A second reading, so it can only block more.
if [[ "$COMMAND" == *\\*$'\n'* ]] && reread=$(split_false_continuations "$COMMAND"); then
    check_deletes "$reread" reread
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
if printf '%s' "$COMMAND" | grep -qE 'chmod\s+(-R\s+)?777\s+(/|~|\.)'; then
    echo "BLOCKED: chmod 777 on broad path is a security risk." >&2
    echo "" >&2
    echo "Command: $COMMAND" >&2
    exit 2
fi

# --- Check 5: find -delete on broad patterns ---
if printf '%s' "$COMMAND" | grep -qE 'find\s+(/|~|\.\.)\s.*-delete'; then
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
    allowed_routes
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