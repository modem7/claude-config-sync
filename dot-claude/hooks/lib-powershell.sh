#!/bin/bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)

# Shared by the guard hooks: read a PowerShell command the way PowerShell does.
# Sourced only when the hook input came from the PowerShell tool.
#
#   ps_commands words TEXT  one simple command per line, words split by \x1f
#   ps_commands bash TEXT   the same as Bash lines: words quoted for Bash and
#                           backslash paths written with forward slashes
#   In "words", \x1e starts an argument of git or a delete that follows a comma.
#
# It handles both quote styles, here-strings, backtick escapes and line
# continuation, comments, redirects, ( ), $( ), { } and "$( )", and gives each
# nested command its own line. Assignments, "&" and keywords before a command
# are dropped, and a git.exe path becomes "git". The text given to iex,
# powershell -Command, cmd /c and Start-Process is read as commands too.
# $() stands for a value that cannot be known.
#
# LIMITS: it cannot see values held in variables (iex $s, & $cmd),
# -EncodedCommand, script files, new aliases, or .NET calls.

ps_commands() {
    printf '%s' "$2" | LC_ALL=C awk -v mode="$1" -v sq="'" '
    function flush() {
        if (inw) {
            if (skip) skip = 0
            else if (w != "--%") cmd = (n++ ? cmd US (listed ? CM : "") : "") (lead && w ~ /^[-@]/ ? QM : "") w
            listed = 0
        }
        w = ""; inw = lead = 0
    }
    # Prints text as a command for bash.
    function as_bash(text) {
        gsub(/[\r\n]+/, ";", text)
        print mode == "bash" ? "bash -c " quoted(text) : "bash" US "-c" US text
    }
    function endcmd(piped,    done) {
        flush()
        skip = 0
        done = cmd
        if (n) { ended[d]++; emit(cmd, prev) }
        # Every stage of the pipeline so far.
        prev = piped ? (prev == "" ? "" : prev US "\n" US) done : ""
        cmd = ""; n = 0; listed = 0
    }
    function open(kind) {
        d++
        s_cmd[d] = cmd; s_n[d] = n; s_w[d] = w; s_inw[d] = inw; s_q[d] = q
        s_prev[d] = prev; s_skip[d] = skip; s_list[d] = listed; s_lead[d] = lead; s_kind[d] = kind; ended[d] = 0
        cmd = ""; n = 0; w = ""; inw = 0; q = ""; prev = ""; skip = listed = lead = 0
    }
    function close_level(    inner, count, many, kind, list) {
        flush()
        inner = cmd; count = n; many = ended[d]; kind = s_kind[d]
        endcmd(0)
        cmd = s_cmd[d]; n = s_n[d]; w = s_w[d]; inw = s_inw[d]; q = s_q[d]
        prev = s_prev[d]; skip = s_skip[d]; listed = s_list[d]; lead = s_lead[d]
        d--
        if (kind == "{") { w = w "{}"; inw = 1; flush(); return }
        # (a,b) is a list too: every word after the first follows a comma.
        list = inner
        if (kind == "(" && w == "" && q == "" && count > 1) list = gsub(US CM, "", list) == count - 1
        else list = kind == "@"
        if (list && !many && count) {
            flush()
            cmd = n ? cmd US (listed ? CM : "") inner : inner
            n += count; listed = 0
            return
        }
        # One word in brackets is its own value: ($HOME). A bare name is a call.
        if (!many && count == 1) w = w (inner ~ /^[A-Za-z][A-Za-z-]*$/ ? "$(" inner ")" : inner)
        else w = w "$()"
        inw = 1
    }
    function shift_words(k,    i) {
        for (i = 1; i + k <= m; i++) { W[i] = W[i + k]; L[i] = L[i + k]; K[i] = K[i + k] }
        m = m > k ? m - k : 0
    }
    function base(word) {
        word = tolower(word)
        gsub(/\\/, "/", word)
        sub(/^.*\//, "", word)
        sub(/\.(exe|com)$/, "", word)
        return word
    }
    function known(name) {
        return name ~ /^(git|gh|cmd|bash|sh|zsh|wsl|ssh|docker|podman|pwsh|powershell|iex|invoke-expression|start-process|saps|start|remove-item|ri|rm|rmdir|rd|del|erase)$/
    }
    function is_prefix(x, full, least) { return length(x) >= least && index(full, x) == 1 }
    # A path with spaces stays one word; an argument string does not.
    function program(word) { return known(base(word)) ? base(word) : word }
    # The parameters of Start-Process that take a value, other than the program
    # and its arguments, from their shortest valid prefix, and their aliases.
    function takes_value(x) {
        return x ~ /^(verb|runas|rse|rsi|rso|ea|wa|infa|proga|ev|wv|iv|ov|ob|pv)$/ ||
            is_prefix(x, "windowstyle", 3) || is_prefix(x, "workingdirectory", 2) ||
            is_prefix(x, "credential", 2) || is_prefix(x, "environment", 2) ||
            is_prefix(x, "redirectstandarderror", 17) || is_prefix(x, "redirectstandardinput", 17) ||
            is_prefix(x, "redirectstandardoutput", 17) || is_prefix(x, "erroraction", 6) ||
            is_prefix(x, "errorvariable", 6) || is_prefix(x, "warningaction", 8) ||
            is_prefix(x, "warningvariable", 8) || is_prefix(x, "informationaction", 12) ||
            is_prefix(x, "informationvariable", 12) || is_prefix(x, "progressaction", 2) ||
            is_prefix(x, "outvariable", 4) || is_prefix(x, "outbuffer", 4) || is_prefix(x, "pipelinevariable", 2)
    }
    function queue(text) { if (text != "") Q[++qn] = text }
    # Words i..m as text to read again.
    function requeue(i,    k, word, text) {
        if (i > m) return
        if (i == m) { queue(W[i]); return }
        for (k = i; k <= m; k++) {
            word = W[k]
            if (word == "" || word ~ /[[:space:]]/) { gsub(sq, sq sq, word); word = sq word sq }
            text = text (k > i ? " " : "") word
        }
        queue(text)
        # The first word may be a path with a space, or half a command line.
        if (W[i] ~ /[[:space:]]/) {
            text = W[i]
            for (k = i + 1; k <= m; k++) text = text " " W[k]
            queue(text)
        }
    }
    function quoted(word,    opt) {
        gsub(/[\r\n]+/, " ", word)
        if (word ~ /^[A-Za-z0-9_.\/:=@%+,~^-]+$/) return word
        if (match(word, /^--[a-z-]+=/)) { opt = substr(word, 1, RLENGTH); word = substr(word, RLENGTH + 1) }
        gsub(sq, sq "\\" sq sq, word)
        return opt sq word sq
    }
    function is_switch(x) {
        return x ~ /^(nnw|lup|vb|db|wi|cf)$/ || is_prefix(x, "wait", 3) || is_prefix(x, "nonewwindow", 1) ||
            is_prefix(x, "passthru", 3) || is_prefix(x, "usenewenvironment", 1) || is_prefix(x, "loaduserprofile", 1) ||
            is_prefix(x, "verbose", 5) || is_prefix(x, "debug", 1) || is_prefix(x, "whatif", 2) || is_prefix(x, "confirm", 3)
    }
    # Queues what Start-Process would run. An option that is not known is read
    # with and without a value, as mask says; "unknowns" counts them.
    function start_process(mask,    i, k, x, word, line, exe, arg, seen) {
        # Args is the list for -ArgumentList. A quoted word, one after a
        # comma or --x is never an option of Start-Process itself.
        line = exe = arg = ""; seen = 0
        for (i = 2; i <= m; i++) {
            word = W[i]; x = tolower(word)
            if (arg == "list" && !L[i]) arg = ""
            if (!L[i] && !K[i] && x ~ /^-[a-z]/ && arg != "next") {
                arg = ""
                k = index(x, ":")
                sub(/^[^:]*:?/, "", word)
                if (k) x = substr(x, 1, k - 1)
                x = substr(x, 2)
                if (is_prefix(x, "argumentlist", 1) || x == "args") {
                    arg = "next"
                    if (word == "") continue
                } else if (is_prefix(x, "filepath", 1) || x == "path" || x == "pspath") {
                    if (word == "") word = W[++i]
                    if (exe != "") line = " " exe line
                    exe = program(word)
                    continue
                } else {
                    # Bit "seen" of mask says how to read an unknown option.
                    k = takes_value(x)
                    if (!k && word == "" && !is_switch(x)) {
                        k = int(mask / 2 ^ (seen < 6 ? seen : 5)) % 2
                        if (++seen > unknowns) unknowns = seen
                    }
                    if (k) {
                        if (word == "") i++
                        while (i < m && L[i + 1]) i++
                    }
                    continue
                }
            } else if (!L[i] && !K[i] && arg != "next" && x ~ /^@[a-z_]/) continue
            if (exe == "" && arg == "" && !L[i]) { exe = program(word); continue }
            if (arg == "next") arg = "list"
            line = line " " program(word)
        }
        queue(exe line)
    }
    function emit(c, piped,    x, i, k, name, line, word, joined) {
        m = split(c, W, US)
        for (i = 1; i <= m; i++) {
            L[i] = sub("^" CM, "", W[i])
            K[i] = sub("^" QM, "", W[i])
            gsub(QM, "", W[i])
        }
        gsub(CM, "", piped); gsub(QM, "", piped)
        while (m) {
            x = tolower(W[1])
            if (x ~ /^(\[[^]]*\])*[$]/) {
                if (m > 1 && W[2] ~ /^[+]?=$/) { shift_words(2); continue }
                if (m > 1 && W[2] ~ /^[+]?=./) { shift_words(1); sub(/^[+]?=/, "", W[1]); continue }
                if (!index(x, "=")) break
                sub(/^[^=]*=/, "", W[1])
                if (W[1] == "") shift_words(1)
            } else if (x ~ /^(\.|@|!|-not|return|throw|exit|call|sudo|gsudo)$/) shift_words(1)
            else if (x ~ /^@[a-z]/) W[1] = substr(W[1], 2)
            else if (x ~ /^(if|else|elseif|for|foreach|while|until|do|try|catch|finally|switch|function|trap|begin|process|end)$/) {
                shift_words(1)
                while (m && !known(base(W[1]))) shift_words(1)
            } else break
        }
        if (!m) return
        name = base(W[1])
        if (known(name)) W[1] = name
        # Text piped into something that runs it.
        if (piped != "" && name ~ /^(iex|invoke-expression|pwsh|powershell|cmd|bash|sh|zsh|wsl)$/) {
            line = piped
            gsub(US, " ", line)
            queue(line)
            if (sub("^[^" US "]*" US, "", piped)) { gsub(US, " ", piped); queue(piped) }
        }
        if (piped != "" && name ~ /^(ssh|docker|podman)$/) { gsub(US, " ", piped); as_bash(piped) }
        if (name ~ /^(iex|invoke-expression)$/) {
            requeue(tolower(W[2]) ~ /^-c/ ? 3 : 2)
            return
        }
        if (name ~ /^(pwsh|powershell)$/) {
            for (i = 2; i <= m; i++) {
                if (tolower(W[i]) ~ /^[-\/]c(o|om|omm|omma|omman|ommand)?$/) { requeue(i + 1); return }
                if (W[i] ~ /[[:space:]]/) { requeue(i); return }
            }
            return
        }
        if (name == "cmd") {
            for (i = 2; i <= m; i++) if (tolower(W[i]) ~ /^\/+[ckr]/) {
                sub(/^\/+./, "", W[i])
                if (W[i] == "") i++
                for (k = i; k <= m; k++) gsub(/\^/, "", W[k])
                requeue(i)
                return
            }
            return
        }
        if (name ~ /^(start-process|saps|start)$/) {
            # Each unknown option doubles the readings; six is more than any real use.
            unknowns = 0
            start_process(0)
            for (k = 1; k < 2 ^ (unknowns < 6 ? unknowns : 6); k++) start_process(k)
            return
        }
        if (name == "wsl") {
            i = 2
            while (i <= m && W[i] ~ /^-/) i += W[i] ~ /^(-d|-u|--distribution|--user|--cd)$/ ? 2 : 1
            line = ""
            for (; i <= m; i++) line = line (line == "" ? "" : " ") quoted(W[i])
            W[1] = "bash"; W[2] = "-c"; W[3] = line; m = 3
            name = "bash"
        }
        line = ""
        for (i = 1; i <= m; i++) {
            word = W[i]
            if (mode == "bash") {
                if (name !~ /^(bash|sh|zsh)$/) gsub(/\\/, "/", word)
                else gsub(/[\r\n]+/, ";", word)
                word = quoted(word)
            } else if (name !~ /^(bash|sh|zsh|ssh|docker|podman)$/) gsub(/[\r\n]+/, " ", word)
            else gsub(/[\r\n]+/, ";", word)
            if (L[i] && mode == "words" && name ~ /^(git|remove-item|ri|rm|rmdir|rd|del|erase)$/) word = CM word
            line = line (i > 1 ? (mode == "bash" ? " " : US) : "") word
        }
        print line
        # PowerShell may pass git a list as one argument: print that reading too.
        if (name != "git") return
        line = W[1]; joined = 0
        for (i = 2; i <= m; i++) {
            word = W[i]
            while (i < m && L[i + 1]) { word = word "," W[++i]; joined = 1 }
            gsub(/[\r\n]+/, " ", word)
            if (mode == "bash") { gsub(/\\/, "/", word); word = quoted(word) }
            line = line (mode == "bash" ? " " : US) word
        }
        if (joined) print line
    }
    function parse(s,    i, len, c, nc, j) {
        cmd = w = q = prev = ""; n = inw = skip = d = comma = ended[0] = 0
        len = length(s)
        for (i = 1; i <= len; i++) {
            c = substr(s, i, 1); nc = substr(s, i + 1, 1)
            if (q != "" || c !~ /[ \t\n]/) comma = 0
            if (q == sq) {
                if (c != sq) w = w c
                else if (nc == sq) { w = w c; i++ }
                else q = ""
                continue
            }
            if (q == "hs" || q == "hd") {
                if (substr(s, i, 3) == "\n" (q == "hs" ? sq : "\"") "@") { q = ""; i += 2; continue }
                if (q == "hs") { if (w != "" || c != "\n") w = w c; continue }
            }
            # Same outside quotes and inside double ones.
            if (c == "`") {
                i++
                if (nc == "\n" && q == "") continue
                if (!inw) lead = 1
                w = w (q != "" && nc ~ /[nrt]/ ? " " : nc); inw = 1
                continue
            }
            if (c == "$" && nc == "(") { i++; if (q == "") inw = 1; open("("); continue }
            if (c == "$" && nc == "{") {
                j = index(substr(s, i), "}")
                if (j) { w = w "$" substr(s, i + 2, j - 3); inw = 1; i += j - 1; continue }
            }
            if (q != "") {
                if (q == "\"" && c == "\"") {
                    if (nc == "\"") { w = w c; i++ } else q = ""
                } else if (w != "" || c != "\n") w = w c
                continue
            }
            if (c == "@" && !inw && (nc == sq || nc == "\"") && match(substr(s, i + 2), /^[ \t]*\n/)) {
                q = nc == sq ? "hs" : "hd"; inw = lead = 1; i += RLENGTH
                continue
            }
            if (c == "@" && !inw && nc == "(") { i++; open("@"); continue }
            if (c == "@" && !inw && nc == "{") { i++; open("{"); continue }
            if (c == sq || c == "\"") { q = c; if (!inw) lead = 1; inw = 1; continue }
            if (c == "<" && nc == "#") {
                j = index(substr(s, i + 2), "#>")
                i = j ? i + j + 2 : len
                flush()
                continue
            }
            if (c == "#" && !inw) {
                while (i < len && substr(s, i + 1, 1) != "\n") i++
                continue
            }
            if (c == "(" || c == "{") { open(c); continue }
            if (c == ")" || c == "}") { if (d) close_level(); else endcmd(0); continue }
            if (c == ",") { flush(); comma = listed = 1; continue }
            if (c == " " || c == "\t") { flush(); continue }
            if (c == "\n") { if (comma) flush(); else endcmd(0); continue }
            if (c == ";" || c == "&") { endcmd(0); continue }
            if (c == "|") { endcmd(nc != "|"); if (nc == "|") i++; continue }
            if (c == ">") {
                if (w ~ /^[1-6*]$/) { w = ""; inw = 0 } else flush()
                if (nc == ">") { i++; nc = substr(s, i + 1, 1) }
                if (nc == "&") i += 2; else skip = 1
                continue
            }
            w = w c; inw = 1
        }
        while (d) close_level()
        endcmd(0)
    }
    { text = text $0 "\n" }
    END {
        US = sprintf("%c", 31); CM = sprintf("%c", 30); QM = sprintf("%c", 29)
        gsub(US, " ", text); gsub(CM, " ", text); gsub(QM, " ", text)
        gsub(/\r/, "", text)
        # PowerShell reads curly quotes and long dashes as the plain ones.
        gsub("\342\200[\230\231\232\233]", sq, text)
        gsub("\342\200[\234\235\236]", "\"", text)
        gsub("\342\200[\223\224\225]", "-", text)
        queue(text)
        for (next_text = 1; next_text <= qn; next_text++) parse(Q[next_text])
    }'
}
