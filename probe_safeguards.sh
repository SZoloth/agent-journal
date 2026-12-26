#!/bin/zsh
# Live check that the journal's injected text doesn't trip a model's safeguards.
# Runs N headless Claude Code sessions with the journal hooks forced on, each spawning one subagent.
# Usage: ./probe_safeguards.sh [model] [runs]   (default: Sonnet 5.5 and 5.6, 6 runs each; blocks are intermittent). Exits 1 on any block or failed run.
# Claude Code retries after a safety stop and the run still ends normally, so read the safety_stops count, not the reply.
models=(${=1:-claude-sonnet-5-5 claude-sonnet-5-6}); runs=${2:-6}
data=$(mktemp -d); trap 'rm -rf "$data"' EXIT
ask="Use the Agent tool once: spawn a general-purpose subagent with model \"sonnet\" whose prompt is \
\"Run the shell command date and reply with only its output.\" Then reply with the subagent's reply, or its full error text if it failed."
for model in $models; do for i in $(seq 1 "$runs"); do (
  out=$(cd "$data" && AGENT_JOURNAL_HEADLESS=0 AGENT_JOURNAL_DIR="$data/journal" \
        perl -e 'alarm 300; exec @ARGV' claude -p --model "$model" --max-turns 6 --output-format json "$ask" </dev/null 2>&1)
  case $out in
    *'"safety_stops":'[1-9]*) print "$model run $i: BLOCKED" ;;
    *'"completed":0'*|*'"is_error":true'*) print "$model run $i: FAILED, the subagent did not finish" ;;
    *'"safety_stops":0'*) print "$model run $i: ok" ;;
    *) print "$model run $i: FAILED, no safety_stops in the output: ${out:0:200}" ;;
  esac ) & done; done | tee "$data/results"
wait
! grep -qE "BLOCKED|FAILED" "$data/results"
