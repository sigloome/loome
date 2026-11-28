#!/bin/sh
# Pre-merge check for loome itself: the full test suite must pass before a
# branch merges into main (AGENTS.md). Run from anywhere: sh dev/check.sh
set -eu
root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$root"
if python3 -m unittest discover -s dev/tests; then
  echo "dev/check.sh: PASS (full suite)"
else
  status=$?
  echo "dev/check.sh: FAIL (full suite, exit $status); do not merge" >&2
  exit 1
fi
