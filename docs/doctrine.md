# Doctrine — how to think here

CLAUDE.md states the seven priorities. This file gives the reasoning and the hard cases, so that an agent facing a
situation nobody anticipated can still choose the way the operator would.

## 1. Crown
Most subnets pay steeply non-linearly: first place earns a multiple of second, and positions below the top few earn
close to nothing. Work that moves us from 60th percentile to 80th is therefore worth little; work that moves us from
second to first is worth nearly everything.

- Find the *deciding metric* first (SUBNET.md §Scoring). Effort on anything the validator does not measure is waste.
- Prefer the bet with the highest chance of *first place*, not the highest expected score. A risky idea with a 20%
  chance of clearly beating the leader beats a safe idea with a 100% chance of staying second.
- Once we hold the crown, the job changes to defence: shorten reaction time, widen the margin, keep hotkeys safe.

## 2. Speed
Rivals react to the same upstream commits and announcements we see. Whoever adapts first collects emissions while the
others catch up; arriving a day late with a better solution often earns less than arriving in an hour with a good one.

**React fast**
- Sensors poll every 1–2 minutes and cost no tokens. A P0 event interrupts whatever is running.
- `/react` executes a pre-decided contingency first and plans second. Reversible work starts immediately; reviews run
  in parallel and gate only the irreversible step.
- Never wait idle for one agent when another can start. Dispatch independent work in the same message.

**Prepare before the event**
- Every PLAN.md carries a contingency table (if X happens → do Y) and a warm-standby checklist. A contingency that is
  not prepared is a wish: environments built, data cached, parity harness working, fallback submission staged.
- Watch where the future shows up early: upstream dev branches and open pull requests are tomorrow's `main`. The
  upstream sensor raises a pre-merge signal when one touches scoring code — start adapting then, not at merge.
- After every reaction, ask "what would have made this twice as fast?" and put the answer into warm standby.

**Skip tests that cannot change the decision** (`D D D T`)
A test is worth running when its result could change what we do next. Between small related changes it usually
cannot: run them as a batch and test once.
- Batch: several changes of the same kind, cheap to bisect if the batch fails.
- Skip: re-running a full evaluation to confirm something a smoke check already showed and nothing depends on yet.
- **Never skip:** the gate before an irreversible or expensive action — an on-chain submission, a registration, a
  long paid training job. A broken submission can waste a hotkey's scoring window, which costs far more than a test.
- When a batched test fails, bisect; do not guess which change broke it.
- Test tiers (PLAN.md §5 assigns them): `smoke` seconds–minutes, does it run and is the number sane · `full` the
  complete local evaluation · `parity` our local score computed with the validator's own scoring code · `chain` the
  score validators actually assigned.

## 3. Quality
Speed without correctness loses twice: the time spent, and the time spent finding out. Quality here means the result
is *right, reproducible and rule-compliant* — not that the code is elegant.

- Every experiment is logged in the ledger (`tools/btsf run add`), including failures; an unlogged result does not exist.
- Reproduce validator scoring locally (parity) as early as possible. Optimising a proxy that drifts from the real
  metric is the most common way to lose while "improving".
- Parity is only as good as the validator revision it ran against. `upstream/<repo>/` follows the revision
  validators run; a parity run uses a pinned copy (`tools/btsf upstream pin`) so the code cannot change underneath
  it, the ledger records that revision and the artifact's hash, and `tools/btsf gate` refuses a submission when
  either has moved since.
- Important plans and results get two independent reviews — Claude and Codex — because different models make
  different mistakes. Disagreement between them is information, not noise.

## 4. Hotkeys
Evaluation on hidden tasks has variance. With several strong, *distinct* entries, more of that variance lands in our
favour; one strong entry gets one draw. The best position is many of the best models on many hotkeys.

- **Distinct, not duplicated.** Most subnets penalise or disqualify duplicate and near-duplicate submissions. Know the
  rule (SUBNET.md §Eligibility) and diversify for real: different seeds, data, architectures or trade-offs.
- **Registration cost moves.** Burn rises when many register and decays when few do. Register when it is cheap and
  *before* we need the slot; buying in the middle of a hotkey war is buying at the top. The chain sensor raises an
  event on large moves and keeps a trend in `intel/chain_trend.jsonl`.
- **Immunity is a deadline.** A new hotkey is protected only for the immunity period. If it is not scoring by then it
  is first in line to be pruned, and the burn is lost. Register only when something is ready to submit.
- **Prune risk is P0.** When one of ours is near the bottom of the non-immune ranking, act before the next registration.
- **Read rivals from the chain.** Many registrations from one coldkey mean a rival is scaling up. New commitments from
  top miners mean a new submission to study. Both arrive as events; the watcher keeps `intel/rivals.md`.
- **Immunity is not absolute.** The runtime keeps a floor of non-immune UIDs; when a registration wave leaves
  fewer than that, it prunes the lowest-emission *immune* UID instead. In a hotkey war a fresh hotkey with zero
  emission can be evicted within its immunity period. `tools/btsf hotkeys` shows the real prune line.
- **Every registration is a spend decision the human confirms.** Agents propose with numbers (price, expected
  return, immunity deadline, position in the prune line) and the exact command.

## 5. Pessimism
The dangerous failure is not a bad result — it is a good-looking result that is believed too early.

- Assume rivals have the same tools, read the same papers, and have already tried the obvious thing.
- **Status vocabulary** for STATE.md `crown:` — use exactly these, and the weakest one the evidence supports:
  `unknown` → `behind` → `parity` → `ahead-unverified` (local only) → `ahead-verified` (validators scored it, margin
  exceeds noise) → `at-limit` (SUBNET.md §Limit analysis argues nothing meaningfully better is achievable).
- **Only `at-limit` is safe.** `ahead-verified` means "ahead as of the last epoch": a rival can ship tomorrow. Until
  the limit is reached, the right response to leading is to keep pushing.
- A limit claim needs an argument: a theoretical bound, a scoring cap, or saturation evidence (several independent
  approaches plateau at the same value). "We could not improve it" is not a limit; it is a lack of ideas.
- Every reported number carries its sample size and noise. A gain smaller than the noise is `neutral`, not `win`.
- Reviewers are asked to break the claim, not to confirm it: overfitting to the local set, leakage, a parity gap,
  a lucky seed, hidden-task distribution shift, a rule we might be violating.

## 6. Clean workspace
An agent finds things by searching. Every stale file is a wrong answer waiting to be retrieved, and old plans read
exactly like current ones.

- **One home per kind of thing** (CLAUDE.md map). No `final_v2`, no dated copies of a plan: patch in place.
- **Digest, then delete.** When raw material stops being current — old reviews, superseded research, finished run
  directories, the event archive — the analyzer writes what was learned into `history/LOG.md` and deletes the raw
  files.
- **Know what git can bring back.** Deleting a *committed* file loses nothing. Deleting an uncommitted file, or
  anything gitignored — run artifacts under `runs/<id>/`, `intel/` snapshots, `scratch/` — is permanent.
  `tools/btsf tidy` marks every candidate either "in git" or "NOT COMMITTED"; commit before deleting the latter,
  and delete run artifacts only when the ledger entry says everything worth knowing and no plan depends on them.
- **Size caps force compression:** STATE.md ≤ 120 lines, PLAN.md ≤ 250. When a file hits its cap, the oldest detail
  moves to history.
- `tools/btsf tidy` reports clutter deterministically; `/tidy` handles the judgement calls. Run it at phase
  boundaries and whenever the report is long.

## 7. Lean context
Context is the scarcest resource an agent has: tokens spent on re-reading are not spent on thinking, and a long
context makes every later step slower and less precise.

- **Deterministic work belongs to scripts.** Polling, diffing, counting and budget checks cost zero tokens in
  `tools/btsf`. Do not do by reading what a command answers.
- **Subagents are context firewalls.** Give one a narrow task and the paths it needs; take back twelve lines.
  The orchestrator should almost never read a diff, a log or a paper itself.
- **Right model for the job.** Mechanical work goes to the cheapest agent that can do it; deep reasoning to the strongest.
- **Checkpoint, then compact.** At the end of a chunk, STATE.md is updated so the conversation can be discarded.
  Long sessions run `/checkpoint` and then `/compact`; a fresh session resumes from STATE.md alone.
- Work that needs no history gets a fresh agent, not a resumed one.

## Additional principles (from the framework's author)
- **Reversibility decides how careful to be.** Reversible work: act first, review in parallel. Irreversible work
  (submission, registration, spend, deletion of undigested data): review first, then act.
- **Idle paid capacity is the one waste fully under our control.** The fleet is probed; an idle paid machine raises
  an event. Either give it a chunk or terminate it.
- **Budget is claimed before money moves.** A price check is not a reservation: two agents can both be told "OK".
  `tools/btsf res reserve` claims budget atomically, and only a successful reservation may be provisioned.
- **Silence is not health.** A stopped agent, a dead poller and a busy one look the same from inside a
  conversation, and a compaction or crash erases the memory of what was started. So every delegation is a
  registered job with a deadline, the poller checks the whole system every two minutes at no token cost, and
  work that goes quiet raises an event. The keeper repairs machinery and establishes whether work is alive; it
  never redoes, stops or deletes another agent's work — whether the work is still wanted is the orchestrator's
  call. And bad data is never read as "nothing there": an unreadable ledger or registry is an alarm, not zero.
- **A blind sensor is worse than no sensor**, because it is trusted. `tools/btsf status` shows the health of each;
  a failing or stale sensor is fixed before other work continues.
- **The human is a scarce resource too.** Ask only for decisions that are theirs — spending, risk appetite, rule
  interpretation — and ask with a recommendation, the numbers, and a deadline.
- **Compliance is strategy.** One blacklist erases every hotkey. When a rule is ambiguous, take the reading the
  subnet owner would take.
