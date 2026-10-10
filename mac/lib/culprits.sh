#!/bin/bash
# Turns owner totals into plain findings: what is holding memory and what you
# can do about it. Everything here only reports; nothing is stopped.

MEMGUARD_STATE_DIR="${MEMGUARD_STATE_DIR:-$HOME/.djaunt/memguard}"
OWNERS_CACHE="$MEMGUARD_STATE_DIR/owners.cache"
LEFTOVERS_CACHE="$MEMGUARD_STATE_DIR/leftovers.cache"
OWNERS_CACHE_SECONDS="${OWNERS_CACHE_SECONDS:-60}"
SECONDS_PER_DAY=86400
SECONDS_PER_HOUR=3600
DOCKER_FINDING_MIN_KB=1048576

# Shared awk helpers: read a DETAIL key, format KB and seconds.
CULPRITS_AWK_HELPERS='
  function detail(text, key,    pairs, count, i) {
    count = split(text, pairs, ";")
    for (i = 1; i <= count; i++)
      if (index(pairs[i], key "=") == 1) return substr(pairs[i], length(key) + 2)
    return ""
  }
  function gb(kb) { return sprintf("%.1f", kb / 1048576) }
  function duration(seconds) {
    if (seconds < 0) return "?"
    if (seconds < 3600) return int(seconds / 60) "m"
    if (seconds < 86400) return int(seconds / 3600) "h"
    return int(seconds / 86400) "d"
  }
'

owner_cache_is_stale() {
  [ -f "$OWNERS_CACHE" ] || return 0
  local age=$(( $(date +%s) - $(stat -f %m "$OWNERS_CACHE" 2>/dev/null || echo 0) ))
  [ "$age" -ge "$OWNERS_CACHE_SECONDS" ]
}

# Samples once and writes both caches, so totals and leftovers always agree.
refresh_owner_cache() {
  local force="${1:-}"
  if [ "$force" = "force" ] || owner_cache_is_stale; then
    refresh_footprint_cache "$force"
    local rows
    rows=$(attribute_processes "$FOOTPRINT_CACHE" <(ps -Axo pid=,ppid=,etime=,rss=,comm=))
    echo "$rows" | owner_totals <(claude_session_table) "$(date +%s)" > "$OWNERS_CACHE.tmp" \
      && mv "$OWNERS_CACHE.tmp" "$OWNERS_CACHE"
    echo "$rows" | long_running_agent_children $(( ${LONG_RUNNING_CHILD_HOURS:-24} * SECONDS_PER_HOUR )) \
      > "$LEFTOVERS_CACHE"
  fi
  [ -f "$OWNERS_CACHE" ] || : > "$OWNERS_CACHE"
  [ -f "$LEFTOVERS_CACHE" ] || : > "$LEFTOVERS_CACHE"
}

# Owner totals with every claude session folded into one "Claude sessions" row,
# so a dozen ~1 GB sessions rank as the one cost they are.
rolled_up_owners() {
  awk -F'|' '
    $1 == "claude-session" { sessions++; session_kb += $4; session_procs += $5; next }
    { print }
    END {
      if (sessions > 0)
        printf "claude-session|claude|Claude sessions (%d)|%d|%d|\n", sessions, session_kb, session_procs
    }' "$1" | sort -t'|' -k4,4nr
}

# Emits one finding per line, only for the conditions that apply.
culprit_findings() {
  local owners_file="$1" leftovers_file="$2" stale_days="$3" leftover_hours="$4"
  awk -F'|' -v stale_seconds=$(( stale_days * SECONDS_PER_DAY )) -v stale_days="$stale_days" \
    -v leftover_hours="$leftover_hours" -v docker_min_kb="$DOCKER_FINDING_MIN_KB" \
    "$CULPRITS_AWK_HELPERS"'
    FILENAME == ARGV[1] {
      if ($1 == "claude-session") {
        sessions++; session_kb += $4; mcp_kb += detail($6, "mcp_kb")
        if (detail($6, "idle_s") + 0 >= stale_seconds) { stale++; stale_kb += $4 }
      }
      if ($1 == "orphan") { orphan_kb += $4; orphan_procs += $5 }
      if ($1 == "docker") docker_kb += $4
      next
    }
    { leftovers++; leftover_kb += $2; leftover_pids = leftover_pids (leftover_pids == "" ? "" : " ") $1 }
    END {
      if (sessions > 0)
        printf "%d claude sessions use %s GB, %s GB of it MCP servers\n", sessions, gb(session_kb), gb(mcp_kb)
      if (stale > 0)
        printf "%d sessions idle %d+ days hold %s GB. /exit them; claude --resume brings them back\n", stale, stale_days, gb(stale_kb)
      if (orphan_procs > 0)
        printf "Orphaned editor extension servers hold %s GB (%d procs). The editor restarts them when needed\n", gb(orphan_kb), orphan_procs
      if (leftovers > 0)
        printf "Claude Bash commands still running after %dh: %d, holding %s GB (pid %s)\n", leftover_hours, leftovers, gb(leftover_kb), leftover_pids
      if (docker_kb >= docker_min_kb)
        printf "Docker holds %s GB until you run docker desktop stop\n", gb(docker_kb)
    }' "$owners_file" "$leftovers_file"
}

current_findings() {
  culprit_findings "$OWNERS_CACHE" "$LEFTOVERS_CACHE" "${STALE_SESSION_DAYS:-2}" "${LONG_RUNNING_CHILD_HOURS:-24}"
}

# Human report for `djt-memguard culprits`.
print_culprits() {
  local owners_file="$1" stale_days="$2"
  printf '\033[1mWhere memory is going\033[0m\n'
  rolled_up_owners "$owners_file" | head -10 | awk -F'|' "$CULPRITS_AWK_HELPERS"'
    { printf "  %6s GB  %-16s %s (%d procs)\n", gb($4), $1, $3, $5 }'
  printf '\n\033[1mClaude sessions\033[0m  (name, idle, GB; * = idle %s+ days)\n' "$stale_days"
  awk -F'|' -v stale_seconds=$(( stale_days * SECONDS_PER_DAY )) "$CULPRITS_AWK_HELPERS"'
    $1 == "claude-session" {
      idle = detail($6, "idle_s") + 0
      marker = (idle >= stale_seconds) ? "*" : " "
      printf "  %s %-40s %5s idle  %5s GB  pid %s\n", marker, substr($3, 1, 40), duration(idle), gb($4), $2
    }' "$owners_file"
}

owners_json() {
  rolled_up_owners "$OWNERS_CACHE" | head -"${1:-8}" | awk -F'|' "$CULPRITS_AWK_HELPERS"'
    function escape(text) { gsub(/\\/, "\\\\", text); gsub(/"/, "\\\"", text); return text }
    { printf "%s{\"kind\": \"%s\", \"label\": \"%s\", \"gb\": %s, \"procs\": %d}", (NR > 1 ? ", " : ""), $1, escape($3), gb($4), $5 }'
}

sessions_json() {
  awk -F'|' -v stale_seconds=$(( ${STALE_SESSION_DAYS:-2} * SECONDS_PER_DAY )) "$CULPRITS_AWK_HELPERS"'
    function escape(text) { gsub(/\\/, "\\\\", text); gsub(/"/, "\\\"", text); return text }
    $1 == "claude-session" {
      idle = detail($6, "idle_s") + 0
      printf "%s{\"pid\": %d, \"name\": \"%s\", \"status\": \"%s\", \"idle_s\": %d, \"gb\": %s, \"mcp_gb\": %s, \"stale\": %s}",
        (count++ > 0 ? ", " : ""), $2, escape($3), detail($6, "status"), idle, gb($4), gb(detail($6, "mcp_kb")),
        (idle >= stale_seconds ? "true" : "false")
    }' "$OWNERS_CACHE"
}

findings_json() {
  current_findings | awk '
    { gsub(/\\/, "\\\\"); gsub(/"/, "\\\""); printf "%s\"%s\"", (NR > 1 ? ", " : ""), $0 }'
}
