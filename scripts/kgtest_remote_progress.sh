#!/bin/bash
# Read runtime paths from environment so any CodeBuddy agent can use this skill.
BENCH_ROOT="${KGTEST_BENCH_ROOT:-/home/gw/bench}"
CTL_REL="${KGTEST_CTL_DIR:-data/rust_ablation}"
OUT_REL="${KGTEST_OUT_DIR:-runs_rust_amd}"
GW_PREFIX="${KGTEST_CONTAINER_PREFIX:-kg_}"
cd "$BENCH_ROOT" || exit 1
CTL=$CTL_REL
OUT=$OUT_REL
DONE=0
MISS=0
while IFS=$'\t' read -r I A C; do
  [ -z "$I" ] && continue
  if [ -f "$OUT/$I/${A}_s0/report.json" ]; then DONE=$((DONE+1)); else MISS=$((MISS+1)); fi
done < $CTL/jobqueue_priority.tsv
G30=$(curl -s -m 5 -o /dev/null -w "%{http_code}" http://127.0.0.1:8630/v1/models 2>/dev/null)
G32=$(curl -s -m 5 -o /dev/null -w "%{http_code}" http://127.0.0.1:8632/v1/models 2>/dev/null)
CONT=$(docker ps --format "{{.Names}}" 2>/dev/null | grep -c "^${GW_PREFIX}")
POOL=$(ps aux 2>/dev/null | grep -E "pool_.*\.sh" | grep -v grep | wc -l)
# live cells: host-side run_cell_*.sh processes still driving a container. More reliable
# than log mtime — a single LLM call can take 400s+ with no log write while still alive.
LIVE=$(ps -eo cmd 2>/dev/null | grep -E "run_cell[^ ]*\.sh run " | grep -v grep | wc -l)
FAIL=$(grep -c "rc=1" $CTL/results.log 2>/dev/null)
PAUSE=$(grep -c "status=paused" $CTL/results.log 2>/dev/null)
# freshest run.log mtime across active cells (minutes since last write) — distinguishes
# "hard instances still computing" (fresh logs) from "all workers stuck" (stale logs)
FRESHEST=9999
for d in "$OUT"/*/*_s0; do
  [ -f "$d/run.log" ] || continue
  m=$(stat -c %Y "$d/run.log" 2>/dev/null) || continue
  age=$(( ($(date +%s) - m) / 60 ))
  [ "$age" -lt "$FRESHEST" ] && FRESHEST=$age
done
echo "done=$DONE miss=$MISS gw8630=$G30 gw8632=$G32 containers=$CONT pools=$POOL live=$LIVE rc1=$FAIL paused=$PAUSE fresh_min=$FRESHEST"
echo "last: $(tail -1 $CTL/results.log)"
