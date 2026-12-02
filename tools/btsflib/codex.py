"""Second-opinion channel: run OpenAI Codex (model + effort from config/models.toml) as reviewer or researcher.

Codex runs read-only against the workspace and writes its final answer to a file; the caller gets the
path plus the head of the answer (the verdict), so the orchestrator's context stays small.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path

from . import core, health

ROLES = ("review", "research", "ask")


def _prompt_text(args: list[str]) -> str:
    """Positional text, `-` for stdin, or `@file` to inline a workspace file.

    `@file` is confined to the workspace and refuses credential-looking files: this wrapper may be
    allow-listed, and whatever it reads is sent to an external model. Anything else goes through stdin,
    where the caller's own shell — and its permission checks — do the reading.
    """
    if args == ["-"] or not args:
        return sys.stdin.read()
    parts = []
    for a in args:
        if a.startswith("@") and len(a) > 1:
            f = Path(a[1:]).expanduser().resolve()
            if not core.inside(f, core.ROOT):
                raise core.BtsfError(f"@{a[1:]} is outside the workspace — pipe it instead: tools/btsf codex <role> - < file")
            if (f in [s.resolve() for s in core.secret_files()] or f.name.startswith((".env", "credentials"))
                    or f.suffix in (".pem", ".key") or ".git" in f.relative_to(core.ROOT.resolve()).parts):
                raise core.BtsfError(f"refusing to send {core.rel(f)} to an external model")
            if not f.is_file():
                raise core.BtsfError(f"no such file: {a[1:]}")
            parts.append(f.read_text())
        else:
            parts.append(a)
    return " ".join(parts)


def check_out_path(out: Path) -> Path:
    """Codex answers may only be written where Codex output belongs, and only replace earlier Codex output."""
    out = out.expanduser()
    out = (core.ROOT / out if not out.is_absolute() else out).resolve()
    ok = False
    if core.inside(out, core.RUNTIME / "codex"):
        ok = out.suffix == ".md"
    elif core.inside(out, core.SUBNETS):
        parts = out.relative_to(core.SUBNETS.resolve()).parts
        ok = len(parts) == 3 and parts[1] in ("reviews", "research") and out.name.endswith(".codex.md")
    if not ok:
        raise core.BtsfError("-o must be subnets/<subnet>/reviews/*.codex.md, subnets/<subnet>/research/*.codex.md "
                             "or .btsf/codex/*.md")
    return out


def default_out(role: str, sdir: Path | None, prompt: str) -> Path:
    slug = re.sub(r"[^a-z0-9]+", "-", prompt.lower())[:40].strip("-") or role
    day = core.iso()[:10].replace("-", "")
    if sdir and role == "review":
        return sdir / "reviews" / f"V-{day}-{slug}.codex.md"
    if sdir and role == "research":
        return sdir / "research" / f"R-{day}-{slug}.codex.md"
    return core.RUNTIME / "codex" / f"{day}-{time.strftime('%H%M%S')}-{role}.md"


def run(role: str, prompt_args: list[str], sdir: Path | None = None, out: Path | None = None, model: str | None = None,
        effort: str | None = None, search: bool | None = None, timeout_min: int | None = None) -> int:
    cfg = core.models()["codex"]
    binary = core.find_bin("codex")
    if not binary:
        raise core.BtsfError("codex CLI not found (looked on PATH, ~/.local/node/bin, VS Code extension)")
    task = _prompt_text(prompt_args).strip()
    if not task:
        raise core.BtsfError("empty prompt")
    role_file = core.ROOT / "tools" / "prompts" / f"codex-{role}.md"
    header = role_file.read_text() if role_file.exists() else ""
    scope = f"\nSubnet workspace for this task: {core.rel(sdir)}/ (read its SUBNET.md and STATE.md first).\n" if sdir else ""
    prompt = f"{header}\n{scope}\n# TASK\n{task}\n"
    out = check_out_path(out or default_out(role, sdir, task))
    out.parent.mkdir(parents=True, exist_ok=True)
    model = model or cfg["model"]
    effort = effort or cfg["effort"]
    search = (role == "research") if search is None else search
    timeout = int((timeout_min or cfg["timeout_minutes"]) * 60)
    # Two layers: Codex's own read-only sandbox for the commands the model runs, and ours around the whole
    # process, because a read-only sandbox still lets a model read (and so transmit) anything on disk.
    # Inside ours there is no home directory except Codex's own state, no credentials file, and nothing of the host but
    # system directories and this workspace; Codex can write only its state and the answer file's directory.
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    launcher = Path(binary)
    # e.g. ~/.local/node (holds node + codex). A launcher directly under ~/bin or /usr/local/bin has no such
    # directory of its own: then only its bin directory is mounted — never the home or the workspace around it.
    installs = set()
    for exe in (launcher, launcher.resolve()):
        top = exe.parent.parent
        installs.add(exe.parent if core.inside(Path.home(), top) or core.inside(core.ROOT, top) or top == Path("/") else top)
    cmd = core.sandbox_prefix(core.ROOT, writable=[codex_home, out.parent], readonly=sorted(installs)) + [binary]
    if search:
        cmd.append("--search")
    cmd += ["exec", "-m", model, "-c", f'model_reasoning_effort="{effort}"', "-s", "read-only", "-C", str(core.ROOT),
            "--skip-git-repo-check", "--color", "never", "-o", str(out), "-"]
    log = core.RUNTIME / "codex" / f"{out.stem}.{os.getpid()}.log"  # per run: review and research overlap
    log.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    if out.exists():
        out.unlink()
    # Registered like any delegation: a review or sweep that is killed mid-run stays visible as a stalled job.
    # The label is what the caller typed on the command line — never text inlined from files or piped in, which
    # may be upstream content and would be shown to every agent by `status`.
    label = " ".join(a for a in prompt_args if a != "-")[:100] or f"prompt on stdin → {core.rel(out)}"
    job = health.job_quiet(health.job_start, "codex", f"{role}: {label}", sdir.name if sdir else "",
                           eta_min=timeout / 60 + 2, where=core.rel(log), detached=True)
    rc = 130  # anything that leaves the block below without setting rc was an interruption
    try:
        with open(log, "w") as lf:
            # The codex launcher is a node script; its own directory holds `node`, which is usually not on the
            # PATH of non-interactive shells (cron, systemd, agent Bash) — so put it there.
            env = core.child_env(allow=("CODEX_HOME",), proxies=True)
            env["PATH"] = f"{Path(binary).resolve().parent}:{Path(binary).parent}:/usr/local/bin:/usr/bin:/bin"
            p = subprocess.run(cmd, input=prompt, text=True, stdout=lf, stderr=subprocess.STDOUT, timeout=timeout, env=env)
        rc = p.returncode
    except subprocess.TimeoutExpired:
        rc = 124
    finally:
        ok = rc == 0 and out.exists() and bool(out.read_text().strip())
        if job:
            health.job_quiet(health.job_close, job["id"], "done" if ok else "failed",
                             core.rel(out) if ok else f"rc={rc}, log {core.rel(log)}")
    dt = time.time() - t0
    body = out.read_text().strip() if out.exists() else ""
    if rc != 0 or not body:
        tail = "\n".join(log.read_text(errors="replace").splitlines()[-12:]) if log.exists() else ""
        print(f"codex[{role}] FAILED rc={rc} after {dt:.0f}s ({model}, {effort}). Log {core.rel(log)} tail:\n{tail}",
              file=sys.stderr)
        return rc or 1
    log.unlink(missing_ok=True)  # keep logs of failures only
    lines = body.splitlines()
    print(f"codex[{role}] {model}/{effort} → {core.rel(out)} ({len(lines)} lines, {dt:.0f}s)")
    print("\n".join(lines[:14]))
    if len(lines) > 14:
        print(f"… read {core.rel(out)} for the remaining {len(lines) - 14} lines")
    return 0
