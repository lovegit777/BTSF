# Operations — how to run the workspace

For the human operator and for the orchestrator.

## Setup — done by the tools, not by you
The starting point is a machine with Claude Code and the Codex CLI. The first `/start <netuid>` (or the sentence
"start working on subnet N") runs `tools/btsf setup`, which is safe to run again at any time:

| step | what it does | if it cannot |
|---|---|---|
| Python environment | creates `.venv` and installs the Bittensor SDK (uses `uv` when present, else `venv` + `pip`) | prints the one package it needs root for |
| git, bubblewrap | installs them as root or through passwordless `sudo` | prints `sudo apt-get install -y <pkg>` |
| Claude, Codex | only checks they can be found | tells you which is missing |
| provider CLIs | installs the CLIs named in `config/providers.toml` into `.venv` | renting from that provider stays off |
| credentials | creates an empty `config/credentials.toml` (mode 600) from the example | — |
| poller | starts it, and adds a cron line (tagged with this workspace's path) that restarts it if it stops | says so; use `ops/btsf-watch.service` |

`tools/btsf setup --check` reports the same without changing anything, and ends with what only you can supply.
`tools/btsf status` begins with `setup: ⚠ NOT DONE` until it has run.

## Daily use
Open the workspace in Claude Code. `.claude/settings.json` makes the main session the **orchestrator**
(Opus 5.5, xhigh) and prints a status digest at session start.

| you want to | type |
|---|---|
| start work on a subnet | say "start working on subnet 56" — or `/start 56` |
| see what a subnet is before starting | `tools/btsf subnet-info 56` (name, repository, site — as published on-chain) |
| run one orchestration cycle | `/cycle` (or `/loop /cycle` to keep cycling) |
| handle a critical event now | `/react <event-id>` |
| get two independent reviews | `/dual-review <file or claim>` |
| run a research sweep | `/research <topic>` |
| see what every agent is doing, and repair what stopped | `/health` (the report alone: `tools/btsf health`) |
| clean up | `/tidy` |
| save state before compacting or leaving | `/checkpoint` |
| paste an announcement (until the Discord feed exists) | `tools/btsf event add -s <subnet> --source discord --sev P0 "<text>"` |

To work without the orchestrator persona, remove the `agent` key from `.claude/settings.json` (or override it
in `.claude/settings.local.json`).

## Sensors
Sensors are plain scripts — they cost no tokens and should run all the time.

```bash
tools/btsf watch once            # single pass over every sensor of every subnet
tools/btsf watch start           # the poller, detached: one instance per workspace; safe to repeat (also: stop, restart)
tools/btsf watch run             # the same in the foreground — prints one line per new event
tools/btsf events follow --sev P1   # stream new events from a running poller (what the Monitor tool watches)
tools/btsf status                # watcher alive? sensors healthy? pending events? fleet?
tools/btsf upstream status       # which validator revision each upstream checkout is at
```
The poller runs every sensor poll in its own process: a hung fetch or RPC on one subnet cannot delay another.

**Keep the poller alive outside any Claude session** — pick one:
- `tools/btsf watch start` — detached, logs to `.btsf/watch.log`; it does not survive a reboot.
- systemd (survives crashes and reboots): see `ops/btsf-watch.service`. Once the unit is enabled for this
  workspace, `watch start / stop / restart` drive it through systemd instead of starting a second copy.
- cron as a safety net for the first option: `*/5 * * * * cd <workspace> && tools/btsf watch start >/dev/null`.

**Inside a session**, the orchestrator arms the Monitor tool on `tools/btsf events follow --sev P1` so a new event
wakes it mid-task. Monitor windows last at most 30 minutes; `/cycle` re-arms it each time.

**Waking Claude when nobody is at the keyboard** (optional): set `[wake] p0_cmd` in `config/policy.toml`. The poller
runs it, detached, once for every unhandled P0 event in any inbox — including ones you paste by hand — with
`BTSF_EVENT_ID`, `BTSF_EVENT_SUBNET` and `BTSF_EVENT_TITLE` set, in a clean environment: add the names of any
other variables the hook needs (a desktop notifier wants `DISPLAY` and `DBUS_SESSION_BUS_ADDRESS`) as
`env = ["…"]` under `[wake]`. A hook that exits non-zero or hangs (5 min
deadline) is retried with backoff for as long as the event is pending, and `tools/btsf status` shows a wake-up
that keeps failing. Each hook runs under a small supervisor of its own that enforces the deadline — for the
hook and for anything it leaves running — and writes the result to `.btsf/wake/`. Every attempt is recorded
before it starts. Restarting the poller mid-hook therefore neither kills the hook (the systemd unit uses
`KillMode=process` for this reason) nor starts a second one beside it: the new poller waits for the recorded
result. (If the result is lost altogether — the machine went down — the hook is retried: delivery is
at-least-once, so a hook should tolerate running twice.) Examples:
```toml
p0_cmd = "notify-send \"BTSF P0\" \"$BTSF_EVENT_TITLE\""
# unattended reaction — read the note below before enabling
p0_cmd = "\"$(tools/btsf bin claude)\" -p \"A P0 event arrived: $BTSF_EVENT_ID. Handle it with the react skill.\" --agent orchestrator --max-budget-usd 25 >> .btsf/react.log 2>&1"
```
An unattended run can only do what the permission mode allows without prompting: every `tools/btsf` command runs,
renting stays inside the budget in `config/policy.toml`, and wallet commands (`btcli`) still stop at the `ask`
rules in `.claude/settings.json`. Start with a notification, and move to unattended reaction once you trust it.

### What each sensor reports
- **upstream** — `git fetch` of every `[[upstream]]` repo, all branches and pull-request heads, then the working
  tree is moved to the tracked ref (`track`, default: the default branch) so agents always read the validator
  code that is live. Default-branch
  change touching `critical_paths` → P0; other default-branch change → P1; a side branch or PR touching critical
  paths → P1 "pre-merge signal"; other side-branch churn → one batched P2; new tag → P1. *Tune `critical_paths`
  per subnet during onboarding — the defaults are generic.*
- **chain** — metagraph snapshot every 2 minutes: our deregistration (P0), our prune risk by the runtime's own
  rule — emission order, owner protection, non-immune floor (P0), crown lost (P0),
  crown change (P1), immunity ending (P1), burn move ≥ 20% (P1), registration burst from one coldkey (P1),
  top-N submissions (P1), the rest (P2). Needs `[ours] coldkeys` (public addresses) in `subnet.toml`.
- **sensor** — any command in `[[sensor]]`; an event carries the diff when its output changes. Use it for
  leaderboards, dashboards, Hugging Face listings. Commands run in a sandbox that contains only system
  directories and this workspace, read-only — no home directory, no credentials file — with an environment built from an
  allow-list: base variables plus the names in the sensor's `env = [...]` (and proxy settings if `proxy = true`)
  — and those extras only when you have granted them to that sensor *and that exact command* under
  `[sensor_env]` in `config/policy.toml`. `subnet.toml` is agent-editable, so a request there is never enough;
  an ungranted sensor fails visibly in `tools/btsf status` with the line to add. A sensor holding a grant runs
  without the workspace mounted, so grant credentials only to self-contained commands (`curl … | jq …`).
- **discord** — the announcement feed named in `config/credentials.toml` (`[discord] feed_url`), polled every
  minute; each new message in a kept channel is an event (P0 by default). Off until the URL is set.
- **resource** — `tools/btsf res probe` flags paid machines idle longer than `idle_alert_minutes`.

## Supervision — who watches the agents
Three layers, cheapest first:

1. **The job registry.** The orchestrator registers every dispatch with a deadline (`tools/btsf job start`) and
   closes it when the result is in; Codex runs register themselves. `tools/btsf job list` is always the answer
   to "what is running?" — including after a compaction or a crashed session, when no conversation remembers.
   A job is tied to the Claude session that registered it: when that session's process is gone, the job shows
   as `ORPHANED` immediately. Work that outlives a session is registered with `--detached`.
2. **The watchdog.** Every two minutes the poller runs `tools/btsf watchdog` in a process of its own: it checks
   the whole system, queues one P1 `keeper` event per *new* problem — a stalled job, a sensor blind for an hour,
   nobody running the cycle on a subnet while work waits there, a burst of failed jobs, a nearly full disk —
   and only then probes the fleet (in parallel, a bounded batch per pass), so a slow machine can cost the probe
   but never the alerts. A problem is announced when it opens and again only if it returns after being gone
   for 30 minutes. The events reach an open session through the same Monitor stream as every other event, and
   a monitor armed later still shows the unacked ones. If the pass itself dies twice in a row, the poller
   raises the event.
3. **The keeper agent** (`/health`). It reads the report, finds out why, restarts framework processes, marks dead
   jobs `lost` so the orchestrator can re-dispatch them, and logs the incident in `ops/INCIDENTS.md`.

```bash
tools/btsf health                # read-only whole-system report: problems first, then machinery / subnets / agents / fleet / tools
tools/btsf health --brief --check   # problems only; exit 1 = degraded, 2 = critical (for cron and scripts)
tools/btsf job list --all        # open jobs with deadline state, plus the last 20 closed
```
What each layer cannot see, and what covers it:
- The watchdog lives inside the poller, so it cannot report the poller's own death. systemd `Restart=always`
  or the cron line above covers that; `tools/btsf status` (printed at every session start) shows it.
- With no subnet onboarded there is no event queue: problems appear in `tools/btsf health` and `status` only,
  and are announced by the first pass after a subnet exists.
- Nothing inside Claude can notice that *no* session is open. Keeper events are P1, so they do not fire the
  P0 wake hook. For an alert when you are away, use cron:
  `*/10 * * * * cd <workspace> && tools/btsf health --brief --check > .btsf/health.txt || notify-send "BTSF" "$(head -3 .btsf/health.txt)"`
- A job nobody registered is invisible. The orchestrator's instructions and `/cycle` require registration;
  nothing enforces it. The report says "registered jobs" for that reason.
- A job with a long deadline that dies early is noticed at its deadline — unless it promised beats
  (`job start --beat-every 10`), in which case silence is noticed within the beat interval plus the grace period.
- A beat proves a job is alive, not that it is getting anywhere. One event is raised when a job has run for
  more than twice its *original* estimate, however often it re-stated its deadline; after that it is the
  report that shows it.
- Session ownership is read from `/proc`: the nearest ancestor process that is Claude Code, identified by
  pid, start time, boot and pid namespace. `ORPHANED` is reported only on proof — that exact process is gone
  or a zombie, or the machine has rebooted. Anything uncertain (an unreadable `/proc` entry, another
  namespace, a job registered from a plain terminal or cron) is judged by its deadline alone.
- "Nobody is running the cycle" is judged per subnet from the one stamp only the orchestrator writes there:
  `updated:` in STATE.md, which every cycle and checkpoint ends with. A watcher's ack, a job being registered
  or closed, a Codex run finishing do not count — and work on one subnet does not excuse five silent hours
  on another. An orchestrator that works for two hours without updating STATE.md will be nudged; that is intended.
- A deliberate pause is not a fault: `phase: paused` in a subnet's STATE.md silences that alarm for that
  subnet, whatever is queued. An unhandled P0 there is still reported.
- Sensors are judged against their own polling interval; jobs against their deadline plus `beat_grace_minutes`
  (so a job registered with the default 60-minute deadline and no beats is first called stalled after 80).

Thresholds live under `[keeper]` in `config/policy.toml` (all optional — the defaults are in
`tools/btsflib/core.py`): `interval_seconds` 120, `default_eta_minutes` 60, `beat_grace_minutes` 20,
`p0_max_minutes` 10, `p1_max_minutes` 240, `silent_minutes` 120, `blind_minutes` 60, `probe_minutes` 10,
`disk_min_gb` 5, `keep_closed_jobs` 200.

**Permissions.** `tools/btsf health`, `tools/btsf job …` and `tools/btsf watch start|restart` are not in the allow
list of `.claude/settings.json` (a human-only file), so outside auto mode each call asks first. To let the
orchestrator and the keeper use them without prompting, add to `permissions.allow`:
- `"Bash(tools/btsf health:*)"` — read-only: it reports and changes nothing.
- `"Bash(tools/btsf job:*)"` — writes the job registry and its companions under `.btsf/` (`jobs.json`,
  `jobs.seq`, and a `jobs.json.damaged-*` copy if the registry ever has to be reset) and nothing else.
- `"Bash(tools/btsf watch start:*)"`, `"Bash(tools/btsf watch restart:*)"` — start and stop the poller process.

Do not add `tools/btsf watchdog` to that list: it is the poller's own pass, it queues events and opens ssh
connections to the fleet, and no agent needs to run it.

## Credentials, providers and announcements
Everything secret lives in one file, `config/credentials.toml` — created empty by `tools/btsf setup`, gitignored,
readable only by your user. Fill in what you have; every entry is optional and switches one feature on:

| entry | switches on |
|---|---|
| `[vast] api_key` | renting from Vast.ai — full VMs with many CPU cores, GPUs by the hour |
| `[lium] api_key` | renting from Lium.io — low-cost GPUs |
| `[discord] feed_url` (+ `feed_token`) | announcements from the subnet's Discord channels become events |
| `[github] token` | higher API rate limits; private upstream repositories |
| `[huggingface] token` | subnets whose submissions are model or dataset uploads |

What protects it, exactly:
- agents are forbidden to read it (CLAUDE.md) and the Read and Edit tools are denied on it (`.claude/settings.json`);
- a sandboxed child — Codex, a sensor command — cannot see the file at all, and gets an allow-listed environment;
- a provider's CLI gets only its own provider's key, and credential values are scrubbed from whatever it prints
  and from sensor error messages before they reach a log or a status line;
- a P0 wake hook gets none of it unless you name a variable in `[wake] env` in `config/policy.toml`;
- `tools/btsf health` lists which entries are present — by name, never by value — and warns if the file is
  readable by other users, tracked by git, or if a stray root `.env` exists.

What does not: the agents and the provider CLIs run as your operating-system user, so a shell command could still
read the file. The protection against that is the rule and the permission system, not a sandbox. Use provider
keys you can rotate, and the spend caps the providers offer on their side, as the last line.

### Renting
```bash
tools/btsf cloud list                                   # which providers are usable right now
tools/btsf cloud vast search offers 'gpu_name=RTX_4090 num_gpus=1' -o dph --limit 20 --raw     # read-only passthrough
tools/btsf cloud lium ls --gpu H100 --max-price 2.50 --format json
tools/btsf cloud rent vast --id gpu-1 --offer <offer id> --query 'gpu_name=RTX_4090 num_gpus=1' --disk 100 \
                           --gpus 1x4090 -s <subnet> --task "C3 training" -- --image pytorch/pytorch
tools/btsf cloud release --id gpu-1                     # destroy it and free its budget
tools/btsf cloud register-key vast                      # once per provider that needs it: this machine's public ssh key
tools/btsf res list                                     # the ledger: what we pay for and what it is doing
```
Every `tools/btsf` command runs without a permission prompt, so the guards are in the code, not in a dialog:

- **Starting a paid machine** happens only in `cloud rent`. It reads the offer's price from the provider, reserves
  that price against `[vps] max_usd_per_hour` / `max_usd_per_day` in `config/policy.toml` (atomic, refused over the
  cap — both are 0 until you set them), and only then creates the machine, labelled so it can be found again
  whatever the create call returns. A create that fails or times out keeps its reservation: it may have worked.
  Extra create arguments are an allow-list too: nothing that adds a paid volume or changes the bid gets through.
  What the reservation covers is the hourly price including the disk asked for; bandwidth is metered by the
  provider on top and is not in the budget.
- **Destroying one** happens only in `cloud release`, and only for the instance carrying the label `cloud rent`
  wrote into the ledger before creating it — a label unique to this workspace, so neither another instance on
  the same account nor another workspace's machine can be hit. Two matches, or an id that contradicts the create
  receipt, stop everything. The ledger entry closes only when the provider answers, readably, that the instance
  is gone; an error or a cut-off answer changes nothing. `res rm --verified-gone` is refused for rented machines.
- **Everything else** a provider's CLI can do — transfer credit, top up, mint API keys, register ssh keys, change
  account — is refused: the passthrough runs only the read-only commands each provider's entry lists as `safe`,
  rejects options (and their abbreviations) that could send the key to another server, and pins the endpoint.
  `config/providers.toml` therefore decides what runs with your keys, and is edited by the human only.

Providers are plain entries in `config/providers.toml` (no secrets): the CLI to drive, the package that installs
it, which credential it needs, the safe commands, and the command templates the tools use. Adding another provider
is adding an entry. Two things to know: a Vast.ai VM is still a beta feature there (every VM offer also carries a
GPU, start-up can take half an hour); Lium rents containers with ssh, not VMs.

### Announcements
Put the feed URL in `[discord] feed_url` and, per subnet, list the channels to keep under `[discord]` in its
`subnet.toml`. The adapter expects a JSON list of `{id, channel, author, ts, content}`; if a feed differs, only
`_parse_feed` in `tools/btsflib/watch.py` needs changing. Without a feed, paste an announcement with
`tools/btsf event add -s <subnet> --source discord --sev P0 "<text>"` — it flows through the same pipeline.

### Wallets
Your *public* coldkey address(es) go in `[ours]` of each `subnet.toml`, with the wallet *name* in `wallet`. Key
files stay in `~/.bittensor/wallets`; agents are denied read access to them, and every `btcli` call asks you.

## Codex (second opinion)
```bash
tools/btsf codex review   -s <subnet> "Review subnets/<s>/PLAN.md as a gate before ..."   # → reviews/V-….codex.md
tools/btsf codex research -s <subnet> "Find methods for ..."                              # web search on → research/R-….codex.md
tools/btsf codex ask "…"                                                                  # → .btsf/codex/
```
Model and effort come from `config/models.toml` (`gpt-6.2-astra`, `xhigh`). Codex runs inside a sandbox that
contains only system directories, this workspace (read-only, the credentials file hidden) and Codex's own state directory —
no wallets, ssh keys or other logins exist inside it; its environment is an allow-list; and it can write only its
answer file (`reviews/*.codex.md`, `research/*.codex.md` or `.btsf/codex/`). `@file` arguments must be workspace files; pipe anything else on stdin. A run at `xhigh` can take
many minutes — launch it in the background and continue.

## Changing models
Claude agents: the `model:` and `effort:` lines in `.claude/agents/<name>.md`. Codex: `config/models.toml`.

## Troubleshooting
| symptom | check |
|---|---|
| `watcher: NOT RUNNING` | `tools/btsf watch start`; `.btsf/watch.log` for the reason it stopped |
| `health: DEGRADED / CRITICAL` | `tools/btsf health` lists each problem with its fix; `/health` has the keeper work through them |
| `jobs: … STALLED` | look where the job's `where` points; alive → `tools/btsf job beat <id> --eta <min>`, gone → `tools/btsf job lost <id>` and re-dispatch |
| `keeper` events while you paused on purpose | set `phase: paused` in that subnet's STATE.md |
| `watchdog: … health pass` old or failed | the poller predates the watchdog or its pass keeps dying: `tools/btsf health` by hand shows why; then `tools/btsf watch restart` |
| `fleet/machines.json is gone, but this workspace has had a fleet ledger` | the ledger was deleted while machines may still be billing: rebuild it from each provider's instance list. Only if there truly are no machines anywhere, delete `.btsf/fleet.established` |
| `fleet/machines.json` unreadable or a machine "has no usable id, status or price" | repair it by hand against each provider's instance list (a merge conflict is the usual cause). Do not restore an old copy — it may be missing a machine that is running. Until then nothing is rented, released or probed, on purpose |
| `cloud release` keeps saying the provider has not confirmed | the instance is still listed, or the provider's answer was not readable: look in the provider's console. If it truly is gone and the tool cannot see that, correct `fleet/machines.json` by hand — no command takes your word for it |
| `tools/btsf` says it needs Python 3.11 | the system Python is older and no project environment exists yet: install `uv` (the message prints the command) and run it again |
| `watch stop` / `restart` refuses | the kernel's lock table does not name the process holding the poller lock, so nothing was signalled: `pgrep -f 'btsf watch run'` and stop that process yourself |
| `watch start` says "hung" | a process holds the lock but writes no heartbeat: `tools/btsf watch restart` |
| a job shows `ORPHANED` | the session that registered it has ended: `tools/btsf job lost <id> --result "session ended"`, then re-dispatch if still wanted |
| registry "reset after damage" | the old jobs are in `.btsf/jobs.json.damaged-*`; re-register what was really running, then delete that file |
| registry "is gone" / "looks rolled back" | `.btsf/jobs.json` was deleted or replaced by an older copy; ask the orchestrator what is running and register it again |
| `ack` / `event show` says an id "exists in several subnets" | events queued before ids were made workspace-unique: add `-s <subnet>` |
| `sensors: chain FAILING` | `tools/btsf watch once --only chain`; SDK present in `.venv`? network reachable? |
| `sensors: upstream … FAILING` | `git -C subnets/<s>/upstream/<repo> fetch` by hand; private repo needs credentials |
| too many P0 events | `critical_paths` too broad — narrow them in `subnet.toml` |
| no events for a change you can see | `critical_paths` too narrow, or the branch is excluded by `watch_branches` |
| `codex … FAILED` | the log path it prints (`.btsf/codex/*.log`); `tools/btsf bin codex`; `codex login status` |
| `res reserve` refused | budget guard — the human raises the `[vps]` caps in `config/policy.toml` (there is no override flag) |
| `res rm` refused | pass `--verified-gone` only after the provider's list shows no machine; a fresh reservation also has to age `release_settle_minutes` first |
| sensor "has no grant" | it asks for a credential; add the printed `[sensor_env]` line to `config/policy.toml` if you agree |
| `gate` fails "validators now run …" | upstream changed after the parity run — pin again, re-run parity, log it, gate again |
| `run add --tier parity` refused | it needs `--pin` (or `--validator repo=<full sha>`), `--artifact`, `--artifact-sha256`, `--metric`, `--n` |
| `bubblewrap … required` | `sudo apt install bubblewrap`; as a last resort the human sets `[sandbox] require = false` |
