---
name: health
description: Whole-system status — poller, sensors, event backlog, every open job and who holds it, machines, tools, disk — and repair of whatever has stopped. Use to see what every agent is doing, when status shows a health problem, when a `keeper` event arrives, after a crash or compaction, or when work seems to have gone quiet.
argument-hint: [subnet]
---

System health for: $ARGUMENTS (the whole workspace if empty)

1. **Report.** Run `tools/btsf health` and show its output to the human as it is — it is the whole-system status,
   and it costs no tokens to produce.

2. **Healthy → stop.** If the verdict is `OK`, you are done. Do not dispatch an agent to confirm that green is green.

3. **Not healthy → `keeper`.** Dispatch it with the problem lines as READ and this DONE WHEN: "every problem is
   either fixed or has a named owner and an exact command". While it works, carry on with anything the problems
   do not block. A `‼ events: P0 … unhandled` line is not the keeper's: run `/react <id>` yourself, now.

4. **Act on its return.**
   - `lost` jobs: decide whether the work is still wanted. If so, register a new job and re-dispatch with the brief
     the keeper gave, pointing at any partial output it found.
   - Fleet items → `resource-manager`. Sensor definition changes → apply to `subnet.toml` (yours) or ask `watcher`.
   - Human items → STATE.md §Blocked on the human, with the exact command or line to add.
   - Ack the `keeper` events it did not ack itself once their consequence is recorded.

5. **Report to the human in ≤8 lines:** the verdict, what was repaired, what is still open and who has it, and
   who is working on what right now.
