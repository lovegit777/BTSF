"""Supervision — is the machinery working, who is doing what, and what has gone quiet.

Two deterministic parts:
- the job registry (`.btsf/jobs.json`): every delegation — an agent, a Codex run, a long process — is recorded with
  a deadline, so work that dies silently, or that the orchestrator lost in a compaction or crash, stays visible;
- the health check: one pass over poller, sensors, event backlog, jobs, fleet, tools and disk. The poller runs it
  as a watchdog (`tools/btsf watchdog`) and queues an event when something has stopped; `tools/btsf health` prints
  the whole-system report and changes nothing.

Nothing here repairs anything. Detection is code; diagnosis and repair belong to the keeper agent.
"""
from __future__ import annotations

import math
import os
import re
import shutil
import sys
import time
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

from . import core, events

JOBS = core.RUNTIME / "jobs.json"
SEQ = core.RUNTIME / "jobs.seq"                # highest job number ever issued — kept apart from the registry
LAST = core.RUNTIME / "health.json"            # outcome of the watchdog's last pass
INCIDENTS = core.RUNTIME / "incidents.json"    # problems already announced, until they clear
CLOSED = ("done", "failed", "lost")            # failed: it reported failure · lost: it never reported at all
ACTIVE_PHASES = ("building", "competing", "defending")
HEARTBEAT_STALE = 10    # minutes without a poller heartbeat before it counts as hung
RECOVER_MINUTES = 30    # a problem must stay away this long before its return counts as a new incident
PROBE_BATCH = 16        # machines probed per watchdog pass (in parallel) — bounded well inside the pass's time limit


def _num(value, default: float) -> float:
    """A positive finite number, or the default. Config is read by a supervisor that must not die of a typo."""
    try:
        v = float(value)
        return v if math.isfinite(v) and v > 0 and not isinstance(value, bool) else float(default)
    except (TypeError, ValueError):
        return float(default)


def _policy() -> tuple[dict, list[str], bool]:
    """(policy, problems, readable). The check has to run whatever state config/policy.toml is in: an unreadable
    file falls back to the defaults, and a [keeper] value that is not a positive number falls back to its
    default — both are reported, neither is fatal."""
    problems, readable = [], True
    try:
        pol = core.policy()
    except core.BtsfError as e:
        pol, readable = core._merged(core.POLICY_DEFAULTS, {}), False
        problems.append(f"{e} — most tools refuse to run until it is fixed")
    k = pol["keeper"]
    for name, default in core.POLICY_DEFAULTS["keeper"].items():
        v = _num(k.get(name, default), math.nan)
        if math.isnan(v):
            problems.append(f"config/policy.toml [keeper] {name} must be a number greater than 0 "
                            f"(got {k.get(name)!r}) — using the default, {default}")
            v = float(default)
        k[name] = v
    return pol, problems, readable


def _dur(minutes: float) -> str:
    m = max(float(minutes), 0.0)
    return f"{m:.0f}m" if m < 90 else (f"{m / 60:.1f}h" if m < 48 * 60 else f"{m / 1440:.1f}d")


def _minutes(value, what: str) -> float:
    v = _num(value, math.nan)
    if math.isnan(v):
        raise core.BtsfError(f"{what} must be a number of minutes greater than 0 (got {value})")
    return v


def _line(text: str, limit: int) -> str:
    return " ".join(str(text).split())[:limit]


# ================================================================ job registry
def _valid(d) -> bool:
    return isinstance(d, dict) and isinstance(d.get("jobs"), list)


def _id_number(j) -> int:
    m = re.fullmatch(r"J(\d{1,18})", str(j.get("id", ""))) if isinstance(j, dict) else None
    return int(m.group(1)) if m else 0


def _registry(for_write: bool = False) -> dict:
    """The registry as stored. An unreadable file reads as empty; before the first write over it, it is moved aside
    (`jobs.json.damaged-<time>`) so the jobs it held are never silently erased — the health check reports it.

    Job ids are never reused, damage or not: a worker that still holds an old id must not be able to close a
    different job that happens to have been given the same number. The new registry therefore starts numbering
    above every id that can be found in the damaged text, and when none can be read, from the clock."""
    d = core.read_json(JOBS, None)
    if _valid(d):
        return d
    seq = 0
    if for_write and JOBS.exists():
        text = JOBS.read_text(errors="replace")
        found = [int(n) for n in re.findall(r"\bJ(\d{1,18})\b", text)] + [int(n) for n in re.findall(r'"seq"\s*:\s*(\d{1,18})', text)]
        seq = max([*found, _high_water()]) or int(time.time())
        aside = JOBS.with_name(f"{JOBS.name}.damaged-{core.now().strftime('%Y%m%dT%H%M%S')}")
        os.replace(JOBS, aside)
        print(f"warning: {core.rel(JOBS)} was unreadable — moved to {aside.name}; new job ids continue after J{seq:04d}",
              file=sys.stderr)
    return {"seq": seq, "jobs": []}


def _high_water() -> int:
    try:
        return int(SEQ.read_text().strip())
    except (OSError, ValueError):
        return 0


# ---- which Claude session a job belongs to
def _proc(pid) -> tuple[str, int, str, str] | None | bool:
    """(command name, parent pid, start time, state) of a process, from /proc.
    None  = it does not exist (the only answer that proves it is gone);
    False = it could not be read (no permission, no /proc): unknown, and never treated as gone."""
    try:
        stat = Path(f"/proc/{int(pid)}/stat").read_text()
        rest = stat[stat.rindex(")") + 2:].split()
        return stat[stat.index("(") + 1:stat.rindex(")")], int(rest[1]), rest[19], rest[0]
    except FileNotFoundError:
        return None if Path("/proc/self/stat").exists() else False
    except (OSError, ValueError, IndexError, TypeError):
        return False


def _here() -> dict:
    """Which machine boot and which pid namespace a pid was read in — a pid means nothing outside them."""
    out = {}
    for key, path in (("boot", "/proc/sys/kernel/random/boot_id"), ("pidns", "/proc/self/ns/pid")):
        try:
            out[key] = os.readlink(path) if key == "pidns" else Path(path).read_text().strip()
        except OSError:
            out[key] = ""
    return out


def session_owner() -> dict | None:
    """The Claude session this command runs inside: the nearest ancestor process that IS Claude Code — its
    executable is called `claude`, or it is node/bun running a claude script — identified by pid, start time,
    boot and pid namespace. A wrapper that merely has "claude" among its arguments is not a session.
    None outside a session — a terminal, cron, the poller."""
    pid = os.getppid()
    for _ in range(40):
        st = _proc(pid)
        if not st or pid <= 1:
            return None
        try:
            argv = [a.decode(errors="replace") for a in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[:2]]
        except OSError:
            argv = []
        exe = os.path.basename(argv[0]) if argv else ""
        if st[0] == "claude" or exe == "claude" or (exe in ("node", "bun") and len(argv) > 1 and "claude" in argv[1]):
            return {"pid": pid, "start": st[2], **_here()}
        pid = st[1]
    return None


def owner_gone(j: dict) -> bool:
    """True only on proof: the job recorded the session that holds it, we are looking from the same boot and pid
    namespace, and that exact process (pid AND start time) no longer exists or is a zombie. Agents do not outlive
    their session, so such a job is dead whatever its deadline says.
    Everything short of proof is False — an unreadable /proc entry, a different pid namespace, a job with no
    recorded owner (detached work, or one registered outside a session) — and the job is then judged by its
    deadline and beats like any other."""
    owner = j.get("owner")
    if not isinstance(owner, dict):
        return False
    here = _here()
    if not here["pidns"] or owner.get("pidns") != here["pidns"] or not here["boot"] or not owner.get("boot"):
        return False
    if owner["boot"] != here["boot"]:
        return True  # the machine has been rebooted since: no process from before exists
    st = _proc(owner.get("pid"))
    if st is False:
        return False
    return st is None or st[2] != str(owner.get("start")) or st[3] == "Z"


def _clean(j) -> dict | None:
    """One registry row, normalised for use — or None when it cannot be trusted. Rows are judged one at a time,
    so a damaged row is skipped (and counted) without hiding the rows around it."""
    try:
        if not isinstance(j, dict) or j.get("status") not in ("open", *CLOSED):
            return None
        for key in ("id", "agent", "task", "started", "due"):
            if not isinstance(j.get(key), str) or not j[key]:
                return None
        if core.age_minutes(j["started"]) is None or core.age_minutes(j["due"]) is None:
            return None
        out = dict(j)
        for key in ("beat", "ended"):       # an unreadable optional timestamp counts as absent
            if key in out and core.age_minutes(out[key]) is None:
                del out[key]
        for key in ("eta_min", "beat_every"):
            if key in out and math.isnan(_num(out[key], math.nan)):
                del out[key]
        for key in ("subnet", "chunk", "where", "note", "result"):
            if key in out and not isinstance(out[key], str):
                out[key] = str(out[key])
        return out
    except Exception:  # noqa: BLE001
        return None


def load_jobs() -> list[dict]:
    """Every readable job record, oldest first."""
    return [c for c in map(_clean, _registry()["jobs"]) if c]


def registry_problems() -> list[str]:
    out = []
    if JOBS.exists() and not _valid(core.read_json(JOBS, None)):
        out.append(f"{core.rel(JOBS)} is unreadable — every job registered in it is invisible")
    elif not JOBS.exists() and _high_water() > 0:
        out.append(f"{core.rel(JOBS)} is gone, but {_high_water()} job number(s) were issued — whatever was open is "
                   "invisible. Ask the orchestrator what is running and register it again")
    elif JOBS.exists() and max(map(_id_number, _registry()["jobs"]), default=0) < _high_water() - int(_num(
            _policy()[0]["keeper"]["keep_closed_jobs"], 200)) - 1:
        out.append(f"{core.rel(JOBS)} holds far fewer jobs than were issued (J{_high_water():04d} was the last) — it "
                   "looks rolled back; open jobs may be missing")
    bad = sum(_clean(j) is None for j in _registry()["jobs"])
    if bad:
        out.append(f"{bad} unreadable record(s) in {core.rel(JOBS)} are skipped — {bad} job(s) may be running unseen")
    aside = sorted(JOBS.parent.glob(JOBS.name + ".damaged-*")) if JOBS.parent.is_dir() else []
    if aside:
        out.append(f"the registry was reset after damage; the jobs it held are in {core.rel(aside[-1])} — "
                   "re-register what was open, then delete that file")
    return out


def job_start(agent: str, task: str, subnet: str = "", chunk: str = "", eta_min=None, where: str = "",
              beat_every=None, detached: bool = False) -> dict:
    """Register a delegation. Unless `detached` (work meant to outlive the session: a tmux or remote process, a
    Codex run), the job records the Claude session it was registered from, so that the end of that session is
    evidence — not a guess — that the agent holding the job is gone."""
    agent, task = _line(agent, 24).lower(), _line(task, 160)
    if not agent or not task:
        raise core.BtsfError("a job needs --agent and a one-line task")
    pol = _policy()[0]
    eta = _minutes(pol["keeper"]["default_eta_minutes"] if eta_min is None else eta_min, "--eta")
    every = None if beat_every is None else _minutes(beat_every, "--beat-every")
    with core.locked(JOBS):
        d = _registry(for_write=True)
        d["seq"] = max(int(_num(d.get("seq"), 0)), max(map(_id_number, d["jobs"]), default=0), _high_water()) + 1
        core.atomic_write(SEQ, f"{d['seq']}\n")  # first: a number is spent even if the registry write below fails
        now = core.now()
        job = {"id": f"J{d['seq']:04d}", "agent": agent, "subnet": subnet, "chunk": _line(chunk, 24), "task": task,
               "where": _line(where, 160), "started": core.iso(now), "due": core.iso(now + timedelta(minutes=eta)),
               "eta_min": eta, "status": "open"}
        if every:
            job["beat_every"] = every
        owner = None if detached else session_owner()
        if owner:
            job["owner"] = owner
        d["jobs"].append(job)
        keep = int(pol["keeper"]["keep_closed_jobs"])
        closed = [j.get("id") for j in d["jobs"] if isinstance(j, dict) and j.get("status") != "open"]
        if len(closed) > keep:  # history is for spotting patterns; the ledger and STATE.md hold the results
            drop = set(closed[:-keep])
            d["jobs"] = [j for j in d["jobs"] if not isinstance(j, dict) or j.get("id") not in drop]
        core.write_json(JOBS, d)
    return job


def _edit(jid: str, fn) -> dict:
    jid = jid.strip().upper()
    with core.locked(JOBS):
        d = _registry()
        for j in d["jobs"]:
            if isinstance(j, dict) and j.get("id") == jid:
                if j.get("status") != "open":
                    raise core.BtsfError(f"{jid} is already closed ({j.get('status')}, {core.human_age(j.get('ended'))})")
                fn(j)
                core.write_json(JOBS, d)
                return j
    raise core.BtsfError(f"no job {jid} — see: tools/btsf job list --all")


def job_beat(jid: str, note: str = "", eta_min=None) -> dict:
    """A sign of life. With eta_min the job also re-states its deadline (that many minutes from now)."""
    eta = None if eta_min is None else _minutes(eta_min, "--eta")

    def fn(j):
        now = core.now()
        j["beat"] = core.iso(now)
        if note:
            j["note"] = _line(note, 160)
        if eta:
            j["due"] = core.iso(now + timedelta(minutes=eta))
    return _edit(jid, fn)


def job_close(jid: str, status: str, result: str = "") -> dict:
    if status not in CLOSED:
        raise core.BtsfError(f"status must be one of {CLOSED}")
    return _edit(jid, lambda j: j.update(status=status, ended=core.iso(), result=_line(result, 300)))


def job_state(j: dict, grace: float) -> tuple[str, float, float]:
    """(state, minutes past its deadline, minutes since its last sign of life).

    on-time  before the deadline
    late     past it, but inside the grace period or still sending beats — slow, not dead
    stalled  past the grace with no recent beat; or, for a job that promised beats, silent longer than promised
    orphaned the Claude session it was registered from no longer exists — the agent holding it died with it
    A beat is "recent" for the grace period — plus the interval the job promised, if it promised one.
    """
    over = core.age_minutes(j["due"]) or 0.0
    silent = core.age_minutes(j.get("beat") or j["started"]) or 0.0
    if owner_gone(j):
        return "orphaned", max(over, 0.0), silent
    promised = float(j.get("beat_every") or 0)
    window = promised + grace  # how long after its last sign of life a job still counts as alive
    if promised and silent > window:
        return "stalled", max(over, 0.0), silent
    if over <= 0:
        return "on-time", 0.0, silent
    if over <= grace or (j.get("beat") and silent <= window):
        return "late", over, silent
    return "stalled", over, silent


def _job_row(j: dict, grace: float) -> str:
    if j["status"] != "open":
        took = (core.age_minutes(j["started"]) or 0) - (core.age_minutes(j.get("ended")) or 0)
        tail = f"{j['status'].upper():<9} took {_dur(took)}, ended {core.human_age(j.get('ended'))}"
        extra = j.get("result") or ""
    else:
        state, over, _ = job_state(j, grace)
        ran, eta = core.age_minutes(j["started"]) or 0, float(j.get("eta_min", 0))
        tail = f"{state.upper():<9} {_dur(ran)} of {_dur(eta)}" + (f", {_dur(over)} over" if over > 0 else "")
        extra = " · ".join(x for x in (j.get("note"), f"where: {j['where']}" if j.get("where") else "") if x)
    head = f"{j['id']}  {j['agent']:<16} {j.get('subnet') or '-':<14} {j.get('chunk') or '-':<5} {tail}"
    return f"{head}  \"{j['task'][:70]}\"" + (f"  [{extra}]" if extra else "")


def job_table(subnet: str | None = None, show_closed: bool = False) -> str:
    grace = _policy()[0]["keeper"]["beat_grace_minutes"]
    jobs = [j for j in load_jobs() if not subnet or j.get("subnet") == subnet]
    rows = [j for j in jobs if j["status"] == "open"]
    if show_closed:
        rows = [j for j in jobs if j["status"] != "open"][-20:] + rows
    out = [f"⚠ {p}" for p in registry_problems()]  # never "no open jobs" over a registry that cannot be read
    if rows:
        out += [_job_row(j, grace) for j in rows]
    else:
        out.append("no readable open jobs" if out else "no open jobs" + ("" if show_closed else " (closed ones: --all)"))
    return "\n".join(out)


def job_quiet(fn, *args, **kw):
    """Run a registry call for a tool that registers itself (Codex). Supervision must never break the work it
    supervises, so a failure here does not stop the run — but it is said out loud: an unregistered run is one
    nobody is watching."""
    try:
        return fn(*args, **kw)
    except Exception as e:  # noqa: BLE001
        print(f"warning: job registry: {type(e).__name__}: {str(e)[:160]} — this run is NOT being supervised",
              file=sys.stderr, flush=True)
        return None


# ================================================================ health check
def _finding(sev: str, area: str, msg: str, fix: str = "", key: str | None = None, subnet: str = "") -> dict:
    """sev: crit | warn.  key: set when the watchdog should queue an event for it — one per episode."""
    return {"sev": sev, "area": area, "msg": msg, "fix": fix, "key": key, "subnet": subnet}


def sensor_limits(interval_s, pol: dict) -> tuple[float, float]:
    """(stale, blind) in minutes for a sensor polled every interval_s seconds. A sensor is judged against its own
    cadence: one that is meant to run every two hours is not stale fifteen minutes after it succeeded."""
    every = _num(interval_s, 60) / 60
    stale = max(_num(pol.get("watch", {}).get("stale_after_minutes"), 15), 2.5 * every)
    blind = max(_num(pol.get("keeper", {}).get("blind_minutes"), 60), 4 * every)
    return stale, blind


@contextmanager
def _section(F: list, name: str):
    """A supervisor must not die of the data it supervises: a section that throws becomes a finding, and the rest
    of the check still runs."""
    try:
        yield
    except Exception as e:  # noqa: BLE001
        F.append(_finding("warn", "health", f"the {name} check itself failed ({type(e).__name__}: {str(e)[:100]}) — "
                          "this report is incomplete", "run tools/btsf health by hand and repair the data it names",
                          key=f"keeper:checkfail:{name}"))


def check(deep: bool = True) -> dict:
    """One read-only pass over the whole system. `deep` adds the slower workspace scan (tidy)."""
    from . import fleet, ops, watch
    pol, pol_problems, pol_readable = _policy()
    k = pol["keeper"]  # every value here is already a positive float
    F: list[dict] = []
    S: dict[str, list[str]] = {}
    for prob in pol_problems:
        F.append(_finding("crit", "config", prob, "the human repairs config/policy.toml"))
    dirs = core.subnet_dirs()
    alive, uptime, jobs, open_jobs, n_machines = False, 0.0, [], [], 0
    facts: dict[str, dict] = {}  # per subnet, for the "is anyone running the cycle here" rule below
    grace = k["beat_grace_minutes"]

    with _section(F, "machinery"):  # the poller, its watchdog pass, the wake hook
        alive, hb = watch.watcher_alive()
        hb_age = core.age_minutes(hb)
        pidfile = core.RUNTIME / "watch.pid"
        uptime = (time.time() - pidfile.stat().st_mtime) / 60 if alive and pidfile.exists() else 0.0
        hung = alive and ((hb_age is not None and hb_age >= HEARTBEAT_STALE) or (hb_age is None and uptime > 1))
        if not alive:
            poller = f"poller NOT RUNNING (last heartbeat {core.human_age(hb)})"
        elif hung:
            poller = f"poller HUNG (heartbeat {core.human_age(hb)})"
            F.append(_finding("crit", "poller", "a process holds the poller lock but its heartbeat "
                              + (f"stopped {core.human_age(hb)}" if hb_age is not None else "was never written")
                              + " — nothing is being polled or watched", "tools/btsf watch restart"))
        else:
            poller = f"poller running (heartbeat {core.human_age(hb)})"
        last = core.read_json(LAST, {})
        last = last if isinstance(last, dict) else {}
        limit = 3 * k["interval_seconds"] / 60 + 2
        wd_age = core.age_minutes(last.get("ts"))
        if alive and not hung and uptime > limit and (wd_age is None or wd_age > limit):
            F.append(_finding("warn", "watchdog", f"the poller's last health pass was {core.human_age(last.get('ts'))} — "
                              "it was started before the watchdog existed, or the pass keeps failing",
                              "tools/btsf watch restart; if it repeats, read .btsf/watch.log"))
        elif last.get("verdict") == "FAILED":
            fails = int(_num(last.get("fails"), 1))
            F.append(_finding("crit" if fails >= 2 else "warn", "watchdog",
                              f"the poller's health pass failed ×{fails} in a row ({str(last.get('error', ''))[:80]}) — "
                              "while that lasts, no job, sensor or machine problem raises an event",
                              "run tools/btsf health by hand; the poller's log (.btsf/watch.log or journalctl) has the traceback"))
        for prob in watch.wake_problems():
            F.append(_finding("crit", "wake", f"{prob} — a pending P0 is not reaching anyone",
                              "read .btsf/wake.log; the hook is [wake] p0_cmd in config/policy.toml (human)"))
        S["machinery"] = [(f"{poller} · watchdog last pass {core.human_age(last.get('ts'))} · "
                           f"wake hook {'on' if pol['wake'].get('p0_cmd') else 'off'}")]

    S["subnets"] = [] if dirs else ["none yet — say \"start working on subnet <netuid>\" (or: /start <netuid>)"]
    for sd in dirs:  # event backlog and sensors, one subnet at a time so a broken one cannot hide the others
        with _section(F, f"subnet {sd.name}"):
            hdr = ops.state_header(sd)
            evs = events.pending(sd)
            by = {s: [e for e in evs if e["sev"] == s] for s in events.SEVS}
            facts[sd.name] = {"phase": hdr.get("phase"), "pending": bool(by["P0"] or by["P1"]), "updated": hdr.get("updated")}
            for e in by["P0"]:
                age = core.age_minutes(e["ts"]) or 0
                if age > k["p0_max_minutes"]:
                    F.append(_finding("crit", "events", f"{sd.name}: P0 {e['id']} unhandled for {_dur(age)} — {e['title'][:70]}",
                                      f"/react {e['id']}", subnet=sd.name))
            old = [e for e in by["P1"] if (core.age_minutes(e["ts"]) or 0) > k["p1_max_minutes"]]
            if old:
                F.append(_finding("warn", "events", f"{sd.name}: {len(old)} P1 event(s) waiting longer than "
                                  f"{_dur(k['p1_max_minutes'])} (oldest {old[0]['id']}, {core.human_age(old[0]['ts'])})",
                                  "/cycle", subnet=sd.name))
            sens, bad = [], 0
            try:
                cfg = core.load_cfg(sd)
                sens = watch.sensors_for(sd, cfg) if pol_readable else []
            except core.BtsfError as e:
                cfg = None
                F.append(_finding("crit", "config", f"{e} — this subnet's sensors are not running",
                                  f"repair subnets/{sd.name}/subnet.toml", subnet=sd.name))
            rec_all = core.read_json(events.health_path(sd), {})
            rec_all = rec_all if isinstance(rec_all, dict) else {}
            for name, interval, _ in sens:
                rec = rec_all.get(name) or {}
                ok_age = core.age_minutes(rec.get("ok_ts"))
                stale_min, blind_min = sensor_limits(interval, pol)
                if rec.get("err"):
                    what = f"FAILING ×{rec.get('fails', 1)} — {str(rec['err'])[:80]}"
                elif ok_age is None:
                    what = "has never run"
                elif ok_age > stale_min:
                    what = f"is stale (last success {core.human_age(rec.get('ok_ts'))})"
                else:
                    continue
                bad += 1
                if not alive and not rec.get("err"):
                    continue  # a consequence of the stopped poller, which is already reported once
                # Blind since: the start of the failure episode, else the last success, else — for a sensor that
                # has produced nothing at all under a running poller — since the poller started.
                since = rec.get("blind_since") or rec.get("ok_ts")
                blind_for = core.age_minutes(since) if since else (uptime if alive else None)
                blind = blind_for is not None and blind_for > blind_min
                F.append(_finding("crit" if blind else "warn", "sensors",
                                  f"{sd.name}: sensor {name} {what}" + (f" — blind for {_dur(blind_for)}" if blind else ""),
                                  f"tools/btsf watch once -s {sd.name} --only {name} --exact",
                                  key=f"keeper:blind:{sd.name}:{name}:{since or 'never'}" if blind else None,
                                  subnet=sd.name))
            if cfg is not None and not (cfg.get("ours", {}).get("coldkeys") or cfg.get("ours", {}).get("hotkeys")):
                F.append(_finding("warn", "config", f"{sd.name}: [ours] is empty in subnet.toml — the chain sensor cannot "
                                  "protect our hotkeys or see our rank", "the human adds the public coldkey address(es)",
                                  subnet=sd.name))
            oldest = f" (oldest {core.human_age(by['P1'][0]['ts'])})" if by["P1"] else ""
            S["subnets"].append(f"{sd.name}: phase={hdr.get('phase', '?')} crown={hdr.get('crown', '?')} · "
                                f"P0={len(by['P0'])} P1={len(by['P1'])}{oldest} P2={len(by['P2'])} · "
                                f"sensors {len(sens) - bad}/{len(sens)} ok · STATE.md updated {core.human_age(hdr.get('updated'))}")

    with _section(F, "jobs"):  # registered work: stalls, overruns, failure bursts, whether anyone runs the cycle
        for prob in registry_problems():
            F.append(_finding("crit", "jobs", prob, "tools/btsf job list --all; re-register what is really running",
                              key="keeper:registry"))
        jobs = load_jobs()
        open_jobs = [j for j in jobs if j["status"] == "open"]
        for j in open_jobs:
            state, over, silent = job_state(j, grace)
            who = f"{j['id']} {j['agent']}{' ' + j['subnet'] if j.get('subnet') else ''}"
            look = f"look at: {j['where']}" if j.get("where") else "find out whether it is still running"
            ran, planned = core.age_minutes(j["started"]) or 0.0, float(j.get("eta_min") or 0)
            if state == "orphaned":
                F.append(_finding("warn", "jobs", f"{who}: the session that held it (pid {j['owner'].get('pid')}) has ended "
                                  f"— an agent does not outlive its session — \"{j['task'][:60]}\"",
                                  f"tools/btsf job lost {j['id']} --result \"session ended\", then re-dispatch if it is "
                                  "still wanted (look for partial output first)",
                                  key=f"keeper:orphaned:{j['id']}", subnet=j.get("subnet") or ""))
            elif state == "stalled":
                late = f"{_dur(over)} past its deadline, " if over > 0 else ""
                F.append(_finding("warn", "jobs", f"{who}: {late}no sign of life for {_dur(silent)} — \"{j['task'][:60]}\"",
                                  f"{look}; alive → tools/btsf job beat {j['id']} --eta <min> · "
                                  f"gone → tools/btsf job lost {j['id']} --result \"<evidence>\", then re-dispatch",
                                  key=f"keeper:stalled:{j['id']}:{j.get('beat') or j['started']}", subnet=j.get("subnet") or ""))
            elif planned and ran > 2 * planned:
                # Measured against the ORIGINAL estimate, so re-stating the deadline with every beat cannot hide
                # it: alive is not the same as progressing, and a beat proves only the first.
                F.append(_finding("warn", "jobs", f"{who}: has run {_dur(ran)} against a plan of {_dur(planned)} — still "
                                  f"beating, but more than twice the estimate — \"{j['task'][:60]}\"",
                                  f"{look}: is it progressing, or looping? progressing → nothing to do; looping → "
                                  "report it — stopping a live job is its owner's decision (the orchestrator's), "
                                  "never the keeper's",
                                  key=f"keeper:overrun:{j['id']}", subnet=j.get("subnet") or ""))
        closed = [j for j in jobs if j["status"] in CLOSED and core.age_minutes(j.get("ended")) is not None]
        day = [j for j in closed if core.age_minutes(j["ended"]) <= 24 * 60]
        burst = [j for j in closed if j["status"] != "done" and core.age_minutes(j["ended"]) <= 60]
        if len(burst) >= 3:
            F.append(_finding("warn", "jobs", f"{len(burst)} jobs failed or were lost in the last hour "
                              f"({', '.join(sorted({j['agent'] for j in burst}))}) — look for a common cause",
                              "usage limit, broken environment, full disk or unreachable machine: tools/btsf job list --all",
                              key="keeper:failburst"))
        cx = [j for j in closed if j["agent"] == "codex"]
        if cx:
            last_cx = max(cx, key=lambda j: (j["ended"], j["id"]))  # ids break ties inside one second
            if last_cx["status"] != "done":
                F.append(_finding("warn", "tools", f"the last Codex run failed {core.human_age(last_cx['ended'])} — "
                                  f"{(last_cx.get('result') or 'no detail')[:80]}",
                                  "tools/btsf bin codex; `codex login status`; the failed run's log is in .btsf/codex/"))
        # Is anyone running the cycle? Judged per subnet from the one stamp only the orchestrator writes there:
        # `updated:` in STATE.md, which every cycle and every checkpoint ends with. Anything a worker can do —
        # ack an event, register or close a job, finish a Codex run — proves that something ran, not that
        # anyone is steering.
        last_act = None
        for sd in dirs:
            fct = facts.get(sd.name)
            if fct is None:
                continue  # that subnet's own section failed and said so
            mine = [j for j in jobs if j.get("subnet") == sd.name]
            stamps = [fct["updated"]]
            stamps = [s for s in stamps if isinstance(s, str) and (core.age_minutes(s) or -1) >= 0]  # the future proves nothing
            last = max(stamps) if stamps else None
            last_act = max(filter(None, (last_act, last)), default=None)
            open_here = any(j["status"] == "open" for j in mine)
            # `phase: paused` is the operator saying "not now": it silences this rule whatever is queued. An
            # unhandled P0 on a paused subnet is still reported — by the events check above, not by this one.
            needs = fct["phase"] != "paused" and (fct["phase"] in ACTIVE_PHASES or fct["pending"] or open_here)
            age = core.age_minutes(last)
            if needs and (age is None or age > k["silent_minutes"]):
                F.append(_finding("warn", "orchestrator", f"{sd.name}: STATE.md not updated for "
                                  f"{_dur(age) if age is not None else 'as long as records go back'} while work is "
                                  "waiting — nobody is running the cycle here",
                                  "/cycle — every cycle ends by updating STATE.md  (a deliberate pause: set "
                                  "`phase: paused` there)",
                                  key=f"keeper:silent:{sd.name}:{last}", subnet=sd.name))
        roles = sorted(p.stem for p in (core.ROOT / ".claude" / "agents").glob("*.md") if p.stem != "orchestrator")
        busy = sorted({j["agent"] for j in open_jobs})
        seen: dict[str, str] = {}
        for j in jobs:
            seen[j["agent"]] = max(seen.get(j["agent"], ""), j["started"])
        idle = [f"{r} ({core.human_age(seen[r]) if r in seen else 'never'})" for r in roles if r not in busy]
        # Everything here is what was *registered*: an agent dispatched without `job start` does not appear.
        S["agents"] = [(f"{len(open_jobs)} registered job(s) open · holding them: {', '.join(busy) or 'nobody'} · "
                        f"orchestrator's last recorded action {core.human_age(last_act)}")]
        S["agents"] += [_job_row(j, grace) for j in open_jobs]
        if idle:
            S["agents"].append("no open job (last one started): " + " · ".join(idle))
        S["agents"].append(f"closed in the last 24h: {sum(j['status'] == 'done' for j in day)} done · "
                           f"{sum(j['status'] == 'failed' for j in day)} failed · {sum(j['status'] == 'lost' for j in day)} lost")

    with _section(F, "fleet"):  # its helpers read the policy file themselves, so an unreadable one lands here
        ledger_ok = True
        try:
            d = fleet.load()
        except core.BtsfError as e:
            d, ledger_ok = {"machines": []}, False
            F.append(_finding("crit", "fleet", f"{e}", "the human repairs fleet/machines.json against each provider's "
                              "instance list; until then nothing is rented, released or probed — on purpose",
                              key="keeper:fleet-ledger"))
        machines = fleet.active(d)
        n_machines = len(machines)
        for m in fleet.stale_reservations(d):
            F.append(_finding("warn", "fleet", f"reservation {m['id']} ({m.get('provider', '?')}) was never activated — "
                              f"made {core.human_age(m.get('reserved_at'))}",
                              f"check the provider's instance list, then tools/btsf res rm {m['id']} --verified-gone"))
        unprobed = []
        for m in machines:
            lp = m.get("last_probe") or {}
            if not lp.get("ts") or (core.age_minutes(lp["ts"]) or 0) > 3 * k["probe_minutes"]:
                unprobed.append(m["id"])
            if lp and not lp.get("ok"):
                F.append(_finding("warn", "fleet", f"machine {m['id']} was unreachable at the last probe "
                                  f"({core.human_age(lp.get('ts'))}) — {str(lp.get('err', ''))[:60]}",
                                  "resource-manager: check it at the provider; the work on it may be lost"))
            elif lp.get("ok") and not lp.get("busy") and float(m.get("usd_per_hour", 0)) > 0:
                idle_min = core.age_minutes(m.get("idle_since")) or 0
                if idle_min >= _num(pol["vps"].get("idle_alert_minutes"), 15):
                    F.append(_finding("warn", "fleet", f"machine {m['id']} idle for {_dur(idle_min)} at "
                                      f"${float(m['usd_per_hour']):.2f}/h", "resource-manager: give it a chunk or release it"))
        if unprobed:
            F.append(_finding("warn", "fleet", f"not probed recently: {', '.join(unprobed)} — an idle or dead machine "
                              "would go unnoticed", "tools/btsf res probe  (a running poller does this itself)"))
        S["fleet"] = ([fleet.summary_line().removeprefix("fleet: ")] if ledger_ok
                      else ["LEDGER UNREADABLE — machines and spend are unknown"])

    with _section(F, "tools"):  # presence only — whether Codex can log in shows in its last run, reported above
        tools = []
        if (core.ROOT / ".venv" / "bin" / "python").exists():
            tools.append("venv present")
        else:
            tools.append("venv MISSING")
            if dirs:
                F.append(_finding("warn", "tools", "no .venv — the chain sensor cannot load the bittensor SDK",
                                  "tools/btsf setup"))
        if core.find_bin("codex"):
            tools.append("codex found")
        else:
            tools.append("codex MISSING")
            F.append(_finding("warn", "tools", "codex CLI not found — reviews and research run on one model, not two",
                              "install Codex or fix its path; check with: tools/btsf bin codex"))
        if shutil.which("bwrap"):
            tools.append("sandbox available")
        elif not pol["sandbox"].get("require", True):
            tools.append("sandbox OFF by policy")
        else:
            tools.append("sandbox MISSING")
            F.append(_finding("warn", "tools", "bubblewrap is missing — Codex and custom sensors refuse to run",
                              "tools/btsf setup  (it installs bubblewrap when it may; otherwise it prints the command)"))
        du = shutil.disk_usage(core.ROOT)
        free_gb = du.free / 1e9
        tools.append(f"disk {free_gb:.0f} GB free ({du.used / du.total:.0%} used)")
        if free_gb < k["disk_min_gb"]:
            F.append(_finding("crit", "disk", f"only {free_gb:.1f} GB free on the workspace disk — runs, clones and the "
                              "event queue fail when it fills", "tools/btsf tidy; du -sh subnets/*/runs subnets/*/upstream",
                              key="keeper:disk"))
        S["tools"] = [" · ".join(tools)]
        # Credentials: which are present (names only — a value is never read back), and that the file is private.
        cred = core.CREDENTIALS
        core.load_credentials()
        if core.CRED_ERROR:
            F.append(_finding("crit", "config", f"{core.CRED_ERROR} — no credential is loaded", "the human repairs config/credentials.toml"))
        if cred.exists():
            if cred.stat().st_mode & 0o077:
                F.append(_finding("warn", "config", "config/credentials.toml is readable by other users of this machine",
                                  "chmod 600 config/credentials.toml  (tools/btsf setup does it)"))
            if core.sh(["git", "-C", str(core.ROOT), "ls-files", "--error-unmatch", "config/credentials.toml"],
                       env=dict(os.environ, GIT_OPTIONAL_LOCKS="0"))[0] == 0:
                F.append(_finding("crit", "config", "config/credentials.toml is tracked by git — the secrets in it will be "
                                  "published with the next push", "git rm --cached config/credentials.toml; then rotate "
                                  "every key in it if it was ever pushed", key="keeper:credentials-tracked"))
        if (core.ROOT / ".env").exists():
            F.append(_finding("warn", "config", "a .env file exists in the workspace root — it is not read; credentials "
                              "live in config/credentials.toml", "move its values there and delete it"))
        present = sorted({v.split(".")[0] for v in core.CRED_KEYS.values()})
        S["tools"].append("credentials: " + (", ".join(present) if present else "none set")
                          + ("" if cred.exists() else " — config/credentials.toml not created yet (tools/btsf setup)"))

    # The poller is what watches all of the above. Its absence matters as soon as anything depends on it — a
    # subnet's sensors, a registered job, a machine — whether or not a subnet has been onboarded yet.
    if not alive:
        unwatched = [x for x in ("every sensor is blind" if dirs else "",
                                 f"{len(open_jobs)} registered job(s) are unwatched" if open_jobs else "",
                                 f"{n_machines} machine(s) are unprobed" if n_machines else "") if x]
        if unwatched:
            F.append(_finding("crit", "poller", "the poller is not running — " + ", ".join(unwatched), "tools/btsf watch start"))

    if deep:
        with _section(F, "workspace"):
            _, issues = ops.tidy(None)
            S["workspace"] = ["tidy: clean" if not issues else f"tidy: {issues} item(s) to look at — tools/btsf tidy"]

    crit = sum(f["sev"] == "crit" for f in F)
    F.sort(key=lambda f: f["sev"] != "crit")  # stable sort: critical first, otherwise in the order found
    return {"ts": core.iso(), "verdict": "CRITICAL" if crit else ("DEGRADED" if F else "OK"), "crit": crit,
            "warn": len(F) - crit, "findings": F, "sections": S, "open_jobs": len(open_jobs)}


def report(res: dict, brief: bool = False) -> str:
    """The whole-system report. Problems first — each with the command that addresses it — then one block per area."""
    head = f"BTSF health · {res['ts']} · {res['verdict']}"
    if res["findings"]:
        head += f" — {res['crit']} critical, {res['warn']} warning(s)"
    out = [head]
    for f in res["findings"]:
        out.append(f"{'‼' if f['sev'] == 'crit' else '⚠'} {f['area']}: {f['msg']}")
        if f["fix"]:
            out.append(f"    → {f['fix']}")
    if brief:
        return "\n".join(out)
    out.append("")
    for name in ("machinery", "subnets", "agents", "fleet", "tools", "workspace"):
        for i, line in enumerate(res["sections"].get(name) or []):
            out.append(f"{name if i == 0 else '':<10} {line}")
    return "\n".join(out)


def status_lines(brief: bool = False) -> list[str]:
    """What `tools/btsf status` adds from here: open jobs, and problems status does not already show itself."""
    try:
        res = check(deep=False)
    except Exception as e:  # noqa: BLE001 — `status` runs at every session start and must always print
        return [f"⚠ health check failed ({type(e).__name__}: {str(e)[:100]}) — run tools/btsf health"]
    lines = []
    if res["open_jobs"]:
        stalled = [f["msg"].split(":")[0] for f in res["findings"]
                   if (f["key"] or "").startswith(("keeper:stalled", "keeper:orphaned"))]
        lines.append(f"jobs: {res['open_jobs']} open" + (f" · ⚠ STALLED/ORPHANED: {', '.join(stalled)}" if stalled else "")
                     + " — tools/btsf job list")
    if not brief:
        lines += [f"⚠ {f['area']}: {f['msg']}" for f in res["findings"]
                  if f["area"] in ("jobs", "orchestrator", "tools", "disk", "watchdog", "health")]
    if res["verdict"] != "OK":
        lines.append(f"health: {res['verdict']} — {res['crit']} critical, {res['warn']} warning(s) · "
                     "whole-system report: tools/btsf health")
    return lines


def _announce(findings: list[dict]) -> None:
    """Queue one event per incident. An incident is a problem *in a place* (its key and its subnet); it opens when
    that first appears and closes once it has been absent for RECOVER_MINUTES. Only an opening is announced.

    The opening is written down before the event is queued, and the event's dedupe key is derived from it. If
    queueing fails half-way — one subnet's inbox unwritable — the next pass retries exactly the missing ones:
    those already queued are recognised by their key and not queued twice. The record is a file of its own, so
    whether a problem counts as new depends neither on how long events stay in an archive nor on the calendar.
    With no subnet there is no event queue: the problem stays in `health` and `status`, unrecorded here, and is
    announced by the first pass after a subnet exists."""
    dirs = {sd.name: sd for sd in core.subnet_dirs()}
    home = next(iter(dirs.values()), None)  # system-wide problems are queued on the first subnet
    now = core.iso()
    current = {f"{f['subnet']}|{f['key']}": f for f in findings if f["key"]}
    with core.locked(INCIDENTS):
        state = core.read_json(INCIDENTS, {})
        state = {key: rec for key, rec in state.items() if isinstance(rec, dict)} if isinstance(state, dict) else {}
        for ident in list(state):
            away = core.age_minutes(state[ident].get("seen"))
            delivered = state[ident].get("event") or not state[ident].get("payload")
            if ident not in current and delivered and (away is None or away > RECOVER_MINUTES):
                del state[ident]
        for ident, f in current.items():
            if ident in state:
                state[ident]["seen"] = now
            elif (dirs.get(f["subnet"]) or home) is not None:
                # The payload is kept with the opening: if queueing fails now and the problem has cleared by
                # the next pass, what happened is still announced — an incident nobody was told about is the
                # one thing this function exists to prevent.
                state[ident] = {"since": now, "seen": now, "event": None,
                                "payload": {k: f[k] for k in ("area", "msg", "fix", "subnet")}}
        core.write_json(INCIDENTS, state)
        for ident, rec in state.items():
            f = rec.get("payload")
            if rec.get("event") or not isinstance(f, dict):
                continue
            target = dirs.get(f.get("subnet")) or home
            if target is None:
                continue
            try:  # a bounded wait: one inbox that somebody is stuck holding must not cost the others their alert
                ev = events.emit(target, "keeper", "P1", f"{f['area']}: {f['msg']}",
                                 f"fix: {f['fix']}\nwhole-system report: tools/btsf health",
                                 {"area": f["area"], "incident": ident}, f"{ident}@{rec['since']}", lock_timeout=15)
                rec["event"] = ev["id"] if ev else "queued-earlier"
                rec.pop("payload", None)
            except Exception as e:  # noqa: BLE001 — one inbox failing must not cost the others their alert
                print(f"keeper-error: could not queue {ident} on {target.name}: {type(e).__name__}: {str(e)[:100]}",
                      file=sys.stderr, flush=True)
        core.write_json(INCIDENTS, state)


def _probe_due(pol: dict) -> None:
    """Probe the machines whose last probe is oldest — a bounded batch, in parallel — so that a large or slow
    fleet takes several passes rather than one endless one."""
    from . import fleet
    try:
        stale = []
        for m in fleet.active():
            age = core.age_minutes((m.get("last_probe") or {}).get("ts"))
            if age is None or age >= pol["keeper"]["probe_minutes"]:
                stale.append((-(1e12 if age is None else age), str(m.get("id"))))
        ids = [mid for _, mid in sorted(stale)[:PROBE_BATCH]]
        if ids:
            fleet.probe(only=ids)
    except Exception as e:  # noqa: BLE001 — the detection above has already been recorded; a probe failure is logged
        print(f"keeper-error: fleet probe: {type(e).__name__}: {str(e)[:120]}", file=sys.stderr, flush=True)


def watchdog() -> dict:
    """One supervised pass, as the poller runs it (`tools/btsf watchdog`). The order is the point: detect, announce
    and record first — probe machines last. ssh to a slow or dead fleet can then cost the probe, never the job and
    sensor alerts. The probe's results are judged by the next pass."""
    try:
        res = check(deep=False)
        _announce(res["findings"])
    except Exception as e:  # noqa: BLE001 — record the crash where the next `health` or `status` will show it
        core.write_json(LAST, {"ts": core.iso(), "verdict": "FAILED", "error": f"{type(e).__name__}: {e}"[:200], "fails": 1})
        raise
    core.write_json(LAST, {x: res[x] for x in ("ts", "verdict", "crit", "warn")})
    _probe_due(_policy()[0])
    return res
