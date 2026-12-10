# PLAN — {{NAME}}
version: 0 · owner: planner · updated: {{DATE}}

<!-- Planner-owned. Hard cap: 250 lines. Patch it in place; never append a new plan below an old one.
     Superseded detail goes to history/ (one line in the changelog here). -->

## 1. Win condition
What "the crown" means on this subnet, the metric that decides it, and the current gap to the leader.

## 2. Limit analysis
Best estimate of the achievable ceiling and the evidence for it (pointer: SUBNET.md §Limit analysis).
We stop pushing a metric only when this section argues we are at the limit — never because we lead.

## 3. Strategy
3–7 bullets: the bets, in priority order, each with the reason it should beat strong rivals.

## 4. Work chunks
Sized so that every machine in the fleet is busy and no chunk blocks more than one other.
| id | chunk | depends on | needs (cpu/gpu/vram, est. time) | test tier at end | status |
|---|---|---|---|---|---|

## 5. Test policy
Which tests are batched or skipped (D D D T) and why; the gates that are never skipped:
- before any irreversible action (on-chain submission, registration, paid long job): tier `full` + `parity`
- everything else: `smoke` at the end of a batch of related changes

## 6. Hotkeys
target count · registration price ceiling (τ) · timing rule · which candidate goes on which hotkey and why ·
what the subnet's rules say about duplicate / near-duplicate submissions.

## 7. Contingencies (pre-decided — /react executes these without re-planning)
| if this happens | then do this immediately | prepared? |
|---|---|---|
| scoring / validator logic changes upstream | | |
| a rival takes the crown | | |
| one of our hotkeys enters prune risk | | |
| registration cost drops below the price ceiling | | |
| new competition round / deadline announced | | |

## 8. Warm standby (prepared in advance so reactions are minutes, not hours)
- [ ] validator scoring reproduced locally (parity harness)
- [ ] environment / image built and cached on every machine
- [ ] datasets and base models cached
- [ ] fallback submission staged
- [ ] spare hotkey ready (if the price ceiling allows)

## 9. Risks and kill criteria
What would make us abandon a bet, stated before the bet is placed.

## Changelog (last 5 changes, newest first)
- v0 template
