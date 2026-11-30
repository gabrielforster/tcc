#!/usr/bin/env bash
# Run a command under a memory and CPU ceiling at low priority. Parallel suites once
# swapped a 32 GB laptop to a halt; with swap disallowed the run is killed instead.
#
#   TEST_MEMORY=6G TEST_CPU=400% scripts/bounded.sh uv run pytest
#   TEST_BOUNDED=0 scripts/bounded.sh uv run pytest     # no ceiling, e.g. in CI
set -euo pipefail

memory="${TEST_MEMORY:-4G}"
cpu="${TEST_CPU:-200%}"

if [ "${TEST_BOUNDED:-1}" = "0" ]; then
  exec "$@"
fi

if command -v systemd-run >/dev/null 2>&1 && systemd-run --user --scope --quiet true 2>/dev/null; then
  set +e
  systemd-run --user --scope --quiet --collect \
    -p MemoryMax="$memory" -p MemorySwapMax=0 -p CPUQuota="$cpu" \
    -- nice -n 10 "$@"
  status=$?
  set -e
  # 137 is SIGKILL, how the OOM killer ends a process in the scope.
  if [ "$status" -eq 137 ]; then
    echo "bounded.sh: killed at the ${memory} memory ceiling; raise it with TEST_MEMORY=" >&2
  fi
  exit "$status"
fi

echo "bounded.sh: systemd-run unavailable; running at low priority with no memory ceiling" >&2
exec nice -n 10 "$@"
