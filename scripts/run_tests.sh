#!/bin/sh
# Run the tests that need no Docker, one process per class, within limits that
# leave the host usable. Usage: scripts/run_tests.sh [NAME_PART]
set -eu
cd "$(dirname "$0")/.."
limit_mib=${T3_TEST_MEMORY_MIB:-3072}
cores=$(nproc)
# Half the cores stay free for the agents that share this host.
jobs=${T3_TEST_JOBS:-$((cores > 4 ? cores / 2 : 2))}

free_mib=$(awk '/^MemAvailable:/ {print int($2 / 1024)}' /proc/meminfo)
if [ "$free_mib" -lt "$((limit_mib + 1024))" ]; then
  echo "only $free_mib MiB of memory is available; $((limit_mib + 1024)) MiB needed" >&2
  exit 75
fi
if [ -z "${T3_TEST_CONFINED:-}" ] && [ "$(id -u)" = 0 ] &&
  [ -d /run/systemd/system ] && command -v systemd-run >/dev/null; then
  T3_TEST_CONFINED=1 exec systemd-run --scope --quiet --collect \
    -p MemoryMax="${limit_mib}M" -p MemorySwapMax=0 -p CPUWeight=20 \
    nice -n 10 "$0" "$@"
fi

logs=$(mktemp -d /var/tmp/t3m-tests.XXXXXX)
trap 'rm -rf "$logs"' EXIT
trap 'exit 130' INT TERM
export PYTHONPATH=tests:. PYTHONDONTWRITEBYTECODE=1 logs
python3 - "${1:-}" >"$logs/list" <<'PY'
import sys
import unittest

wanted, seen = sys.argv[1], set()


def walk(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            walk(item)
            continue
        name = item.id().rsplit(".", 1)[0]
        if "docker_integration" not in name and wanted in name and name not in seen:
            seen.add(name)
            print(name)


walk(unittest.defaultTestLoader.discover("tests"))
PY
status=0
# shellcheck disable=SC2016
xargs -P "$jobs" -I{} sh -c \
  'python3 -m unittest {} >"$logs/{}.log" 2>&1 || { echo "FAILED {}"; cat "$logs/{}.log"; exit 1; }' \
  <"$logs/list" || status=1
cat "$logs"/*.log | awk '/^Ran / {n += $2} END {print n + 0 " tests ran"}'
exit "$status"
