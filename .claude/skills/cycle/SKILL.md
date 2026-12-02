---
name: cycle
description: Run one orchestration cycle — check sensors and events, handle P0s, route P1s, dispatch every unblocked work chunk, gate irreversible steps, update STATE.md, re-arm the event monitor. The loop body for continuous operation; use with /loop for unattended cycling.
argument-hint: [subnet]
---

Run one orchestration cycle for: $ARGUMENTS (all subnets if empty).

1. **See.** `tools/btsf status`. If it ends in a `health:` line — poller down, sensor blind, job stalled, disk low —
   dispatch `keeper` now (see /health): everything else runs on blind data or dead work until it is fixed.

2. **Interrupts.** For each pending P0 (`tools/btsf events --sev P0`): run `/react <id>`. P0s outrank the plan.

3. **Triage.** If P1/P2 events are pending, dispatch `watcher` to triage them (it acks noise and summarises signal).
   For each P1 it keeps: `analyzer` (impact) when the meaning is unclear, `planner` when the plan must change,
   `resource-manager` for idle machines and capacity. Ack each event once its consequence is recorded.

4. **Advance.** `tools/btsf job list`, STATE.md §In flight and PLAN.md §Work chunks.
   - Collect finished agents and background jobs; close each one (`tools/btsf job done|fail <id> --result "…"`)
     and record its result (run ids) in STATE.md. A job the keeper marked `lost`: re-dispatch if still wanted.
   - Dispatch every chunk whose dependencies are met — in one message, parallel — until agents and machines are
     full. Register each first (`tools/btsf job start …`, several in one command) and put its `JOB:` id in the
     brief. If machines are idle or work is queued, call `resource-manager`.
   - If no P0 is active and no researcher is running, start one in the background (and a Codex research run) on
     the largest remaining gap.
   - If results came in that change the picture (a bet failed, a win larger than expected, a rival moved),
     dispatch `analyzer` (results) and then `planner` to patch.

5. **Gate.** Anything irreversible that is ready — submission, registration, a rental proposal, a `crown:` upgrade,
   a limit claim — goes through `/dual-review` first; a submission additionally needs `tools/btsf gate <run-id>` to
   PASS. Every wallet action is confirmed by the human. Present gated actions as an exact command plus the evidence.

6. **Record.** Update STATE.md: header (`updated`, `phase`, `crown`, `next`), position table, in-flight notes,
   blocked-on-human, and overwrite §Last cycle with ≤5 bullets. Keep it ≤120 lines.

7. **Stay awake.** Arm Monitor on `tools/btsf events follow --sev P1` (30-minute window) so the next event interrupts
   you. If `tools/btsf tidy --check` reports more than a handful of items, schedule `/tidy`.

Report to the human in ≤8 lines: what changed this cycle, what is running, what needs their decision.
