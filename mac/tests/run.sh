#!/bin/bash
# Zero-dependency test runner. Each tests/test_*.sh runs in its own bash
# process against a throwaway state directory.
set -uo pipefail

TESTS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
failed_files=0

for test_file in "$TESTS_DIR"/test_*.sh; do
  scratch_state_dir=$(mktemp -d)
  if MEMGUARD_STATE_DIR="$scratch_state_dir" bash "$test_file"; then
    echo "PASS  $(basename "$test_file")"
  else
    echo "FAIL  $(basename "$test_file")"
    failed_files=$((failed_files + 1))
  fi
  rm -rf "$scratch_state_dir"
done

[ "$failed_files" -eq 0 ] && echo "all passed" || { echo "$failed_files file(s) failed"; exit 1; }
