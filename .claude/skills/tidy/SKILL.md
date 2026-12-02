---
name: tidy
description: Clean the workspace — delete expired scratch, digest stale reviews, research, run artifacts and event archives into history and remove the originals, compress files over their size caps, relocate strays. Use at phase boundaries, when `tools/btsf tidy` reports clutter, or when agents start finding outdated files.
argument-hint: [subnet]
---

Tidy: $ARGUMENTS (all subnets if empty)

Clutter misleads agents: an old plan reads exactly like a current one. The rule is **digest, then delete**.
Git brings back only what was committed: the report marks each candidate "in git" or "NOT COMMITTED", and run
artifacts are gitignored, so deleting those is permanent.

1. `tools/btsf tidy --apply` — removes what is always safe (expired scratch, caches, empty run dirs, validator pins
   no recent run refers to) and prints the report of everything that needs judgement. Pins are **kept** while
   any job is open on that subnet (`tools/btsf job list`): a parity run reaches the ledger only when it ends,
   so an unreferenced pin may be the one a running job is scoring against. Run it again when the jobs are done.
   If the report contains "NOT COMMITTED" items, ask the human to commit (or for permission to commit) before
   anything of that kind is deleted; until then, digest them and leave the files in place.

2. For each subnet with items, dispatch one `analyzer` in digest mode with the report section as its brief:
   - **digest-then-delete candidates** → one dated entry in `history/LOG.md` (decisions, dead ends, lessons,
     numbers worth keeping), then delete the files that are "in git".
   - **stale run dirs** → deletion is permanent. Delete only when the ledger entry already holds what matters
     (metric, n, baseline, verdict, what changed), the run is not a winner, and no plan chunk or pending
     submission refers to it; otherwise keep it and say why.
   - **events archive over cap** → summarise the period (what changed upstream, rival moves, burn trend), then
     `tools/btsf event trim -s <subnet>`.
   - **strays** → move into the right place in the layout, or delete.

3. **Size caps:** STATE.md over cap → compress it yourself (you own it). PLAN.md over cap → `planner` compresses;
   superseded detail goes to the analyzer's digest. `research/INDEX.md`: `researcher` collapses long-rejected ideas.

4. `tools/btsf tidy --check` should now report clean, apart from items waiting for a commit. Tell the human what
   was removed in ≤5 lines and what is waiting for their commit.

Do not delete anything under `work/`, `upstream/`, a winning run still referenced by the plan, or any file the
report did not list — and never delete undigested material to make the report shorter.
