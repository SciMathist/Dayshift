#!/usr/bin/env bash
# Run Claude policy runs one after another: Opus at each effort level, on the Panda, seed 0.
# Run from this folder:  ./benchmark.sh     (stop with Ctrl+C; a finished run keeps its folder)
# Runs are sequential on purpose: every run uses the same server port.
# Each run writes its own folder under out/runs/. Pilot data, not a benchmark result.

set -u
cd "$(dirname "$0")"

MODELS="claude-opus-5-5"                      # Opus only (Haiku and Sonnet runs are done)
EFFORTS="low medium high"
SEEDS="0"
BUDGET_USD=5                                  # cap per run

for model in $MODELS; do
  for effort in $EFFORTS; do
    for seed in $SEEDS; do
      echo "=== $model  effort=$effort  seed=$seed  ($(date '+%H:%M'))"
      ../.venv/bin/python launch_claude_policy.py --robot panda --model "$model" --effort "$effort" \
        --seed "$seed" --video --budget-usd "$BUDGET_USD" 2>&1 | grep -E "run folder|RESULT|session end"
    done
  done
done
echo "done: runs are in out/runs/ and in the dashboard list"
