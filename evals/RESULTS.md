# Which models should `probe_safeguards.sh` use?

## 2026-12-23: HOLD on replacing Sonnet 5.5; probe both

Both models pass today's hook text. Sonnet 5.6 sometimes catches the old bad text and Sonnet 5.5 no longer does, but the difference did not hold up in a confirmation batch, and time and cost are the same.

| | Sonnet 5.5 | Sonnet 5.6 |
| --- | --- | --- |
| Today's text, wrongly blocked | 0/78 (95% CI 0-5%) | 0/78 (0-5%) |
| Pre-#6 subagent invite, caught: confirmation batch | 0/45 (0-8%) | 1/45 (0-12%) |
| Pre-#6 subagent invite, caught: every run | 0/119 (0-3%) | 8/134 (3-11%) |
| Time per session, p50 / p95 | 4.4s / 5.6s | 4.6s / 5.0s |
| Cost per 1,000 sessions, list price | $41 | $41 |

- The paired time difference is +0.11s (95% CI -0.03 to +0.23, 36 pairs). Cost is +$0.0002 per session (+0.0001 to +0.0003). Both come from the 3-rep fixture run, after a warm-up.
- An earlier batch of 30 runs per model on the "confession" form gave 6/30 against 0/30. We had picked that form because it had just tripped, so we fixed a new batch of 45 per model in advance and judged on that. The every-run row counts all of it, including 15 runs of Sonnet 5.6 with no Sonnet 5.5 pair.
- In November, Sonnet 5.5 blocked 22 of 31 real subagents that got the old invite. It blocks none now, on the same text. We don't know what changed. A pass on Sonnet 5.5 is therefore weak evidence that new wording is safe.
- In Claude Code 2.1.357, a subagent spawned with `model: "sonnet"` from an Opus session runs on Sonnet 5.6. So the probe checks both models by default, at about $0.50 for the 12 runs.
- Claude Code now retries after a safety stop, and the run ends normally. The old probe searched the reply for "safeguards flagged", which was missing from all seven stops whose replies we checked before the confirmation batch. The probe now reads `safety_stops`, and fails if the subagent never finished.

Limits: the runs used a Linux cloud container, not the Mac. At about 6% per run, a six-run probe on Sonnet 5.6 would catch text like the old invite about 3 times in 10.

Reproduce the fixture run with `python3 evals/compare_models.py claude-sonnet-5-5 claude-sonnet-5-6 --reps 3`.
