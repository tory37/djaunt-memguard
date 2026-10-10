#!/bin/bash
TESTS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
. "$TESTS_DIR/assert.sh"
# shellcheck disable=SC1091
. "$TESTS_DIR/../lib/owners.sh"

FIXTURES="$TESTS_DIR/fixtures/owners"
NOW_EPOCH=2000000000
ONE_DAY_SECONDS=86400

rows=$(attribute_processes "$FIXTURES/footprint.txt" "$FIXTURES/ps.txt")
totals=$(echo "$rows" | owner_totals <(claude_session_table "$FIXTURES/sessions") "$NOW_EPOCH")

owner_line() { echo "$totals" | awk -F'|' -v kind="$1" -v id="$2" '$1 == kind && $2 == id'; }
row_for_pid() { echo "$rows" | awk -F'|' -v pid="$1" '$1 == pid'; }

# A session in a VS Code terminal owns its MCP servers and Bash calls.
assert_eq "claude-session|120|fix login|836000|8|status=idle;idle_s=259200;age_s=259200;mcp_kb=390000;cwd=/src/app" \
  "$(owner_line claude-session 120)" "VS Code-hosted session totals, footprint preferred over rss"
assert_eq "claude-session|210|busy one|495000|2|status=busy;idle_s=0;age_s=36000;mcp_kb=185000;cwd=/src/other" \
  "$(owner_line claude-session 210)" "busy session counts as 0s idle"
assert_eq "claude-session|220|at a shell|320000|1|status=shell;idle_s=3600;age_s=1800;mcp_kb=0;cwd=" \
  "$(owner_line claude-session 220)" "non-busy status counts idle from its last change"

assert_eq "shell" "$(row_for_pid 130 | cut -d'|' -f7)" "claude Bash shell role"
assert_eq "shell-child" "$(row_for_pid 131 | cut -d'|' -f7)" "claude Bash child role"
assert_eq "mcp" "$(row_for_pid 122 | cut -d'|' -f7)" "MCP grandchild role"

# Non-claude terminal work goes to the app hosting the shell, not the app itself.
assert_eq "vscode|Visual Studio Code|Visual Studio Code|690000|3|" \
  "$(owner_line vscode 'Visual Studio Code')" "VS Code keeps only its own processes"
assert_eq "terminal|terminal:Visual Studio Code|Visual Studio Code terminals|905000|2|" \
  "$(owner_line terminal 'terminal:Visual Studio Code')" "shell-launched node charged to VS Code terminals"

assert_eq "docker|docker|Docker / VMs|12080000|2|" "$(owner_line docker docker)" "VM and Docker backend grouped"
assert_eq "browser|Google Chrome|Google Chrome|400000|2|" "$(owner_line browser 'Google Chrome')" "Chrome helpers grouped"
assert_eq "orphan|editor-extensions|Orphaned editor extension servers|2600000|1|" \
  "$(owner_line orphan editor-extensions)" "launchd-adopted extension server flagged; live one stays with VS Code"
assert_eq "app|Slack|Slack|300000|1|" "$(owner_line app Slack)" "plain app"
assert_eq "other|WindowServer|WindowServer|400000|1|" "$(owner_line other WindowServer)" "system process"

assert_eq "docker" "$(echo "$totals" | head -1 | cut -d'|' -f1)" "largest owner first"
assert_eq "11" "$(echo "$rows" | awk -F'|' '$4 == "claude-session"' | wc -l | tr -d ' ')" "all session processes attributed"

# Only the demo script outlives a day; the shell wrapper and a fresh jest run don't count.
assert_eq "131" "$(echo "$rows" | long_running_agent_children "$ONE_DAY_SECONDS" | cut -d'|' -f1 | tr '\n' ' ' | sed 's/ $//')" \
  "long-running Bash leftovers"

# A missing sessions directory still yields every session, labelled by pid with unknown idle.
fallback=$(echo "$rows" | owner_totals <(claude_session_table "$FIXTURES/does-not-exist") "$NOW_EPOCH" 2>&1)
assert_eq "3" "$(echo "$fallback" | grep -c '^claude-session|.*|claude (pid ')" "missing sessions dir falls back"
assert_eq "3" "$(echo "$fallback" | grep -c 'status=unknown;idle_s=-1')" "missing sessions dir gives unknown idle"
assert_eq "0" "$(echo "$fallback" | grep -ci 'error\|no such')" "missing sessions dir is silent"

# An empty footprint cache falls back to rss instead of dropping every process.
rss_only=$(attribute_processes /dev/null "$FIXTURES/ps.txt")
assert_eq "300000" "$(echo "$rss_only" | awk -F'|' '$1 == 120' | cut -d'|' -f2)" "empty footprint cache uses rss"

finish_tests
