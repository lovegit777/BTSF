# STATE — {{NAME}}
updated: {{DATE}}
phase: onboarding
crown: unknown
next: run /subnet-init to produce SUBNET.md and the first PLAN.md

<!-- Orchestrator-owned. The first file every agent reads; it is "now", never history. Hard cap: 120 lines.
     phase: onboarding | building | competing | defending | paused
     crown: unknown | behind | parity | ahead-unverified | ahead-verified | at-limit
     Keep the five header lines above in `key: value` form — tools/btsf status parses them. -->

## Position (evidence only — every number cites a ledger run id or an on-chain observation)
| metric | ours | best rival | ceiling est. | source |
|---|---|---|---|---|

## In flight
- live table: `tools/btsf job list` — every dispatch is registered there with its deadline. Record here only what
  the registry cannot hold: what each job's result unblocks, and what to do if it fails

## Ready to ship
- fallback submission: none yet (rule: from the first working baseline onward, one is always staged)

## Hotkeys
- live table: `tools/btsf hotkeys` — record decisions and pending registrations here, not snapshots

## Blocked on the human
- (nothing)

## Last cycle (≤ 5 bullets, overwritten every cycle)
- workspace scaffolded
