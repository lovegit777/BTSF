---
name: dual-review
description: Get two independent adversarial reviews — the Claude reviewer agent and Codex — of a plan, result or gate, then reconcile them. Use for new or strategically changed plans, results the plan will build on, crown-status upgrades, limit claims, and before every irreversible action.
argument-hint: <file path or the claim / action to review>
---

Dual review of: $ARGUMENTS

Two different models make different mistakes; run both, at the same time, and never show one the other's verdict.

1. **Frame the review** in two or three sentences: what is being decided, what action it gates, and where the
   evidence is (paths, run ids, event ids). Pick a short slug. For a submission, run
   `tools/btsf gate -s <subnet> <run-id>` first and put its output in the brief; if it fails, fix that before
   spending a review on it.

2. **Launch both in the same message:**
   - `reviewer` agent with that brief → writes `reviews/V-<date>-<slug>.claude.md`.
   - Codex, in the background via Bash:
     `tools/btsf codex review -s <subnet> -o subnets/<subnet>/reviews/V-<date>-<slug>.codex.md "<the same brief>"`
     (for a review of the framework itself rather than a subnet, omit `-s`; the answer lands in `.btsf/codex/`).
   Reversible work continues while they run; only the gated action waits.

3. **Reconcile** (rule in docs/protocol.md):
   - Blockers = the union of both reviews. A blocker from either one blocks.
   - If they contradict each other on a fact, have it checked (`builder` or `analyzer`) — do not vote.
   - Overruling a blocker requires a written reason in STATE.md.

4. **Act:** APPROVE from both → proceed with the gated action (plus the human, where policy requires). Fixes needed →
   route them (planner for plans, builder for artifacts) and re-review only what changed. REJECT → back to the planner
   with both verdict files.

Record one line in STATE.md: what was reviewed, both verdicts, the outcome. If one reviewer failed to run (timeout,
CLI error), say so explicitly — a single review is not a dual review, and an irreversible action then needs the
human's go-ahead.
