#!/bin/sh
# Pre-merge check for loome itself: the full test suite must pass before a
# branch merges into main (AGENTS.md). Run from anywhere: sh dev/check.sh
set -eu
here=$(dirname -- "$0")
root=$(CDPATH= cd -- "$here/.." && pwd)
cd "$root"
out=$(mktemp "${TMPDIR:-/tmp}/loome-check.XXXXXX")
status=0
python3 -m unittest discover -s dev/tests >"$out" 2>&1 || status=$?
cat "$out"
ran=$(sed -n 's/^Ran \([0-9][0-9]*\) tests\{0,1\} in .*/\1/p' "$out" | tail -n 1)
skipped=$(sed -n 's/.*skipped=\([0-9][0-9]*\).*/\1/p' "$out" | tail -n 1)
rm -f "$out"
# Python < 3.12 exits 0 when no tests are found, so check the count too.
if [ "$status" -ne 0 ] || [ -z "$ran" ] || [ "$ran" -eq 0 ]; then
  echo "dev/check.sh: FAIL (full suite, exit $status, ${ran:-no} tests ran); do not merge" >&2
  exit 1
fi
echo "dev/check.sh: PASS (full suite, $ran tests, ${skipped:-0} skipped)"
