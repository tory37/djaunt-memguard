#!/bin/bash
# Black box recorder.
#
# The out-of-memory dialog names a culprit, but by the time you read it nothing
# is measuring, so the claim can never be checked. On every escalation this
# writes a timestamped snapshot ranked by physical footprint — the same metric
# the dialog ranks by — so the next incident leaves evidence behind.

MEMGUARD_STATE_DIR="${MEMGUARD_STATE_DIR:-$HOME/.djaunt/memguard}"
INCIDENT_DIR="$MEMGUARD_STATE_DIR/incidents"
INCIDENT_KEEP=40

record_incident() {
  local tier_name="$1" reason="$2"
  mkdir -p "$INCIDENT_DIR"
  local stamp file
  stamp=$(date '+%Y%m%d-%H%M%S')
  file="$INCIDENT_DIR/$stamp-$tier_name.txt"

  # Force a fresh sample; a cached one could be up to a minute stale.
  refresh_owner_cache force

  {
    echo "Djaunt MemGuard incident"
    echo "when    $(date '+%Y-%m-%d %H:%M:%S')"
    echo "tier    $tier_name"
    echo "reason  $reason"
    echo
    echo "free ${FREE_PCT}%  pressure ${PRESSURE_LEVEL}  swap ${SWAP_USED_GB} GB used"
    echo "swap growth ${SWAP_GROWTH_GB_PER_MIN} GB/min  compressor ${COMPRESSOR_GB} GB"
    echo "wired ${WIRED_GB} GB  boot disk free ${DISK_FREE_GB} GB"
    echo
    echo "=== by owner (physical footprint) ==="
    rolled_up_owners "$OWNERS_CACHE" | head -15 | awk -F'|' '{ printf "%9.2f GB  %-16s %s (%d procs)\n", $4 / 1048576, $1, $3, $5 }'
    echo
    echo "=== findings ==="
    current_findings
    echo
    echo "=== 25 largest processes ==="
    classify_processes | sort -t'|' -k2,2nr | head -25 | awk -F'|' '
      { label = $6; sub(/.*\//, "", label)
        printf "%8.0f MB  %-9s pid %-7s %s\n", $2 / 1024, $1, $3, label }'
    echo
    echo "=== reclaimable at this moment ==="
    reclaim_candidates | awk -F'|' '{ s += $2 } END { printf "%.2f GB across %d idle renderers\n", s / 1048576, NR }'
  } > "$file"

  memguard_log "incident recorded: $file"

  # Keep the directory bounded.
  ls -1t "$INCIDENT_DIR" 2>/dev/null | tail -n +$((INCIDENT_KEEP + 1)) \
    | while read -r old; do rm -f "$INCIDENT_DIR/$old"; done
}
