"""Shared plumbing for the btsf tool layer: paths, config, locking, atomic IO.

Everything here is stdlib-only so the tools run before any venv exists.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import tomllib
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(os.environ.get("BTSF_ROOT") or Path(__file__).resolve().parents[2])
SUBNETS = ROOT / "subnets"
RUNTIME = ROOT / ".btsf"  # gitignored runtime state: locks, pid, heartbeat
FLEET = ROOT / "fleet" / "machines.json"

POLICY_DEFAULTS = {
    "vps": {"max_usd_per_hour": 0.0, "max_usd_per_day": 0.0, "idle_alert_minutes": 15, "reservation_ttl_minutes": 30,
            "release_settle_minutes": 5},
    "sandbox": {"require": True},
    "caps": {"state_lines": 120, "plan_lines": 250, "archive_events": 1500},
    "tidy": {"scratch_ttl_hours": 24, "stale_days": 7, "large_file_mb": 50},
    "wake": {"p0_cmd": "", "env": []},  # env: names of extra variables the hook may see (e.g. DISPLAY)
    "watch": {"upstream_interval": 60, "chain_interval": 120, "sensor_interval": 300, "stale_after_minutes": 15},
    # Supervision thresholds (tools/btsflib/health.py). Minutes unless the name says otherwise.
    "keeper": {"interval_seconds": 120,      # how often the poller runs the health pass
               "default_eta_minutes": 60,    # deadline of a job registered without --eta
               "beat_grace_minutes": 20,     # slack past a deadline, or since the last beat, before a job is "stalled"
               "p0_max_minutes": 10,         # an unhandled P0 older than this is critical
               "p1_max_minutes": 240,
               "silent_minutes": 120,        # no dispatch / ack / STATE.md update while work is waiting
               "blind_minutes": 60,          # a sensor failing this long is critical and raises an event
               "probe_minutes": 10,          # how often the poller probes the fleet
               "disk_min_gb": 5,
               "keep_closed_jobs": 200},
}
MODEL_DEFAULTS = {"codex": {"model": "gpt-6.2-astra", "effort": "xhigh", "timeout_minutes": 45}}


class BtsfError(Exception):
    """User-facing error: printed without a traceback."""


# ---------------------------------------------------------------- time
def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None = None) -> str:
    return (dt or now()).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def age_minutes(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        return (now() - parse_iso(ts)).total_seconds() / 60
    except (ValueError, TypeError):
        return None


def human_age(ts: str | None) -> str:
    m = age_minutes(ts)
    if m is None:
        return "never"
    if m < 1:
        return "just now"
    if m < 90:
        return f"{m:.0f}m ago"
    if m < 48 * 60:
        return f"{m / 60:.1f}h ago"
    return f"{m / 1440:.1f}d ago"


# ---------------------------------------------------------------- subnets + config
def subnet_dirs() -> list[Path]:
    if not SUBNETS.is_dir():
        return []
    return sorted(p for p in SUBNETS.iterdir() if (p / "subnet.toml").is_file())


def resolve_subnet(name: str | None) -> Path:
    """Accept a dir name ('sn56-gradients'), 'sn56', a bare netuid ('56') or the slug part."""
    dirs = subnet_dirs()
    if not dirs:
        raise BtsfError("no subnets yet — create one with: tools/btsf new <netuid> <slug> --repo <url>")
    if not name:
        if len(dirs) == 1:
            return dirs[0]
        raise BtsfError("several subnets exist, pass one of: " + ", ".join(d.name for d in dirs))
    name = name.strip().rstrip("/").split("/")[-1]
    hits = [d for d in dirs if d.name == name]
    if not hits:
        key = name.lower().removeprefix("sn")
        hits = [d for d in dirs if d.name.split("-", 1)[0] == f"sn{key}" or d.name.split("-", 1)[-1] == name]
    if len(hits) != 1:
        raise BtsfError(f"subnet '{name}' not found; known: " + ", ".join(d.name for d in dirs))
    return hits[0]


def load_toml(path: Path) -> dict:
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as e:
        raise BtsfError(f"{path.relative_to(ROOT)}: invalid TOML — {e}") from e


def load_cfg(sdir: Path) -> dict:
    return load_toml(sdir / "subnet.toml")


def _merged(defaults: dict, over: dict) -> dict:
    out = {k: dict(v) for k, v in defaults.items()}
    for k, v in over.items():
        if isinstance(v, dict):
            out.setdefault(k, {}).update(v)
        else:
            out[k] = v
    return out


def policy() -> dict:
    return _merged(POLICY_DEFAULTS, load_toml(ROOT / "config" / "policy.toml"))


def models() -> dict:
    return _merged(MODEL_DEFAULTS, load_toml(ROOT / "config" / "models.toml"))


CREDENTIALS = ROOT / "config" / "credentials.toml"       # every secret this workspace uses; gitignored
CRED_KEYS: dict[str, str] = {}  # environment name → "section.key" it came from (names only, never values)
CRED_ERROR = ""                 # why the file could not be read, if it could not
_CRED_SET: dict[str, str] = {}  # what the last load put into the environment — so a reload can take it back out
_ALIASES = {"HUGGINGFACE_TOKEN": "HF_TOKEN"}  # the name some libraries insist on


def load_credentials() -> None:
    """Load config/credentials.toml into this process's environment (variables already set win).

    `[section] key = "value"` becomes SECTION_KEY — `[vast] api_key` is VAST_API_KEY, `[discord] feed_url` is
    DISCORD_FEED_URL. Values are never printed, and children do not inherit them: sandboxed children get an
    allow-listed environment, and a provider CLI gets only its own provider's keys (`tools/btsf cloud`).
    A file that cannot be read stops nothing: the tools run without credentials and `health` says why."""
    global CRED_ERROR
    for name, value in _CRED_SET.items():  # a reload replaces what the last load set; it never touches other variables
        if os.environ.get(name) == value:
            del os.environ[name]
    _CRED_SET.clear()
    CRED_KEYS.clear()
    CRED_ERROR = ""
    if not CREDENTIALS.is_file():
        return
    try:
        data = load_toml(CREDENTIALS)
    except (BtsfError, OSError) as e:
        CRED_ERROR = str(e)
        return
    for section, table in data.items():
        if not isinstance(table, dict):
            continue
        for key, value in table.items():
            if isinstance(value, bool) or not isinstance(value, (str, int, float)) or str(value).strip() == "":
                continue
            name = re.sub(r"[^A-Z0-9]+", "_", f"{section}_{key}".upper()).strip("_")
            for env_name in (name, _ALIASES.get(name)):
                if env_name:
                    CRED_KEYS[env_name] = f"{section}.{key}"
                    if env_name not in os.environ:
                        os.environ[env_name] = _CRED_SET[env_name] = str(value).strip()


def scrub(text: str) -> str:
    """Replace every loaded credential value that appears in `text`. Longest first, so a key that contains
    another is not left half-visible. Applied to everything a provider CLI prints and to every sensor error —
    an exception message is the usual way a URL with a token in it reaches a log."""
    text = str(text)
    for value in sorted({os.environ.get(name, "") for name in CRED_KEYS}, key=len, reverse=True):
        if len(value) >= 4:
            text = text.replace(value, "***")
    return text


def secret_files() -> list[Path]:
    """Files that hold secrets inside the workspace: hidden from sandboxed children and never sent to a model."""
    cfg = ROOT / "config"
    found = [f for f in cfg.glob("credentials*") if f.is_file() and ".example" not in f.name] if cfg.is_dir() else []
    return sorted(found + [f for f in ROOT.glob(".env*") if f.is_file() and f.name != ".env.example"])


BASE_ENV = ("PATH", "HOME", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "TERM", "TZ", "USER", "LOGNAME", "SHELL")
PROXY_ENV = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "no_proxy", "all_proxy",
             "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE")


def child_env(allow: list[str] | tuple = (), proxies: bool = False) -> dict:
    """Environment for sandboxed children, built from an explicit allow-list — never by filtering the parent's.
    A deny-list by name misses things like DATABASE_URL; an allow-list cannot. Only the base names, the names
    the caller allows, and (on request) proxy / CA settings are forwarded."""
    names = BASE_ENV + tuple(allow) + (PROXY_ENV if proxies else ())
    return {k: os.environ[k] for k in names if k in os.environ}


def sandbox_prefix(cwd: Path, writable: list[Path] | tuple = (), readonly: list[Path] | tuple = (),
                   workspace: bool = True) -> list[str]:
    """bubblewrap argv for a child that may reach the network but only the files it needs.

    The filesystem is built up from nothing: system directories (read-only), an empty home, a private /tmp,
    the workspace (read-only, with the credentials file masked), plus the caller's `readonly` and `writable` paths. Nothing else
    on the host exists inside — no wallets, ssh keys, tool logins, browser profiles or other projects.
    Raises unless bwrap is available or the operator opted out ([sandbox] require = false in
    config/policy.toml, a human-only file).
    """
    bwrap = shutil.which("bwrap")
    if not bwrap:
        if policy()["sandbox"].get("require", True):
            raise BtsfError("bubblewrap (bwrap) is required to run Codex and custom sensors safely — "
                            "install it (apt install bubblewrap), or the human may set [sandbox] require = false "
                            "in config/policy.toml")
        return []
    argv = [bwrap, "--unshare-all", "--share-net", "--die-with-parent", "--proc", "/proc", "--dev", "/dev",
            "--tmpfs", "/tmp", "--ro-bind", "/usr", "/usr", "--ro-bind", "/etc", "/etc"]
    for d in ("/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32"):
        dp = Path(d)
        if dp.is_symlink():
            argv += ["--symlink", os.readlink(dp), d]
        elif dp.is_dir():
            argv += ["--ro-bind", d, d]
    resolv = Path("/etc/resolv.conf")
    if resolv.is_symlink():  # e.g. systemd-resolved: the real file lives under /run
        target = resolv.resolve()
        if target.exists() and not inside(target, Path("/etc")) and not inside(target, Path("/usr")):
            argv += ["--ro-bind", str(target.parent), str(target.parent)]
    argv += ["--dir", str(Path.home())]
    if workspace:
        argv += ["--ro-bind", str(ROOT), str(ROOT)]
    for r in readonly:
        # Never a directory that holds the home or the workspace: that would bring in everything the sandbox
        # exists to keep out. A caller that asks for one gets nothing mounted for it, and fails visibly.
        if r.exists() and not inside(Path.home(), r) and not inside(ROOT, r):
            argv += ["--ro-bind", str(r), str(r)]
    for w in writable:
        w.mkdir(parents=True, exist_ok=True)
        argv += ["--bind", str(w), str(w)]
    for f in secret_files():  # last, so no mount above can put a secret file back in view
        argv += ["--ro-bind", "/dev/null", str(f)]
    return argv + ["--chdir", str(cwd), "--"]


def inside(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


# ---------------------------------------------------------------- locking + IO
@contextmanager
def locked(path: Path, timeout: float | None = None):
    """Cross-process exclusive lock keyed on a file path (lock files live in .btsf/locks).
    With `timeout` (seconds) the wait is bounded and ends in a BtsfError — for callers that must not hang on a
    lock somebody else is stuck holding (the poller, the watchdog)."""
    lock_dir = RUNTIME / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock = lock_dir / (hashlib.sha1(str(path.resolve()).encode()).hexdigest()[:16] + ".lock")
    with open(lock, "w") as fh:
        if timeout is None:
            fcntl.flock(fh, fcntl.LOCK_EX)
        else:
            end = time.time() + timeout
            while True:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.time() >= end:
                        raise BtsfError(f"{rel(path)} is locked by another process for more than {timeout:.0f}s") from None
                    time.sleep(0.1)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def write_json(path: Path, obj) -> None:
    atomic_write(path, json.dumps(obj, indent=1, sort_keys=True) + "\n")


def read_jsonl(path: Path) -> list[dict]:
    out = []
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue  # a torn line must never take the queue down
    except FileNotFoundError:
        pass
    return out


def write_jsonl(path: Path, rows: list[dict]) -> None:
    atomic_write(path, "".join(json.dumps(r, sort_keys=True) + "\n" for r in rows))


def append_jsonl(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps(obj, sort_keys=True) + "\n")


# ---------------------------------------------------------------- processes
def sh(cmd: list[str] | str, cwd: Path | None = None, timeout: int = 120, shell: bool = False,
       stdin: str | None = None, env: dict | None = None) -> tuple[int, str, str]:
    try:
        p = subprocess.run(cmd, cwd=cwd, timeout=timeout, shell=shell, input=stdin, env=env,
                           capture_output=True, text=True, errors="replace")
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s"
    except FileNotFoundError as e:
        return 127, "", str(e)


def find_bin(name: str) -> str | None:
    """Locate CLIs that are installed but not on a non-interactive PATH (codex, claude)."""
    hit = shutil.which(name)
    if hit:
        return hit
    home = Path.home()
    candidates: list[Path] = []
    if name == "codex":
        candidates += [home / ".local/node/bin/codex", home / ".npm-global/bin/codex", Path("/usr/local/bin/codex")]
        candidates += sorted(home.glob(".vscode*/extensions/openai.chatgpt-*/bin/linux-x86_64/codex"), reverse=True)
    elif name == "claude":
        candidates += [home / ".local/bin/claude", home / ".claude/local/claude", Path("/usr/local/bin/claude")]
        exts = list(home.glob(".vscode*/extensions/anthropic.claude-code-*/resources/native-binary/claude"))
        candidates += sorted(exts, key=_version_key, reverse=True)
    for c in candidates:
        if c.is_file() and os.access(c, os.X_OK):
            return str(c)
    return None


def _version_key(p: Path) -> tuple:
    m = re.search(r"claude-code-(\d+)\.(\d+)\.(\d+)", str(p))
    return tuple(int(x) for x in m.groups()) if m else (0, 0, 0)


def rel(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(ROOT))
    except ValueError:
        return str(path)
