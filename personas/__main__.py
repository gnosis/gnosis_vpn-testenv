"""python3 -m personas run <persona> [--duration 45m] [--seed N] [--exit-policy auto|spread:<i>|<exit id>] [--out DIR]
Exit: 0 PASS, 1 FAIL, 2 usage, 3 INCONCLUSIVE."""
import argparse
import os
import random
import signal
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import runtime

HERE = Path(__file__).resolve().parent


def interrupt(*_):
    raise KeyboardInterrupt


def main():
    ap = argparse.ArgumentParser(prog="personas")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run one persona against the client on this machine")
    r.add_argument("persona")
    r.add_argument("--duration", help="e.g. 45m; default: one sequence, or forever for a weighted persona")
    r.add_argument("--seed", type=int, help="default: random, logged so a run replays")
    r.add_argument("--exit-policy", default="auto", help="auto (the app's pick), spread:<i> (rank i, round-robin) or an exit id")
    r.add_argument("--out", type=Path)
    r.add_argument("--network", default=os.environ.get("GVPN_NETWORK", ""))
    r.add_argument("--personas", type=Path, default=HERE / "personas.toml")
    a = ap.parse_args()

    personas = runtime.load_personas(a.personas)
    if a.persona not in personas:
        ap.error(f"unknown persona {a.persona}; known: {', '.join(personas)}")
    seed = a.seed if a.seed is not None else random.randrange(2**31)
    out = a.out or Path("persona-runs") / f"{a.persona}-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
    # SIGTERM (systemd, vm-run.sh timeouts) unwinds like Ctrl-C, so the session is torn down and the verdict written
    signal.signal(signal.SIGTERM, interrupt)
    try:
        duration = runtime.seconds(a.duration) if a.duration else None
        label = runtime.run(a.persona, personas[a.persona], duration=duration, seed=seed,
                            exit_policy=a.exit_policy, out=out, network=a.network)
    except KeyboardInterrupt:
        label = "INCONCLUSIVE"
    return {"PASS": 0, "FAIL": 1, "INCONCLUSIVE": 3}[label]


sys.exit(main())
