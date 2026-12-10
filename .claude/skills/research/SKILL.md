---
name: research
description: Run a research sweep with two independent researchers — the Claude researcher agent and Codex with web search — and merge the results into the ranked backlog. Use to find better methods for a subnet, to investigate a specific technique, or to keep the backlog fresh while nothing critical is happening.
argument-hint: [subnet] <topic or question — empty means the largest current gap>
---

Research sweep: $ARGUMENTS

1. **Frame the question** from STATE.md and PLAN.md: the deciding metric, our number, the leader's, the ceiling, and
   what has already been tried or rejected (`research/INDEX.md`). A sharp question gets sharp answers.

2. **Launch both in the same message, in the background:**
   - `researcher` agent with the question.
   - `tools/btsf codex research -s <subnet> "<the same question, plus: write cards in the format in docs/protocol.md>"`
     → `research/R-<date>-<slug>.codex.md`.
   Give them different emphasis when the question is broad (e.g. one on recent papers, one on rival and GitHub
   implementations) so their overlap is small.

3. **Merge** when they return: the researcher owns INDEX.md — dispatch it briefly (or do it yourself if trivial) to
   fold the Codex file into cards/rows, de-duplicate, and re-rank by expected gain ÷ cost.

4. **Use it:** if a new idea ranks above something in the current plan, dispatch `planner` to schedule its
   cheapest test. Ideas that would change strategy go through `/dual-review` with the plan patch.

Research never blocks a P0 and never stops: when a sweep ends and no P0 is active, the next gap gets a sweep.
