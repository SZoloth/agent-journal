#!/bin/sh
# PostToolUse fast path for the journal adapter.
# The adapter only records `gh pr create|merge` (adapter.capture_pr requires tool_input.command to start with gh),
# so a shell call whose decoded command plainly starts with something else exits here without starting Python.
# Usage: posttool_gate.sh PYTHON CLIENT
# jq decodes the JSON (escapes included). Whenever the gate cannot be sure (no jq, bad JSON, command not a
# string), the payload goes to the adapter, which makes the real decision.
input=$(cat)
jq=${AGENT_JOURNAL_JQ:-/usr/bin/jq}  # override for tests
[ -x "$jq" ] || jq=$(command -v jq 2>/dev/null)
if [ -n "$jq" ]; then
  verdict=$(printf '%s' "$input" | "$jq" -r 'if (.tool_input.command | type) == "string"
    then (if (.tool_input.command | test("^gh\\s")) then "pass" else "skip" end) else "pass" end' 2>/dev/null)
  [ "$verdict" = skip ] && exit 0
fi
printf '%s' "$input" | exec "$1" "$(dirname "$0")/adapter.py" hook "$2"
