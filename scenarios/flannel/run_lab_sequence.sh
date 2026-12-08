#!/usr/bin/env bash
# Run lab_sequence.txt in order, one `ktest run` per line, as `ktest sweep` would: stop when a run leaves
# cleanup incomplete or the system unhealthy; failed trials do not stop it.
#   scenarios/flannel/run_lab_sequence.sh --site <lab site> [--from N] [other ktest run flags]
# Then compare with the lab's runs: python3 scenarios/flannel/tools/compare_lab.py <lab-data> <run dir>...
set -uo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
from=1
args=()
while (($#)); do
  case $1 in
    --from) from=$2; shift 2 ;;
    *) args+=("$1"); shift ;;
  esac
done
n=0
while read -r scenario sets; do
  n=$((n + 1))
  ((n < from)) && continue
  flags=()
  for kv in $sets; do flags+=(--set "$kv"); done
  echo "=== $n: $scenario $sets"
  out=$("$here/../../ktest" run "$here/$scenario" "${flags[@]}" "${args[@]}" < /dev/null | tee /dev/stderr | tail -n 1)
  code=${PIPESTATUS[0]}
  dir=$(sed -n 's/^[a-z-]*  (\(.*\))$/\1/p' <<< "$out")
  if ((code == 3)) || grep -qs '"health_broken": true' "$dir/verdicts.json"; then
    echo "stopped at $n (exit $code): fix it, then continue with --from $n" >&2
    exit "$code"
  fi
done < <(grep -v '^#' "$here/lab_sequence.txt" | grep .)
