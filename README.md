# BTSF — Bittensor Subnet Framework

A Claude Code workspace that runs a team of AI agents to compete on Bittensor subnets: onboard a subnet, watch
everything that can change the game, plan, research, build, review, and react — fast.

## Quick start
You need a Linux machine (a VPS is fine) with **Claude Code** and the **Codex CLI** installed and logged in.
Nothing else.

```bash
git clone <this repository> btsf && cd btsf && claude
```
Then say:

> **Start working on subnet 56**

That one sentence is the whole interface. The orchestrator sets the machine up (`tools/btsf setup`: Python
environment, sandbox, provider CLIs, sensor poller and its keep-alive), reads from the chain what subnet 56 is and
where its code lives, onboards it — mechanism, scoring, rivals, first plan, two independent reviews — and keeps
cycling. `/health` shows what every agent is doing at any time.

**What you bring, when you want the feature** — none of it is needed to start:

| you provide | where | it turns on |
|---|---|---|
| Vast.ai API key | `config/credentials.toml` → `[vast] api_key` | renting full VMs (many CPU cores) and GPUs |
| Lium.io API key | `config/credentials.toml` → `[lium] api_key` | renting low-cost GPUs |
| Discord announcement feed URL | `config/credentials.toml` → `[discord] feed_url` | announcements become events within a minute |
| a rental budget | `config/policy.toml` → `[vps] max_usd_per_hour`, `max_usd_per_day` | agents may rent, up to that cap |
| your **public** coldkey address | `subnets/<subnet>/subnet.toml` → `[ours]` | your hotkeys are watched and protected |

`config/credentials.toml` is created empty by the setup, is gitignored and readable only by your user. Agents are
forbidden to read it and the Read tool is denied on it; the tools load it themselves, hand each provider's CLI only
its own key, scrub keys from what those CLIs print, and hide the file from Codex and from sensor commands. That is
a rule plus tool-level guards, not an operating-system wall: the agents run as your user, so use provider keys
you could afford to rotate, and set the spend caps the providers themselves offer. Wallet keys never go in the
file — they stay in `~/.bittensor/wallets`, and every wallet action asks you first.

## How it works
```
                     ┌──────────────── sensors (scripts, zero tokens) ────────────────┐
                     │ upstream git: all branches + PRs · chain: metagraph diffs       │
                     │ custom commands · Discord feed · fleet probe                    │
                     └───────────────────────────┬────────────────────────────────────┘
                                                 │ events  P0 interrupt · P1 this cycle · P2 batch
                                                 ▼
   human ◄──── decisions ────►  ORCHESTRATOR (Opus 5.5 xhigh)  — routes, dispatches, keeps STATE.md true
                                    │
      ┌──────────┬──────────┬───────┴───┬──────────────┬───────────────┬───────────┐
      ▼          ▼          ▼           ▼              ▼               ▼           ▼
   watcher    analyzer   planner    researcher      reviewer     resource-mgr   builder
   Sonnet 5.5 Opus 5.5   Fable 5.2  Fable 5.2       Fable 5.2    Opus 5.5       Opus 5.5
   triage,    impact,    PLAN.md    + Codex Astra   + Codex Astra fleet, rent,  code, runs,
   rivals     digests               6.2 (web)       6.2           release       ledger

   KEEPER (Sonnet 5.5) supervises all of the above: every dispatch is a registered job with a deadline, the
   poller checks the whole system every two minutes, and the keeper reports status, restarts the poller and
   hands dead jobs back to the orchestrator for re-dispatch.

   Agents never talk to each other — they read and write files with one owner each:
   STATE.md (now) · PLAN.md (next) · SUBNET.md (facts) · events · research · reviews · runs/ledger · history
```

**A critical update, end to end.** A commit touching validator scoring lands upstream → the upstream sensor raises a
P0 event within a minute → the orchestrator runs `/react`: it starts the pre-decided contingency from PLAN.md,
and in parallel an analyzer reads the diff and reports what it invalidates → the planner patches the plan → builders
adapt → Claude and Codex review the new submission independently → the human approves any spend → submit.
A pull request touching the same files would have raised a *pre-merge signal* days earlier.

## What is where
| path | what |
|---|---|
| [CLAUDE.md](CLAUDE.md) | the constitution every agent loads: priorities, map, rules, hard rails |
| [docs/doctrine.md](docs/doctrine.md) | the reasoning behind each rule and how to apply it in hard cases |
| [docs/protocol.md](docs/protocol.md) | file ownership, brief and return formats, event severities, review verdicts |
| [docs/operations.md](docs/operations.md) | setup, sensors, supervision, wake hooks, credentials and providers, Codex, troubleshooting |
| `.claude/agents/` | the nine agent definitions (model and effort are in each file's header) |
| `.claude/skills/` | procedures: `/start` `/subnet-init` `/cycle` `/react` `/health` `/dual-review` `/research` `/tidy` `/checkpoint` |
| `tools/btsf` | deterministic CLI — `tools/btsf -h` |
| `config/` | `credentials.toml` (your keys; gitignored), `policy.toml` (your limits), `providers.toml` (Vast.ai, Lium.io), `models.toml` (Codex) |
| `subnets/` | one directory per subnet, created by `tools/btsf new` from `templates/subnet/` |

## Safety defaults
- Agents cannot read wallet files, ssh keys or the credentials file; every `btcli` call asks you first; there is no automatic
  TAO spending.
- Renting is disabled until you set a budget in `config/policy.toml`. Every `tools/btsf` command runs without a
  permission prompt, so the guards are code: a paid machine is started only by `cloud rent` (price read from the
  provider, reserved against the cap, then created), destroyed only by `cloud release` (the instance this
  workspace created, confirmed gone by the provider), and the provider CLIs run only read-only commands otherwise.
- Codex and custom sensor commands run in a sandbox that contains only system directories and the workspace
  (read-only): no home directory, no wallets, keys or credentials file, and an allow-listed environment.
- A submission needs `tools/btsf gate` to pass: a scored parity run on the exact artifact (digest taken before
  scoring), against a pinned validator revision that is still the live one.
- Chain access by the sensors is read-only.

## Tests
```bash
python3 -m unittest discover -s tools/tests      # offline, a few seconds
```
