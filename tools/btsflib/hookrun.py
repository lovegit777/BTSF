"""Supervisor of one wake hook. The poller starts it:  python -m btsflib.hookrun <subnet> <event id> <attempt> [timeout]

It is deliberately NOT a `tools/btsf` subcommand, and it takes nothing from its caller but which event to act on.
The command it runs is the operator's own (`[wake] p0_cmd` in config/policy.toml, a file only the human edits), the
event must really be a pending P0 in that subnet's queue, and the place it records the result is derived from the
event — never passed in. Started by anyone else, the most it can do is run the operator's hook for a real alert.

The hook gets a clean environment: the base variables, the event's details, and only those extra variables the
operator names in `[wake] env`. Credentials from config/credentials.toml are not passed unless named there.
"""
from __future__ import annotations

import re
import sys

from . import core, events, watch


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        return 2
    subnet, ev_id, attempt = argv[0], argv[1], argv[2]
    if not (re.fullmatch(r"sn\d{1,5}-[a-z0-9-]{1,60}", subnet) and re.fullmatch(r"E[0-9a-f]{4,16}", ev_id)
            and re.fullmatch(r"\d{1,6}", attempt)):
        return 2
    sdir = core.SUBNETS / subnet
    ev = next((e for e in core.read_jsonl(events.inbox(sdir)) if e.get("id") == ev_id and e.get("sev") == "P0"), None)
    if ev is None:
        return 2  # not a pending P0: nothing to wake anyone for
    core.load_credentials()
    wake = core.policy()["wake"]
    cmd = str(wake.get("p0_cmd") or "")
    if not cmd:
        return 2
    try:
        timeout = min(float(argv[3]), float(watch.WAKE_TIMEOUT)) if len(argv) > 3 else float(watch.WAKE_TIMEOUT)
    except ValueError:
        return 2
    names = [n for n in (wake.get("env") or []) if isinstance(n, str) and n.isidentifier()]
    env = core.child_env(allow=names, proxies=True)
    env.update(BTSF_EVENT_ID=ev_id, BTSF_EVENT_SUBNET=subnet, BTSF_EVENT_TITLE=str(ev.get("title", "")),
               BTSF_EVENT_SEV="P0", BTSF_ROOT=str(core.ROOT))
    return watch.hook_run(cmd, watch.outcome_path(subnet, ev_id, int(attempt)), max(timeout, 0.0), env)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
