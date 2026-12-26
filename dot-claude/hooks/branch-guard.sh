#!/bin/bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)

# ================================================================
# branch-guard.sh — Branch Push Protector
# ================================================================
# PURPOSE:
#   Prevents accidental git push to main/master branches AND
#   blocks force-push on ALL branches without explicit approval.
#
#   Force-pushes rewrite history and can destroy teammates' work.
#   Protected branch pushes bypass code review.
#
# TRIGGER: PreToolUse
# MATCHER: "Bash|PowerShell"
#
# HOW IT CHECKS:
#   1. If any line starts with "git push", the whole command is
#      checked with the original broad patterns (so a protected
#      branch name elsewhere in such a command can block it). This
#      backstops step 2. The one exception: the base branch given to
#      "gh pr create" or "gh pr edit" (--base, -B) is ignored.
#   2. Every git push anywhere in the command is then found with a
#      small quote-aware scan and its own arguments are checked.
#      This covers pushes after ; && || | & or a newline, inside
#      ( ) $( ) ` ` { }, after env assignments, wrappers (command,
#      env, sudo, time, nice, nohup, timeout, exec), keywords
#      (then, do), git global options (-C, -c, --git-dir ...),
#      a path such as /usr/bin/git, bash/sh -c '...', eval, and
#      a heredoc fed to bash/sh. Quoted text is only scanned
#      where it runs (sh -c, eval, "$( )").
#
# WHAT IT BLOCKS (exit 2):
#   - git push origin main/master (any protected branch)
#   - refspecs aimed at one: HEAD:main, refs/heads/main, +main
#   - git push --all / --branches, glob refspecs (include main)
#   - git push --force, -f, --force-with-lease, --mirror
#   - a +refspec (force push of that ref)
#
# WHAT IT ALLOWS (exit 0):
#   - git push origin feature-branch (non-force)
#   - git push -u origin feature-branch
#   - All other git commands
#   - All non-git commands, and text that only mentions git push
#
# LIMITS: a guard against accidents, not a sandbox. It cannot see
#   the branch a bare "git push" or "HEAD" uses, refspecs held in
#   variables, aliases, scripts run from files, text piped into a
#   shell (echo ... | bash), xargs/find -exec, ssh host '...', or
#   deliberately obfuscated commands, or $_ after a "gh pr"
#   base-branch option. A heredoc body is scanned
#   only when a shell is named on its line.
#   A PowerShell command is first rewritten as Bash lines, so the
#   same checks run on it; lib-powershell.sh lists what it misses.
#
# CONFIGURATION:
#   CC_PROTECT_BRANCHES — colon-separated list of protected branches
#     default: "main:master"
#   CC_ALLOW_FORCE_PUSH=1 — disable force-push protection
# ================================================================
set -euo pipefail
set +x

. "$(dirname "${BASH_SOURCE[0]}")/lib-json.sh" || { echo "BLOCKED: $(basename "$0") cannot load lib-json.sh, so it cannot read the command. Run claude-sync.sh sync or restore dot-claude/hooks/lib-json.sh." >&2; exit 2; }
INPUT=$(cat)
COMMAND=$(json_get tool_input.command "$INPUT")

if [[ -z "$COMMAND" ]]; then
    exit 0
fi

# PowerShell: check the same commands written as Bash.
if is_powershell "$INPUT"; then
    { . "$(dirname "${BASH_SOURCE[0]}")/lib-powershell.sh" && COMMAND=$(ps_commands bash "$COMMAND"); } ||
        { echo "BLOCKED: $(basename "$0") cannot read this PowerShell command (lib-powershell.sh or awk failed)." >&2; exit 2; }
fi

# jq on Windows writes CRLF, which would break a backslash-newline.
# The raw text is checked too: bash does end a line at a real CR.
RAW=$COMMAND
COMMAND=${COMMAND//$'\r'/}
BOTH=$COMMAND
[[ "$RAW" == "$COMMAND" ]] || BOTH=$RAW$'\n'$COMMAND

# Nothing to do unless the word "push" appears somewhere.
case "$COMMAND" in
    *push*) ;;
    *) exit 0 ;;
esac

PROTECTED="${CC_PROTECT_BRANCHES:-main:master}"
IFS=':' read -ra BRANCHES <<< "$PROTECTED"

block_force() {
    echo "BLOCKED: Force push detected." >&2
    echo "" >&2
    echo "Command: $COMMAND" >&2
    echo "" >&2
    echo "Force push rewrites remote history and can destroy" >&2
    echo "other people's work. This is almost never what you want." >&2
    echo "" >&2
    echo "If you truly need to force push, set CC_ALLOW_FORCE_PUSH=1" >&2
    exit 2
}

block_protected() {
    echo "BLOCKED: Attempted push to protected branch." >&2
    echo "" >&2
    echo "Command: $COMMAND" >&2
    echo "" >&2
    echo "Protected branches: $PROTECTED" >&2
    echo "" >&2
    echo "Push to a feature branch first, then create a pull request." >&2
    exit 2
}

# ---------------------------------------------------------------
# Part 1: original whole-command checks (unchanged patterns).
# Here-strings, not pipes: grep -q can SIGPIPE a printf.
# ---------------------------------------------------------------
if grep -qE '^\s*git\s+push' <<< "$BOTH"; then
    if [[ "${CC_ALLOW_FORCE_PUSH:-0}" != "1" ]]; then
        if grep -qE 'git\s+push\s+.*(-f\b|--force\b|--force-with-lease\b)' <<< "$BOTH"; then
            block_force
        fi
    fi
    # Drop a PR's base-branch option, only where "gh pr create|edit"
    # starts a command and nothing but plain or quoted words lie between.
    checked=$BOTH
    gh_pr='(^|[;&|])([[:space:]]*gh[[:space:]]+pr[[:space:]]+(create|edit)'
    gh_pr+='([[:space:]]+("[^"$`\\]*"|'"'"'[^'"'"']*'"'"'|[^][:space:];&|()<>$`\\"'"'"']+))*)'
    for branch in ${BRANCHES[@]+"${BRANCHES[@]}"}; do
        re=$(sed 's/[][\\.*^$+?(){}|#]/\\&/g' <<< "$branch") || continue
        # A failed sed keeps the text as it was, so the check still runs.
        out=$(sed -E "s#${gh_pr}[[:space:]]+(--base|-B)[ =]${re}([[:space:];&|]|\$)#\1\2\6#g" <<< "$checked") && checked=$out
    done
    for branch in ${BRANCHES[@]+"${BRANCHES[@]}"}; do
        if grep -qwE "origin\s+${branch}|${branch}\s|${branch}$" <<< "$checked"; then
            block_protected
        fi
    done
fi

# ---------------------------------------------------------------
# Part 2: find each git push invocation and check its arguments.
# ---------------------------------------------------------------
export LC_ALL=C

ASSIGN_RE='^[A-Za-z_][A-Za-z0-9_]*\+?='
SCAN_POS=0
# 0: a substitution splits the command. 1: it is one word of it.
AS_WORD=0
SUBST=$'\001'

is_shell() {
    case "${1##*/}" in
        bash|sh|zsh|dash|ksh|bash.exe|sh.exe) return 0 ;;
    esac
    return 1
}

# Arguments of one "git push": force flags and target refs.
check_push() {
    local force=0 prot=0 haverepo=0 endopts=0 a r dst b
    local -a pos=()
    while (( $# )); do
        a=$1; shift
        if (( ! endopts )); then
            case "$a" in
                --) endopts=1; continue ;;
                --force|--force-with-lease|--force-with-lease=*) force=1; continue ;;
                --mirror) force=1; prot=1; continue ;;
                --all|--branches) prot=1; continue ;;
                --repo=*) haverepo=1; continue ;;
                --repo|--push-option|--receive-pack|--exec)
                    [[ "$a" == --repo ]] && haverepo=1
                    if (( $# )); then shift; fi
                    continue ;;
                --*) continue ;;
                -?*)
                    # Short cluster: letters up to -o, whose value
                    # is the rest of the word or the next word.
                    a=${a#-}
                    while [[ -n "$a" ]]; do
                        case "$a" in
                            f*) force=1 ;;
                            o) if (( $# )); then shift; fi; break ;;
                            o*) break ;;
                        esac
                        a=${a#?}
                    done
                    continue ;;
            esac
        fi
        pos+=("$a")
    done
    # The first positional is the remote, unless --repo named it.
    local start=1
    (( haverepo )) && start=0
    local k=0
    for r in ${pos[@]+"${pos[@]}"}; do
        k=$((k + 1))
        (( k <= start )) && continue
        [[ "$r" == +* ]] && force=1
        r=${r#+}
        dst=${r##*:}
        case "$dst" in
            refs/*) ;;
            heads/*) dst=refs/$dst ;;
            *) dst=refs/heads/$dst ;;
        esac
        for b in ${BRANCHES[@]+"${BRANCHES[@]}"}; do
            [[ -z "$b" ]] && continue
            [[ "$dst" == "refs/heads/$b" ]] && prot=1
            # A glob refspec (refs/heads/*) covers the branch too.
            # shellcheck disable=SC2053
            [[ "$dst" == *'*'* && "refs/heads/$b" == $dst ]] && prot=1
        done
    done
    if (( force )) && [[ "${CC_ALLOW_FORCE_PUSH:-0}" != "1" ]]; then
        block_force
    fi
    if (( prot )); then
        block_protected
    fi
    return 0
}

# "git [global options] push ...".
check_git() {
    while (( $# )); do
        case "$1" in
            -C|-c|--git-dir|--work-tree|--namespace|--config-env|--super-prefix)
                shift
                if (( $# )); then shift; fi ;;
            -*) shift ;;
            *) break ;;
        esac
    done
    if (( $# )) && [[ "$1" == push ]]; then
        shift
        check_push "$@"
    fi
    return 0
}

# "bash [options] -c 'string'": scan the string.
check_shell() {
    local depth=$1 hasc=0
    shift
    while (( $# )); do
        case "$1" in
            -o|+o|-O|+O|--rcfile|--init-file)
                shift
                if (( $# )); then shift; fi
                continue ;;
            --) shift; break ;;
            --*) shift; continue ;;
            -*|+*)
                [[ "$1" == -*c* ]] && hasc=1
                # A cluster ending in o or O (-euo) takes the next word.
                if [[ "$1" == *[oO] ]]; then
                    shift
                    if (( $# )); then shift; fi
                else
                    shift
                fi
                continue ;;
        esac
        break
    done
    if (( hasc )) && (( $# )); then
        scan "$1" 0 $((depth + 1)) ""
    fi
    return 0
}

# One simple command, as words with quotes removed.
check_cmd() {
    local depth=$1 w
    shift
    while (( $# )); do
        if [[ "$1" =~ $ASSIGN_RE || "$1" == "$SUBST" ]]; then
            shift; continue
        fi
        w=${1##*/}
        case "$w" in
            then|do|else|elif|if|while|until|'!'|'{'|'}'|builtin|nohup)
                shift ;;
            command|exec|time|env|sudo|doas|nice|timeout)
                shift
                while (( $# )) && [[ "$1" == -* ]]; do
                    case "$w:$1" in
                        sudo:-[ugCDhprtUT]|doas:-[uC]|env:-[uCS]|nice:-n|timeout:-[sk]|time:-[fo]|exec:-a)
                            shift ;;
                        sudo:--user|sudo:--group|sudo:--host|sudo:--prompt|sudo:--chdir|sudo:--close-from|sudo:--role|sudo:--type|sudo:--other-user|sudo:--command-timeout|sudo:--chroot)
                            shift ;;
                        env:--unset|env:--chdir|env:--split-string|timeout:--signal|timeout:--kill-after|nice:--adjustment|time:--format|time:--output)
                            shift ;;
                    esac
                    if (( $# )); then shift; fi
                done
                if [[ "$w" == timeout ]] && (( $# )); then shift; fi ;;
            *) break ;;
        esac
    done
    (( $# )) || return 0
    w=${1##*/}
    shift
    case "$w" in
        git|git.exe) check_git "$@" ;;
        eval) (( depth < 8 )) && scan "$*" 0 $((depth + 1)) "" ;;
        *) if is_shell "$w" && (( depth < 8 )); then check_shell "$depth" "$@"; fi ;;
    esac
    return 0
}

# Quote-aware scan of $1 from index $2. $4 is "" (to the end), ")"
# or "`" (stop at the matching close). Sets SCAN_POS past the end.
# Separators: ; & | newline ( ) `. Redirections are dropped.
# Heredoc bodies are skipped, or scanned when a shell is named on
# the same line (bash <<EOF, sudo bash <<EOF, cat <<EOF | bash).
# $5=1 means the whole scan is arithmetic, $(( )).
scan() {
    local s=$1 i=$2 depth=$3 stop=$4 arith_all=${5:-0}
    local n=${#s} c nc q="" word="" inword=0 kind="" pdepth=0 blk="" boff=-1000
    local op j line rest cmp body pos k arith=0 line_shell=0
    local -a words=() hd_delim=() hd_strip=()

    flush_word() {
        if (( inword )); then
            case "$kind" in
                redir) ;;
                heredoc|heredoc-)
                    if [[ "$word" =~ ^[A-Za-z_] ]]; then
                        hd_delim+=("$word")
                        if [[ "$kind" == heredoc- ]]; then hd_strip+=(1); else hd_strip+=(0); fi
                    fi ;;
                *)
                    words+=("$word")
                    if is_shell "$word"; then line_shell=1; fi ;;
            esac
            kind=""
        fi
        word=""
        inword=0
    }
    end_cmd() {
        flush_word
        kind=""
        if (( ${#words[@]} )); then
            check_cmd "$depth" "${words[@]}"
        fi
        words=()
    }
    # At a newline: skip (or scan) pending heredoc bodies.
    skip_heredocs() {
        if (( ${#hd_delim[@]} == 0 )); then
            line_shell=0
            return 0
        fi
        pos=$((i + 1))
        k=0
        body=""
        # One read loop over the rest keeps this linear.
        while (( k < ${#hd_delim[@]} && pos < n )) && IFS= read -r line; do
            pos=$((pos + ${#line} + 1))
            cmp=$line
            if (( hd_strip[k] )); then
                cmp=${line#"${line%%[!$'\t']*}"}
            fi
            cmp=${cmp%$'\r'}
            if [[ "$cmp" == "${hd_delim[k]}" ]]; then
                if (( line_shell )) && (( depth < 8 )); then
                    scan "$body" 0 $((depth + 1)) ""
                fi
                body=""
                k=$((k + 1))
            else
                body+="$line"$'\n'
            fi
        done <<< "${s:pos}"
        # No closing delimiter: the body runs to the end.
        if (( k < ${#hd_delim[@]} )) && (( line_shell )) && (( depth < 8 )); then
            scan "$body" 0 $((depth + 1)) ""
        fi
        hd_delim=(); hd_strip=(); line_shell=0
        (( pos > n )) && pos=$n
        i=$((pos - 1))
    }

    while (( i < n )); do
        # Read through a 512-byte window: ${s:i:1} on a long
        # string costs O(length) per call in bash.
        if (( i < boff || i >= boff + 500 )); then
            blk=${s:i:512}
            boff=$i
        fi
        c=${blk:i-boff:1}
        nc=${blk:i-boff+1:1}

        # Inside quotes.
        if [[ -n "$q" ]]; then
            case "$q" in
                "'")
                    if [[ "$c" == "'" ]]; then q=""; else word+=$c; fi ;;
                "\$'")
                    if [[ "$c" == "\\" ]]; then
                        word+=$nc; i=$((i + 1))
                    elif [[ "$c" == "'" ]]; then
                        q=""
                    else
                        word+=$c
                    fi ;;
                '"')
                    case "$c" in
                        '"') q="" ;;
                        "\\")
                            case "$nc" in
                                '"'|"\\"|'$'|'`') word+=$nc; i=$((i + 1)) ;;
                                $'\n') i=$((i + 1)) ;;
                                *) word+=$c ;;
                            esac ;;
                        '$')
                            if [[ "$nc" == "(" ]]; then
                                # "$((" is arithmetic: no heredocs there.
                                if [[ "${blk:i-boff+2:1}" == "(" ]]; then j=1; else j=0; fi
                                scan "$s" $((i + 2)) "$depth" ")" "$j"
                                i=$((SCAN_POS - 1))
                                word+="_"
                            else
                                word+=$c
                            fi ;;
                        '`')
                            scan "$s" $((i + 1)) "$depth" '`'
                            i=$((SCAN_POS - 1))
                            word+="_" ;;
                        *) word+=$c ;;
                    esac ;;
            esac
            i=$((i + 1))
            continue
        fi

        case "$c" in
            "\\")
                if [[ "$nc" != $'\n' ]]; then
                    word+=$nc; inword=1
                fi
                i=$((i + 2))
                continue ;;
            "'") q="'"; inword=1 ;;
            '"') q='"'; inword=1 ;;
            '$')
                if [[ "$nc" == "'" ]]; then
                    q="\$'"; inword=1; i=$((i + 1))
                elif [[ "$nc" == "(" ]] && (( AS_WORD )); then
                    if [[ "${blk:i-boff+2:1}" == "(" ]]; then j=1; else j=0; fi
                    scan "$s" $((i + 2)) "$depth" ")" "$j"
                    word+=$SUBST; inword=1
                    i=$SCAN_POS
                    continue
                elif [[ "$nc" == '"' || "$nc" == "(" ]]; then
                    :
                else
                    word+=$c; inword=1
                fi ;;
            ' '|$'\t'|$'\r') flush_word ;;
            $'\n')
                end_cmd
                skip_heredocs ;;
            ';'|'|') end_cmd ;;
            '&')
                if [[ "$nc" == ">" ]]; then
                    flush_word
                    kind=redir
                    i=$((i + 1))
                    [[ "${blk:i-boff+1:1}" == ">" ]] && i=$((i + 1))
                else
                    end_cmd
                fi ;;
            '(')
                end_cmd
                pdepth=$((pdepth + 1))
                # "((" opens arithmetic until its parens close.
                if (( arith == 0 )) && [[ "$nc" == "(" ]]; then
                    arith=$pdepth
                fi ;;
            ')')
                end_cmd
                if [[ "$stop" == ")" ]] && (( pdepth == 0 )); then
                    SCAN_POS=$((i + 1))
                    return 0
                fi
                (( pdepth > 0 )) && pdepth=$((pdepth - 1))
                (( arith > pdepth )) && arith=0 ;;
            '`')
                if (( AS_WORD )) && [[ "$stop" != '`' ]]; then
                    scan "$s" $((i + 1)) "$depth" '`'
                    word+=$SUBST; inword=1
                    i=$SCAN_POS
                    continue
                fi
                end_cmd
                if [[ "$stop" == '`' ]]; then
                    SCAN_POS=$((i + 1))
                    return 0
                fi ;;
            '<'|'>')
                # In arithmetic these are operators, not redirections.
                if (( arith || arith_all )); then
                    word+=$c; inword=1
                    i=$((i + 1))
                    continue
                fi
                # A bare number before it is a file descriptor.
                if (( inword )) && [[ "$word" =~ ^[0-9]+$ ]]; then
                    word=""; inword=0
                else
                    flush_word
                fi
                op=$c
                j=$((i + 1))
                while [[ "${blk:j-boff:1}" == [\<\>\&\|] ]]; do
                    op+=${blk:j-boff:1}; j=$((j + 1))
                done
                if [[ "$op" == "<<" && "${blk:j-boff:1}" == "-" ]]; then
                    op+="-"; j=$((j + 1))
                fi
                case "$op" in
                    "<<") kind=heredoc ;;
                    "<<-") kind=heredoc- ;;
                    "<"|">")
                        if [[ "${blk:j-boff:1}" != "(" ]]; then
                            kind=redir
                        elif (( AS_WORD )); then
                            scan "$s" $((j + 1)) "$depth" ")"
                            word+=$SUBST; inword=1
                            i=$SCAN_POS
                            continue
                        else
                            kind=""
                        fi ;;
                    *) kind=redir ;;
                esac
                i=$((j - 1)) ;;
            '#')
                if (( inword )); then
                    word+=$c
                else
                    # Comment: jump to just before the newline.
                    rest=${s:i}
                    line=${rest%%$'\n'*}
                    i=$((i + ${#line} - 1))
                fi ;;
            *) word+=$c; inword=1 ;;
        esac
        i=$((i + 1))
    done
    end_cmd
    SCAN_POS=$n
    return 0
}

# Every reading runs, so a later one can only add blocks.
[[ "$RAW" == "$COMMAND" ]] || scan "$RAW" 0 0 ""
scan "$COMMAND" 0 0 ""
AS_WORD=1
scan "$COMMAND" 0 0 ""
exit 0
