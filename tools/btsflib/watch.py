"""Sensors that cost zero LLM tokens: upstream git repos, custom command diffs, Discord feed, and the poll loop.

Design rule: sensors only *detect and classify by rule*. Judgement (what it means, what to do) belongs to agents.
"""
from __future__ import annotations

import difflib
import fnmatch
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from . import core, events

DEFAULT_CRITICAL = ["*validator*", "*scor*", "*reward*", "*weights*", "*constants*", "*protocol*", "*synapse*",
                    "requirements*.txt", "pyproject.toml", "min_compute.yml"]


# ================================================================ upstream git
def _git(repo: Path, *args: str, timeout: int = 180) -> tuple[int, str, str]:
    return core.sh(["git", "-C", str(repo), *args], timeout=timeout)


def path_matches(path: str, patterns: list[str]) -> bool:
    """Glob match where '*' crosses directories; patterns without '/' also match the basename."""
    base = path.rsplit("/", 1)[-1]
    for pat in patterns:
        p = pat.replace("**", "*")
        if fnmatch.fnmatch(path, p) or fnmatch.fnmatch("/" + path, p) or ("/" not in p and fnmatch.fnmatch(base, p)):
            return True
    return False


def clone_dir(sdir: Path, up: dict) -> Path:
    return sdir / "upstream" / up["name"]


def ensure_clone(sdir: Path, up: dict) -> Path:
    repo = clone_dir(sdir, up)
    if not (repo / ".git").exists():
        url = str(up.get("url", ""))
        # subnet.toml is edited by agents and seeded from text a stranger published on-chain: the URL is data.
        # Only a plain repository address is cloned — nothing git could read as an option or a command transport.
        if not re.fullmatch(r"(https://|ssh://|git@|/)[A-Za-z0-9@:/._~+-]+", url) or ".." in url.split("/"):
            raise core.BtsfError(f"refusing to clone {url[:120]!r}: not a plain https://, ssh or local repository address")
        repo.parent.mkdir(parents=True, exist_ok=True)
        rc, _, err = core.sh(["git", "clone", "--quiet", "--", url, str(repo)], timeout=900)
        if rc != 0:
            raise core.BtsfError(f"clone failed for {up['url']}: {err.strip()[:200]}")
    return repo


def _refs(repo: Path) -> dict[str, str]:
    rc, out, err = _git(repo, "for-each-ref", "--format=%(refname) %(objectname)", "refs/remotes/origin")
    if rc != 0:
        raise core.BtsfError(err.strip()[:200])
    refs = {}
    for line in out.splitlines():
        name, sha = line.rsplit(" ", 1)
        name = name.removeprefix("refs/remotes/origin/")
        if name != "HEAD":
            refs[name] = sha
    return refs


def _default_branch(repo: Path, up: dict) -> str:
    if up.get("default_branch"):
        return up["default_branch"]
    rc, out, _ = _git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    return out.strip().removeprefix("origin/") if rc == 0 and out.strip() else "main"


def tracked_ref(repo: Path, up: dict) -> str:
    """The ref validators are assumed to run: `track` in [[upstream]] (branch or tag), else the default branch."""
    return up.get("track") or _default_branch(repo, up)


def head_sha(sdir: Path, up: dict) -> str | None:
    """SHA of the tracked ref as of the last fetch (no network)."""
    repo = clone_dir(sdir, up)
    if not (repo / ".git").exists():
        return None
    ref = tracked_ref(repo, up)
    for cand in (f"refs/remotes/origin/{ref}", f"refs/tags/{ref}"):
        rc, out, _ = _git(repo, "rev-parse", "--verify", "--quiet", f"{cand}^{{commit}}")
        if rc == 0:
            return out.strip()
    return None


def heads(sdir: Path, cfg: dict) -> dict[str, str | None]:
    return {up["name"]: head_sha(sdir, up) for up in cfg.get("upstream", [])}


def sync_checkout(sdir: Path, up: dict) -> str | None:
    """Move the working tree of upstream/<repo> to the tracked ref. `git fetch` alone leaves the files at
    the commit of the original clone — agents would then read, and test parity against, an old validator."""
    repo = clone_dir(sdir, up)
    sha = head_sha(sdir, up)
    if not sha:
        return None
    cur = _git(repo, "rev-parse", "HEAD")[1].strip()
    if cur != sha:
        rc, _, err = _git(repo, "checkout", "--quiet", "--force", "--detach", sha)
        if rc != 0:
            raise core.BtsfError(f"cannot move {up['name']} checkout to {sha[:10]}: {err.strip()[:160]}")
    return sha


def pin(sdir: Path, up: dict, ref: str | None = None) -> tuple[Path, str]:
    """An immutable worktree of the validator code at one commit, for parity runs and reviews.
    The main checkout moves with upstream; a pin never does."""
    repo = clone_dir(sdir, up)
    if ref:
        rc, out, err = _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        if rc != 0:
            rc, out, err = _git(repo, "rev-parse", "--verify", "--quiet", f"origin/{ref}^{{commit}}")
        if rc != 0:
            raise core.BtsfError(f"unknown ref '{ref}' in {up['name']}")
        sha = out.strip()
    else:
        sha = head_sha(sdir, up)
        if not sha:
            raise core.BtsfError(f"{up['name']} has not been fetched yet — run: tools/btsf watch once --only upstream")
    path = sdir / "upstream" / ".pins" / f"{up['name']}@{sha[:12]}"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        rc, _, err = _git(repo, "worktree", "add", "--quiet", "--detach", str(path), sha)
        if rc != 0:
            raise core.BtsfError(f"worktree add failed: {err.strip()[:200]}")
    return path, sha


def pins(sdir: Path) -> list[Path]:
    d = sdir / "upstream" / ".pins"
    return sorted(p for p in d.iterdir() if p.is_dir()) if d.is_dir() else []


def unpin(sdir: Path, path: Path) -> None:
    name = path.name.rsplit("@", 1)[0]
    _git(sdir / "upstream" / name, "worktree", "remove", "--force", str(path))
    _git(sdir / "upstream" / name, "worktree", "prune")


def _exists(repo: Path, sha: str) -> bool:
    return _git(repo, "cat-file", "-e", f"{sha}^{{commit}}")[0] == 0


def _describe(repo: Path, base: str, head: str, three_dot: bool) -> tuple[int, list[str], list[str]]:
    rng = f"{base}..{head}"
    n = int((_git(repo, "rev-list", "--count", rng)[1] or "0").strip() or 0)
    subjects = _git(repo, "log", "--format=%h %s", "-n", "8", rng)[1].splitlines()
    diff_args = [f"{base}...{head}"] if three_dot else [base, head]
    files = [f for f in _git(repo, "diff", "--name-only", *diff_args)[1].splitlines() if f]
    return n, subjects, files


def poll_upstream(sdir: Path, up: dict) -> list[dict]:
    """Fetch one upstream repo and emit an event per meaningful ref change.

    Every branch and (optionally) every pull-request head is watched: work that lands on a dev
    branch or an open PR is tomorrow's main, and seeing it early is the cheapest speed advantage.
    """
    repo = ensure_clone(sdir, up)
    spec = ["+refs/heads/*:refs/remotes/origin/*"]
    if up.get("watch_prs", True) and "github.com" in up["url"]:
        spec.append("+refs/pull/*/head:refs/remotes/origin/pr/*")
    rc, _, err = _git(repo, "fetch", "--quiet", "--prune", "--tags", "--force", "origin", *spec, timeout=300)
    if rc != 0:
        raise core.BtsfError(f"fetch {up['name']}: {err.strip()[:200]}")

    synced = sync_checkout(sdir, up)
    state_path = sdir / "intel" / f"upstream.{up['name']}.json"
    prev = core.read_json(state_path, None)
    refs = _refs(repo)
    tags = sorted(_git(repo, "tag", "--list")[1].split())
    default = _default_branch(repo, up)
    new_state = {"refs": refs, "tags": tags, "default": default, "head": synced, "ts": core.iso()}
    if prev is None:
        core.write_json(state_path, new_state)
        return []  # first run records the baseline silently

    critical = up.get("critical_paths") or DEFAULT_CRITICAL
    branch_globs = up.get("watch_branches") or ["*"]
    out, minor = [], []

    def emit(sev: str, title: str, detail: str, data: dict, key: str):
        ev = events.emit(sdir, "upstream", sev, title, detail, data, key)
        if ev:
            out.append(ev)

    for ref, sha in sorted(refs.items()):
        old = prev["refs"].get(ref)
        if old == sha:
            continue
        is_pr = ref.startswith("pr/")
        is_default = ref == default
        if not (is_default or is_pr or any(fnmatch.fnmatch(ref, g) for g in branch_globs)):
            continue
        if old and _exists(repo, old):
            n, subjects, files = _describe(repo, old, sha, three_dot=False)
            base, kind = old, "updated"
        else:  # new ref, or history rewritten: describe it relative to the default branch
            if is_default or default not in refs:
                continue
            n, subjects, files = _describe(repo, refs[default], sha, three_dot=True)
            base, kind = refs[default], ("new" if not old else "rewritten")
            if n == 0:
                continue  # already merged / nothing ahead of default
        crit = [f for f in files if path_matches(f, critical)]
        label = f"PR #{ref[3:]}" if is_pr else f"branch {ref}"
        diff_cmd = (f"git -C {core.rel(repo)} diff {base[:10]}{'...' if kind != 'updated' else ' '}{sha[:10]}"
                    + (" -- " + " ".join(crit[:6]) if crit else ""))
        detail = "\n".join(
            [f"{n} commit(s), {len(files)} file(s) changed"]
            + (["CRITICAL paths: " + ", ".join(crit[:12]) + (" …" if len(crit) > 12 else "")] if crit else [])
            + ["commits:"] + [f"  {s}" for s in subjects] + [f"diff: {diff_cmd}"])
        data = {"repo": up["name"], "ref": ref, "old": old, "new": sha, "base": base, "commits": n,
                "files": len(files), "critical": crit[:40], "diff_cmd": diff_cmd, "premerge": not is_default}
        key = f"upstream:{up['name']}:{ref}:{sha}"
        if is_default:
            sev = "P0" if crit else "P1"
            emit(sev, f"{up['name']} {default} +{n}" + (f" — touches {len(crit)} critical file(s)" if crit else ""),
                 detail, data, key)
        elif crit:
            emit("P1", f"{up['name']} pre-merge signal: {label} {kind}, {len(crit)} critical file(s)", detail, data, key)
        else:
            minor.append((label, kind, n, subjects[:1], key))

    for tag in sorted(set(tags) - set(prev.get("tags", []))):
        emit("P1", f"{up['name']} new tag {tag}", f"inspect: git -C {core.rel(repo)} show --stat {tag}",
             {"repo": up["name"], "tag": tag}, f"upstream:{up['name']}:tag:{tag}")

    if minor:  # non-critical side-branch churn is one batched FYI, never a stream of interrupts
        lines = [f"{lab} {kind} +{n}: {(subj or ['?'])[0]}" for lab, kind, n, subj, _ in minor]
        emit("P2", f"{up['name']}: {len(minor)} non-critical branch/PR update(s)", "\n".join(lines[:40]),
             {"repo": up["name"], "refs": [m[0] for m in minor][:60]},
             "upstream:minor:" + hashlib.sha1("|".join(sorted(m[4] for m in minor)).encode()).hexdigest())
    # State is advanced only after events are queued: a crash in between re-detects (dedupe keys absorb repeats)
    # instead of silently losing an upstream change.
    core.write_json(state_path, new_state)
    return out


# ================================================================ custom command sensors
def sensor_grant_key(sdir: Path, s: dict) -> str:
    return f"{sdir.name}/{s['name']}@{hashlib.sha256(s['cmd'].encode()).hexdigest()[:12]}"


def poll_sensor(sdir: Path, s: dict) -> list[dict]:
    """Run a configured shell command and emit an event when its output changes (leaderboards, APIs, HF repos…).

    The command comes from subnet.toml and runs outside any permission prompt, so it is confined: it sees
    system directories and this workspace read-only (no home directory, no credentials file), and an environment built
    from an allow-list — base variables plus the names in the sensor's `env = [...]` that the operator has
    granted to this sensor and command in config/policy.toml [sensor_env].
    """
    want = list(s.get("env", [])) + (["PROXY"] if s.get("proxy") else [])
    if want:
        # subnet.toml is agent-editable, so asking is not getting: a human must grant these names to this
        # sensor *with this exact command* in config/policy.toml. Change the command and the grant is void.
        key = sensor_grant_key(sdir, s)
        granted = set(core.policy().get("sensor_env", {}).get(key, []))
        missing = [w for w in want if w not in granted]
        if missing:
            raise core.BtsfError(f"sensor {s['name']} asks for {', '.join(missing)} but has no grant. Only the human "
                                 f"can add to config/policy.toml:  [sensor_env]  \"{key}\" = {json.dumps(want)}")
    # A sensor that receives credentials runs without the workspace mounted: its grant is bound to the command
    # text, and that binding would be worthless if the command could call a workspace script an agent can edit.
    argv = (core.sandbox_prefix(Path("/tmp"), workspace=False) if want else core.sandbox_prefix(sdir)) + ["bash", "-c", s["cmd"]]
    rc, out, err = core.sh(argv, cwd=sdir, timeout=int(s.get("timeout", 60)),
                           env=core.child_env(s.get("env", []), proxies=bool(s.get("proxy", False))))
    if rc != 0:
        raise core.BtsfError(f"sensor {s['name']} exit {rc}: {(err or out).strip()[:200]}")
    path = sdir / "intel" / f"sensor.{s['name']}.txt"
    prev = path.read_text() if path.exists() else None
    if prev == out:
        return []
    if prev is None:
        core.atomic_write(path, out)
        return []
    diff = list(difflib.unified_diff(prev.splitlines(), out.splitlines(), "before", "after", lineterm="", n=1))[2:]
    shown = "\n".join(diff[:60]) + (f"\n… {len(diff) - 60} more diff lines" if len(diff) > 60 else "")
    ev = events.emit(sdir, "sensor", s.get("sev", "P1"), f"{s['name']} changed", shown,
                     {"sensor": s["name"], "snapshot": core.rel(path)},
                     f"sensor:{s['name']}:{hashlib.sha1(out.encode()).hexdigest()[:16]}")
    core.atomic_write(path, out)
    return [ev] if ev else []


# ================================================================ discord (adapter pending real API)
def poll_discord(sdir: Path, cfg: dict) -> list[dict]:
    """Generic JSON-feed adapter. PENDING: the real announcement API is not available yet.

    Expected feed: a JSON list of {id, channel, author, ts, content}. When the real API arrives,
    adapt `_parse_feed` only — severity rules, dedupe and the event pipeline already work.
    Until then, paste announcements with:  tools/btsf event add -s <subnet> --source discord --sev P0 "<text>"
    """
    url = os.environ.get("DISCORD_FEED_URL", "")
    dc = cfg.get("discord", {})
    if not url:
        return []
    req = urllib.request.Request(url)
    if os.environ.get("DISCORD_FEED_TOKEN"):
        req.add_header("Authorization", "Bearer " + os.environ["DISCORD_FEED_TOKEN"])
    with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310 — URL comes from config/credentials.toml
        msgs = _parse_feed(json.loads(r.read().decode("utf-8", "replace")))
    channels = set(dc.get("channels", []))
    p0 = set(dc.get("p0_channels", []))
    state_path = sdir / "intel" / "discord.json"
    state = core.read_json(state_path, None)
    seen = set(state["seen"]) if state else set()
    out = []
    for m in msgs:
        if channels and m["channel"] not in channels:
            continue
        if m["id"] in seen:
            continue
        seen.add(m["id"])
        if state is None:
            continue  # baseline
        sev = "P0" if (m["channel"] in p0 or not p0) else "P1"
        ev = events.emit(sdir, "discord", sev, f"#{m['channel']} {m['author']}: {m['content'][:90]}", m["content"],
                         {"channel": m["channel"], "author": m["author"], "msg_ts": m["ts"]}, f"discord:{m['id']}")
        if ev:
            out.append(ev)
    core.write_json(state_path, {"seen": sorted(seen)[-5000:], "ts": core.iso()})
    return out


def _parse_feed(payload) -> list[dict]:
    rows = payload.get("messages", []) if isinstance(payload, dict) else payload
    out = []
    for m in rows:
        out.append({"id": str(m.get("id")), "channel": str(m.get("channel", m.get("channel_name", "?"))),
                    "author": str(m.get("author", "?")), "ts": str(m.get("ts", m.get("timestamp", ""))),
                    "content": str(m.get("content", ""))})
    return out


# ================================================================ orchestration of sensors
def sensors_for(sdir: Path, cfg: dict) -> list[tuple[str, int, callable]]:
    """(name, interval_seconds, fn) for every sensor configured on a subnet."""
    w = core.policy()["watch"]
    out = []
    for up in cfg.get("upstream", []):
        out.append((f"upstream:{up['name']}", int(up.get("interval", w["upstream_interval"])),
                    lambda up=up: poll_upstream(sdir, up)))
    ch = cfg.get("chain", {})
    if ch.get("enabled", True) and cfg.get("netuid") is not None:
        from . import chain
        out.append(("chain", int(ch.get("interval", w["chain_interval"])), lambda: chain.poll(sdir, cfg)))
    for s in cfg.get("sensor", []):
        out.append((f"sensor:{s['name']}", int(s.get("interval", w["sensor_interval"])),
                    lambda s=s: poll_sensor(sdir, s)))
    if os.environ.get("DISCORD_FEED_URL"):
        out.append(("discord", int(cfg.get("discord", {}).get("interval", 60)), lambda: poll_discord(sdir, cfg)))
    return out


class _Timeout(Exception):
    pass


HARD_TIMEOUT = 420


def run_sensor(sdir: Path, name: str, fn, hard_timeout: int = HARD_TIMEOUT) -> list[dict]:
    """Run one sensor with a hard wall-clock limit; record health either way. Never raises."""
    def _alarm(*_):
        raise _Timeout()
    old = signal.signal(signal.SIGALRM, _alarm)
    signal.alarm(hard_timeout)
    try:
        # One poll of a given sensor at a time, across processes: `watch once` next to the daemon must not
        # interleave "read snapshot → diff → write snapshot".
        with core.locked(sdir / "intel" / f"poll.{name}"):
            evs = fn()
        events.mark(sdir, name)
        return evs
    except _Timeout:
        events.mark(sdir, name, f"hard timeout {hard_timeout}s")
    except Exception as e:  # noqa: BLE001 — a sensor failure must not kill the loop
        why = core.scrub(f"{type(e).__name__}: {e}")  # an exception text can carry a URL with a token in it
        events.mark(sdir, name, why)
        print(f"sensor-error {sdir.name} {name}: {why[:160]}", file=sys.stderr, flush=True)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)
    return []


def poll_once(only_subnet: Path | None = None, only: str | None = None, exact: bool = False) -> list[dict]:
    out = []
    for sdir in ([only_subnet] if only_subnet else core.subnet_dirs()):
        try:
            cfg = core.load_cfg(sdir)
        except core.BtsfError as e:
            print(f"sensor-error {sdir.name} config: {e}", file=sys.stderr)
            continue
        for name, _, fn in sensors_for(sdir, cfg):
            if only and name != only and (exact or not name.startswith(only)):
                continue
            out += run_sensor(sdir, name, fn)
    return out


def outcome_path(subnet: str, ev_id: str, attempt: int) -> Path:
    """Where the supervisor of one hook attempt records its result — derived from the event, never chosen by a caller."""
    return core.RUNTIME / "wake" / f"{subnet}.{ev_id}.{int(attempt)}.rc"


def _wake(ev: dict, attempt: int) -> subprocess.Popen:
    """Start the operator's P0 hook (push notification, headless Claude…) detached; the caller tracks its exit.

    The hook does not run bare: it runs under its own supervisor (btsflib.hookrun → `hook_run` below), which
    enforces the deadline and records the outcome whether or not the poller that started it is still there.
    The supervisor is told only WHICH event — it reads the command from config/policy.toml itself."""
    outcome = outcome_path(ev["subnet"], ev["id"], attempt)
    outcome.parent.mkdir(parents=True, exist_ok=True)
    outcome.unlink(missing_ok=True)
    env = dict(os.environ, BTSF_ROOT=str(core.ROOT), PYTHONPATH=str(Path(__file__).resolve().parents[1]),
               PYTHONDONTWRITEBYTECODE="1")
    with open(core.RUNTIME / "wake.log", "a") as log:
        return subprocess.Popen([sys.executable, "-m", "btsflib.hookrun", ev["subnet"], ev["id"], str(int(attempt)),
                                 str(WAKE_TIMEOUT)], cwd=core.ROOT, env=env, stdout=log, stderr=log, start_new_session=True)


def _group_members(pgid: int) -> int:
    """How many live (non-zombie) processes other than this one are in process group `pgid`."""
    n = 0
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            stat = (entry / "stat").read_text()
            rest = stat[stat.rindex(")") + 2:].split()
            if int(rest[2]) == pgid and rest[0] != "Z":
                n += 1
        except (OSError, ValueError, IndexError):
            continue
    return n


def hook_run(cmd: str, outcome: Path, timeout: float, env: dict) -> int:
    """Run one wake hook under supervision (called by btsflib.hookrun). It is the reason a poller restart cannot
    put two handlers on the same P0: it owns the hook from start to finish, independently of whichever poller
    started it:

    - the hook's exit status is written to `outcome` the moment the hook returns, so any poller — this one or a
      later one — learns the result without having to signal anything;
    - it then stays until nothing the hook started is left in its process group, or the deadline comes, and at
      the deadline kills the whole group. A hook that returns at once but leaves a child running is still inside
      a deadline somebody enforces;
    - the group kill happens whether or not the result could be written.

    A group is only ever killed by its own leader. Started by the poller this process leads a fresh session; started
    any other way it first makes itself one, and if it cannot, it supervises the hook process alone."""
    if os.getpgrp() != os.getpid():
        try:
            os.setsid()
        except OSError:
            pass
    leads = os.getpgrp() == os.getpid() and Path("/proc/self/stat").exists()
    deadline = time.time() + float(timeout)
    proc = subprocess.Popen(cmd, shell=True, cwd=core.ROOT, env=env)
    rc: int | None = None
    try:
        try:
            rc = proc.wait(timeout=max(0.0, deadline - time.time()))
            core.atomic_write(Path(outcome), f"{rc}\n")
        except subprocess.TimeoutExpired:
            core.atomic_write(Path(outcome), "timeout\n")
        while leads and rc is not None and time.time() < deadline:
            if _group_members(os.getpid()) == 0:
                return rc  # the hook is done and has left nothing behind
            time.sleep(0.5)
    finally:
        if leads and (rc is None or _group_members(os.getpid()) > 0):
            os.killpg(os.getpid(), signal.SIGKILL)  # our own group: the hook, whatever it started, and this process
        elif rc is None:
            proc.kill()
    return rc if rc is not None else 124


def _outcome(path) -> int | str | None:
    """What a hook's supervisor recorded: its exit status, 'timeout', or None when there is no record (yet)."""
    try:
        text = Path(str(path)).read_text().strip()
    except (OSError, TypeError, ValueError):
        return None
    if text == "timeout":
        return "timeout"
    try:
        return int(text)
    except ValueError:
        return None


WAKE_TIMEOUT = 300       # seconds before a hung hook is killed and counted as a failure
WAKE_BACKOFF_MAX = 600   # retries never stop while the P0 is pending; they settle at this interval
HOOK_SLACK = 20          # seconds past the deadline by which a hook's own supervisor has certainly ended it
_WAKE_PROCS: dict[str, subprocess.Popen] = {}
_WAKE_STARTED: dict[str, float] = {}
_WAKE_GROUPS: dict[int, float] = {}  # process-group id (= hook pid, it leads its own session) → start time
_WAKE_LEADERS: dict[int, subprocess.Popen] = {}  # the same groups' leaders, kept so they are reaped when they exit


def _kill_group(proc: subprocess.Popen) -> None:
    """Hooks start in their own session, so the pid is the process-group id: kill the shell and everything it
    spawned, then reap."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        proc.kill()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _num(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def wake_problems() -> list[str]:
    """Pending P0s whose wake hook keeps failing — shown by `status` so the operator knows to step in."""
    state = core.read_json(core.RUNTIME / "woken.json", {})
    return [f"{ev_id}: wake hook failed ×{rec.get('attempts', 0)} (last exit {rec.get('rc', '?')})"
            for ev_id, rec in (state.items() if isinstance(state, dict) else [])
            if rec.get("state") == "failed" and rec.get("attempts", 0) >= 2]


def deliver_wakes() -> list[dict]:
    """Run the wake hook for every unhandled P0 in any inbox — whoever queued it (a sensor, a child process, a
    human pasting an announcement) — until the hook has *succeeded* for that event.

    State is kept per pending event only (it disappears when the event is acked), so it is bounded and nothing
    is ever forgotten by truncation. A hook that exits non-zero, or whose outcome was lost in a restart, is
    retried with backoff for as long as the event is pending; a hook that hangs is killed after WAKE_TIMEOUT.
    With the hook disabled nothing is recorded, so enabling it later still wakes for whatever is pending. Returns the events for which the hook was started in this call.
    """
    cmd = core.policy()["wake"].get("p0_cmd", "")
    path = core.RUNTIME / "woken.json"
    saved = core.read_json(path, {})
    saved = saved if isinstance(saved, dict) else {}
    before = json.dumps(saved, sort_keys=True)  # records are mutated in place below, so compare serialised forms
    # Keyed by subnet AND event id: ids are only unique inside one subnet's queue, and two P0s that happen to
    # share one must both be delivered.
    pending = {f"{sdir.name}/{e['id']}": e for sdir in core.subnet_dirs() for e in core.read_jsonl(events.inbox(sdir))
               if e["sev"] == "P0"}
    by_id: dict[str, list[str]] = {}
    for key in pending:
        by_id.setdefault(key.split("/", 1)[1], []).append(key)
    for old in [k for k in saved if "/" not in k]:  # written before keys carried the subnet: keep what they recorded
        if len(by_id.get(old, [])) == 1:
            saved.setdefault(by_id[old][0], saved[old])
    state = {k: v for k, v in saved.items() if k in pending and isinstance(v, dict)}
    fired, now = [], time.time()
    # Each hook leader's own exit status, read BEFORE any process group is killed below. A hook that has already
    # exited keeps the status it earned — a success is never re-labelled a timeout and fired a second time — and
    # one still running at its deadline is a timeout, whichever of the two checks below reaps it.
    exited = {ev_id: proc.poll() for ev_id, proc in _WAKE_PROCS.items()}
    # Every process group a hook ever started is followed until it is empty — whether its event was acked
    # meanwhile, and whether or not the shell that led it has already exited leaving children behind.
    for pgid, started in list(_WAKE_GROUPS.items()):
        if pgid in _WAKE_LEADERS:
            _WAKE_LEADERS[pgid].poll()  # reap the leader once it has exited, so an emptied group is seen as empty
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            _WAKE_GROUPS.pop(pgid)
            _WAKE_LEADERS.pop(pgid, None)
            continue
        except PermissionError:
            pass
        if now - started > WAKE_TIMEOUT:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            print(f"wake-error: hook process group {pgid} killed after {WAKE_TIMEOUT}s", file=sys.stderr, flush=True)
    for gone in set(_WAKE_PROCS) - set(pending):
        if _WAKE_PROCS[gone].poll() is not None:  # reaped; its group, if any of it lives on, stays in _WAKE_GROUPS
            _WAKE_PROCS.pop(gone)
            _WAKE_STARTED.pop(gone, None)
    for ev_id, e in pending.items():
        rec = state.get(ev_id)
        if rec and rec["state"] == "running":
            proc = _WAKE_PROCS.get(ev_id)
            if proc is None:
                # Started by a poller that has since been restarted. Nothing is signalled from here — after a
                # restart a recorded pid no longer proves whose process it is. Instead: the hook's own supervisor
                # has left a result (use it: a success is not fired again), or it is still inside the deadline it
                # enforces itself (wait), or that deadline has passed and nothing of the hook is left (retry).
                result = _outcome(rec.get("outcome"))
                age = now - _num(rec.get("started"))
                if result is not None:
                    rec.update(state="ok" if result == 0 else "failed", rc=result)
                elif 0 <= age <= WAKE_TIMEOUT + HOOK_SLACK:
                    continue
                else:
                    rec["state"] = "failed"
            else:
                # The supervisor's record is the hook's result, and it is written when the hook returns — the
                # supervisor itself may live on a while, watching over children the hook left. Without a record:
                # still running (wait, or kill at the deadline), or the supervisor died without writing one.
                result, leader_rc = _outcome(rec.get("outcome")), exited.get(ev_id, proc.poll())
                if result is None and leader_rc is None:
                    if now - _num(rec.get("started"), now) <= WAKE_TIMEOUT:
                        continue
                    _kill_group(proc)
                    result = "timeout"
                    print(f"wake-error {e['subnet']} {ev_id}: hook killed after {WAKE_TIMEOUT}s", file=sys.stderr, flush=True)
                elif result is None:
                    result = leader_rc if leader_rc != 0 else 1  # it ended without leaving a result: not a success
                _WAKE_PROCS.pop(ev_id)  # its process group stays followed in _WAKE_GROUPS until it is empty
                _WAKE_STARTED.pop(ev_id, None)
                rec.update(state="ok" if result == 0 else "failed", rc=result)
                if rec["state"] == "failed" and result != "timeout":
                    print(f"wake-error {e['subnet']} {ev_id}: hook exited {result} "
                          f"(attempt {rec['attempts']}); see .btsf/wake.log", file=sys.stderr, flush=True)
        if rec and rec["state"] == "ok":
            continue
        if not cmd:
            continue
        rec = rec or {"attempts": 0, "state": "new", "next": 0}
        if now < rec.get("next", 0):
            state[ev_id] = rec
            continue
        attempt = int(_num(rec.get("attempts"))) + 1
        outcome = outcome_path(e["subnet"], e["id"], attempt)
        # The attempt is on disk BEFORE the hook is started. If this process dies between the two, its successor
        # finds a recorded attempt and waits for that hook's result — it does not start a second one beside it.
        rec.update(state="running", attempts=attempt, started=now, outcome=str(outcome),
                   next=now + min(WAKE_BACKOFF_MAX, 15 * 2 ** min(attempt - 1, 10)))
        state[ev_id] = rec
        core.write_json(path, state)
        before = json.dumps(state, sort_keys=True)
        _WAKE_PROCS[ev_id] = _wake(e, attempt)
        _WAKE_STARTED[ev_id] = now
        _WAKE_GROUPS[_WAKE_PROCS[ev_id].pid] = now
        _WAKE_LEADERS[_WAKE_PROCS[ev_id].pid] = _WAKE_PROCS[ev_id]
        fired.append(e)
    if json.dumps(state, sort_keys=True) != before:
        core.write_json(path, state)
    keep = {rec.get("outcome") for rec in state.values()}
    for f in (core.RUNTIME / "wake").glob("*.rc") if (core.RUNTIME / "wake").is_dir() else []:
        if str(f) not in keep:  # its event was handled: the record has done its job
            try:
                f.unlink(missing_ok=True)
            except OSError:
                pass  # tidiness only — never worth a failed delivery pass
    return fired


CHILD_GRACE = 60  # seconds past a sensor's own hard timeout before the loop kills its process
HEALTH_TIMEOUT = 180  # seconds before a health pass (which may probe machines over ssh) is killed


def _exe() -> list[str]:
    """argv prefix that runs this tool layer in a child process."""
    own = core.ROOT / "tools" / "btsf"
    # a BTSF_ROOT without its own tools/ (tests): use the code that is loaded
    return [sys.executable, str(own if own.exists() else Path(__file__).resolve().parents[1] / "btsf")]


def _watchdog_failed(fails: int, why: str, since: str) -> subprocess.Popen | None:
    """The health pass died or overran. The poller records it where `health` and `status` look — an atomic write
    that takes no lock — and, from the second failure in a row, starts a short-lived child to queue the event.
    The poller itself never waits on a queue lock: whatever is jamming the pass must not be able to stop the
    heartbeat and the P0 wake-ups too."""
    print(f"keeper-error: health pass {why} (×{fails} in a row)", file=sys.stderr, flush=True)
    try:
        core.write_json(core.RUNTIME / "health.json", {"ts": core.iso(), "verdict": "FAILED", "error": why, "fails": fails})
        if fails >= 2:
            return subprocess.Popen(_exe() + ["watchdog", "--failed", str(fails), "--why", why, "--since", since],
                                    cwd=core.ROOT, stdin=subprocess.DEVNULL, start_new_session=True)
    except Exception as e:  # noqa: BLE001 — the loop must outlive this too
        print(f"keeper-error: could not record the failure: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
    return None


def announce_watchdog_failure(fails: int, why: str, since: str) -> None:
    """`tools/btsf watchdog --failed` — queue the event for a watchdog that keeps dying (one per run of failures)."""
    dirs = core.subnet_dirs()
    if dirs:
        events.emit(dirs[0], "keeper", "P1",
                    f"watchdog: the health pass has failed {fails} times in a row ({why}) — jobs, sensors and "
                    "machines are not being supervised",
                    "fix: run `tools/btsf health` by hand; the poller's log (.btsf/watch.log or journalctl) has "
                    "the traceback", {"area": "watchdog"}, f"keeper:watchdog-failing:{since}")


def _health_interval() -> float:
    """Seconds between health passes: the validated policy value, and never so long that supervision lapses."""
    try:
        from . import health
        return min(3600.0, max(30.0, health._policy()[0]["keeper"]["interval_seconds"]))
    except Exception:  # noqa: BLE001
        return 120.0


def run_loop() -> int:
    """Long-running poller. One instance per workspace (pid lock).

    Every due sensor poll runs in its own child process, so a hung fetch or RPC on one subnet cannot delay
    any other sensor; children print one line per new event on our stdout.
    """
    import fcntl
    core.RUNTIME.mkdir(exist_ok=True)
    lock = open(core.RUNTIME / "watch.pid", "a+")
    for attempt in range(20):  # a `status` probing the lock holds it for an instant; a real poller holds it for good
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if attempt == 19:
                print("watcher already running (see tools/btsf status); use `tools/btsf events follow` to stream "
                      "events", file=sys.stderr)
                return 3
            time.sleep(0.1)
    lock.seek(0)
    lock.truncate()
    lock.write(str(os.getpid()))
    lock.flush()
    stop = {"flag": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.update(flag=True))
    exe = _exe()
    due: dict[tuple[str, str], float] = {}
    running: dict[tuple[str, str], tuple[subprocess.Popen, float]] = {}
    # The watchdog: a health pass over the whole system (jobs, sensors, fleet, disk) in a child of its own, so a
    # slow ssh probe can never delay a sensor. It queues an event when something has stopped.
    health: tuple[subprocess.Popen, float] | None = None
    health_due = time.time() + 3
    health_fails, health_bad_since = 0, ""
    creds_read = time.time()
    alerts: list[tuple[subprocess.Popen, float]] = []  # short-lived children announcing a failing watchdog
    hb = core.RUNTIME / "watch.heartbeat"
    print(f"watcher started pid={os.getpid()}", file=sys.stderr, flush=True)
    try:
        while not stop["flag"]:
            now = time.time()
            if now - creds_read > 60:  # a key or feed URL the human has just filled in takes effect without a restart
                core.load_credentials()
                creds_read = now
            for k, (proc, started) in list(running.items()):
                if proc.poll() is not None:
                    del running[k]
                elif now - started > HARD_TIMEOUT + CHILD_GRACE:
                    proc.kill()
                    del running[k]
                    sd = core.SUBNETS / k[0]
                    try:  # bounded: the loop never waits on a lock somebody else is stuck holding
                        events.mark(sd, k[1], "killed by the watcher loop: exceeded hard timeout", lock_timeout=5)
                    except core.BtsfError as e:
                        print(f"sensor-error {k[0]} {k[1]}: could not record the kill: {e}", file=sys.stderr, flush=True)
                    print(f"sensor-error {k[0]} {k[1]}: killed after {HARD_TIMEOUT + CHILD_GRACE}s", file=sys.stderr, flush=True)
            for sdir in core.subnet_dirs():
                try:
                    cfg = core.load_cfg(sdir)
                except core.BtsfError as e:
                    print(f"sensor-error {sdir.name} config: {e}", file=sys.stderr, flush=True)
                    continue
                for name, interval, _ in sensors_for(sdir, cfg):
                    k = (sdir.name, name)
                    if k in running or now < due.get(k, 0):
                        continue
                    running[k] = (subprocess.Popen(exe + ["watch", "once", "-s", sdir.name, "--only", name, "--exact", "--quiet"],
                                                   cwd=core.ROOT, stdin=subprocess.DEVNULL), now)
                    due[k] = now + max(10, interval)
            why = ""
            if health and health[0].poll() is None and now - health[1] > HEALTH_TIMEOUT:
                _kill_group(health[0])  # it leads its own session: this takes any ssh it started with it
                why = f"killed after {HEALTH_TIMEOUT}s"
            if health and health[0].poll() is not None:
                why = why or (f"exited {health[0].returncode}" if health[0].returncode else "")
                health = None
                if why:  # the watchdog cannot report its own death, so its parent does
                    health_fails += 1
                    health_bad_since = health_bad_since or core.iso()
                    child = _watchdog_failed(health_fails, why, health_bad_since)
                    if child:
                        alerts.append((child, now))
                else:
                    health_fails, health_bad_since = 0, ""
            for child, started in list(alerts):
                if child.poll() is None and now - started > 30:
                    _kill_group(child)
                if child.poll() is not None:
                    alerts.remove((child, started))
            if health is None and now >= health_due:
                health = (subprocess.Popen(exe + ["watchdog", "--quiet"], cwd=core.ROOT,
                                           stdin=subprocess.DEVNULL, start_new_session=True), now)
                health_due = now + _health_interval()
            try:
                deliver_wakes()
            except Exception as e:  # noqa: BLE001 — one bad delivery pass must not stop the heartbeat or the next pass
                print(f"wake-error: delivery pass failed: {type(e).__name__}: {str(e)[:160]}", file=sys.stderr, flush=True)
            core.atomic_write(hb, core.iso() + "\n")
            for _ in range(2):
                if stop["flag"]:
                    break
                time.sleep(1)
    except KeyboardInterrupt:
        pass
    for proc, _ in running.values():
        proc.terminate()
    if health and health[0].poll() is None:
        _kill_group(health[0])
    return 0


UNIT = "btsf-watch"


def _unit() -> dict | None:
    """Properties of the systemd user unit from ops/ when it is installed *for this workspace*, else None."""
    rc, out, _ = core.sh(["systemctl", "--user", "show", UNIT, "-p", "LoadState", "-p", "ActiveState",
                          "-p", "UnitFileState", "-p", "WorkingDirectory", "-p", "MainPID"], timeout=5)
    if rc != 0:
        return None
    p = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    wd = p.get("WorkingDirectory", "").strip()
    if p.get("LoadState") != "loaded" or not wd or Path(wd).resolve() != core.ROOT.resolve():
        return None
    return p


def lock_owner() -> int | None:
    """The pid that holds this workspace's poller lock, taken from the kernel's own lock table — the only proof
    of ownership there is. A pid written in a file can be stale, and having the file open is not holding the
    lock. None when nobody holds it, or the kernel will not say, or the answer is not unique."""
    pidfile = core.RUNTIME / "watch.pid"
    try:
        st = pidfile.stat()
        want = f"{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}:{st.st_ino}"  # device and inode, as the kernel prints them
        rows = Path("/proc/locks").read_text().splitlines()
    except OSError:
        return None
    owners = set()
    for row in rows:
        parts = row.split()  # "1: FLOCK  ADVISORY  WRITE 1234 08:01:262231 0 EOF"; a waiter has "->" in second place
        if len(parts) >= 6 and parts[1] == "FLOCK" and parts[3] == "WRITE" and parts[5] == want:
            try:
                owners.add(int(parts[4]))
            except ValueError:
                pass
    owners = {pid for pid in owners if pid > 1 and _has_open(pid, pidfile)}
    return owners.pop() if len(owners) == 1 else None


def _has_open(pid: int, path: Path) -> bool:
    try:
        want = str(path.resolve())
        return any(os.path.realpath(fd) == want for fd in Path(f"/proc/{pid}/fd").iterdir())
    except OSError:
        return False


def _wait_alive(want: bool, seconds: float) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        if watcher_alive()[0] == want:
            return True
        time.sleep(0.2)
    return watcher_alive()[0] == want


def _signal_owner(pid: int, sig: int) -> bool:
    """Signal `pid` only while the kernel still names it as the lock holder — through a pidfd, so the signal
    cannot land on a different process that was given the same number. False = nothing was signalled."""
    pidfd = None
    try:
        if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
            return False  # without a pidfd there is no way to be sure the signal reaches the process we checked
        pidfd = os.pidfd_open(pid)
        if lock_owner() != pid:
            return False
        signal.pidfd_send_signal(pidfd, sig)
        return True
    except (ProcessLookupError, PermissionError):
        return False
    finally:
        if pidfd is not None:
            os.close(pidfd)


def stop(timeout: float = 10) -> str:
    """Stop the poller that holds this workspace's lock. Raises unless it is really gone, and signals nothing
    whose ownership of the lock cannot be proven."""
    if not watcher_alive()[0]:
        return "poller is not running"
    owner, unit = lock_owner(), _unit()
    # systemd stops it only when systemd is the one running it: its main pid is the lock holder.
    if unit and owner is not None and unit.get("MainPID") == str(owner):
        core.sh(["systemctl", "--user", "stop", UNIT], timeout=45)
        if not _wait_alive(False, timeout):  # hung: systemd's own stop has not finished it
            core.sh(["systemctl", "--user", "kill", "--signal=SIGKILL", UNIT], timeout=10)
        if not _wait_alive(False, timeout):
            raise core.BtsfError("systemd could not stop the poller — journalctl --user -u btsf-watch")
        return "stopped (systemd)"
    if owner is None:
        if not watcher_alive()[0]:
            return "poller had already exited"
        raise core.BtsfError("a process holds the poller lock, but the kernel's lock table (/proc/locks) does not name "
                             "it — nothing was signalled. Find it with: pgrep -f 'btsf watch run'")
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if not _signal_owner(owner, sig):
            break
        if _wait_alive(False, timeout):
            return f"stopped pid {owner}" + (" (it ignored SIGTERM — killed)" if sig == signal.SIGKILL else "")
    if not watcher_alive()[0]:
        return f"poller (pid {owner}) had already exited"
    raise core.BtsfError(f"could not stop the poller: the lock is still held and pid {owner} did not let go")


def _beating(wait: float) -> bool | None:
    """True: the lock is held and a heartbeat no older than half a minute was read in the same look (the loop
    writes one every few seconds). False: held, but no such heartbeat within `wait` seconds — hung.
    None: the holder let go while we watched — there is no poller. A held lock alone is not a working poller, and
    a fresh heartbeat left behind by a process that has just died is not one either."""
    end = time.time() + wait
    while True:
        alive, hb = watcher_alive()
        if not alive:
            return None
        age = core.age_minutes(hb)
        if age is not None and 0 <= age < 0.5:
            return True
        if time.time() >= end:
            return False
        time.sleep(0.5)


def start(beat_wait: float = 10) -> str:
    """Start the poller detached from the caller, unless a working one is running. Success means a poller holds
    the lock AND has written a heartbeat since this call began — a hung one never passes for a working one."""
    alive, hb = watcher_alive()
    if alive:
        holder, beating = lock_owner(), _beating(beat_wait)
        if beating and lock_owner() == holder:
            return "poller already running (heartbeat fresh)"
        if beating is False:
            raise core.BtsfError(f"a process holds the poller lock but writes no heartbeat (last: {core.human_age(hb)}) "
                                 "— it is hung: tools/btsf watch restart")
        # otherwise the holder exited (or changed) while we watched: fall through and start one
        if watcher_alive()[0] and _beating(beat_wait):
            return "poller already running (heartbeat fresh)"
    t0 = core.iso()
    unit = _unit()
    if unit and (unit.get("UnitFileState") == "enabled" or unit.get("ActiveState") in ("active", "activating", "reloading")):
        rc, _, err = core.sh(["systemctl", "--user", "start", UNIT], timeout=30)
        how = "systemd"
    else:
        core.RUNTIME.mkdir(exist_ok=True)
        with open(core.RUNTIME / "watch.log", "a") as log:
            log.write(f"--- started {core.iso()} by `tools/btsf watch start`\n")
            log.flush()
            # Through a shell that backgrounds it and exits: the poller is re-parented to init, so it neither
            # dies with the caller nor lingers as the caller's zombie once it is stopped.
            subprocess.run(["sh", "-c", '"$@" &', "sh", *_exe(), "watch", "run"], cwd=core.ROOT,
                           stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True, check=False)
        rc, err, how = 0, "", "detached; output in .btsf/watch.log"
    end = time.time() + 20
    while rc == 0 and time.time() < end:
        alive, hb = watcher_alive()
        if alive and hb and hb >= t0:  # same fixed-width UTC format, so string order is time order
            return f"poller started ({how})"
        time.sleep(0.2)
    raise core.BtsfError(f"the poller did not come up with a fresh heartbeat ({how}) — "
                         f"{err.strip()[:200] or 'see .btsf/watch.log'}")


def watcher_alive() -> tuple[bool, str | None]:
    """(alive, heartbeat_ts). Alive = the pid lock is held by a live process.

    Read-only: the file is opened for reading and probed with a *shared* lock, which only a poller's exclusive
    lock refuses. Two probes at once therefore never mistake each other for a poller, and a report can run on a
    read-only filesystem."""
    import fcntl
    pidfile = core.RUNTIME / "watch.pid"
    hb = core.RUNTIME / "watch.heartbeat"
    try:
        ts = hb.read_text().strip() or None
    except OSError:
        ts = None
    try:
        fh = open(pidfile)
    except OSError:
        return False, ts
    with fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
            fcntl.flock(fh, fcntl.LOCK_UN)
            return False, ts
        except BlockingIOError:
            return True, ts


def replay_pending(min_sev: str = "P2") -> set[tuple[str, str]]:
    """Print what a freshly armed monitor must not miss; return (subnet, id) of everything already in the inboxes."""
    rank = {"P0": 0, "P1": 1, "P2": 2}
    seen = set()
    for sdir in core.subnet_dirs():
        for e in core.read_jsonl(events.inbox(sdir)):
            seen.add((sdir.name, e["id"]))
            if e["sev"] == "P0" or (e.get("source") == "keeper" and rank[e["sev"]] <= rank[min_sev]):
                print(events.fmt_line(e) + "  [pending]", flush=True)
    return seen


def follow(min_sev: str = "P2", idle_exit: int = 0) -> int:
    """Stream new inbox events as lines (for the Monitor tool).

    Unhandled P0s are replayed first: an event that arrived between a cycle's inbox check and the moment the
    monitor was armed must still interrupt. So are unacked `keeper` events (a stalled job, a blind sensor): they
    exist to restart work, and there is one per incident, not a stream. Everything else starts from 'now'.
    """
    rank = {"P0": 0, "P1": 1, "P2": 2}
    seen = replay_pending(min_sev)
    start = time.time()
    try:
        while True:
            for sdir in core.subnet_dirs():
                for e in core.read_jsonl(events.inbox(sdir)):
                    if (sdir.name, e["id"]) not in seen:
                        seen.add((sdir.name, e["id"]))
                        if rank[e["sev"]] <= rank[min_sev]:
                            print(events.fmt_line(e), flush=True)
            if idle_exit and time.time() - start > idle_exit:
                return 0
            time.sleep(2)
    except KeyboardInterrupt:
        return 0
