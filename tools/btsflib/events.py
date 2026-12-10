"""Event queue: the single channel from sensors (and humans) to the orchestrator.

inbox.jsonl   = unhandled events, append-only for sensors
archive.jsonl = acknowledged events (digested into history/ by the analyzer, then trimmed)

Severity:  P0 act now (interrupt)  |  P1 handle this cycle  |  P2 batch / FYI
"""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

from . import core

SEVS = ("P0", "P1", "P2")


def inbox(sdir: Path) -> Path:
    return sdir / "events" / "inbox.jsonl"


def archive(sdir: Path) -> Path:
    return sdir / "events" / "archive.jsonl"


def fmt_line(ev: dict) -> str:
    return f"{ev['sev']} {ev['id']} {ev['subnet']} {ev['source']}: {ev['title']}"


def emit(sdir: Path, source: str, sev: str, title: str, detail: str = "", data: dict | None = None,
         key: str | None = None, quiet: bool = False, lock_timeout: float | None = None) -> dict | None:
    """Append an event unless one with the same dedupe key is already queued or recently archived."""
    if sev not in SEVS:
        raise core.BtsfError(f"severity must be one of {SEVS}")
    key = key or hashlib.sha1(f"{source}|{title}|{detail}".encode()).hexdigest()
    path = inbox(sdir)
    with core.locked(path, lock_timeout):
        queued = core.read_jsonl(path)
        recent = core.read_jsonl(archive(sdir))[-500:]
        if key in {e.get("key") for e in queued + recent}:
            return None
        ts = core.iso()
        # The id is derived from the subnet too: the same announcement delivered to two subnets must be two
        # separately acknowledgeable events. Ids are used bare — `/react E12ab34`, `ack E12ab34`, the monitor's
        # "already seen" list — so one must never name two events anywhere in the workspace: re-salt on a
        # collision with any queued event of any subnet, or a recent one of this subnet.
        taken = {e["id"] for e in queued + recent}
        for other in core.subnet_dirs():
            if other != sdir:
                taken |= {e.get("id") for e in core.read_jsonl(inbox(other))}
        salt = 0
        while True:
            ev_id = "E" + hashlib.sha1(f"{sdir.name}|{key}|{ts}|{salt}".encode()).hexdigest()[:6]
            if ev_id not in taken:
                break
            salt += 1
        ev = {
            "id": ev_id,
            "ts": ts, "subnet": sdir.name, "source": source, "sev": sev,
            "title": title.strip()[:200], "detail": detail.strip()[:4000],
            "data": data or {}, "key": key,
        }
        core.append_jsonl(path, ev)
    if not quiet:
        print(fmt_line(ev), flush=True)
    return ev


def pending(sdir: Path, sev: str | None = None) -> list[dict]:
    evs = core.read_jsonl(inbox(sdir))
    if sev:
        evs = [e for e in evs if e["sev"] == sev]
    return sorted(evs, key=lambda e: (e["sev"], e["ts"]))


def find(ev_id: str, only: Path | None = None) -> tuple[Path, dict]:
    hits = [(sdir, e) for sdir in ([only] if only else core.subnet_dirs())
            for e in core.read_jsonl(inbox(sdir)) + core.read_jsonl(archive(sdir))[-500:] if e["id"] == ev_id]
    if not hits:
        raise core.BtsfError(f"event {ev_id} not found")
    if len({sdir for sdir, _ in hits}) > 1:  # only possible for events queued before ids were made workspace-unique
        raise core.BtsfError(f"event {ev_id} exists in several subnets ({', '.join(sorted(s.name for s, _ in hits))}) — "
                             "name the one you mean with -s <subnet>")
    return hits[0]


def ack(ids: list[str], note: str = "", only: Path | None = None) -> list[dict]:
    """Move events from inbox to archive (in one subnet when `only` is given)."""
    if only is None:  # an id that names events in two subnets must not acknowledge both by accident
        homes: dict[str, set[str]] = {}
        for sdir in core.subnet_dirs():
            for e in core.read_jsonl(inbox(sdir)):
                if e["id"] in ids:
                    homes.setdefault(e["id"], set()).add(sdir.name)
        twice = {i: sorted(s) for i, s in homes.items() if len(s) > 1}
        if twice:
            raise core.BtsfError("ambiguous: " + "; ".join(f"{i} is pending in {' and '.join(s)}" for i, s in twice.items())
                                 + " — ack with -s <subnet>")
    done = []
    for sdir in ([only] if only else core.subnet_dirs()):
        path = inbox(sdir)
        with core.locked(path):
            rows = core.read_jsonl(path)
            hit = [e for e in rows if e["id"] in ids]
            if not hit:
                continue
            for e in hit:
                e["ack_ts"] = core.iso()
                e["ack_note"] = note
                core.append_jsonl(archive(sdir), e)
            core.write_jsonl(path, [e for e in rows if e["id"] not in ids])
            done += hit
    missing = set(ids) - {e["id"] for e in done}
    if missing:
        print(f"warning: not in any inbox: {', '.join(sorted(missing))}", file=sys.stderr)
    return done


# ---------------------------------------------------------------- sensor health
def health_path(sdir: Path) -> Path:
    return sdir / "intel" / "health.json"


def mark(sdir: Path, sensor: str, error: str | None = None, lock_timeout: float | None = None) -> None:
    """Record the outcome of a sensor run. A sensor that dies silently is the worst failure we can have."""
    path = health_path(sdir)
    with core.locked(path, lock_timeout):
        h = core.read_json(path, {})
        rec = h.setdefault(sensor, {})
        rec["run_ts"] = core.iso()
        if error:
            rec["err"] = error[:300]
            rec["err_ts"] = rec["run_ts"]
            rec["fails"] = rec.get("fails", 0) + 1
            rec.setdefault("blind_since", rec.get("ok_ts") or rec["run_ts"])  # start of this failure episode
        else:
            rec["ok_ts"] = rec["run_ts"]
            rec["fails"] = 0
            rec.pop("err", None)
            rec.pop("blind_since", None)
        core.write_json(path, h)
