---
name: checkpoint
description: Write the current state into STATE.md so the conversation can be compacted or ended without loss. Use at chunk boundaries in long sessions, before /compact, and before stopping work.
argument-hint: [subnet]
---

Checkpoint: $ARGUMENTS (every subnet touched this session if empty)

The test of a good checkpoint: a brand-new session, reading only STATE.md, continues the work without asking
anything.

For each subnet touched:
1. Update the STATE.md header — `updated:` (UTC, `YYYY-MM-DDTHH:MM:SSZ`), `phase:`, `crown:` (the weakest status the
   evidence supports), `next:` (the single next action).
2. In flight: `tools/btsf job list` must show every running agent, background job and remote job, each with a
   `--where` that says how to check on it (tmux session, log path, machine) — register any that is missing and
   close any that already returned. In STATE.md §In flight keep only what each result unblocks.
3. §Position: only numbers with a run id or on-chain source.
4. §Blocked on the human: open questions with your recommendation and the deadline.
5. §Last cycle: ≤5 bullets, overwriting the old ones. Decisions and their reasons — not a narrative.
6. Anything learned this session that belongs elsewhere goes there now: a fact → SUBNET.md (analyzer), a plan
   change → PLAN.md (planner), a rival observation → intel/rivals.md (watcher). Do not park it in STATE.md.

Then confirm `tools/btsf status` shows the state you expect, and tell the human it is safe to `/compact` or close.
