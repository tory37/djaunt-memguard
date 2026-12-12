#!/bin/bash
# Runs every test with the standard library only. Touches no real process or setting.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
exec python3 -m unittest discover -s tests -t . "$@"
