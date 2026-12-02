"""Chain sensor: metagraph snapshots and their diffs (registrations, deregistrations, burn, crown, prune risk,
rival submissions). Read-only — it never touches a wallet.

Requires bittensor>=11 (installed in ROOT/.venv; tools/btsf re-execs into it automatically).

The prune rule mirrors the runtime (`get_neuron_to_prune`, pallets/subtensor/src/subnets/registration.rs, v497):
  * nobody is pruned while the subnet has spare UIDs — registrations append;
  * owner-immortal hotkeys are never pruned: the owner coldkey's hotkeys, oldest first, up to
    ImmuneOwnerUidsLimit, with the subnet-owner hotkey placed first;
  * candidates are ordered by (emission asc, registration block asc, uid asc);
  * a non-immune candidate is taken only while more than MinNonImmuneUids of them exist;
    otherwise the lowest *immune* candidate is pruned — immunity is not absolute.
When Subtensor changes this function, change `prune_line` and its tests together.
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path

import re

from . import core, events

BLOCK_SECONDS = 12
OWNER_LIMIT_MAX = 10  # runtime MaxImmuneOwnerUidsLimit (lib.rs, v497)
TREND_MAX_LINES = 5000


def snapshot_path(sdir: Path) -> Path:
    return sdir / "intel" / "metagraph.json"


REPO_RE = re.compile(r"^https://(github\.com|gitlab\.com|bitbucket\.org|codeberg\.org)"
                     r"/(?!\.{1,2}/)[A-Za-z0-9][A-Za-z0-9._-]*/(?!\.{1,2}(?:\.git)?/?$)[A-Za-z0-9._-]+?(\.git)?/?$")


def _text(value, limit: int = 300) -> str:
    """Owner-published text, flattened to one printable line. It is data from a stranger, never instructions."""
    s = value.decode("utf-8", "replace") if isinstance(value, (bytes, bytearray)) else str(value or "")
    return " ".join("".join(ch if ch.isprintable() else " " for ch in s).split())[:limit]


def identity(network: str, netuid: int) -> dict:
    """The identity a subnet's owner registered on-chain: name, code repository, site, Discord, description.

    This is how "start working on subnet N" finds out what N is. `slug` is derived from the name; `repo` is set
    only when the published repository is a plain https URL of a known code host — nothing else is ever cloned
    automatically."""
    try:
        import bittensor as bt
    except ImportError as e:
        raise core.BtsfError("the Bittensor SDK is not installed yet — run: tools/btsf setup") from e
    st = None
    try:
        st = bt.Subtensor(network=network)
        raw = st.subnets.subnet_identity(netuid)
    except Exception as e:  # noqa: BLE001 — network, RPC and decoding errors all mean the same to the caller
        raise core.BtsfError(f"could not read subnet {netuid} from {network}: {type(e).__name__}: {str(e)[:120]}") from e
    finally:
        if st is not None:
            try:
                st.close()
            except Exception:  # noqa: BLE001
                pass
    if not raw:
        raise core.BtsfError(f"subnet {netuid} has not published an identity on {network} (or does not exist)")
    name = _text(raw.get("subnet_name"), 60)
    published = _text(raw.get("github_repo"), 200)
    return {"netuid": netuid, "network": network, "name": name,
            "slug": re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or f"subnet{netuid}",
            "repo": published.rstrip("/").removesuffix(".git") if REPO_RE.match(published) else "",
            "repo_as_published": published, "url": _text(raw.get("subnet_url"), 200),
            "discord": _text(raw.get("discord"), 200), "contact": _text(raw.get("subnet_contact"), 120),
            "description": _text(raw.get("description")), "additional": _text(raw.get("additional"))}


def fetch(network: str, netuid: int) -> dict:
    try:
        import bittensor as bt
        from bittensor._generated import storage as S
    except ImportError as e:
        raise core.BtsfError("the Bittensor SDK is not installed yet — run: tools/btsf setup") from e
    st = bt.Subtensor(network=network)
    try:
        mg = st.subnets.metagraph(netuid)
        if mg is None:
            raise core.BtsfError(f"netuid {netuid} does not exist on {network}")
        burn = st.subnets.burn(netuid)
        extra = {}
        # Read at the metagraph's own block, so the prune line is computed from one consistent state.
        for field, item in (("min_non_immune_uids", "MinNonImmuneUids"), ("immune_owner_uids_limit", "ImmuneOwnerUidsLimit")):
            try:
                extra[field] = int(st.query(getattr(S.SubtensorModule, item), [netuid], block=int(mg.block)))
            except Exception as e:  # noqa: BLE001 — a failed read is recorded; diff() then alerts and assumes the worst
                extra[field] = None
                extra.setdefault("prune_param_errors", []).append(f"{item}: {type(e).__name__}: {str(e)[:80]}")
    finally:
        st.close()
    raw = mg.raw or {}
    neurons = []
    for n in mg.neurons:
        c = n.commitment
        neurons.append({
            "uid": n.uid, "hotkey": n.hotkey, "coldkey": n.coldkey, "incentive": float(n.incentive),
            "emission": n.emission.rao / 1e9, "stake": n.total_stake.rao / 1e9, "reg_block": int(n.block_at_registration),
            "pruning_score": float(n.pruning_score), "vpermit": bool(n.validator_permit), "active": bool(n.active),
            "commit": ({"block": int(c.block), "value": (c.value or "")[:500], "status": c.status} if c else None),
        })
    return {
        "ts": core.iso(), "network": network, "netuid": netuid, "name": mg.name, "block": int(mg.block),
        "tempo": int(mg.tempo), "max_uids": int(mg.max_uids), "burn_tao": burn.rao / 1e9,
        "immunity_period": int(raw.get("immunity_period", 0) or 0),
        "registration_allowed": bool(raw.get("registration_allowed", True)),
        "owner_hotkey": mg.owner_hotkey, "owner_coldkey": mg.owner_coldkey, **extra,
        "neurons": neurons,
    }


# ---------------------------------------------------------------- derived views
def is_ours(n: dict, cfg: dict) -> bool:
    ours = cfg.get("ours", {})
    return n["coldkey"] in set(ours.get("coldkeys", [])) or n["hotkey"] in set(ours.get("hotkeys", []))


def _ignored(cfg: dict | None) -> set[int]:
    """UIDs excluded from the *ranking*: owner / burn uids that hold incentive but are not competitors."""
    return set((cfg or {}).get("chain", {}).get("ignore_uids", []))


def miners_ranked(snap: dict, cfg: dict | None = None) -> list[dict]:
    """Competing neurons ordered by incentive (desc). Validators with zero incentive are not competitors."""
    skip = _ignored(cfg)
    ms = [n for n in snap["neurons"] if n["uid"] not in skip and (n["incentive"] > 0 or not n["vpermit"])]
    return sorted(ms, key=lambda n: (-n["incentive"], n["uid"]))


def immune_left(n: dict, snap: dict) -> int:
    """Blocks of immunity remaining (runtime: immune while block - registered_at < immunity_period)."""
    return max(0, n["reg_block"] + snap["immunity_period"] - snap["block"])


def owner_immortal(snap: dict) -> set[str]:
    limit = snap.get("immune_owner_uids_limit")
    limit = 1 if limit is None else int(limit)
    if limit <= 0:
        return set()
    owned = sorted((n for n in snap["neurons"] if n["coldkey"] == snap.get("owner_coldkey")),
                   key=lambda n: (n["reg_block"], n["uid"]))
    hks = [n["hotkey"] for n in owned][:limit]
    oh = snap.get("owner_hotkey")
    if oh and any(n["hotkey"] == oh for n in snap["neurons"]) and oh not in hks:
        hks = ([oh] + hks)[:limit]
    return set(hks)


def at_risk(snap: dict, depth: int) -> tuple[list[dict], dict]:
    """The first `depth` neurons in line for eviction. When a prune input could not be read from chain, the
    true order is unknown: return the union of the first `depth` under every assumption that input allows
    (floor unlimited or zero; owner protection on or off), so a real threat is never hidden by a failed read."""
    order, info = prune_line(snap)
    if info["reliable"] or not info["full"]:
        return order[:depth], info
    # Known inputs are kept; an unknown one ranges over everything the runtime admits. For the floor the two
    # extremes suffice (any floor yields "k non-immune then immune", a subset of the union of both extremes);
    # the owner limit is bounded by the runtime (Min/MaxImmuneOwnerUidsLimit = 1..10; 0 included for safety).
    floors = [snap["min_non_immune_uids"]] if snap.get("min_non_immune_uids") is not None else [0, 10 ** 9]
    limits = ([snap["immune_owner_uids_limit"]] if snap.get("immune_owner_uids_limit") is not None
              else list(range(0, OWNER_LIMIT_MAX + 1)))
    seen, out = set(), []
    for floor in floors:
        for limit in limits:
            alt, _ = prune_line(dict(snap, min_non_immune_uids=floor, immune_owner_uids_limit=limit), _assume=True)
            for n in alt[:depth]:
                if n["hotkey"] not in seen:
                    seen.add(n["hotkey"])
                    out.append(n)
    return out, info


def prune_line(snap: dict, _assume: bool = False) -> tuple[list[dict], dict]:
    """The order in which the runtime would evict neurons if registrations kept arriving, and why.

    Returns (order, info). `order` is empty while the subnet has spare capacity. Each entry is a neuron dict
    with an added "immune_pruned" flag when it would be evicted *despite* immunity (non-immune floor reached).
    info["reliable"] is False when a prune input was unreadable — then `order` is a guess; use `at_risk`.
    """
    neurons = snap["neurons"]
    floor = snap.get("min_non_immune_uids")
    info = {"full": len(neurons) >= snap["max_uids"], "floor": floor, "immortal": len(owner_immortal(snap)),
            "reliable": _assume or (floor is not None and snap.get("immune_owner_uids_limit") is not None)}
    floor = 0 if floor is None else int(floor)
    immortal = owner_immortal(snap)
    key = lambda n: (n["emission"], n["reg_block"], n["uid"])  # noqa: E731
    cands = [n for n in neurons if n["hotkey"] not in immortal]
    free = sorted((n for n in cands if immune_left(n, snap) == 0), key=key)
    immune = sorted((n for n in cands if immune_left(n, snap) > 0), key=key)
    info.update(free=len(free), immune=len(immune))
    if not info["full"]:
        return [], info
    order = []
    while free or immune:
        if len(free) > floor:
            order.append(dict(free.pop(0), immune_pruned=False))
        elif immune:
            order.append(dict(immune.pop(0), immune_pruned=True))
        else:
            break  # only the protected floor is left: the runtime prunes nobody
    return order, info


def short(addr: str) -> str:
    return addr[:6] + "…" + addr[-4:] if len(addr) > 12 else addr


def blocks_to_human(blocks: int) -> str:
    s = blocks * BLOCK_SECONDS
    return f"{s // 3600}h{(s % 3600) // 60:02d}m" if s >= 3600 else f"{s // 60}m"


# ---------------------------------------------------------------- diff → events
def diff(sdir: Path, prev: dict, cur: dict, cfg: dict) -> list[dict]:
    ch = cfg.get("chain", {})
    out: list[dict] = []

    def emit(sev, title, detail="", data=None, key=None):
        ev = events.emit(sdir, "chain", sev, title, detail, data, key)
        if ev:
            out.append(ev)

    blk = cur["block"]
    # --- registrations / deregistrations, by hotkey *set*: robust to uid reuse, uid moves and a shrinking subnet
    prev_hot = {n["hotkey"]: n for n in prev["neurons"]}
    cur_hot = {n["hotkey"]: n for n in cur["neurons"]}
    regs = [n for hk, n in cur_hot.items() if hk not in prev_hot]
    deregs = [n for hk, n in prev_hot.items() if hk not in cur_hot]
    for p in deregs:
        if is_ours(p, cfg):
            emit("P0", f"OUR hotkey DEREGISTERED: {short(p['hotkey'])} (was uid {p['uid']})",
                 f"last incentive {p['incentive']:.5f}, emission {p['emission']:.5f}; gone by block {blk}. "
                 f"Burn now τ{cur['burn_tao']:.4f}.",
                 {"hotkey": p["hotkey"], "uid": p["uid"]}, f"chain:dereg:{p['hotkey']}:{p['reg_block']}")
    for n in regs:
        if is_ours(n, cfg):
            emit("P2", f"our hotkey registered: {short(n['hotkey'])} uid {n['uid']}",
                 f"immunity ends in {blocks_to_human(immune_left(n, cur))}", {"hotkey": n["hotkey"], "uid": n["uid"]},
                 f"chain:reg:{n['hotkey']}:{n['reg_block']}")
    rival_regs = [n for n in regs if not is_ours(n, cfg)]
    if rival_regs:
        by_ck = Counter(n["coldkey"] for n in rival_regs)
        burst = int(ch.get("reg_burst", 3))
        top_ck, top_n = by_ck.most_common(1)[0]
        sev = "P1" if (top_n >= burst or len(rival_regs) >= 2 * burst) else "P2"
        lines = [f"{short(ck)} ×{c}" for ck, c in by_ck.most_common(8)]
        emit(sev, f"{len(rival_regs)} new registration(s)" + (f" — one coldkey ×{top_n} (hotkey push)" if top_n >= burst else ""),
             "by coldkey: " + ", ".join(lines) + f"\nderegistered: {len(deregs)}; burn now τ{cur['burn_tao']:.4f}",
             {"regs": [{"uid": n["uid"], "hotkey": n["hotkey"], "coldkey": n["coldkey"]} for n in rival_regs][:60],
              "by_coldkey": dict(by_ck.most_common(20))},
             f"chain:regs:{blk}")

    # --- burn (registration cost) moves, measured against the last value we alerted on
    state_path = sdir / "intel" / "chain_state.json"
    state = core.read_json(state_path, {})
    ref = state.get("burn_ref", prev["burn_tao"])
    pct = float(ch.get("burn_alert_pct", 20))
    if ref > 0 and abs(cur["burn_tao"] - ref) / ref * 100 >= pct:
        direction = "DOWN (cheap registration window?)" if cur["burn_tao"] < ref else "UP (registration pressure)"
        emit("P1", f"burn cost {direction}: τ{ref:.4f} → τ{cur['burn_tao']:.4f}",
             f"change {((cur['burn_tao'] - ref) / ref * 100):+.0f}% since last alert", {"from": ref, "to": cur["burn_tao"]},
             f"chain:burn:{blk}")
        state["burn_ref"] = cur["burn_tao"]
    else:
        state.setdefault("burn_ref", ref)
    core.write_json(state_path, state)

    # --- crown
    p_rank, c_rank = miners_ranked(prev, cfg), miners_ranked(cur, cfg)
    if p_rank and c_rank and p_rank[0]["hotkey"] != c_rank[0]["hotkey"] and c_rank[0]["incentive"] > 0:
        was_ours, now_ours = is_ours(p_rank[0], cfg), is_ours(c_rank[0], cfg)
        if was_ours and not now_ours:
            sev, title = "P0", f"CROWN LOST to {short(c_rank[0]['hotkey'])} (uid {c_rank[0]['uid']})"
        elif now_ours and not was_ours:
            sev, title = "P1", f"crown TAKEN by our {short(c_rank[0]['hotkey'])} (uid {c_rank[0]['uid']}) — verify, then defend"
        elif now_ours:
            sev, title = "P2", f"crown moved between our hotkeys → uid {c_rank[0]['uid']}"
        else:
            sev, title = "P1", f"crown changed hands: uid {p_rank[0]['uid']} → uid {c_rank[0]['uid']} ({short(c_rank[0]['coldkey'])})"
        top = [f"#{i + 1} uid {n['uid']} inc {n['incentive']:.5f} ck {short(n['coldkey'])}" + (" (OURS)" if is_ours(n, cfg) else "")
               for i, n in enumerate(c_rank[:5])]
        emit(sev, title, "\n".join(top), {"top": [n["uid"] for n in c_rank[:10]]}, f"chain:crown:{c_rank[0]['hotkey']}:{blk}")

    # --- our hotkeys: prune risk (exact runtime order) and immunity expiry
    bottom = int(ch.get("prune_alert_bottom", 5))
    warn_blocks = int(ch.get("immunity_warn_blocks", 600))
    day = blk // 7200
    risk, info = at_risk(cur, bottom)
    if not info["reliable"]:
        emit("P1", "chain sensor DEGRADED: prune parameters unreadable — the next eviction is not known",
             "could not read " + "; ".join(cur.get("prune_param_errors", ["MinNonImmuneUids / ImmuneOwnerUidsLimit"]))
             + "\nPrune alerts now assume the worst case (immune uids may be evicted, owner protection may not apply). "
               "Fix the read: SDK version, storage item renamed, RPC endpoint.",
             {"errors": cur.get("prune_param_errors", [])}, f"chain:degraded:prune:{day}")
    for pos, n in enumerate(risk):
        if is_ours(n, cfg):
            if not info["reliable"]:
                title = f"PRUNE RISK (worst case, parameters unreadable): our {short(n['hotkey'])} (uid {n['uid']}) may be next"
                why = "the runtime's floor / owner-protection values could not be read, so this assumes the worst"
            else:
                title = f"PRUNE RISK: our {short(n['hotkey'])} (uid {n['uid']}) is #{pos + 1} in line to be deregistered"
                why = ("IMMUNE but the non-immune floor is reached — immunity does not protect it"
                       if n["immune_pruned"] else "lowest emission among non-immune uids")
            emit("P0", title,
                 f"{why}. emission {n['emission']:.6f}, incentive {n['incentive']:.5f}; non-immune {info['free']} "
                 f"(floor {info['floor']}), immune {info['immune']}; burn τ{cur['burn_tao']:.4f}",
                 {"hotkey": n["hotkey"], "uid": n["uid"], "position": pos + 1, "immune_pruned": n["immune_pruned"]},
                 f"chain:prune:{n['hotkey']}:{day}")
    for n in cur["neurons"]:
        left = immune_left(n, cur)
        if is_ours(n, cfg) and 0 < left <= warn_blocks:
            emit("P1", f"immunity ends in {blocks_to_human(left)} for our {short(n['hotkey'])} (uid {n['uid']})",
                 f"emission {n['emission']:.6f}, incentive {n['incentive']:.5f} — make sure it is earning before then",
                 {"hotkey": n["hotkey"], "uid": n["uid"], "blocks_left": left}, f"chain:immunity:{n['hotkey']}:{n['reg_block']}")

    # --- submissions (on-chain commitments)
    prev_commit = {n["hotkey"]: n["commit"] for n in prev["neurons"]}
    rank_of = {n["hotkey"]: i + 1 for i, n in enumerate(c_rank)}
    top_n = int(ch.get("top_n", 10))
    notable, others = [], []
    for n in cur["neurons"]:
        c = n["commit"]
        if not c or is_ours(n, cfg):
            continue
        p = prev_commit.get(n["hotkey"])
        if p and p["block"] == c["block"] and p["value"] == c["value"]:
            continue
        row = {"uid": n["uid"], "hotkey": n["hotkey"], "coldkey": n["coldkey"], "rank": rank_of.get(n["hotkey"]),
               "block": c["block"], "value": c["value"][:200], "status": c["status"]}
        (notable if (row["rank"] or 999) <= top_n else others).append(row)
    if notable:
        lines = [f"#{r['rank']} uid {r['uid']} ck {short(r['coldkey'])}: {r['value'][:110] or '(sealed)'}" for r in notable]
        emit("P1", f"{len(notable)} new submission(s) from top-{top_n} miners", "\n".join(lines[:20]),
             {"submissions": notable[:40]}, f"chain:commit:top:{blk}")
    if others:
        lines = [f"uid {r['uid']} ck {short(r['coldkey'])}: {r['value'][:90] or '(sealed)'}" for r in others]
        emit("P2", f"{len(others)} new submission(s) from other miners", "\n".join(lines[:30]),
             {"submissions": others[:80]}, f"chain:commit:other:{blk}")
    return out


def poll(sdir: Path, cfg: dict) -> list[dict]:
    """One snapshot → diff → events. The stored snapshot advances only after the events are durably queued:
    a crash in between replays the diff next time (dedupe keys absorb repeats) instead of losing a P0."""
    cur = fetch(cfg.get("network", "finney"), int(cfg["netuid"]))
    path = snapshot_path(sdir)
    prev = core.read_json(path, None)
    out = diff(sdir, prev, cur, cfg) if prev is not None and prev.get("netuid") == cur["netuid"] else []
    core.write_json(path, cur)
    _trend(sdir, cur, cfg)
    return out


def _trend(sdir: Path, snap: dict, cfg: dict) -> None:
    """Compact time series (≈ every 10 min) for burn-timing and rank-history analysis. Self-trimming."""
    path = sdir / "intel" / "chain_trend.jsonl"
    rows = core.read_jsonl(path)
    if rows and (core.age_minutes(rows[-1]["ts"]) or 99) < 10:
        return
    ranked = miners_ranked(snap, cfg)
    rank_of = {n["hotkey"]: i + 1 for i, n in enumerate(ranked)}
    rows.append({
        "ts": snap["ts"], "block": snap["block"], "burn": snap["burn_tao"],
        "top": [{"uid": n["uid"], "inc": round(n["incentive"], 6)} for n in ranked[:5]],
        "ours": [{"uid": n["uid"], "inc": round(n["incentive"], 6), "rank": rank_of.get(n["hotkey"])}
                 for n in snap["neurons"] if is_ours(n, cfg)],
    })
    core.write_jsonl(path, rows[-TREND_MAX_LINES:])


def hotkeys_report(sdir: Path, cfg: dict) -> str:
    snap = core.read_json(snapshot_path(sdir), None)
    if not snap:
        return "no chain snapshot yet — run: tools/btsf watch once -s " + sdir.name
    ranked = miners_ranked(snap, cfg)
    rank_of = {n["hotkey"]: i + 1 for i, n in enumerate(ranked)}
    order, info = prune_line(snap)
    prune_pos = {n["hotkey"]: i + 1 for i, n in enumerate(order)}
    lines = [f"{sdir.name} · netuid {snap['netuid']} ({snap['name']}) · block {snap['block']} · snapshot {core.human_age(snap['ts'])}",
             f"burn τ{snap['burn_tao']:.4f} · registration {'open' if snap['registration_allowed'] else 'CLOSED'} · "
             f"uids {len(snap['neurons'])}/{snap['max_uids']} · immunity {snap['immunity_period']} blocks "
             f"({blocks_to_human(snap['immunity_period'])})"]
    if not info["full"]:
        lines.append("prune line: none — the subnet has spare UIDs, new registrations append")
    else:
        lines.append(f"prune line: non-immune {info['free']} (floor {info['floor']}) · immune {info['immune']} · "
                     f"owner-protected {info['immortal']}"
                     + (" · ⚠ at the floor: IMMUNE uids are being pruned" if order and order[0]["immune_pruned"] else "")
                     + ("" if info["reliable"] else " · ⚠ prune parameters unreadable, order approximate"))
    ours = [n for n in snap["neurons"] if is_ours(n, cfg)]
    if not (cfg.get("ours", {}).get("coldkeys") or cfg.get("ours", {}).get("hotkeys")):
        lines.append("OURS: not configured — add public ss58 addresses under [ours] in subnet.toml")
    elif not ours:
        lines.append("OURS: none registered on this subnet")
    else:
        lines.append(f"OURS ({len(ours)}):  uid  hotkey        rank  incentive  emission   immune-left  prune-pos  commitment")
        for n in sorted(ours, key=lambda n: rank_of.get(n["hotkey"], 9999)):
            left = immune_left(n, snap)
            lines.append(f"  {n['uid']:>4}  {short(n['hotkey']):<12}  {rank_of.get(n['hotkey'], '-'):>4}  {n['incentive']:.6f}  "
                         f"{n['emission']:.6f}  {(blocks_to_human(left) if left else 'none'):>11}  "
                         f"{str(prune_pos.get(n['hotkey'], '-')):>9}  {(n['commit'] or {}).get('value', '')[:50]}")
    lines.append("TOP MINERS:")
    for i, n in enumerate(ranked[:8]):
        lines.append(f"  #{i + 1} uid {n['uid']:>3} inc {n['incentive']:.6f} ck {short(n['coldkey'])}"
                     + (" (OURS)" if is_ours(n, cfg) else "") + (f"  {n['commit']['value'][:50]}" if n["commit"] else ""))
    cks = Counter(n["coldkey"] for n in snap["neurons"] if not n["vpermit"])
    lines.append("LARGEST COLDKEY CLUSTERS (hotkeys per coldkey): "
                 + ", ".join(f"{short(ck)}×{c}" for ck, c in cks.most_common(6)))
    return "\n".join(lines)
