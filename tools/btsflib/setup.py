"""First-run setup: turn a machine that has only Claude Code and Codex into a working BTSF workspace.

Idempotent — every step looks before it acts, so it is safe to run at any time and from any directory the
workspace was cloned to. It installs only what the tool layer itself needs (a Python environment, bubblewrap,
the provider CLIs named in config/providers.toml), creates the credentials file from its example, starts the
sensor poller and keeps it alive across crashes and reboots.

It never asks for, prints or reads a secret, never touches a wallet and never spends anything. What only the
human can supply — API keys, a budget — is listed at the end, each with the exact place it goes.
"""
from __future__ import annotations

import os
import shlex
import shutil
import sys

from . import core

VENV = core.ROOT / ".venv"
PY = VENV / "bin" / "python"
REQUIREMENTS = core.ROOT / "tools" / "requirements.txt"
MARK = "# btsf-poller"  # tags our crontab line, followed by the workspace path, so two workspaces never collide


def _apt(pkg: str) -> tuple[bool, str]:
    """Install one OS package if we may: as root, or through passwordless sudo. Never prompts."""
    if not shutil.which("apt-get"):
        return False, f"install `{pkg}` with this system's package manager"
    prefix = [] if os.geteuid() == 0 else (["sudo", "-n"] if core.sh(["sudo", "-n", "true"], timeout=10)[0] == 0 else None)
    if prefix is None:
        return False, f"needs root — run: sudo apt-get install -y {pkg}"
    env = dict(os.environ, DEBIAN_FRONTEND="noninteractive")
    rc, _, err = core.sh([*prefix, "apt-get", "install", "-y", "--no-install-recommends", pkg], timeout=600, env=env)
    if rc != 0:  # a fresh image often has no package lists yet
        core.sh([*prefix, "apt-get", "update"], timeout=600, env=env)
        rc, _, err = core.sh([*prefix, "apt-get", "install", "-y", "--no-install-recommends", pkg], timeout=600, env=env)
    return rc == 0, "" if rc == 0 else f"apt-get install {pkg} failed: {err.strip().splitlines()[-1][:160] if err.strip() else rc}"


def _sdk_ok() -> bool:
    return PY.exists() and core.sh([str(PY), "-c", "import bittensor"], timeout=180)[0] == 0


def step_python(check: bool) -> tuple[str, str]:
    """The project's own Python environment with the Bittensor SDK (the chain sensor and `btcli` live in it)."""
    if _sdk_ok():
        return "ok", "Python environment with the Bittensor SDK"
    if check:
        return "todo", "no Python environment yet (.venv) — the chain sensor cannot run"
    uv = shutil.which("uv")
    if not PY.exists():
        make = [uv, "venv", str(VENV)] if uv else [sys.executable, "-m", "venv", str(VENV)]
        rc, _, err = core.sh(make, timeout=300)
        if rc != 0 and not uv:  # Debian/Ubuntu ship python3 without the venv module
            ok, why = _apt("python3-venv")
            if not ok:
                return "fail", f"cannot create .venv — {why}"
            shutil.rmtree(VENV, ignore_errors=True)
            rc, _, err = core.sh(make, timeout=300)
        if rc != 0:
            return "fail", f"cannot create .venv — {err.strip()[-200:]}"
    install = ([uv, "pip", "install", "--python", str(PY), "-r", str(REQUIREMENTS)] if uv
               else [str(PY), "-m", "pip", "install", "-r", str(REQUIREMENTS)])
    rc, _, err = core.sh(install, timeout=1800)
    if rc != 0 or not _sdk_ok():
        return "fail", f"installing tools/requirements.txt failed — {err.strip()[-200:] or 'the SDK does not import'}"
    return "done", "created .venv and installed the Bittensor SDK"


def step_package(binary: str, pkg: str, why: str, check: bool) -> tuple[str, str]:
    if shutil.which(binary):
        return "ok", f"{binary} ({why})"
    if check:
        return "todo", f"{binary} is missing — {why}"
    ok, msg = _apt(pkg)
    return ("done", f"installed {pkg} ({why})") if ok and shutil.which(binary) else ("fail", f"{binary} is missing — {msg}")


def step_clis() -> list[tuple[str, str]]:
    """Claude Code and Codex come with the machine; setup only confirms it can find them."""
    out = []
    for name, role in (("claude", "the agents"), ("codex", "the second reviewer and researcher")):
        hit = core.find_bin(name)
        out.append(("ok", f"{name} CLI — {hit}") if hit else ("fail", f"{name} CLI not found — it runs {role}; install it and log in"))
    return out


def providers() -> dict:
    """Rental providers declared in config/providers.toml (no secrets in that file)."""
    try:
        return {k: v for k, v in core.load_toml(core.ROOT / "config" / "providers.toml").items() if isinstance(v, dict)}
    except core.BtsfError:
        return {}


def provider_cli(name: str, spec: dict) -> str | None:
    """Path of a provider's CLI: the project environment first, then PATH."""
    cli = str(spec.get("cli") or "")
    if not cli or "/" in cli:
        return None
    local = VENV / "bin" / cli
    return str(local) if local.exists() else shutil.which(cli)


def step_provider_clis(check: bool) -> list[tuple[str, str]]:
    out = []
    for name, spec in providers().items():
        cli, pkg = spec.get("cli"), spec.get("pip")
        if not cli:
            continue
        if provider_cli(name, spec):
            out.append(("ok", f"{spec.get('name', name)} CLI ({cli})"))
        elif check or not pkg or not PY.exists():
            out.append(("todo", f"{spec.get('name', name)} CLI ({cli}) is not installed — renting from it is off"))
        else:
            uv = shutil.which("uv")
            cmd = [uv, "pip", "install", "--python", str(PY), str(pkg)] if uv else [str(PY), "-m", "pip", "install", str(pkg)]
            rc, _, err = core.sh(cmd, timeout=900)
            out.append(("done", f"installed the {spec.get('name', name)} CLI ({pkg})") if rc == 0 and provider_cli(name, spec)
                       else ("fail", f"could not install {pkg} — {err.strip()[-160:]}"))
    return out


def credential_slots() -> dict[str, bool]:
    """Every credential the example file names → whether config/credentials.toml has a value for it. Names only."""
    example = core.load_toml(core.ROOT / "config" / "credentials.example.toml")
    core.load_credentials()
    have = set(core.CRED_KEYS.values())
    return {f"{s}.{k}": f"{s}.{k}" in have for s, table in example.items() if isinstance(table, dict) for k in table}


def step_credentials(check: bool) -> tuple[str, str]:
    path = core.CREDENTIALS
    made = False
    if not path.exists():
        if check:
            return "todo", "config/credentials.toml does not exist yet (setup creates it, empty, from the example)"
        shutil.copyfile(core.ROOT / "config" / "credentials.example.toml", path)
        made = True
    if not check and path.stat().st_mode & 0o077:
        path.chmod(0o600)  # secrets are for this user only
    if core.CRED_ERROR:
        return "fail", core.CRED_ERROR
    slots = credential_slots()
    filled = [k for k, v in slots.items() if v]
    summary = f"filled: {', '.join(filled) or 'none'}"
    return ("done", f"created config/credentials.toml (mode 600) — {summary}") if made else ("ok", f"config/credentials.toml — {summary}")


def _crontab_read() -> str | None | bool:
    """The user's crontab text; '' when they have none; None when this machine has no cron;
    False when it exists but could not be read — in which case it must not be written either."""
    if not shutil.which("crontab"):
        return None
    rc, out, err = core.sh(["crontab", "-l"], timeout=20)
    if rc == 0:
        return out
    return "" if "no crontab for" in err.lower() else False


def _crontab_write(text: str) -> bool:
    return core.sh(["crontab", "-"], stdin=text, timeout=20)[0] == 0


def cron_line() -> str:
    return (f"*/5 * * * * cd {shlex.quote(str(core.ROOT))} && tools/btsf watch start >/dev/null 2>&1  "
            f"{MARK} {core.ROOT}")


def step_poller(check: bool) -> list[tuple[str, str]]:
    """Start the sensor poller, and make sure something restarts it after a crash or a reboot."""
    from . import watch
    out = []
    if watch.watcher_alive()[0]:
        out.append(("ok", "sensor poller is running"))
    elif check:
        out.append(("todo", "sensor poller is not running"))
    else:
        try:
            out.append(("done", watch.start()))
        except core.BtsfError as e:
            out.append(("fail", f"sensor poller did not start — {e}"))
    unit = watch._unit()
    if unit and unit.get("UnitFileState") == "enabled":
        out.append(("ok", "kept alive by the systemd user unit"))
        return out
    current = _crontab_read()
    by_hand = "install ops/btsf-watch.service (see its first lines), or the poller will not come back after a reboot"
    if current is None:
        out.append(("todo", f"no cron on this machine — {by_hand}"))
    elif current is False:
        out.append(("todo", f"this user's crontab could not be read, so it was left untouched — {by_hand}"))
    elif any(ch in str(core.ROOT) for ch in "%\n\r'\"\\"):
        out.append(("todo", f"the workspace path contains a character cron cannot carry safely — {by_hand}"))
    elif f"{MARK} {core.ROOT}" in current:
        out.append(("ok", "kept alive by cron (every 5 minutes)"))
    elif check:
        out.append(("todo", "nothing restarts the poller after a crash or reboot yet"))
    else:
        ok = _crontab_write(current.rstrip("\n") + ("\n" if current.strip() else "") + cron_line() + "\n")
        out.append(("done", "added a cron line that restarts the poller if it stops") if ok
                   else ("fail", "could not write the crontab — the poller will not come back after a reboot"))
    return out


def missing() -> list[str]:
    """What stops the tools from working at all — shown by `status` and `health` until setup has run."""
    out = []
    if not PY.exists():
        out.append("Python environment")
    if not shutil.which("bwrap"):
        out.append("bubblewrap")
    if not core.CREDENTIALS.exists():
        out.append("credentials file")
    return out


def for_the_human() -> list[str]:
    """Things only the operator can supply. Each is optional and each says exactly where it goes."""
    out = []
    try:
        slots = credential_slots()
    except (core.BtsfError, OSError):
        slots = {}
    labels = {"vast.api_key": "Vast.ai key — renting full VMs and GPUs from Vast.ai is off",
              "lium.api_key": "Lium.io key — renting GPUs from Lium is off",
              "discord.feed_url": "Discord feed URL — announcements are not watched (paste them with `tools/btsf event add`)"}
    empty = [text for key, text in labels.items() if key in slots and not slots[key]]
    if empty:
        out.append("config/credentials.toml — still empty: " + "; ".join(empty))
    try:
        vps = core.policy()["vps"]
        if float(vps.get("max_usd_per_hour", 0)) <= 0:
            out.append("config/policy.toml [vps] max_usd_per_hour / max_usd_per_day are 0 — agents may rent nothing "
                       "until you set a budget there")
    except (core.BtsfError, TypeError, ValueError) as e:
        out.append(f"config/policy.toml cannot be read — {e}")
    return out


def run(check: bool = False, poller: bool = True) -> tuple[bool, str]:
    """Do (or with `check` only report) every step. Returns (nothing failed, report text).
    `poller=False` prepares the machine without starting anything or touching cron (building an image, for example)."""
    steps: list[tuple[str, str]] = [step_python(check),
                                    step_package("git", "git", "upstream repositories", check),
                                    step_package("bwrap", "bubblewrap", "the sandbox for Codex and sensor commands", check)]
    steps += step_clis()
    steps += step_provider_clis(check)
    steps.append(step_credentials(check))
    if poller:
        steps += step_poller(check)
    icon = {"ok": "✓", "done": "＋", "todo": "…", "fail": "✗"}
    lines = [f"BTSF setup — {core.ROOT}" + ("  (check only: nothing was changed)" if check else "")]
    lines += [f"  {icon[s]} {text}" for s, text in steps]
    human = for_the_human()
    if human:
        lines.append("only you can provide (all optional — each feature stays off until then):")
        lines += [f"  · {h}" for h in human]
    failed = any(s == "fail" for s, _ in steps)
    todo = any(s == "todo" for s, _ in steps)
    lines.append("setup has problems — fix the ✗ lines and run it again" if failed
                 else ("run `tools/btsf setup` to do the … lines" if check and todo
                       else "ready" + (" (the … lines above are still open)" if todo else "")
                       + " — say: start working on subnet <netuid>"))
    return not failed, "\n".join(lines)
