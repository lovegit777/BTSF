"""Fleet ledger: every machine we pay for, what it is doing, and whether it is idle.

The budget guard here is deterministic on purpose: an agent may be persuaded, a number comparison may not.
Renting itself is done by the resource-manager through each provider's API/CLI; it must call
`res check` before and `res add` after, so the ledger is always the truth about spend.
"""
from __future__ import annotations

import json
import math
import re
from concurrent.futures import ThreadPoolExecutor

from . import core, events

SETTABLE = {"task", "subnet", "notes", "gpus", "ssh"}  # everything else is evidence the budget guard relies on

PROBE = ("nvidia-smi --query-gpu=utilization.gpu,memory.used,memory.total --format=csv,noheader,nounits 2>/dev/null;"
         " echo ---; cat /proc/loadavg; nproc")


STATUSES = ("reserved", "active", "released", "terminated")
# Written the first time the ledger holds a machine. From then on a missing ledger is a lost ledger, not a new
# workspace — and the budget guard must not read "lost" as "nothing is rented".
ESTABLISHED = core.RUNTIME / "fleet.established"
# A machine that cannot be counted is not counted as free: with a row whose price or status is unreadable the
# budget guard would under-count what is committed and let a rental through. And an old copy of the ledger is
# not a repair — it can be missing a machine that is running and billing right now.
REPAIR = ("refusing to guess, because the rental budget is counted from this file. Repair it by hand against "
          "each provider's own instance list; do not restore an old copy, which may be missing a live machine.")
# user and host each start with a letter or digit — never '-', which ssh would read as an option
_SSH = re.compile(r"^((?:[A-Za-z0-9][A-Za-z0-9._-]*@)?[A-Za-z0-9][A-Za-z0-9._:-]*)(?: -p (\d{1,5}))?$")


def check_ssh(spec: str) -> str:
    """'local' or 'user@host [-p port]' — nothing else. The poller probes machines unattended, so the stored
    value must not be able to carry ssh options (ProxyCommand and friends) into that command line."""
    spec = " ".join(str(spec).split())
    if spec == "local" or _SSH.match(spec):
        return spec
    raise core.BtsfError(f"ssh must be 'local' or 'user@host [-p port]' (got '{spec[:60]}') — ssh options are not accepted")


def load() -> dict:
    """The ledger. A missing file is an empty fleet; an unreadable one is an error — never an empty fleet: the
    budget guard counts what this returns, and "no machines" from a damaged file would let a rental through."""
    if not core.FLEET.exists():
        if ESTABLISHED.exists():
            raise core.BtsfError("fleet/machines.json is gone, but this workspace has had a fleet ledger — refusing to "
                                 "treat the fleet as empty: a machine it listed may still be running and billing. "
                                 "Rebuild the ledger from each provider's instance list. (Only if there truly are no "
                                 f"machines anywhere: delete {core.rel(ESTABLISHED)}.)")
        return {"machines": []}
    try:
        d = json.loads(core.FLEET.read_text())
    except (OSError, ValueError, RecursionError) as e:
        d, why = None, str(e)[:80]
    else:
        why = "it is not a ledger: expected {\"machines\": [ {...}, ... ]}"
    if not isinstance(d, dict) or not isinstance(d.get("machines"), list):
        raise core.BtsfError(f"fleet/machines.json is unreadable ({why}) — {REPAIR}")
    for i, m in enumerate(d["machines"]):
        price = m.get("usd_per_hour") if isinstance(m, dict) else None
        try:
            ok = (isinstance(m, dict) and isinstance(m.get("id"), str) and bool(m["id"]) and m.get("status") in STATUSES
                  and not isinstance(price, bool) and isinstance(price, (int, float)) and math.isfinite(price)
                  and 0 <= price < 1e9)
        except (OverflowError, TypeError):  # a number too large to be a price is not a price
            ok = False
        if not ok:
            raise core.BtsfError(f"fleet/machines.json: machine #{i + 1} has no usable id, status ({' | '.join(STATUSES)}) "
                                 f"or price — {REPAIR}")
        if not isinstance(m.get("last_probe"), (dict, type(None))):
            del m["last_probe"]  # unreadable cached telemetry is no telemetry: the machine counts as never probed
    return d


def save(d: dict) -> None:
    core.write_json(core.FLEET, d)
    if d.get("machines") and not ESTABLISHED.exists():
        core.atomic_write(ESTABLISHED, core.iso() + "\n")


def active(d: dict | None = None) -> list[dict]:
    return [m for m in (d or load())["machines"] if m.get("status") == "active"]


def reserved(d: dict | None = None) -> list[dict]:
    return [m for m in (d or load())["machines"] if m.get("status") == "reserved"]


def burn_rate(d: dict | None = None) -> float:
    """$/h of machines that exist."""
    return sum(float(m.get("usd_per_hour", 0)) for m in active(d))


def committed_rate(d: dict | None = None) -> float:
    """$/h the budget must cover: running machines plus reservations about to be provisioned."""
    d = d or load()
    return sum(float(m.get("usd_per_hour", 0)) for m in active(d) + reserved(d))


def _verdict(d: dict, extra_usd_per_hour: float) -> tuple[bool, str]:
    if not math.isfinite(extra_usd_per_hour) or extra_usd_per_hour < 0:
        return False, f"DENY price must be a finite number >= 0 (got {extra_usd_per_hour})"
    pol = core.policy()["vps"]
    cur = committed_rate(d)
    new = cur + extra_usd_per_hour
    cap_h, cap_d = float(pol["max_usd_per_hour"]), float(pol["max_usd_per_day"])
    if extra_usd_per_hour <= 0:
        return True, f"OK free resource (fleet committed ${cur:.2f}/h)"
    if cap_h <= 0:
        return False, "DENY renting is disabled: config/policy.toml [vps] max_usd_per_hour = 0 — ask the human to set a budget"
    if new > cap_h:
        return False, f"DENY ${new:.2f}/h would exceed the hourly cap ${cap_h:.2f}/h (committed ${cur:.2f}/h incl. reservations)"
    if cap_d > 0 and new * 24 > cap_d:
        return False, f"DENY ${new * 24:.2f}/day run-rate would exceed the daily cap ${cap_d:.2f}"
    return True, f"OK ${new:.2f}/h after renting (cap ${cap_h:.2f}/h, headroom ${cap_h - new:.2f}/h)"


def check(extra_usd_per_hour: float) -> tuple[bool, str]:
    """Advisory only — a price lookup. It reserves nothing; two callers can both be told OK.
    The budget is actually claimed by `reserve`, which must succeed BEFORE any provider call."""
    return _verdict(load(), extra_usd_per_hour)


def reserve(mid: str, provider: str, gpus: str, usd_per_hour: float, subnet: str = "", task: str = "") -> dict:
    """Atomically claim budget for a machine that does not exist yet. Under one lock: re-read the ledger,
    test the caps against running + reserved machines, write the reservation. Only then may the provider
    be asked to create the instance. There is deliberately no override: the human raises the cap in
    config/policy.toml, and that file is the record of the approval."""
    with core.locked(core.FLEET):
        d = load()
        if any(m["id"] == mid and m.get("status") in ("active", "reserved") for m in d["machines"]):
            raise core.BtsfError(f"machine '{mid}' is already {'/'.join(m['status'] for m in d['machines'] if m['id'] == mid)}")
        ok, msg = _verdict(d, usd_per_hour)
        if not ok:
            raise core.BtsfError(msg)
        m = {"id": mid, "provider": provider, "ssh": "", "gpus": gpus, "usd_per_hour": usd_per_hour,
             "subnet": subnet, "task": task, "status": "reserved", "reserved_at": core.iso()}
        d["machines"] = [x for x in d["machines"] if x["id"] != mid] + [m]
        save(d)
    return m


def activate(mid: str, ssh: str, provider_id: str = "") -> dict:
    """The provider confirmed the instance: turn the reservation into a running machine."""
    with core.locked(core.FLEET):
        d = load()
        for m in d["machines"]:
            if m["id"] == mid and m.get("status") == "reserved":
                if m.get("receipt") and provider_id and str(provider_id) != str(m.get("provider_id")):
                    raise core.BtsfError(f"the provider reported instance {m.get('provider_id')} when '{mid}' was created — "
                                         f"refusing to record a different one ({provider_id})")
                m.update(status="active", ssh=check_ssh(ssh), rented_at=core.iso(),
                         provider_id=m.get("provider_id") if m.get("receipt") else provider_id)
                save(d)
                return m
    raise core.BtsfError(f"no reservation named '{mid}' — reserve it first: tools/btsf res reserve --id {mid} …")


def receipt(mid: str, label: str, provider_id=None) -> dict:
    """Record, on a reservation, the label a provider instance is created under and — once the provider has
    answered — the instance id it reported. Written by `cloud rent` only: this is what later identifies the
    machine as ours, so it is never taken from a caller."""
    with core.locked(core.FLEET):
        d = load()
        for m in d["machines"]:
            if m["id"] == mid and m.get("status") in ("reserved", "active"):
                m["label"] = label
                if provider_id not in (None, ""):
                    m.update(provider_id=str(provider_id), receipt=True)
                save(d)
                return m
    raise core.BtsfError(f"machine '{mid}' is not active or reserved")


def attempt(mid: str, request_id: str = "") -> dict:
    """Stamp a provider create call that is about to be made for a reservation. The release guard counts from
    the latest attempt, so a slow or retried create cannot outlive the settle window."""
    with core.locked(core.FLEET):
        d = load()
        for m in d["machines"]:
            if m["id"] == mid and m.get("status") == "reserved":
                m["create_attempt_at"] = core.iso()
                m.setdefault("request_ids", [])
                if request_id:
                    m["request_ids"].append(request_id)
                save(d)
                return m
    raise core.BtsfError(f"no reservation named '{mid}'")


def add(mid: str, provider: str, ssh: str, gpus: str, usd_per_hour: float, subnet: str = "", task: str = "") -> dict:
    """Register a machine that already exists (this box, an owned server). Same budget test as `reserve`."""
    reserve(mid, provider, gpus, usd_per_hour, subnet, task)
    return activate(mid, ssh)


def update(mid: str, fields: dict) -> dict:
    with core.locked(core.FLEET):
        d = load()
        for m in d["machines"]:
            if m["id"] == mid:
                for k, v in fields.items():
                    if k not in SETTABLE:
                        raise core.BtsfError(f"field '{k}' cannot be set directly — only {', '.join(sorted(SETTABLE))}; "
                                             "status, price, timestamps and request ids change through "
                                             "reserve / attempt / activate / rm")
                    m[k] = check_ssh(v) if k == "ssh" else v
                if "task" in fields:
                    m["task_since"] = core.iso()
                save(d)
                return m
    raise core.BtsfError(f"machine '{mid}' not found")


def terminate(mid: str, verified_gone: bool = False, by_tool: bool = False) -> dict:
    """Mark a machine gone, or release a reservation — returning its budget.

    Only after the provider's own instance list confirms nothing is running under it. A create call that timed
    out or errored may still have created the machine: releasing its reservation then would let a second
    rental through while the first one bills. Hence the explicit confirmation."""
    if not verified_gone:
        raise core.BtsfError(f"refusing to release '{mid}': first confirm in the provider's instance list that no "
                             "machine exists for it (a timed-out create may have succeeded), then pass --verified-gone")
    settle = float(core.policy()["vps"].get("release_settle_minutes", 5))
    with core.locked(core.FLEET):
        d = load()
        for m in d["machines"]:
            if m["id"] == mid and m.get("status") in ("active", "reserved"):
                if m.get("label") and not by_tool:
                    # A machine created through `cloud rent` leaves the books only when the provider itself no
                    # longer lists it. Nobody's word is taken for that — `cloud release` asks the provider.
                    raise core.BtsfError(f"'{mid}' was rented through `cloud rent`: close it with  tools/btsf cloud "
                                         f"release --id {mid}  — it checks with the provider before the budget is freed")
                last = max(filter(None, [m.get("reserved_at"), m.get("create_attempt_at")]), default=None)
                age = core.age_minutes(last) or 0
                if m["status"] == "reserved" and age < settle:
                    raise core.BtsfError(f"the last create attempt for '{mid}' was only {age:.1f} min ago — providers are "
                                         f"eventually consistent, and an instance can appear after an empty listing. "
                                         f"Check again and release after {settle:.0f} min.")
                m.update(status="released" if m["status"] == "reserved" else "terminated",
                         terminated_at=core.iso(), task="")
                save(d)
                return m
    raise core.BtsfError(f"machine '{mid}' is not active or reserved")


def stale_reservations(d: dict | None = None) -> list[dict]:
    ttl = float(core.policy()["vps"]["reservation_ttl_minutes"])
    return [m for m in reserved(d) if (core.age_minutes(m.get("reserved_at")) or 0) > ttl]


def parse_probe(text: str) -> dict:
    """Parse PROBE output → {gpu_util: [..], gpu_mem: [..], load1, cores, busy}."""
    gpu_part, _, sys_part = text.partition("---")
    util, mem = [], []
    for line in gpu_part.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 3 and parts[0].replace(".", "").isdigit():
            util.append(float(parts[0]))
            mem.append(round(float(parts[1]) / max(float(parts[2]), 1) * 100))
    toks = sys_part.split()
    if not toks:  # an empty answer is not an idle machine — and must never raise an "idle, release it" alarm
        raise ValueError("no load figures in the probe output")
    load1 = float(toks[0])
    cores = int(toks[-1]) if toks and toks[-1].isdigit() else 1
    busy = (max(util) >= 10 or max(mem) >= 20) if util else (load1 / cores >= 0.3)
    return {"gpu_util": util, "gpu_mem_pct": mem, "load1": load1, "cores": cores, "busy": busy}


def ssh_argv(spec: str) -> list[str]:
    """ssh arguments for a validated spec: the port as its own option, the destination after `--`."""
    dest, port = _SSH.match(check_ssh(spec)).groups()
    return (["-p", port] if port else []) + ["--", dest]


def _probe_one(m: dict) -> tuple[int, str, str]:
    try:
        spec = check_ssh(m.get("ssh", ""))
        if spec == "local":
            return core.sh(PROBE, shell=True, timeout=20)
        return core.sh(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "StrictHostKeyChecking=accept-new",
                        *ssh_argv(spec), PROBE], timeout=30)
    except Exception as e:  # noqa: BLE001 — a hand-edited ledger or a broken ssh must cost this machine only
        return 255, "", f"{type(e).__name__}: {e}"


def probe(only: list[str] | None = None) -> list[str]:
    """Measure active machines (all, or the ids in `only`); flag paid machines that sit idle. Returns report lines.
    Machines are probed in parallel, so one that hangs costs its own 30 seconds and nobody else's."""
    pol = core.policy()["vps"]
    targets = [m for m in active() if "id" in m and (only is None or m["id"] in only)]
    # The slow part (ssh) runs without the lock, so `res set/add` are never blocked by it.
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = dict(zip([m["id"] for m in targets], pool.map(_probe_one, targets), strict=True))
    lines, idle_events = [], []
    with core.locked(core.FLEET):
        d = load()
        for m in active(d):
            if m["id"] not in results:
                continue
            rc, out, err = results[m["id"]]
            ts = core.iso()
            if rc != 0:
                m["last_probe"] = {"ts": ts, "ok": False, "err": (err or out).strip()[:160]}
                lines.append(f"{m['id']}: UNREACHABLE — {(err or out).strip()[:100]}")
                continue
            try:
                p = parse_probe(out)
            except Exception as e:  # noqa: BLE001 — one unreadable answer must not discard everyone else's
                m["last_probe"] = {"ts": ts, "ok": False, "err": f"unreadable probe output ({type(e).__name__}): {out.strip()[:80]}"}
                lines.append(f"{m['id']}: UNREADABLE PROBE — {out.strip()[:80]}")
                continue
            m["last_probe"] = {"ts": ts, "ok": True, **p}
            if p["busy"]:
                m.pop("idle_since", None)
            else:
                m.setdefault("idle_since", ts)
            idle_min = core.age_minutes(m.get("idle_since")) or 0
            gpu = (f"gpu {'/'.join(f'{u:.0f}%' for u in p['gpu_util'])}" if p["gpu_util"] else "no gpu")
            lines.append(f"{m['id']}: {'BUSY' if p['busy'] else f'IDLE {idle_min:.0f}m'} · {gpu} · load {p['load1']:.1f}/{p['cores']}"
                         f" · ${m['usd_per_hour']:.2f}/h · task: {m.get('task') or '—'}")
            if not p["busy"] and idle_min >= float(pol["idle_alert_minutes"]) and m["usd_per_hour"] > 0:
                idle_events.append((dict(m), idle_min))
        save(d)
    for m, idle_min in idle_events:
        try:
            target = core.resolve_subnet(m.get("subnet") or None)
        except core.BtsfError:
            dirs = core.subnet_dirs()
            target = dirs[0] if dirs else None
        if target:
            events.emit(target, "resource", "P1", f"machine {m['id']} idle {idle_min:.0f}m at ${m['usd_per_hour']:.2f}/h",
                        "assign a work chunk or terminate it — idle paid capacity is the one waste we fully control",
                        {"machine": m["id"]}, f"resource:idle:{m['id']}:{m['idle_since']}")
    return lines or ["no active machines — register this box with: tools/btsf res add --id local --provider local --ssh local --gpus none --usd-per-hour 0"]


def table(show_all: bool = False) -> str:
    d = load()
    ms = d["machines"] if show_all else active(d)
    pol = core.policy()["vps"]
    ms = ms + ([] if show_all else reserved(d))
    lines = [f"fleet: {len(active(d))} active · ${burn_rate(d):.2f}/h running · ${committed_rate(d):.2f}/h committed "
             f"(cap ${float(pol['max_usd_per_hour']):.2f}/h)"]
    for m in stale_reservations(d):
        lines.append(f"  ⚠ reservation '{m['id']}' is {core.human_age(m['reserved_at'])} old — activate it or release it "
                     f"(tools/btsf res rm {m['id']}); check the provider for an orphaned instance")
    for m in ms:
        lp = m.get("last_probe", {})
        state = "?" if not lp else ("unreachable" if not lp.get("ok") else ("busy" if lp.get("busy") else "IDLE"))
        lines.append(f"  {m['id']:<12} {m['status']:<10} {m['provider']:<10} {m['gpus']:<14} ${float(m['usd_per_hour']):>6.2f}/h  "
                     f"{state:<11} {m.get('subnet') or '-':<16} {m.get('task') or '—'}")
    return "\n".join(lines)


def summary_line() -> str:
    d = load()
    act = active(d)
    if not act and not reserved(d):
        return "fleet: no machines registered"
    idle = [m["id"] for m in act if m.get("last_probe", {}).get("ok") and not m["last_probe"].get("busy")]
    unassigned = [m["id"] for m in act if not m.get("task")]
    s = f"fleet: {len(act)} active · ${burn_rate(d):.2f}/h"
    if reserved(d):
        s += f" · {len(reserved(d))} reserved" + (" (⚠ STALE)" if stale_reservations(d) else "")
    if idle:
        s += f" · ⚠ IDLE: {', '.join(idle)}"
    if unassigned:
        s += f" · no task: {', '.join(unassigned)}"
    return s
