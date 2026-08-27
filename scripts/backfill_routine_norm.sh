#!/bin/bash
set -euo pipefail
u="${NEO4J_AUTH%%/*}"
p="${NEO4J_AUTH#*/}"
total=0
batches=0
echo "start $(date -u +%H:%M:%S)"
while true; do
  n=$(cypher-shell -u "$u" -p "$p" --format plain --file /tmp/backfill_routine_norm.cypher | tail -n 1)
  case "$n" in
    ''|*[!0-9]*)
      echo "bad batch result: $n" >&2
      exit 1
      ;;
  esac
  batches=$((batches + 1))
  total=$((total + n))
  if [ $((batches % 20)) -eq 0 ] || [ "$n" -lt 2000 ]; then
    echo "$(date -u +%H:%M:%S) batch=$n total=$total"
  fi
  if [ "$n" -lt 2000 ]; then
    break
  fi
done
echo "DONE total=$total"
