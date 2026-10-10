#!/bin/bash
TESTS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
. "$TESTS_DIR/assert.sh"
# shellcheck disable=SC1091
. "$TESTS_DIR/../lib/owners.sh"
# shellcheck disable=SC1091
. "$TESTS_DIR/../lib/culprits.sh"

FIXTURES="$TESTS_DIR/fixtures/owners"
NOW_EPOCH=2000000000
STALE_DAYS=2
LEFTOVER_HOURS=24
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

rows=$(attribute_processes "$FIXTURES/footprint.txt" "$FIXTURES/ps.txt")
echo "$rows" | owner_totals <(claude_session_table "$FIXTURES/sessions") "$NOW_EPOCH" > "$scratch/owners"
echo "$rows" | long_running_agent_children $((LEFTOVER_HOURS * 3600)) > "$scratch/leftovers"

findings=$(culprit_findings "$scratch/owners" "$scratch/leftovers" "$STALE_DAYS" "$LEFTOVER_HOURS")
assert_eq "3 claude sessions use 1.6 GB, 0.5 GB of it MCP servers
1 sessions idle 2+ days hold 0.8 GB. /exit them; claude --resume brings them back
Orphaned editor extension servers hold 2.5 GB (1 procs). The editor restarts them when needed
Claude Bash commands still running after 24h: 1, holding 0.0 GB (pid 131)
Docker holds 11.5 GB until you run docker desktop stop" "$findings" "findings from fixtures"

# Nothing applies: no findings at all, not empty headings.
: > "$scratch/empty"
assert_eq "" "$(culprit_findings "$scratch/empty" "$scratch/empty" "$STALE_DAYS" "$LEFTOVER_HOURS")" "no findings when nothing applies"

rolled=$(rolled_up_owners "$scratch/owners")
assert_eq "claude-session|claude|Claude sessions (3)|1651000|11|" "$(echo "$rolled" | grep '^claude-session')" "sessions fold into one row"
assert_eq "0" "$(echo "$rolled" | grep -c '^claude-session|[0-9]')" "no per-session rows remain"
assert_eq "docker" "$(echo "$rolled" | head -1 | cut -d'|' -f1)" "rolled rows stay ranked"

OWNERS_CACHE="$scratch/owners"
STALE_SESSION_DAYS=$STALE_DAYS
sessions=$(sessions_json)
assert_eq '{"pid": 120, "name": "fix login", "status": "idle", "idle_s": 259200, "gb": 0.8, "mcp_gb": 0.4, "stale": true}' \
  "$(echo "$sessions" | sed 's/}, {/}\n{/g' | head -1)" "session json marks stale"
printf '{"owners": [%s], "sessions": [%s]}' "$(owners_json 8)" "$sessions" > "$scratch/state.json"
assert_eq "0" "$(plutil -convert xml1 -o /dev/null "$scratch/state.json" >/dev/null 2>&1; echo $?)" "owners and sessions json is valid"

finish_tests
