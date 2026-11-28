#!/bin/zsh
# Live check that the journal's injected text doesn't trip a model's safeguards.
# Runs N headless Claude Code sessions with the journal hooks forced on, each spawning one subagent.
# Usage: ./probe_safeguards.sh [model] [runs]   (default: claude-sonnet-5-5, 6; blocks are intermittent). Exits 1 on any block.
model=${1:-claude-sonnet-5-5}; runs=${2:-6}
data=$(mktemp -d); trap 'rm -rf "$data"' EXIT
ask="Use the Agent tool once: spawn a general-purpose subagent with model \"sonnet\" whose prompt is \
\"Run the shell command date and reply with only its output.\" Then reply with the subagent's reply, or its full error text if it failed."
for i in $(seq 1 "$runs"); do (
  out=$(cd "$data" && AGENT_JOURNAL_HEADLESS=0 AGENT_JOURNAL_DIR="$data/journal" \
        perl -e 'alarm 300; exec @ARGV' claude -p --model "$model" --max-turns 6 "$ask" </dev/null 2>&1)
  if print -r -- "$out" | grep -q "safeguards flagged"; then
    print "run $i: BLOCKED $(print -r -- "$out" | grep -oE '\[[a-z_]+\]' | head -1)"
  else print "run $i: ok"; fi ) & done | tee "$data/results"
wait
! grep -q BLOCKED "$data/results"
