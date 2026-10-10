#!/bin/bash
# Attributes every process to the owner you'd act on: a claude session, Docker,
# an app bundle, or the terminals an app hosts.
#
# Grouping by process name hides the real spend. A claude session is one small
# "claude" process plus MCP servers that show up as uv/python, and the macOS
# out-of-memory dialog charges all of it to whichever app opened the terminal.
# Walking ancestry puts each process back under the session or app that owns it.
#
# Claude session names and idle times come from ~/.claude/sessions/<pid>.json,
# an internal Claude Code format. When a file is missing or unreadable the
# session still counts, labelled by pid with an unknown idle time.

CLAUDE_SESSIONS_DIR="${CLAUDE_SESSIONS_DIR:-$HOME/.claude/sessions}"
UNKNOWN_IDLE_SECONDS=-1

# Emits "pid|name|status|status_updated_epoch|cwd" for each session file.
claude_session_table() {
  local sessions_dir="${1:-$CLAUDE_SESSIONS_DIR}"
  local session_file
  for session_file in "$sessions_dir"/*.json; do
    [ -f "$session_file" ] || continue
    sed -n '1p' "$session_file" | awk '
      function field(json, key,    pattern, value) {
        pattern = "\"" key "\":\"[^\"]*\""
        if (!match(json, pattern)) return ""
        value = substr(json, RSTART + length(key) + 4, RLENGTH - length(key) - 5)
        gsub(/\|/, "/", value)
        return value
      }
      function number(json, key,    pattern) {
        pattern = "\"" key "\":[0-9]+"
        if (!match(json, pattern)) return ""
        return substr(json, RSTART + length(key) + 3, RLENGTH - length(key) - 3)
      }
      {
        pid = number($0, "pid")
        if (pid == "") exit
        updated_ms = number($0, "statusUpdatedAt")
        updated_epoch = (updated_ms == "") ? "" : int(updated_ms / 1000)
        printf "%s|%s|%s|%s|%s\n", pid, field($0, "name"), field($0, "status"), updated_epoch, field($0, "cwd")
      }'
  done
}

# Input: footprint file ("pid kb") and a ps file ("pid ppid etime rss comm").
# Emits one row per process: PID|KB|AGE_S|KIND|OWNER_ID|LABEL|ROLE|COMMAND
#   KIND  claude-session, docker, vscode, browser, app, terminal, orphan, other
#   ROLE  main, mcp (claude's non-shell children), shell (a claude Bash call's
#         shell), shell-child (what that shell runs), helper
attribute_processes() {
  local footprint_file="$1" ps_file="$2"
  awk '
    function age_seconds(etime,    days, parts, count) {
      days = 0
      if (index(etime, "-")) {
        days = substr(etime, 1, index(etime, "-") - 1)
        etime = substr(etime, index(etime, "-") + 1)
      }
      count = split(etime, parts, ":")
      if (count == 3) return days * 86400 + parts[1] * 3600 + parts[2] * 60 + parts[3]
      return days * 86400 + parts[1] * 60 + parts[2]
    }
    function basename_of(path,    name) { name = path; sub(/.*\//, "", name); return name }
    function bundle_of(path) {
      if (!match(path, /\/[^\/]+\.app\//)) return ""
      return substr(path, RSTART + 1, RLENGTH - 6)
    }
    function is_shell(pid,    name) {
      name = basename_of(command[pid])
      return name ~ /^-?(zsh|bash|sh|fish|csh|tcsh|ksh)$/ || name == "login" \
             || name ~ /^(tmux|screen|sshd)$/
    }
    function is_claude(pid) { return basename_of(command[pid]) == "claude" }
    function is_docker(pid) {
      return command[pid] ~ /com\.apple\.Virtualization\.VirtualMachine|\/Docker\.app\/|com\.docker\./
    }
    function kind_for_bundle(bundle) {
      if (bundle ~ /^(Visual Studio Code|Cursor|Code - Insiders)$/) return "vscode"
      if (bundle ~ /^(Google Chrome|Firefox|Safari|Arc|Brave Browser|Microsoft Edge)$/) return "browser"
      return "app"
    }
    function emit(pid, kind, owner_id, label, role) {
      printf "%s|%d|%d|%s|%s|%s|%s|%s\n", pid, kb[pid], age[pid], kind, owner_id, label, role, command[pid]
    }

    FILENAME == ARGV[1] { footprint[$1] = $2; next }
    {
      pid = $1
      parent[pid] = $2
      age[pid] = age_seconds($3)
      name = $5
      for (i = 6; i <= NF; i++) name = name " " $i
      command[pid] = name
      kb[pid] = (pid in footprint) ? footprint[pid] : $4
      order[++count] = pid
    }
    END {
      for (n = 1; n <= count; n++) {
        pid = order[n]

        if (is_claude(pid)) { emit(pid, "claude-session", pid, "claude", "main"); continue }

        # Nearest claude ancestor owns the process, whatever app hosts it.
        child_of_claude = pid
        ancestor = parent[pid]
        owning_claude = ""
        hops = 0
        while (ancestor > 1 && (ancestor in parent) && hops < 64) {
          if (is_claude(ancestor)) { owning_claude = ancestor; break }
          child_of_claude = ancestor
          ancestor = parent[ancestor]
          hops++
        }
        if (owning_claude != "") {
          role = "mcp"
          if (is_shell(child_of_claude)) role = is_shell(pid) ? "shell" : "shell-child"
          emit(pid, "claude-session", owning_claude, "claude", role)
          continue
        }

        # Editor language servers outlive the editor and get adopted by launchd.
        if (parent[pid] == 1 && command[pid] ~ /\/\.(vscode|cursor)(-insiders)?\/extensions\//) {
          emit(pid, "orphan", "editor-extensions", "Orphaned editor extension servers", "main")
          continue
        }

        if (is_docker(pid)) { emit(pid, "docker", "docker", "Docker / VMs", "helper"); continue }

        own_bundle = bundle_of(command[pid])
        if (own_bundle != "") {
          emit(pid, kind_for_bundle(own_bundle), own_bundle, own_bundle, "helper")
          continue
        }

        # Plain executables: charge terminal work to the app hosting the shell.
        found_shell = is_shell(pid)
        host_bundle = ""
        ancestor = parent[pid]
        hops = 0
        while (ancestor > 1 && (ancestor in parent) && hops < 64) {
          if (is_shell(ancestor)) found_shell = 1
          host_bundle = bundle_of(command[ancestor])
          if (host_bundle != "") break
          ancestor = parent[ancestor]
          hops++
        }
        if (found_shell) {
          terminal_label = (host_bundle == "") ? "terminals" : host_bundle " terminals"
          emit(pid, "terminal", "terminal:" host_bundle, terminal_label, "helper")
        } else if (host_bundle != "") {
          emit(pid, kind_for_bundle(host_bundle), host_bundle, host_bundle, "helper")
        } else {
          emit(pid, "other", basename_of(command[pid]), basename_of(command[pid]), "main")
        }
      }
    }' "$footprint_file" "$ps_file"
}

# Input: session table file, then attributed rows on stdin.
# Emits one row per owner, largest first: KIND|OWNER_ID|LABEL|TOTAL_KB|PROCS|DETAIL
# For claude sessions DETAIL is "status=..;idle_s=..;age_s=..;mcp_kb=..;cwd=..".
# idle_s counts from the last status change for any status but busy, and is -1
# when unknown.
owner_totals() {
  local session_table_file="$1" now_epoch="$2"
  awk -F'|' -v now="$now_epoch" -v unknown_idle="$UNKNOWN_IDLE_SECONDS" '
    # Compared by name: an empty session table would make FNR == NR true for stdin.
    FILENAME == ARGV[1] {
      session_name[$1] = $2; session_status[$1] = $3
      session_updated[$1] = $4; session_cwd[$1] = $5
      next
    }
    {
      key = $4 "|" $5
      if (!(key in total)) { keys[++count] = key; kind[key] = $4; owner[key] = $5; label[key] = $6 }
      total[key] += $2
      procs[key]++
      if ($7 == "mcp") mcp[key] += $2
      if ($7 == "main") main_age[key] = $3
    }
    END {
      for (n = 1; n <= count; n++) {
        key = keys[n]
        detail = ""
        if (kind[key] == "claude-session") {
          pid = owner[key]
          if (pid in session_name && session_name[pid] != "") label[key] = session_name[pid]
          else label[key] = "claude (pid " pid ")"
          status = (pid in session_status && session_status[pid] != "") ? session_status[pid] : "unknown"
          idle = unknown_idle
          if (status == "busy") idle = 0
          else if (status != "unknown" && session_updated[pid] != "") idle = now - session_updated[pid]
          detail = sprintf("status=%s;idle_s=%d;age_s=%d;mcp_kb=%d;cwd=%s",
                           status, idle, main_age[key], mcp[key], session_cwd[pid])
        }
        printf "%s|%s|%s|%d|%d|%s\n", kind[key], owner[key], label[key], total[key], procs[key], detail
      }
    }' "$session_table_file" - | sort -t'|' -k4,4nr
}

# Claude Bash-call leftovers still running after min_age_seconds, e.g. a dev
# server or demo script nobody stopped. Emits the attributed row.
long_running_agent_children() {
  local min_age_seconds="$1"
  awk -F'|' -v min_age="$min_age_seconds" '$7 == "shell-child" && $3 >= min_age'
}

# Live snapshot of owner totals.
current_owner_totals() {
  refresh_footprint_cache
  attribute_processes "$FOOTPRINT_CACHE" <(ps -Axo pid=,ppid=,etime=,rss=,comm=) \
    | owner_totals <(claude_session_table) "$(date +%s)"
}
