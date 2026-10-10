#!/bin/bash
# Assertions shared by tests. A failed assertion prints and marks the file failed.

assertion_failures=0

assert_eq() {
  local expected="$1" actual="$2" label="$3"
  if [ "$expected" != "$actual" ]; then
    echo "  ✗ $label: expected [$expected], got [$actual]"
    assertion_failures=$((assertion_failures + 1))
  fi
}

finish_tests() { [ "$assertion_failures" -eq 0 ]; }
