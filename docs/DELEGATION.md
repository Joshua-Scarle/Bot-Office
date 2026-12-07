# Delegation template (1.1.5)

Joshua, Dec 7 2026: delegate more to fresh, limited-context helpers instead of letting
persistent conversations grow. The compaction ladder (first nudge 150k, +50k per defer, 400k
hard cap, silence = compact) applies to every tracked Bot-Office bot automatically; this page
is the human half of the same rule.

## When to delegate

- Delegate bounded, independent slices: one experiment run, one file-family audit, one search
  sweep, one extraction batch. Keep synthesis and the owner conversation in the parent.
- Long or ongoing work goes to a persistent bot (`bot-task add --for <bot> --start`); short
  bounded work goes to a same-turn subagent or a background CLI run.
- Do not delegate when the task needs most of the parent's context, or the owner conversation.

## Every delegation carries

1. A self-contained brief: goal, inputs, exact paths, what done looks like, limits.
2. A return budget: summary back in chat, detail written to files. Never paste transcripts or
   dossiers back into the parent context.
3. An effort/model class: workers Medium, scouts Hydrogen-Low (paths + short excerpts, no bulk
   reading into the lead), High only for preregs, experiment design, and hard debugging.
4. A fresh session. Resuming a helper is allowed only for the persistent-reviewer pattern
   (same artifact, delta rounds; review sessions are exempt from the compaction ladder).

## Shape

- Leads/heads direct only: plan, assign, check, report. Doing goes down one level.
- Workers delegate one level down the same way; no sub-delegation beyond one level unless the
  brief says so. The parent owns the result.
- Ephemeral subagents are compact by construction (fresh session per run, scope bounded by the
  brief and the output-to-file rule). Their token spend still counts in the weekly meter.
