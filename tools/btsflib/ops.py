"""Workspace operations: scaffold a subnet, the experiment ledger, tidy report, status digest."""
from __future__ import annotations

import hashlib
import math
import os
import re
import shutil
import time
from pathlib import Path

from . import core, events

LAYOUT_FILES = {"SUBNET.md", "STATE.md", "PLAN.md", "subnet.toml"}
LAYOUT_DIRS = {"events", "intel", "research", "reviews", "runs", "history", "work", "upstream", "scratch"}
ROOT_KNOWN = {".claude", ".git", ".gitignore", ".venv", ".btsf", "CLAUDE.md", "README.md",
              "config", "docs", "fleet", "ops", "subnets", "templates", "tools"}
VERDICTS = ("win", "loss", "neutral", "invalid", "pending")
TIERS = ("smoke", "full", "parity", "chain")


# ================================================================ scaffold
def new_subnet(netuid: int, slug: str, repos: list[str], network: str = "finney", clone: bool = True) -> Path:
    slug = re.sub(r"[^a-z0-9-]+", "-", slug.lower()).strip("-")
    if not slug:
        raise core.BtsfError("slug must contain letters or digits")
    name = f"sn{netuid}-{slug}"
    sdir = core.SUBNETS / name
    if sdir.exists():
        raise core.BtsfError(f"{core.rel(sdir)} already exists")
    if any(d.name.split("-", 1)[0] == f"sn{netuid}" for d in core.subnet_dirs()):
        raise core.BtsfError(f"netuid {netuid} already has a workspace")
    tpl = core.ROOT / "templates" / "subnet"
    shutil.copytree(tpl, sdir)
    ups = []
    for url in repos:
        url = url.rstrip("/").removesuffix(".git")
        up_name = re.sub(r"[^A-Za-z0-9._-]+", "-", url.rsplit("/", 1)[-1])
        ups.append(f'[[upstream]]\nname = "{up_name}"\nurl = "{url}"\n'
                   "watch_prs = true\n"
                   '# track = "main"   # the ref validators actually run (branch or tag); default: the default branch.\n'
                   "#                  # upstream/<name>/ is kept checked out at it; parity and the gate are tied to it.\n"
                   "# TUNE THIS during onboarding: globs for files that define scoring, eligibility, deadlines.\n"
                   "# A change to any of them on the default branch is a P0 event.\n"
                   'critical_paths = ["*validator*", "*scor*", "*reward*", "*weights*", "*constants*", "*protocol*", '
                   '"*synapse*", "requirements*.txt", "pyproject.toml", "min_compute.yml"]\n')
    subs = {"{{NAME}}": name, "{{NETUID}}": str(netuid), "{{SLUG}}": slug, "{{NETWORK}}": network,
            "{{DATE}}": core.iso(), "{{UPSTREAMS}}": "\n".join(ups) or "# [[upstream]] — add with name/url/critical_paths\n"}
    for p in sdir.rglob("*"):
        if p.is_file() and p.suffix in (".md", ".toml"):
            text = p.read_text()
            for k, v in subs.items():
                text = text.replace(k, v)
            p.write_text(text)
    for d in LAYOUT_DIRS:
        (sdir / d).mkdir(exist_ok=True)
    if clone:
        from . import watch
        for up in core.load_cfg(sdir).get("upstream", []):
            try:
                watch.ensure_clone(sdir, up)
            except core.BtsfError as e:
                print(f"warning: {e}")
    return sdir


# ================================================================ experiment ledger
def ledger_path(sdir: Path) -> Path:
    return sdir / "runs" / "ledger.jsonl"


def _kv(pairs: list[str]) -> dict:
    out = {}
    for p in pairs or []:
        if "=" not in p:
            raise core.BtsfError(f"expected key=value, got '{p}'")
        k, v = p.split("=", 1)
        try:
            out[k] = float(v)
        except ValueError:
            out[k] = v
    return out


def _scores(metrics: dict) -> dict:
    """The usable numbers in a metrics dict: finite floats only (NaN and inf are not scores)."""
    return {k: v for k, v in (metrics or {}).items() if isinstance(v, float) and math.isfinite(v)}


def staged_path(sdir: Path, run: dict) -> Path:
    return sdir / "runs" / run["id"] / "submit" / Path(run["artifact"]).name


def symlinks_in(path: Path) -> list[str]:
    """Symlinks at or below `path` (not followed). A parity artifact may not contain any: a link is a pointer
    to bytes that can change after they were hashed — e.g. to a checkpoint a training job keeps overwriting."""
    if path.is_symlink():
        return [str(path)]
    out = []
    if path.is_dir():
        for root, dirs, files in os.walk(path, followlinks=False):
            out += [os.path.join(root, n) for n in dirs + files if os.path.islink(os.path.join(root, n))]
    return out


def deciding_metric(cfg: dict) -> str:
    return str(cfg.get("deciding_metric") or "").strip()


def _unstage(sdir: Path, run_id: str) -> None:
    base = sdir / "runs" / run_id
    for d in ([base / "submit"] + sorted(base.glob(".submit.tmp-*")) if base.is_dir() else []):
        core.sh(["chmod", "-R", "u+w", str(d)])
        shutil.rmtree(d, ignore_errors=True)


def _unstage_tmp(sdir: Path, run_id: str) -> None:
    for d in sorted((sdir / "runs" / run_id).glob(".submit.tmp-*")):
        core.sh(["chmod", "-R", "u+w", str(d)])
        shutil.rmtree(d, ignore_errors=True)


def _stage(sdir: Path, run: dict) -> tuple[Path | None, str | None]:
    """Copy the artifact into a private temp dir under runs/<id>/, make the copied files read-only and hash the
    copy. The caller publishes it to runs/<id>/submit/ with one rename, and only on PASS — so the submit path
    either holds exactly what was judged or does not exist."""
    src = _artifact_path(sdir, run["artifact"])
    if not src.exists():
        return None, None
    tmp = sdir / "runs" / run["id"] / f".submit.tmp-{os.getpid()}"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    dst = tmp / src.name
    rc, _, err = core.sh(["cp", "-a", "--reflink=auto", str(src), str(dst)], timeout=3600)
    if rc != 0:
        raise core.BtsfError(f"could not stage the artifact: {err.strip()[:160]}")
    if symlinks_in(dst):
        return dst, None  # a link appeared while copying: treat as changed
    # Files become read-only (no accidental in-place overwrite); directories stay writable so tidy can remove them.
    core.sh(["find", str(tmp), "-type", "f", "-exec", "chmod", "a-w", "{}", "+"])
    return dst, artifact_hash(dst)


def artifact_hash(path: Path) -> str | None:
    """sha256 of a file, or of a directory's (relative path, content) pairs. None when the path is missing."""
    if not path.exists():
        return None
    h = hashlib.sha256()
    files = [path] if path.is_file() else sorted(q for q in path.rglob("*") if q.is_file())
    for f in files:
        if path.is_dir():
            h.update(str(f.relative_to(path)).encode() + b"\0")
        with open(f, "rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                h.update(block)
    return h.hexdigest()


def _artifact_path(sdir: Path, artifact: str) -> Path:
    p = Path(artifact)
    if p.is_absolute():
        return p
    return (core.ROOT / p) if (core.ROOT / p).exists() else (sdir / p)


def run_add(sdir: Path, hyp: str, change: str, metrics: list[str], baseline: list[str], tier: str, verdict: str,
            chunk: str = "", artifact: str = "", note: str = "", n: int | None = None,
            validator: dict | None = None, artifact_sha256: str | None = None) -> dict:
    """Append one experiment.

    Ordinary runs record the tracked validator head and the artifact hash as they are *now* — good enough for
    bookkeeping. A `parity` run is evidence for the submission gate, so its provenance must come from the
    evaluation itself and cannot be inferred afterwards (the validator or the artifact may have moved while
    scoring ran): the caller states the pinned validator revision of every upstream (`validator`) and the
    artifact digest taken *before* scoring (`artifact_sha256`), and the artifact must still match it.
    """
    from . import watch
    path = ledger_path(sdir)
    cfg = core.load_cfg(sdir)
    sha = artifact_hash(_artifact_path(sdir, artifact)) if artifact else None
    if tier == "parity":
        names = [u["name"] for u in cfg.get("upstream", [])]
        missing = [x for x in names if not (validator or {}).get(x)]
        if missing or not names:
            raise core.BtsfError("a parity run must name the pinned validator revision it was scored against for "
                                 f"every upstream ({', '.join(names) or 'none configured'}): --pin <path printed by "
                                 "`tools/btsf upstream pin`> or --validator repo=<full sha>")
        if any(len(str(v)) != 40 for v in validator.values()):
            raise core.BtsfError("--validator needs the full 40-character commit sha")
        if not artifact or not artifact_sha256:
            raise core.BtsfError("a parity run needs --artifact <exact file/dir to submit> and --artifact-sha256 "
                                 "<digest taken BEFORE scoring with `tools/btsf hash <path>`>")
        if sha != artifact_sha256:
            raise core.BtsfError(f"artifact changed during evaluation: digest before scoring {artifact_sha256[:16]}…, "
                                 f"now {str(sha)[:16]}… — the score does not describe this artifact; re-run parity")
        dm = deciding_metric(cfg)
        if not dm:
            raise core.BtsfError("subnet.toml has no `deciding_metric` — set it to the name of the metric that decides "
                                 "emissions on this subnet (onboarding does this); parity runs must report it")
        if not n or n <= 0 or dm not in _scores(_kv(metrics)):
            raise core.BtsfError(f"a parity run needs --metric {dm}=<finite number> (the subnet's deciding metric) "
                                 "and a positive --n")
        if gate_owned(_artifact_path(sdir, artifact)):
            raise core.BtsfError("the artifact is inside a gate staging directory (runs/<id>/submit); the gate clears "
                                 "that path — keep the artifact elsewhere (e.g. work/ or runs/<id>/artifact/)")
        links = symlinks_in(_artifact_path(sdir, artifact))
        if links:
            raise core.BtsfError(f"the artifact contains symlinks ({links[0]}{' …' if len(links) > 1 else ''}) — a link "
                                 "can point at bytes that change later. Materialise it first (cp -rL <src> <dst>), "
                                 "then hash and score the copy")
    upstream = validator if validator is not None else watch.heads(sdir, cfg)
    with core.locked(path):
        rows = core.read_jsonl(path)
        rec = {"id": f"R{len(rows) + 1:04d}", "ts": core.iso(), "hyp": hyp, "change": change, "metrics": _kv(metrics),
               "baseline": _kv(baseline), "tier": tier, "verdict": verdict, "chunk": chunk, "artifact": artifact,
               "artifact_sha256": sha, "upstream": upstream, "note": note, "n": n}
        core.append_jsonl(path, rec)
    return rec


def gate_owned(path: Path) -> bool:
    """True for paths inside a gate staging directory (runs/<id>/submit or runs/<id>/.submit.tmp-*). The gate
    deletes and recreates these, so nothing an agent wants scored or kept may live there."""
    parts = path.resolve().parts
    return any(parts[i] == "runs" and (parts[i + 2] == "submit" or parts[i + 2].startswith(".submit.tmp-"))
               for i in range(len(parts) - 2))


def gate(sdir: Path, run_id: str, fetch: bool = True) -> tuple[bool, list[str]]:
    """Deterministic pre-submission check. PASS only when the named run is a scored `parity` run, its artifact
    is byte-identical to what was tested, and — after a fresh fetch — the validator has not moved from the
    revision parity was scored against. Run it immediately before submitting; a PASS is evidence for the
    reviewers and the human, not a replacement for them. (`fetch=False` exists for tests only.)

    Order matters and is deliberate:
      1. take the per-run lock and delete any earlier staged copy — before anything that can fail, so no
         failure of any kind (bad config, crash, FAIL) leaves an old `submit/` behind;
      2. cheap checks on the ledger entry, and a first fetch + validator comparison to fail fast;
      3. stage and hash the artifact (the only slow step);
      4. fetch and compare the validator AGAIN, then publish with one rename — so the revision named in
         `GATE PASS` was the live one an instant before the submit path appeared.
    """
    from . import watch
    if not re.fullmatch(r"R\d+", run_id):
        return False, [f"FAIL  '{run_id}' is not a run id (R0001 …)"]
    with core.locked(sdir / "runs" / run_id / "gate"):
        _unstage(sdir, run_id)
        try:
            ok, lines = _gate(sdir, run_id, fetch, watch)
        except BaseException:
            _unstage(sdir, run_id)
            raise
        if not ok:
            _unstage(sdir, run_id)
        return ok, lines


def _gate(sdir: Path, run_id: str, fetch: bool, watch) -> tuple[bool, list[str]]:
    cfg = core.load_cfg(sdir)
    rows = {r["id"]: r for r in core.read_jsonl(ledger_path(sdir))}
    lines, ok = [], True

    def check(cond: bool, good: str, bad: str):
        nonlocal ok
        ok = ok and cond
        lines.append(("PASS  " if cond else "FAIL  ") + (good if cond else bad))

    def validator_current(label: str) -> dict:
        if fetch:  # a failed fetch fails the gate (closed): "current" must be verified, not assumed
            for up in cfg.get("upstream", []):
                err = None
                try:
                    watch.run_sensor(sdir, f"upstream:{up['name']}", lambda up=up: watch.poll_upstream(sdir, up))
                    err = core.read_json(events.health_path(sdir), {}).get(f"upstream:{up['name']}", {}).get("err")
                except core.BtsfError as e:
                    err = str(e)
                check(not err, f"{up['name']}: fetched ({label})",
                      f"{up['name']}: could not fetch upstream ({err}) — validator revision unverified")
        cur = watch.heads(sdir, cfg)
        if not cur:
            check(False, "", "no [[upstream]] configured — cannot tie parity to a validator revision")
        for name, sha in cur.items():
            check(sha is not None and rec.get(name) == sha,
                  f"{name}: parity ran against the current validator {str(sha)[:12]} ({label})",
                  f"{name}: parity was scored against {str(rec.get(name))[:12]} but validators now run {str(sha)[:12]} "
                  f"— pin again and re-run parity")
        return cur

    r = rows.get(run_id)
    if not r:
        return False, [f"FAIL  run {run_id} is not in the ledger"]
    rec = r.get("upstream") or {}
    check(r["tier"] == "parity", f"{run_id} is a parity run",
          f"{run_id} is tier '{r['tier']}' — the gate needs a parity run (scored with the validator's own code)")
    check(r["verdict"] in ("win", "neutral"), f"verdict {r['verdict']}", f"verdict is '{r['verdict']}'")
    n = r.get("n")
    check(isinstance(n, int) and n > 0, f"sample size n={n}", f"sample size must be a positive integer (got {n!r})")
    dm = deciding_metric(cfg)
    scored = _scores(r.get("metrics"))
    check(bool(dm) and dm in scored, f"deciding metric {dm}={scored.get(dm, float('nan')):.6g}",
          (f"the deciding metric '{dm}' is missing or not a finite number in this run" if dm
           else "subnet.toml has no `deciding_metric` — the gate cannot tell which number decides"))
    src = _artifact_path(sdir, r["artifact"]) if r.get("artifact") else None
    if src is None:
        check(False, "", "no artifact recorded — log the parity run with --artifact <the exact file or dir to submit>")
    elif gate_owned(src):
        check(False, "", "the artifact lives inside a gate staging directory (runs/<id>/submit) — the gate owns and "
                         "clears that path; keep the artifact elsewhere and re-run parity")
    elif symlinks_in(src):
        check(False, "", "the artifact contains symlinks — materialise it (cp -rL), then re-run parity on the copy")

    cur = validator_current("before staging")
    staged = None
    if not ok:
        lines.append("SKIP  artifact not staged — fix the failures above first")
    else:
        tmp_copy, now = _stage(sdir, r)
        check(now is not None and now == r.get("artifact_sha256"),
              f"artifact identical to the one scored: sha256 {str(now)[:16]}… (staged read-only)",
              f"artifact {'is missing' if tmp_copy is None else 'CHANGED since the parity run'} — re-run parity on what you will submit")
        if ok:
            cur = validator_current("after staging")  # staging may have taken long: confirm again, then publish at once
        if ok:
            staged = staged_path(sdir, r)
            os.rename(tmp_copy.parent, staged.parent)  # atomic publish: the path appears only for a verified copy
        _unstage_tmp(sdir, r["id"])
    lines.append(("GATE PASS" if ok else "GATE FAIL") + f" — {run_id}"
                 + (f" · artifact sha256 {r.get('artifact_sha256')}" if ok else "")
                 + (" · validator " + ", ".join(f"{k}@{str(v)[:12]}" for k, v in cur.items()) if ok else ""))
    if ok:
        lines.append(f"SUBMIT FROM: {core.rel(staged)}   (the staged copy — not the working artifact; "
                     "after uploading, compare the remote digest where the platform shows one)")
    return ok, lines


def run_table(rows: list[dict]) -> str:
    if not rows:
        return "(ledger empty)"
    lines = ["id     when         tier    verdict  metrics (vs baseline)                    hypothesis"]
    for r in rows:
        ms = []
        for k, v in r["metrics"].items():
            b = r["baseline"].get(k)
            delta = f" ({v - b:+.4g})" if isinstance(v, float) and isinstance(b, float) else ""
            ms.append(f"{k}={v:.5g}{delta}" if isinstance(v, float) else f"{k}={v}")
        lines.append(f"{r['id']}  {r['ts'][5:16]}  {r['tier']:<6}  {r['verdict']:<7}  {', '.join(ms)[:40]:<40}  {r['hyp'][:70]}")
    return "\n".join(lines)


# ================================================================ tidy
def _age_days(p: Path) -> float:
    return (time.time() - p.stat().st_mtime) / 86400


def _newest_mtime(p: Path) -> float:
    if p.is_file():
        return p.stat().st_mtime
    return max((q.stat().st_mtime for q in p.rglob("*") if q.is_file()), default=p.stat().st_mtime)


def recoverable(path: Path) -> bool:
    """True when deleting `path` loses nothing: it is tracked by git and identical to the committed version."""
    rel = core.rel(path)
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")  # a report must not write: no opportunistic index refresh
    if core.sh(["git", "-C", str(core.ROOT), "ls-files", "--error-unmatch", rel], env=env)[0] != 0:
        return False
    return core.sh(["git", "-C", str(core.ROOT), "status", "--porcelain", "--", rel], env=env)[1].strip() == ""


def tidy(sdir: Path | None, apply: bool = False) -> tuple[str, int]:
    """Report clutter. --apply removes only what is always safe: expired scratch, __pycache__, empty run dirs.

    Everything else is a judgement call (digest first, then delete) and is left to the analyzer via /tidy.
    """
    pol = core.policy()
    ttl_h, stale_d, big_mb = pol["tidy"]["scratch_ttl_hours"], pol["tidy"]["stale_days"], pol["tidy"]["large_file_mb"]
    out: list[str] = []
    issues = 0

    def section(title: str, rows: list[str]):
        nonlocal issues
        if rows:
            issues += len(rows)
            out.append(f"## {title} ({len(rows)})")
            out.extend(f"  {r}" for r in rows[:40])
            if len(rows) > 40:
                out.append(f"  … {len(rows) - 40} more")

    stray_root = [p.name for p in core.ROOT.iterdir() if p.name not in ROOT_KNOWN]
    section("stray entries in workspace root — move into a subnet dir or delete", stray_root)

    removed = []
    for cache in list(core.ROOT.rglob("__pycache__")):
        # Never inside run artifacts: a staged submission is hashed as a tree, and removing a cache directory
        # from it after GATE PASS would change what gets submitted. Runs are evidence — left exactly as they are.
        if {".venv", "upstream", ".git", "runs"} & set(cache.parts) or gate_owned(cache):
            continue
        if apply:
            shutil.rmtree(cache, ignore_errors=True)
            removed.append(core.rel(cache))

    for sd in ([sdir] if sdir else core.subnet_dirs()):
        out.append(f"# {sd.name}")
        stray = [p.name + ("/" if p.is_dir() else "") for p in sd.iterdir()
                 if p.name not in LAYOUT_FILES | LAYOUT_DIRS and not p.name.startswith(".")]
        section("stray entries (outside the standard layout)", stray)

        expired = [p for p in (sd / "scratch").glob("*") if (time.time() - _newest_mtime(p)) / 3600 >= ttl_h]
        if apply:
            for p in expired:
                shutil.rmtree(p, ignore_errors=True) if p.is_dir() else p.unlink(missing_ok=True)
                removed.append(core.rel(p))
        else:
            section(f"scratch older than {ttl_h}h — deleted by --apply", [core.rel(p) for p in expired])

        refs = "".join((sd / f).read_text() for f in ("STATE.md", "PLAN.md") if (sd / f).exists())
        idx = sd / "research" / "INDEX.md"
        refs += idx.read_text() if idx.exists() else ""
        cands = []
        for folder in ("reviews", "research"):
            for p in sorted((sd / folder).glob("*.md")):
                if p.name == "INDEX.md":
                    continue
                if _age_days(p) >= stale_d and p.name not in refs and p.stem not in refs:
                    safe = "in git" if recoverable(p) else "NOT COMMITTED — deleting is permanent; commit first"
                    cands.append(f"{core.rel(p)}  ({_age_days(p):.0f}d, unreferenced, {safe})")
        section(f"digest-then-delete candidates (> {stale_d}d, not referenced by STATE/PLAN/INDEX)", cands)

        verdict = {r["id"]: r["verdict"] for r in core.read_jsonl(ledger_path(sd))}
        run_c = []
        for p in sorted((sd / "runs").iterdir()) if (sd / "runs").is_dir() else []:
            if not p.is_dir():
                continue
            if not any(p.iterdir()):
                if apply:
                    p.rmdir()
                    removed.append(core.rel(p))
                else:
                    run_c.append(f"{core.rel(p)}  (empty)")
            elif (time.time() - _newest_mtime(p)) / 86400 >= stale_d and verdict.get(p.name) != "win":
                run_c.append(f"{core.rel(p)}  ({verdict.get(p.name, 'no ledger entry')}, {_age_days(p):.0f}d)")
        section("stale run artifact dirs that are not winners — gitignored, so deleting them is PERMANENT", run_c)

        from . import watch
        try:
            cur_heads = {(h or "")[:12] for h in watch.heads(sd, core.load_cfg(sd)).values()}
        except core.BtsfError:
            cur_heads = set()
        old_pins = [p for p in watch.pins(sd)
                    if p.name.rsplit("@", 1)[-1] not in cur_heads and _age_days(p) >= stale_d
                    and not any(p.name.rsplit("@", 1)[-1] in str((r.get("upstream") or {}).values())
                                for r in core.read_jsonl(ledger_path(sd))[-50:])]
        # A parity run reaches the ledger only when it has finished, so "no logged run refers to this pin" does
        # not mean nobody is scoring against it right now. While any job is open on this subnet — or the job
        # registry cannot be read — pins are reported, never removed.
        from . import health as keeper
        busy = [j["id"] for j in keeper.load_jobs() if j["status"] == "open" and j.get("subnet") in (sd.name, "")]
        why_kept = ("the job registry is unreadable" if keeper.registry_problems()
                    else f"open job(s) {', '.join(busy)} may be scoring against one" if busy else "")
        if apply and not why_kept:
            with core.locked(keeper.JOBS):  # no job can be registered between this look and the removal
                if not any(j["status"] == "open" and j.get("subnet") in (sd.name, "") for j in keeper.load_jobs()):
                    for p in old_pins:
                        watch.unpin(sd, p)
                        removed.append(core.rel(p))
        elif why_kept:
            section(f"validator pins no logged run refers to — KEPT by --apply: {why_kept}", [core.rel(p) for p in old_pins])
        else:
            section("validator pins no recent run refers to — removed by --apply", [core.rel(p) for p in old_pins])

        caps = []
        for fname, cap in (("STATE.md", pol["caps"]["state_lines"]), ("PLAN.md", pol["caps"]["plan_lines"])):
            f = sd / fname
            if f.exists():
                n = len(f.read_text().splitlines())
                if n > cap:
                    caps.append(f"{core.rel(f)}: {n} lines > cap {cap} — compress (move detail to history/)")
        n_arch = len(core.read_jsonl(events.archive(sd)))
        if n_arch > pol["caps"]["archive_events"]:
            caps.append(f"events/archive.jsonl: {n_arch} events > cap {pol['caps']['archive_events']} — digest into "
                        f"history/, then: tools/btsf event trim -s {sd.name}")
        n_in = len(core.read_jsonl(events.inbox(sd)))
        if n_in > 30:
            caps.append(f"events/inbox.jsonl: {n_in} unhandled events — triage and ack")
        section("size caps exceeded", caps)

        big = []
        for p in sd.rglob("*"):
            parts = p.relative_to(sd).parts
            if parts[0] in ("upstream", "scratch", "intel") or (parts[0] == "runs" and len(parts) > 2):
                continue
            if p.is_file() and p.stat().st_size > big_mb * 1e6:
                big.append(f"{core.rel(p)}  ({p.stat().st_size / 1e6:.0f} MB) — move under runs/<id>/ or scratch/")
        section(f"large files (> {big_mb} MB) in tracked areas", big)

    from . import fleet
    try:
        section("fleet reservations never activated — release them and check the provider for orphans",
                [f"{m['id']} ({m.get('provider', '?')}, ${float(m['usd_per_hour']):.2f}/h, reserved "
                 f"{core.human_age(m.get('reserved_at'))})" for m in fleet.stale_reservations()])
    except core.BtsfError as e:  # an unreadable ledger must not cost the report of what was just removed
        section("fleet ledger unreadable — reservations could not be checked", [str(e)])
    if apply:
        out.append(f"removed {len(removed)} always-safe item(s)" + (": " + ", ".join(removed[:12]) if removed else ""))
    if issues == 0 and not removed:
        out.append("clean — nothing to tidy")
    return "\n".join(out), issues


# ================================================================ status digest
def state_header(sdir: Path) -> dict:
    """Parse the `key: value` header at the top of STATE.md (see templates/subnet/STATE.md)."""
    hdr = {}
    f = sdir / "STATE.md"
    if not f.exists():
        return hdr
    for line in f.read_text().splitlines()[1:12]:
        if not line.strip():
            break  # the header block ends at the first blank line; anything below is prose
        m = re.match(r"^([a-z_]+):\s*(.*)$", line)
        if m:
            hdr[m.group(1)] = m.group(2).strip()
    return hdr


def status(brief: bool = False) -> str:
    from . import chain, fleet, setup, watch
    pol = core.policy()
    lines = []
    if setup.missing():
        lines.append(f"setup: ⚠ NOT DONE on this machine ({', '.join(setup.missing())} missing) — run: tools/btsf setup")
    alive, hb = watch.watcher_alive()
    hb_age = core.age_minutes(hb)
    if alive and (hb_age is None or hb_age < 10):
        lines.append(f"watcher: RUNNING (heartbeat {core.human_age(hb)})")
    elif alive:
        lines.append(f"watcher: ⚠ process alive but heartbeat {core.human_age(hb)} — a sensor may be hanging")
    else:
        lines.append("watcher: ⚠ NOT RUNNING — sensors are blind. Start: tools/btsf watch start")
    dirs = core.subnet_dirs()
    if not dirs:
        lines.append("subnets: none yet — say \"start working on subnet <netuid>\" (or: /start <netuid>)")
    for sd in dirs:
        hdr = state_header(sd)
        evs = events.pending(sd)
        cnt = {s: sum(1 for e in evs if e["sev"] == s) for s in events.SEVS}
        lines.append(f"{sd.name}: phase={hdr.get('phase', '?')} crown={hdr.get('crown', '?')} "
                     f"events P0={cnt['P0']} P1={cnt['P1']} P2={cnt['P2']} · state updated {core.human_age(hdr.get('updated'))}")
        if hdr.get("next"):
            lines.append(f"  next: {hdr['next'][:150]}")
        for e in [e for e in evs if e["sev"] == "P0"][:5]:
            lines.append(f"  ‼ {e['id']} {e['source']}: {e['title'][:120]} ({core.human_age(e['ts'])})")
        health = core.read_json(events.health_path(sd), {})
        try:
            cfg = core.load_cfg(sd)
        except core.BtsfError as e:
            lines.append(f"  ⚠ {e}")
            continue
        from . import health as keeper
        bad = []
        for name, interval, _ in watch.sensors_for(sd, cfg):
            h = health.get(name, {})
            age = core.age_minutes(h.get("ok_ts"))
            if h.get("err"):
                bad.append(f"{name} FAILING ×{h.get('fails', 1)}: {h['err'][:70]}")
            elif age is None:
                bad.append(f"{name} never ran")
            elif age > keeper.sensor_limits(interval, pol)[0]:  # against the sensor's own cadence
                bad.append(f"{name} stale ({core.human_age(h.get('ok_ts'))})")
        if bad:
            lines.append("  ⚠ sensors: " + "; ".join(bad))
        elif not brief:
            lines.append("  sensors: all healthy")
        if not cfg.get("upstream"):
            lines.append("  ⚠ no [[upstream]] repos configured in subnet.toml")
        if not (cfg.get("ours", {}).get("coldkeys") or cfg.get("ours", {}).get("hotkeys")):
            lines.append("  ⚠ [ours] is empty in subnet.toml — the chain sensor cannot protect our hotkeys or detect our crown")
        if not brief:
            snap = core.read_json(chain.snapshot_path(sd), None)
            if snap:
                ours = [n for n in snap["neurons"] if chain.is_ours(n, cfg)]
                ranked = chain.miners_ranked(snap, cfg)
                rank_of = {n["hotkey"]: i + 1 for i, n in enumerate(ranked)}
                best = min((rank_of.get(n["hotkey"], 9999) for n in ours), default=None)
                lines.append(f"  chain: burn τ{snap['burn_tao']:.4f} · our hotkeys {len(ours)} · best rank "
                             f"{best if best else '-'} of {len(ranked)} · snapshot {core.human_age(snap['ts'])}")
    try:
        lines.append(fleet.summary_line())
    except Exception as e:  # noqa: BLE001 — a damaged ledger must not blank the digest printed at session start
        lines.append(f"fleet: ⚠ fleet/machines.json is unreadable ({type(e).__name__}: {str(e)[:60]})")
    for prob in watch.wake_problems():
        lines.append(f"⚠ {prob} — the P0 wake-up is not reaching you; see .btsf/wake.log")
    from . import health
    lines += health.status_lines(brief)
    return "\n".join(lines)
