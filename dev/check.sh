#!/bin/sh
# Pre-merge and scheduled full-suite check for loome itself (AGENTS.md).
# Run from anywhere:
#   sh dev/check.sh                     # full parallel suite
#   sh dev/check.sh --full              # full parallel suite
#   sh dev/check.sh --changed [base]    # diff-scoped parallel suite (auto-escalates to full)
#   sh dev/check.sh --jobs N ...        # override worker count
set -eu
here=$(dirname -- "$0")
root=$(CDPATH= cd -- "$here/.." && pwd)
cd "$root"

mode="full"
base=""
jobs=""
escalate_flag=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --full)
      mode="full"
      shift
      ;;
    --changed)
      mode="changed"
      shift
      if [ "$#" -gt 0 ]; then
        case "$1" in
          -*) ;;
          *) base="$1"; shift ;;
        esac
      fi
      ;;
    --jobs|-j)
      if [ "$#" -lt 2 ] || [ -z "$2" ]; then
        echo "dev/check.sh: --jobs requires a number" >&2
        exit 2
      fi
      jobs="$2"
      shift 2
      ;;
    --jobs=*)
      jobs="${1#--jobs=}"
      if [ -z "$jobs" ]; then
        echo "dev/check.sh: --jobs requires a number" >&2
        exit 2
      fi
      shift
      ;;
    --no-escalate|--escalate)
      escalate_flag="$1"
      shift
      ;;
    *)
      echo "dev/check.sh: unknown option: $1" >&2
      exit 2
      ;;
  esac
done

out=$(mktemp "${TMPDIR:-/tmp}/loome-check.XXXXXX")
printed=0
child=""
cleanup() {
  rm -f "$out"
}
on_signal() {
  sig_code=$1
  sig_name=$2
  if [ -n "${child:-}" ]; then
    kill -"$sig_name" "$child" 2>/dev/null || true
    wait "$child" 2>/dev/null || true
  fi
  if [ "$printed" -eq 0 ] && [ -n "${out:-}" ] && [ -r "$out" ] && [ -s "$out" ]; then
    printed=1
    cat "$out" || true
  fi
  cleanup
  trap - HUP INT TERM EXIT
  exit "$sig_code"
}
trap 'cleanup' EXIT
trap 'on_signal 129 HUP' HUP
trap 'on_signal 130 INT' INT
trap 'on_signal 143 TERM' TERM

# Public-repository hygiene guard (no-op unless .loome-public-hygiene.json enables it).
if [ -f "$root/core/hooks/public_hygiene.py" ]; then
  python3 -B "$root/core/hooks/public_hygiene.py" check --tracked --repo "$root" || exit 1
fi

status=0
used_runner=0
if [ -f "$root/dev/run_tests.py" ]; then
  used_runner=1
  set -- python3 -B "$root/dev/run_tests.py"
  if [ "$mode" = "changed" ]; then
    set -- "$@" --changed
    if [ -n "$base" ]; then
      set -- "$@" "$base"
    fi
  fi
  if [ -n "$jobs" ]; then
    set -- "$@" --jobs "$jobs"
  fi
  if [ -n "$escalate_flag" ]; then
    set -- "$@" "$escalate_flag"
  fi
  "$@" >"$out" 2>&1 &
  child=$!
  wait "$child" || status=$?
else
  python3 -B -m unittest discover -s dev/tests >"$out" 2>&1 &
  child=$!
  wait "$child" || status=$?
fi

trap - HUP INT TERM
if [ "$printed" -eq 0 ] && [ -r "$out" ]; then
  printed=1
  cat "$out"
fi
ran=$(sed -n 's/^Ran \([0-9][0-9]*\) tests\{0,1\} in .*/\1/p' "$out" | tail -n 1)
skipped=$(sed -n 's/.*skipped=\([0-9][0-9]*\).*/\1/p' "$out" | tail -n 1)
label="full suite"
if [ "$used_runner" -eq 1 ] && [ "$mode" = "changed" ] && ! grep -q '^escalated to full suite:' "$out"; then
  label="changed suite"
fi

# Python < 3.12 exits 0 when no tests are found, so check the count too.
if [ "$status" -ne 0 ] || [ -z "$ran" ] || [ "$ran" -eq 0 ]; then
  echo "dev/check.sh: FAIL ($label, exit $status, ${ran:-no} tests ran); do not merge" >&2
  exit 1
fi
echo "dev/check.sh: PASS ($label, $ran tests, ${skipped:-0} skipped)"
