"""Rental providers: run a provider's own CLI with that provider's credential — and nothing else of ours.

Every `tools/btsf` command runs without a permission prompt, so the guards on money and on destruction are here,
in code:

- `run`           the passthrough is an ALLOW-list. A provider's CLI can also transfer credit, top up, mint API
                  keys and destroy machines; only the read-only subcommands its entry in config/providers.toml
                  lists as `safe` are run, and options that could send the key somewhere else are refused.
- `rent`          the only way a paid machine is started: the price is read from the provider, reserved against
                  the budget, and only then is the machine created — under a label that is unique to this
                  workspace and written into the ledger before the call.
- `release`       the only way one is destroyed or taken off the books: it acts on the instance carrying that
                  label and no other, and closes the ledger entry only when the provider itself answers,
                  readably, that the instance is gone.
- `register_key`  registers this machine's own public ssh key with a provider — never a key somebody passes in.

The provider's CLI gets an allow-listed environment: the base variables plus the key(s) its entry names. Not the
other providers' keys, not the Discord token. What it prints is scrubbed of credential values before it is shown.
It runs as this user and is not filesystem-sandboxed: its protection is what it is given, not where it can look.
"""
from __future__ import annotations

import json
import math
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path

from . import core, setup

SSH_KEY = Path.home() / ".ssh" / "id_ed25519"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}")              # offer ids, machine names, instance ids
QUERY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_ .,:<>=!\[\]+*/-]{0,400}")  # a search expression: never starts with '-'
FLAG = re.compile(r"--?[A-Za-z][\w-]*(=.*)?", re.S)


def spec(provider: str) -> dict:
    known = setup.providers()
    if provider not in known:
        raise core.BtsfError(f"unknown provider '{provider}' — declared in config/providers.toml: {', '.join(known) or 'none'}")
    return known[provider]


def key_names(s: dict) -> list[str]:
    keys = s.get("keys") or []
    return [k for k in ([keys] if isinstance(keys, str) else keys) if isinstance(k, str) and k.isidentifier()]


def table() -> str:
    """Which providers can be used right now — names only, never a key."""
    core.load_credentials()
    rows = []
    for name, s in setup.providers().items():
        cli = setup.provider_cli(name, s)
        keys = key_names(s)
        have = bool(keys) and all(os.environ.get(k) for k in keys)
        state = "ready" if cli and have else " · ".join(x for x in ("" if cli else f"CLI `{s.get('cli')}` not installed (tools/btsf setup)",
                                                                       "" if have else f"no key — fill [{name}] in config/credentials.toml") if x)
        rows.append(f"{name:<8} {s.get('name', name):<10} {state:<70} {s.get('good_for', '')}")
    return "\n".join(rows) if rows else "no providers declared in config/providers.toml"


def workspace_id() -> str:
    """A short random id for this workspace. It goes into every label, so that two workspaces sharing one provider
    account can never mistake each other's machines for their own."""
    path = core.RUNTIME / "workspace.id"
    try:
        wid = path.read_text().strip()
        if re.fullmatch(r"[0-9a-f]{8}", wid):
            return wid
    except OSError:
        pass
    wid = secrets.token_hex(4)
    core.atomic_write(path, wid + "\n")
    return wid


def _flag(arg: str) -> str:
    return arg.split("=", 1)[0]


def _denied(s: dict, args: list[str]) -> str:
    """An option the provider's entry forbids — including any abbreviation of it the CLI's parser would accept."""
    deny = [str(f) for f in (s.get("deny_flags") or [])]
    for a in args:
        if not isinstance(a, str) or not a.startswith("-"):
            continue
        flag = _flag(a)
        if flag in deny or (flag.startswith("--") and len(flag) > 2 and any(d.startswith(flag) for d in deny)):
            return flag
    return ""


def refused(s: dict, args: list[str]) -> str:
    """Why this call may not go through the plain passthrough — or '' if it may."""
    bad = _denied(s, args)
    if bad:
        return f"the option {bad} is not allowed"
    for phrase in s.get("safe") or []:
        words = str(phrase).split()
        if words and args[:len(words)] == words:
            return ""
    return (f"`{' '.join(args[:3])}` is not one of the read-only commands for this provider "
            f"({', '.join(s.get('safe') or []) or 'none declared'})")


def _exec(provider: str, s: dict, args: list[str], timeout: int) -> tuple[int, str, str]:
    """Run the provider's CLI with only that provider's key(s); return (rc, stdout, stderr), both scrubbed.
    The entry's `pin` arguments are appended last, so the endpoint the key is sent to is always the declared one."""
    cli = setup.provider_cli(provider, s)
    if not cli:
        raise core.BtsfError(f"the {s.get('name', provider)} CLI (`{s.get('cli')}`) is not installed — run: tools/btsf setup")
    core.load_credentials()
    keys = key_names(s)
    if not keys or [k for k in keys if not os.environ.get(k)]:
        raise core.BtsfError(f"no credential for {s.get('name', provider)} — the human fills [{provider}] in "
                             "config/credentials.toml (agents never read or write that file)")
    env = core.child_env(allow=[*keys, "SSH_AUTH_SOCK"], proxies=True)
    for k, v in (s.get("env") or {}).items():  # fixed, non-secret settings the CLI wants
        env[str(k)] = str(v)
    env["PATH"] = f"{setup.VENV / 'bin'}:{env.get('PATH', '/usr/bin:/bin')}"
    try:
        p = subprocess.run([cli, *args, *[str(x) for x in (s.get("pin") or [])]], env=env, cwd=core.ROOT,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return 124, "", f"{provider}: no answer after {timeout}s"
    return p.returncode, core.scrub(p.stdout), core.scrub(p.stderr)


def _show(out: str, err: str) -> None:
    sys.stdout.write(out)
    sys.stderr.write(err + ("\n" if err and not err.endswith("\n") else ""))


def run(provider: str, args: list[str], timeout: int = 600) -> int:
    """`tools/btsf cloud <provider> <args…>` — the provider CLI's read-only commands: searching, listing, reading."""
    s = spec(provider)
    why = refused(s, args)
    if why:
        raise core.BtsfError(f"{why}.\n  to start a paid machine:  tools/btsf cloud rent {provider} --id <name> --offer <offer id> …\n"
                             f"  to destroy one of ours:   tools/btsf cloud release --id <name>")
    rc, out, err = _exec(provider, s, args, timeout)
    _show(out, err)
    return rc


def _fill(template, **values) -> list[str]:
    if not isinstance(template, list) or not template:
        raise core.BtsfError("config/providers.toml: this provider has no command template for that step")
    return [str(part).format(**values) for part in template]


def _dig(row, path: str):
    """row['a']['b'] for the path 'a.b'; None when any step is missing."""
    cur = row
    for part in str(path).split("."):
        cur = cur.get(part) if isinstance(cur, dict) else None
    return cur


def _records(text: str, what: str) -> list[dict]:
    """The records of a JSON answer — strictly. Decisions about money and about destruction are taken from these,
    so an answer that is not clean JSON, reports an error, or has an unexpected shape is not an empty list: it is
    a failure, and nothing is decided from it."""
    try:
        data = json.loads(text.strip())
    except ValueError:
        raise core.BtsfError(f"{what}: the provider's answer is not readable JSON — nothing was changed") from None
    if isinstance(data, dict):
        if data.get("error") or data.get("success") is False:
            raise core.BtsfError(f"{what}: the provider reported an error ({str(data.get('msg') or data.get('error'))[:120]}) — nothing was changed")
        lists = [v for v in data.values() if isinstance(v, list)]
        data = lists[0] if len(lists) == 1 else None
    if not isinstance(data, list) or not all(isinstance(r, dict) for r in data):
        raise core.BtsfError(f"{what}: the provider's answer has an unexpected shape — nothing was changed")
    return data


def _loose(text: str) -> list[dict]:
    """Best effort, for the answer to a create call (which may carry other text around its JSON)."""
    start = min((i for i in (text.find("["), text.find("{")) if i >= 0), default=-1)
    try:
        data = json.loads(text[start:]) if start >= 0 else None
    except ValueError:
        return []
    return [r for r in (data if isinstance(data, list) else [data]) if isinstance(r, dict)]


def offer_price(provider: str, offer: str, query: str = "", disk: int = 50, timeout: int = 180) -> float:
    """The provider's own price for an offer, in USD per hour — read from the provider, never taken from the caller.
    The budget is checked against this number."""
    s = spec(provider)
    if not NAME.fullmatch(str(offer)):
        raise core.BtsfError(f"'{str(offer)[:40]}' is not an offer id")
    if query and not QUERY.fullmatch(query):
        raise core.BtsfError("the --query may contain only a search expression (letters, digits, spaces and _ . , : "
                             "< > = ! [ ] + * / -), and cannot begin with '-'")
    if s.get("offer_needs_query") and not query.strip():
        raise core.BtsfError(f"{s.get('name', provider)} cannot look an offer up by id alone — pass the search that found "
                             "it:  --query '<the same query>'")
    rc, out, err = _exec(provider, s, _fill(s.get("offer"), offer=offer, query=query, disk=disk), timeout)
    if rc != 0:
        raise core.BtsfError(f"could not get {s.get('name', provider)}'s offers ({(err or out).strip()[:160]}) — nothing was rented")
    fields = [str(f) for f in (s.get("offer_id_fields") or ["id"])]
    match = [r for r in _records(out, "reading the offer's price") if any(str(r.get(f)) == str(offer) for f in fields)]
    try:
        price = float(match[0][str(s.get("price_field"))])
    except (IndexError, KeyError, TypeError, ValueError):
        price = math.nan
    if not math.isfinite(price) or price <= 0:
        raise core.BtsfError(f"offer {offer} is not in {s.get('name', provider)}'s current list"
                             + (" for that query" if query else "") + " (it may have just been taken) — nothing was rented")
    return price


def instances(provider: str, timeout: int = 180) -> list[dict]:
    """What the provider says we are running right now. Raises unless the answer is clean and complete JSON."""
    s = spec(provider)
    rc, out, err = _exec(provider, s, _fill(s.get("list")), timeout)
    if rc != 0:
        raise core.BtsfError(f"could not list {s.get('name', provider)} instances ({(err or out).strip()[:160]}) — nothing was changed")
    return _records(out, f"listing {s.get('name', provider)} instances")


def rent(provider: str, machine_id: str, offer: str, query: str = "", disk: int = 50, gpus: str = "", subnet: str = "",
         task: str = "", extra: list[str] | None = None) -> int:
    """Rent one machine, with the money guarded in code at every step:

    1. the extra create arguments are checked against the provider's allow-list — nothing that adds a paid volume,
       changes the bid or names another offer gets through;
    2. the offer's price is read from the provider, for the disk size asked for;
    3. that price is reserved against the budget — atomically, and refused if it would exceed the cap
       (config/policy.toml [vps]); nothing is sent to the provider unless this succeeded;
    4. the label the machine will carry — unique to this workspace — is written into the ledger BEFORE the create
       call, and the id the provider answers with is written there after it. Neither is ever taken from a caller;
    5. the reservation is never released here. A create that fails or times out keeps it, because it may have worked."""
    from . import fleet
    s = spec(provider)
    extra = [str(a) for a in (extra or [])]
    if not NAME.fullmatch(str(machine_id)):
        raise core.BtsfError("--id must be a short name made of letters, digits and _ . : -")
    allowed = {str(f) for f in (s.get("create_allow") or [])}
    for a in extra:
        if FLAG.fullmatch(a) and _flag(a) not in allowed:
            raise core.BtsfError(f"{_flag(a)} cannot be passed to `cloud rent` for {s.get('name', provider)}. Allowed after "
                                 f"`--`: {' '.join(sorted(allowed)) or 'nothing'}")
    needs = [str(f) for f in (s.get("create_needs") or [])]
    if needs and not {_flag(a) for a in extra} & set(needs):
        raise core.BtsfError(f"{s.get('name', provider)} needs one of {' / '.join(needs)} after `--`, e.g.  -- {needs[0]} <value>")
    if not (isinstance(disk, int) and not isinstance(disk, bool) and 1 <= disk <= 100000):
        raise core.BtsfError("--disk must be a number of GB")
    price = offer_price(provider, offer, query, disk)
    m = fleet.reserve(machine_id, provider, gpus or "?", price, subnet, task)
    label = f"btsf-{workspace_id()}-{machine_id}"
    fleet.receipt(machine_id, label)
    fleet.attempt(machine_id, label)
    print(f"reserved {m['id']} at ${price:.3f}/h ({provider} offer {offer}) — fleet committed ${fleet.committed_rate():.2f}/h")
    rc, out, err = _exec(provider, s, _fill(s.get("create"), offer=offer, label=label, disk=disk) + extra,
                         int(s.get("create_timeout") or 600))
    _show(out, err)
    answer = _loose(out)
    ok_field = str(s.get("created_ok") or "")
    created = rc == 0 and (not ok_field or any(_dig(r, ok_field) for r in answer))  # some CLIs exit 0 on an API error
    listing = f"tools/btsf cloud {provider} {' '.join(str(x) for x in (s.get('list') or []))}"
    if created:
        pid = next((_dig(r, str(s.get("created_id") or "")) for r in answer if _dig(r, str(s.get("created_id") or ""))), None)
        if pid is not None and NAME.fullmatch(str(pid)):
            fleet.receipt(machine_id, label, pid)
        print(f"created{f' — provider instance {pid}' if pid else ''}, labelled `{label}`. Its ssh address is in:  {listing}\n"
              f"then:  tools/btsf res activate {machine_id} --ssh 'user@host -p port'")
        return 0
    print(f"create did NOT succeed (exit {rc}). The reservation for {machine_id} is KEPT: the machine may exist anyway.\n"
          f"Look for the label `{label}`:  {listing}\n"
          f"there → tools/btsf res activate {machine_id} --ssh '…'   ·   "
          f"not there → tools/btsf cloud release --id {machine_id}   (it asks the provider again, then frees the budget)",
          file=sys.stderr)
    return rc or 1


def _gone(provider: str, s: dict, instance: str) -> bool:
    """A second, direct question about one instance, where the provider's entry defines one. True only on the
    provider's explicit "no such instance"; any other answer — an error, a timeout, something unreadable — is not gone."""
    template = s.get("show")
    if not template:
        return True  # no direct question defined for this provider: the (strict) listing is the verification
    rc, out, _ = _exec(provider, s, _fill(template, instance=instance), 120)
    if rc in [int(x) for x in (s.get("show_gone_rc") or [])]:
        return True
    field = s.get("show_gone_null")
    if field and rc == 0:
        try:
            data = json.loads(out.strip())
        except ValueError:
            return False
        return isinstance(data, dict) and field in data and data[field] is None and not data.get("error")
    return False


def release(machine_id: str) -> int:
    """Destroy the provider instance behind one of OUR machines and free its budget — and nothing else.

    "Ours" is the instance carrying the label `cloud rent` wrote into the ledger before it created the machine; an
    id that somebody typed is never enough, and two instances with that label, or an id that contradicts the
    create receipt, stop everything. The ledger entry is closed only when the provider answers — in clean JSON,
    on a second listing and, where it offers one, a direct question — that the instance is gone. A failed or
    unreadable answer changes nothing."""
    from . import fleet
    m = next((x for x in fleet.load()["machines"] if x["id"] == machine_id and x["status"] in ("active", "reserved")), None)
    if m is None:
        raise core.BtsfError(f"'{machine_id}' is not an active or reserved machine in the ledger (tools/btsf res list)")
    label = m.get("label")
    if not label:
        raise core.BtsfError(f"'{machine_id}' was not created by `cloud rent`, so there is no instance of ours to destroy. "
                             f"A machine that was only registered is written off with: tools/btsf res rm {machine_id} --verified-gone")
    provider = str(m.get("provider"))
    s = spec(provider)
    id_field, label_field = str(s.get("list_id_field") or "id"), str(s.get("list_label_field") or "label")
    receipt = str(m["provider_id"]) if m.get("receipt") and m.get("provider_id") else None

    def look():
        rows = instances(provider)
        mine = [r for r in rows if str(r.get(label_field)) == label]
        strangers = [r for r in rows if receipt and str(r.get(id_field)) == receipt and str(r.get(label_field)) != label]
        return mine, strangers
    mine, strangers = look()
    if strangers:
        raise core.BtsfError(f"instance {receipt} exists at {provider} but does not carry our label `{label}` — not touching "
                             "it. Check it by hand in the provider's console.")
    if len(mine) > 1 or (mine and receipt and str(mine[0].get(id_field)) != receipt):
        raise core.BtsfError(f"{len(mine)} instance(s) carry the label `{label}` and they do not match the create receipt "
                             f"({receipt or 'none recorded'}) — ambiguous, so nothing was destroyed. Resolve it in the provider's console.")
    target = str(mine[0].get(id_field)) if mine else receipt
    if mine:
        if not NAME.fullmatch(target):
            raise core.BtsfError("the provider returned an instance id that is not a plain id — nothing was destroyed")
        rc, out, err = _exec(provider, s, _fill(s.get("destroy"), instance=target), 300)
        _show(out, err)
        mine, _ = look()
    if mine or (target and not _gone(provider, s, target)):
        print(f"{provider} has not confirmed that the instance for {machine_id} is gone. Run this again in a minute; "
              f"the budget stays claimed until the provider says so.", file=sys.stderr)
        return 1
    done = fleet.terminate(machine_id, verified_gone=True, by_tool=True)  # a fresh reservation still has to settle
    print(f"{machine_id}: the provider confirms no instance — ledger entry {done['status']}, "
          f"fleet committed ${fleet.committed_rate():.2f}/h")
    return 0


def pubkey() -> str:
    """This machine's public ssh key, for registering with a provider. Made on first use (no passphrase: it is used
    unattended, to reach machines we rent). The private half is never printed and agents are denied reading it."""
    pub = SSH_KEY.with_suffix(".pub")
    if not pub.exists():
        candidates = sorted(SSH_KEY.parent.glob("id_*.pub")) if SSH_KEY.parent.is_dir() else []
        if candidates:
            return candidates[0].read_text().strip()
        SSH_KEY.parent.mkdir(mode=0o700, exist_ok=True)
        rc, _, err = core.sh(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "btsf", "-f", str(SSH_KEY)], timeout=60)
        if rc != 0:
            raise core.BtsfError(f"could not create an ssh key: {err.strip()[:160]}")
    return pub.read_text().strip()


def register_key(provider: str) -> int:
    """Register THIS machine's public key with a provider that needs it done by hand. The key is read here; a key
    cannot be passed in, so nobody else's ever reaches the account."""
    s = spec(provider)
    if not s.get("ssh_key"):
        print(f"{s.get('name', provider)} needs no registration: it takes this machine's key by itself when a machine is rented")
        return 0
    key = pubkey()
    if not re.fullmatch(r"(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp\d+) [A-Za-z0-9+/=]+( [\w@.:-]+)?", key):
        raise core.BtsfError("this machine's public key file does not look like an ssh public key")
    rc, out, err = _exec(provider, s, _fill(s.get("ssh_key"), pubkey=key), 120)
    _show(out, err)
    return rc
