"""python3 -m personas run <persona> [--duration 45m] [--seed N] [--exit-policy auto|spread:<i>|<exit id>] [--out DIR]
python3 -m personas gvpn-e2e <spec.toml> [--client-version V] [--testenv-ref REF] [--results DIR] [--dry-run]   (gitops gvpn-e2e workflow)
python3 -m personas collect <results dir> <spec.toml>
Exit: 0 PASS, 1 FAIL, 2 usage, 3 INCONCLUSIVE."""
import argparse
import os
import random
import signal
import socket
import sys
import zlib
from datetime import datetime, timezone
from pathlib import Path

from . import gvpn_e2e, runtime

HERE = Path(__file__).resolve().parent


def interrupt(*_):
    raise KeyboardInterrupt


def main():
    ap = argparse.ArgumentParser(prog="personas")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run one persona against the client on this machine")
    r.add_argument("persona")
    r.add_argument("--duration", help="e.g. 45m; default: one sequence, or forever for a weighted persona")
    r.add_argument("--seed", type=int, help="default: random, logged so a run replays. Under a GnosisVPNTestRun each client gets its own (see below)")
    r.add_argument("--exit-policy", default="auto", help="auto (the app's pick), spread:<i> (rank i, round-robin) or an exit id")
    r.add_argument("--out", type=Path)
    r.add_argument("--network", default=os.environ.get("GVPN_NETWORK") or os.environ.get("GNOSISVPN_NETWORK", ""))
    r.add_argument("--linger", default=os.environ.get("PERSONA_LINGER_S", "0") + "s", help="stay connected this long after the last action, e.g. 120s")
    r.add_argument("--personas", type=Path, default=HERE / "personas.toml")
    g = sub.add_parser("gvpn-e2e", help="run a fleet spec on the gitops gvpn-e2e workflow (Proxmox), one gvpn-e2e-run per group")
    g.add_argument("spec", type=Path)
    g.add_argument("--gvpn-e2e-run", default=str(HERE.parent.parent / "gitops/scripts/gvpn-e2e-run"),
                   help="the gitops client script (default: a gitops checkout next to this one)")
    g.add_argument("--results", type=Path, help="default fleet-runs/gvpn-e2e-<ts>")
    g.add_argument("--dry-run", action="store_true", help="print the gvpn-e2e-run calls, start nothing")
    g.add_argument("--client-version", help="overrides the spec's client_version: snapshot, stable or a version")
    g.add_argument("--testenv-ref", help="overrides the spec's testenv_ref: the pushed branch or tag the VMs clone")
    c = sub.add_parser("collect", help="fleet report from a gvpn-e2e results dir (after a run, or to redo it)")
    c.add_argument("results", type=Path)
    c.add_argument("spec", type=Path)
    for p in (g, c):
        p.add_argument("--personas", type=Path, default=HERE / "personas.toml")
    a = ap.parse_args()

    personas = runtime.load_personas(a.personas)
    if a.cmd == "gvpn-e2e":
        results = a.results or Path("fleet-runs") / f"gvpn-e2e-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
        return gvpn_e2e.run(a.spec, personas, gvpn_e2e_run=a.gvpn_e2e_run, results=results, dry_run=a.dry_run,
                            client_version_override=a.client_version, testenv_ref_override=a.testenv_ref)
    if a.cmd == "collect":
        return gvpn_e2e.collect(a.results, gvpn_e2e.load_spec(a.spec, personas))
    if a.persona not in personas:
        ap.error(f"unknown persona {a.persona}; known: {', '.join(personas)}")
    seed = a.seed if a.seed is not None else random.randrange(2**31)
    if "GVPN_CLIENT_INDEX" in os.environ:  # every client of a GnosisVPNTestRun gets the same arguments: its index and host make each seed its own
        seed = (seed + int(os.environ["GVPN_CLIENT_INDEX"]) * 7919 + zlib.crc32(socket.gethostname().encode())) % 2**31
    out = a.out or Path("persona-runs") / f"{a.persona}-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
    # SIGTERM (systemd, vm-run.sh timeouts) unwinds like Ctrl-C, so the session is torn down and the verdict written
    signal.signal(signal.SIGTERM, interrupt)
    try:
        duration = runtime.seconds(a.duration) if a.duration else None
        label = runtime.run(a.persona, personas[a.persona], duration=duration, seed=seed,
                            exit_policy=a.exit_policy, out=out, network=a.network,
                            linger=runtime.seconds(a.linger))
    except KeyboardInterrupt:
        label = "INCONCLUSIVE"
    print((out / "report.md").read_text() if (out / "report.md").exists() else "no report")
    return {"PASS": 0, "FAIL": 1, "INCONCLUSIVE": 3}[label]


sys.exit(main())
