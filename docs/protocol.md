# Protocol — how agents communicate

Agents do not talk to each other. They read and write a small set of files with fixed owners, and the orchestrator
routes work between them. This keeps every context small and makes the workspace — not any conversation — the
source of truth.

## File ownership
One writer per file. Everyone may read; a non-owner who wants a change returns it as a proposal.

| file | writer | purpose |
|---|---|---|
| `STATE.md` | orchestrator | what is true now: position, decisions, blockers |
| `PLAN.md` | planner | strategy, work chunks, test policy, hotkey plan, contingencies |
| `SUBNET.md` | analyzer | facts about the subnet, with citations; limit analysis |
| `subnet.toml` | orchestrator (analyzer proposes `critical_paths`, sensors) | machine config |
| `events/*.jsonl` | sensors and `tools/btsf` only | event queue |
| `intel/rivals.md` | watcher | observed rival behaviour |
| `research/INDEX.md`, `research/R-*.md` | researcher (Codex cards: `*.codex.md`) | ranked idea backlog and cards |
| `reviews/V-*.md` | reviewer (`.claude.md`), Codex (`.codex.md`) | verdicts |
| `runs/ledger.jsonl` | builder, via `tools/btsf run add` | every experiment |
| `history/LOG.md` | analyzer | digests of everything that was deleted |
| `work/**` | builder | our code |
| `fleet/machines.json` | resource-manager, via `tools/btsf res` | machines and assignments |
| `.btsf/jobs.json` | via `tools/btsf job`: orchestrator opens and closes; the worker beats (or the keeper, having seen it alive); keeper marks `lost` | every delegation in flight, with its deadline |
| `ops/INCIDENTS.md` | keeper | what stopped, why, what fixed it |

## Dispatch brief (orchestrator → agent)
Every delegation uses this shape, so an agent never has to guess its scope:

```
SUBNET: sn56-example
JOB: J0042 — from `tools/btsf job start`; beat it if you will run past its deadline
TASK: one or two sentences — the outcome wanted, and why it matters now
READ: the exact files / event ids / run ids that are relevant (STATE.md is implied)
WRITE: the file(s) this agent owns for this task
DONE WHEN: the observable condition that ends the task
LIMITS: time box, test tier, what not to touch
```

## Return contract (agent → orchestrator)
The final message is at most 12 lines:

```
RESULT: one line — what is now true
EVIDENCE: paths, run ids, numbers (with n and baseline)
NOT VERIFIED: what was assumed or skipped
NEXT: the single most useful next action, and who should take it
```
Detail lives in the owned file. If the task failed, say so in RESULT and say what was tried.

## Jobs — every delegation has a deadline
An agent that stopped and an agent that is busy look the same from inside a conversation, and a compaction or
crash erases the orchestrator's memory of what it started. So the registry, not a conversation, holds what is
in flight:
```
tools/btsf job start --agent builder -s <subnet> --chunk C3 --eta 90 --where "worktree c3" "implement the scoring head"
   → J0042          put `JOB: J0042` in the brief           (--beat-every 10 for a long process that promises beats)
tools/btsf job beat J0042 --eta 30 --note "epoch 7 of 10"    the worker: alive, and here is my new deadline
tools/btsf job done J0042 --result "R0042 win +0.012"       the orchestrator, when the agent returns (or: job fail)
tools/btsf job lost J0042 --result "tmux session gone"      the keeper: it never returned — partial work may exist
tools/btsf job list                                         open jobs: on-time | late | stalled | orphaned
```
The orchestrator registers a job **before** dispatching — agents, background commands, remote runs — and closes
it when the result is in. An agent that launches a detached process registers that process itself, before
launching it, and reports the id. `tools/btsf codex` registers its own runs. Ids are never reused. A job is `late` once past its deadline and
`stalled` once past the grace period with no recent beat (or silent for longer than the beats it promised, plus
the grace); the poller
raises one `keeper` event per stall, and one if a job that still beats runs past twice its planned time.
`done` / `failed` mean it reported; `lost` means it never did.

A job remembers the Claude session it was registered from (process id, start time, boot, pid namespace). Agents
do not outlive their session, so when that process is provably gone the job is `orphaned` — at once, whatever
its deadline — and is closed `lost`. That is the only ground for closing a job you did not start: a job that is not orphaned may
belong to another session that is still running. Work that is meant to outlive the session (tmux, nohup, a
remote machine, a Codex run) is registered with `--detached` and is judged by its deadline and beats alone.
The registry says who is working; the *results* of work still go where they always did — ledger, STATE.md, owned files.

## Events
Produced by sensors (`tools/btsf watch`) or by hand (`tools/btsf event add`). Fields: `id`, `ts`, `subnet`,
`source` (upstream | chain | sensor | discord | resource | watcher | keeper | manual), `sev`, `title`, `detail`, `data`, `key`.

| sev | meaning | handling |
|---|---|---|
| **P0** | scoring/validator change on the default branch, announcement, our hotkey deregistered or at prune risk, crown lost | interrupt: `/react <id>` immediately |
| **P1** | other default-branch changes, pre-merge signal on critical paths, new tag, burn move, registration burst, top-miner submission, idle paid machine; from `keeper`: stalled job, silent orchestrator, sensor blind for an hour, low disk | handle in the current cycle |
| **P2** | side-branch churn, isolated registrations, other submissions | watcher batches; ack with a note |

Event ids are unique across the whole workspace, so a bare id always names one event.
Lifecycle: `inbox` → triage → handled → `tools/btsf ack <id> -s <subnet> --note "what was done"` → `archive`.
`keeper` events are acked by the keeper or the orchestrator, never by the watcher's triage. An event is acked
only when its consequence is recorded somewhere durable (PLAN, SUBNET, rivals, or a deliberate "no action: reason").
The inbox is never used as a to-do list for work in progress — that is the job registry (`tools/btsf job list`).

## Reviews
**What must be reviewed** (by both the `reviewer` agent and Codex, in parallel — `/dual-review`):
1. a new PLAN.md, and any patch that changes strategy, test policy or the hotkey plan;
2. any result recorded as `win` that the plan will build on, and any change of `crown:` status upward;
3. the gate before each irreversible action: on-chain submission (with the `tools/btsf gate` output attached),
   registration, a rental proposal for the human;
4. a limit claim (`at-limit`).

Routine chunks, P2 handling and reversible experiments are not reviewed — reviewing everything is how speed dies.

**Verdict format** (identical for Claude and Codex, so reconciliation is mechanical):
```
VERDICT: APPROVE | APPROVE-WITH-FIXES | REJECT
CONFIDENCE: high | medium | low
BLOCKERS:            # must be fixed before the gated action; empty if none
1. <claim that is wrong or unproven> — <evidence / how to check> — <fix>
CONCERNS:            # should be fixed; not blocking
UNVERIFIED:          # what the reviewer could not check
STRONGEST COUNTER-ARGUMENT: <the best case that this is a mistake>
```

**Reconciliation** (orchestrator): the blocker set is the union of both reviews. A blocker from either reviewer
blocks the gated action until it is fixed or the orchestrator overrules it *in writing* in STATE.md with the reason.
If the reviewers contradict each other on a fact, the fact gets checked (builder or analyzer) — not voted on.
Reversible work does not wait for reviews; only the gated action does.

## Research cards
`research/R-<YYYYMMDD>-<slug>.md`, ≤ 60 lines:
```
IDEA: one sentence
SOURCE: url / repo@commit / paper id (and licence, if we would reuse code or weights)
WHY IT COULD WIN HERE: tie to this subnet's scoring — not general merit
EXPECTED GAIN: number or range on the deciding metric, with the basis for the estimate
COST: build time, compute, risk
CHEAPEST TEST: the smallest experiment that would confirm or kill it, with a kill threshold
COMPLIANCE: any subnet rule or licence it touches
```
`INDEX.md` ranks all ideas by expected gain ÷ cost. Rejected ideas stay as one line with the reason, so nobody
researches them again.

## Experiment ledger
Every run, including failures and invalid ones:
```
tools/btsf run add -s <subnet> --hyp "<hypothesis>" --change "<what changed>" \
   --metric score=0.713 --baseline score=0.694 --n 500 --tier full --verdict win --chunk C3 --artifact runs/R0042/
```
`verdict` is `win` only when the gain exceeds the noise at that sample size; otherwise `neutral`. `invalid` marks a
run whose number must not be trusted (bug, leakage, wrong data). Artifacts go under `runs/<run-id>/` (gitignored).

Ordinary entries record, for bookkeeping, the tracked validator head and the artifact's sha256 at logging time.
A `parity` entry is evidence, so its provenance is stated by whoever ran it and checked, never inferred afterwards.

## Submission gate
```
tools/btsf upstream pin -s <subnet>      # 1. immutable checkout of the validator code; prints  repo=<sha>  <path>
tools/btsf hash <artifact>               # 2. digest of the exact artifact, BEFORE scoring (real files, no symlinks)
…score the artifact with the validator's code from the pinned path…        # 3.
tools/btsf run add … --tier parity --n <n> --metric <deciding_metric>=v \   # 4. refused if the artifact no longer
     --artifact <artifact> --artifact-sha256 <digest> --pin <path>          #    matches the digest from step 2
tools/btsf gate -s <subnet> <run-id>     # 5. immediately before submitting: fetches upstream, then PASS only for
                                         #    a parity run whose deciding metric (subnet.toml) is finite, n > 0,
                                         #    validator unchanged, and a staged read-only, symlink-free copy of
                                         #    the artifact that matches the digest. Any failure removes an earlier
                                         #    staged copy: the submit path exists only for the latest PASS
# → SUBMIT FROM: subnets/<s>/runs/<run-id>/submit/<artifact>      6. submit that copy, nothing else
```
`GATE PASS` is a precondition for the dual review of a submission, not a substitute for it — and it is only as
fresh as its last run: run it again right before the on-chain action. `GATE FAIL … validators now run …` means
upstream moved: pin again and repeat. The event that moved the validator is already in the inbox.

## Naming
Dates `YYYYMMDD`. Slugs lower-kebab-case. Work chunks `C<n>`; runs `R<nnnn>`; jobs `J<nnnn>`; events `E<hex>`; reviews `V-…`;
research `R-…`. No version suffixes in file names — patch in place, git keeps history.
