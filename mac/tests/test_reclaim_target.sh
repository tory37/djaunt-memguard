#!/bin/bash
TESTS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
. "$TESTS_DIR/assert.sh"
# shellcheck disable=SC1091
. "$TESTS_DIR/../lib/relief.sh"

MEM_TOTAL_GB=36
WARN_LOAD_PCT=120
PLENTY_AVAILABLE_GB=50
RECLAIM_MARGIN_PCT=5
RECLAIM_FLOOR_GB=2

assert_eq "2.0" "$(reclaim_target_gb 104 $MEM_TOTAL_GB $WARN_LOAD_PCT $PLENTY_AVAILABLE_GB)" "under warn: floor"
assert_eq "3.6" "$(reclaim_target_gb 125 $MEM_TOTAL_GB $WARN_LOAD_PCT $PLENTY_AVAILABLE_GB)" "warn: back to 115%"
assert_eq "7.6" "$(reclaim_target_gb 136 $MEM_TOTAL_GB $WARN_LOAD_PCT $PLENTY_AVAILABLE_GB)" "critical: back to 115%"
assert_eq "1.3" "$(reclaim_target_gb 136 $MEM_TOTAL_GB $WARN_LOAD_PCT 1.3)" "capped at what safe tabs give"
assert_eq "0.0" "$(reclaim_target_gb 136 $MEM_TOTAL_GB $WARN_LOAD_PCT 0)" "nothing available"

# Dry run reports candidates in order and signals nothing.
reclaim_candidates() {
  printf '%s\n' "CANDIDATE|1048576|11|0.0|SAFE|/x/Renderer" "CANDIDATE|1048576|12|0.0|SAFE|/x/Renderer" \
    "CANDIDATE|1048576|13|0.0|RISKY|/x/Code Renderer" "CANDIDATE|1048576|14|0.0|SAFE|/x/Renderer"
}
reclaim_pid() { echo "$1" >> "$MEMGUARD_STATE_DIR/signalled"; }
dry_output=$(reclaim_safe_until 1.5 1 2>"$MEMGUARD_STATE_DIR/dry.err")
assert_eq "2.00" "$dry_output" "dry run stops once target is met"
assert_eq "11 12" "$(awk '{print $4}' "$MEMGUARD_STATE_DIR/dry.err" | tr '\n' ' ' | sed 's/ $//')" "dry run lists the pids it would reclaim"
assert_eq "no" "$([ -f "$MEMGUARD_STATE_DIR/signalled" ] && echo yes || echo no)" "dry run signals nothing"

finish_tests
