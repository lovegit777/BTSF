---
name: react
description: Fast path for a critical (P0) event — upstream scoring change, announcement, our hotkey deregistered or at prune risk, crown lost. Executes the pre-decided contingency first, analyses in parallel, patches the plan, and gates only the irreversible step. Use the moment a P0 event appears.
argument-hint: <event-id>
---

React to event: $ARGUMENTS

Minutes matter. Do not re-plan from scratch and do not wait for one agent when another can start.

1. **Read the event** — `tools/btsf event show <id>` — and PLAN.md §7 Contingencies. That is all the reading you do.

2. **In one message, dispatch in parallel:**
   - **The contingency**, if a row matches: start its first action now (usually a `builder`; a `resource-manager`
     if it needs capacity). This is reversible work and does not wait for analysis.
   - **`analyzer` (impact mode)** on the event: what changed, what it invalidates, the fastest correct response,
     when it takes effect.
   - For chain events about our hotkeys (deregistered, prune risk, crown lost): `tools/btsf hotkeys` yourself, and an
     `analyzer` on *why* (rival improvement? our submission failing? scoring change?).

3. **When the analyzer returns:** if the contingency was right, let it run. If the plan needs changing, dispatch
   `planner` with the analyzer's return to patch PLAN.md, then redirect or cancel in-flight chunks it invalidates.

4. **Gate the irreversible step only.** When the response is ready to ship (new submission, registration,
   re-registration after a deregistration, rental): `tools/btsf gate -s <subnet> <parity-run-id>` must PASS — after
   an upstream change this is exactly what proves parity was re-run against the *new* validator — then
   `/dual-review` on that step with the gate output. Submit from the staged path the gate prints, and run the
   gate again if more than a few minutes pass before the on-chain action. Wallet actions and rentals beyond the budget need the human:
   ask now with the numbers and the deadline, and keep preparing meanwhile.

5. **Close the loop.** Update STATE.md (what happened, what is running, deadline).
   `tools/btsf ack <id> -s <subnet> --note "<response>"` — with the subnet the event line names.
   Tell the human in ≤6 lines: the event, our response, time from event to response, anything needed from them.

6. **Learn.** Add to PLAN.md §8 Warm standby (via `planner`) whatever would have made this reaction faster, and if
   no contingency matched, have the planner add one.
