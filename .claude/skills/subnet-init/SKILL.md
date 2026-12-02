---
name: subnet-init
description: Onboard a Bittensor subnet into the workspace — scaffold, clone upstream, analyse mechanism and scoring, baseline the chain, write and review the first plan. Normally reached through /start; use it directly to (re)run onboarding for a subnet.
argument-hint: <netuid or subnet dir> [slug] [repo-url ...]
---

Onboard subnet: $ARGUMENTS

The aim is a reviewed first plan and running sensors as fast as possible. Run the phases below; inside each phase,
dispatch everything in one message so the agents work in parallel.

## Phase 0 — scaffold (seconds, do it yourself)
1. If `subnets/sn<netuid>-*/` does not exist yet: `tools/btsf new <netuid>` — the name and repository come from
   the identity the subnet's owner registered on-chain (`tools/btsf new <netuid> <slug> --repo <url>` overrides
   either). It creates `subnets/sn<netuid>-<slug>/` and clones upstream.
2. `tools/btsf watch once -s <subnet>` — records the upstream and chain baselines.
3. Check the poller is running (`tools/btsf status`); if not: `tools/btsf watch start`.
4. If `[ours]` in `subnet.toml` is empty, ask the human for the public coldkey address(es) and wallet name — and
   keep going; nothing below waits for the answer.

## Phase 1 — understand (parallel analyzers, one brief each)
- **analyzer A — scoring:** SUBNET.md §Mechanism, §Scoring (exact, with file:line), §Evaluation parity. Also propose
  `critical_paths` for `subnet.toml`.
- **analyzer B — rules and economics:** SUBNET.md §Summary, §Eligibility and rules, §Economics, §Cadence.
- **analyzer C — competition:** from `tools/btsf hotkeys` and public material — who leads, by how much, coldkey
  clusters, what top miners have published; draft SUBNET.md §Limit analysis. Hands rival facts to you for the watcher.
- **researcher** (background, with `tools/btsf codex research -s <subnet> "<same question>"` alongside): the best known
  methods for the task the validator measures.
When A returns, apply its `critical_paths` to `subnet.toml` (sensors pick it up on the next poll), and set what
only onboarding can know: `deciding_metric` (the name builders will log the emission-deciding score under — the
submission gate checks exactly that value), `track` under `[[upstream]]` if validators run a release tag or a
branch other than the default, and `ignore_uids` under `[chain]` for owner / burn UIDs that hold incentive
without competing.

## Phase 2 — plan
Dispatch `planner` with the analyzer returns and the research index: first PLAN.md, including work chunks sized to
the current fleet, the test policy, the hotkey plan, contingencies and warm standby.

## Phase 3 — review and start (parallel)
- `/dual-review` the plan (reviewer + Codex).
- At the same time dispatch what cannot be wrong whatever the review says: the builder chunks for the local
  evaluation / parity harness and a first working baseline, and `resource-manager` to map chunks to machines.
- Fold review blockers into a plan patch (`planner`), then continue.

## Finish
Update STATE.md: `phase: building`, `crown:` at the weakest status the evidence supports (normally `behind` or
`unknown`), position table, in-flight notes (the jobs themselves are in `tools/btsf job list`), anything blocked on the human. Report to the human in ≤10 lines:
how the subnet pays, where the leader is, our plan in three bullets, what you need from them.
