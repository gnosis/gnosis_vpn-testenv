"""Fleet run (host side): the spec's clients, one persona per guest, in parallel through scripts/vm/vm-run.sh."""
import base64
import io
import json
import random
import shlex
import subprocess
import tarfile
import time
import tomllib
from datetime import datetime, timezone
from pathlib import Path

from . import report
from .runtime import seconds

REPO = Path(__file__).resolve().parent.parent
OVERLAY = ["personas", "e2e/harness.mjs", "flake.nix", "flake.lock", "justfile"]
READY = 'gnosis_vpn-ctl -o json status | jq -e ".type == \\"status\\""'


def load_spec(path, personas):
    with open(path, "rb") as f:
        spec = tomllib.load(f)
    for g in spec.get("group", []):
        if g.get("persona") not in personas:
            raise ValueError(f"unknown persona {g.get('persona')!r}; known: {', '.join(personas)}")
    if not spec.get("group"):
        raise ValueError("the spec has no [[group]]")
    return spec


def clients(spec):
    """Client i in group order; its seed derives from the fleet seed, so one failing client replays alone."""
    out = []
    for g in spec["group"]:
        for j in range(g.get("count", 1)):
            policy = g.get("exit_policy", spec.get("exit_policy", "auto"))
            out.append({"persona": g["persona"], "exit_policy": f"spread:{j}" if policy == "spread" else policy,
                        "seed": random.Random(f"{spec.get('seed', 0)}:{len(out)}").randrange(2**31),
                        "duration": g.get("duration", spec.get("duration"))})
    return out


def overlay():
    """This checkout's personas code, base64 tar.gz, for persona.sh to lay over the guest's checkout."""
    files = subprocess.run(["git", "-C", str(REPO), "ls-files", "-co", "--exclude-standard", *OVERLAY],
                           check=True, capture_output=True, text=True).stdout.split()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for f in files:
            if "__pycache__" not in f and not f.startswith(("personas/tests/", "personas/fleets/")) and (REPO / f).exists():
                tar.add(REPO / f, arcname=f)
    return base64.b64encode(buf.getvalue()).decode()


def step_script(c, run_id, ref, payload):
    env = {"PERSONA": c["persona"], "PERSONA_SEED": c["seed"], "PERSONA_EXIT_POLICY": c["exit_policy"],
           "PERSONA_DURATION": c["duration"] or "", "PERSONA_RUN_ID": run_id, "PERSONA_OVERLAY": payload,
           "PERSONA_TESTENV_REF": ref or ""}
    body = (REPO / "scripts/vm/steps/persona.sh").read_text()
    exports = "".join(f"export {k}={shlex.quote(str(v))}\n" for k, v in env.items())
    head, rest = body.split("\n", 1)
    return f"{head}\n{exports}{rest}"


def run(spec_path, personas, *, host, guests, transport, out, ref, ship, dry_run):
    spec = load_spec(spec_path, personas)
    todo = clients(spec)
    if len(todo) > len(guests):
        raise SystemExit(f"the spec needs {len(todo)} clients, only {len(guests)} guests given")
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = out or REPO / "fleet-runs" / f"{spec.get('network', 'fleet')}-{run_id}"
    out.mkdir(parents=True, exist_ok=True)
    payload = overlay() if ship else ""
    # stagger = "1m": clients start one after another, not in one burst on the payment relayer
    stagger = seconds(spec["stagger"]) if spec.get("stagger") else 0
    procs = []
    for i, (guest, c) in enumerate(zip(guests, todo)):
        if stagger and i and not dry_run:
            time.sleep(stagger)
        c["guest"] = guest
        d = out / guest
        d.mkdir(exist_ok=True)
        step = d / "persona-step.sh"
        step.write_text(step_script(c, run_id, ref, payload))
        limit = int(seconds(c["duration"])) + 3600 if c["duration"] else 10800
        cmd = [str(REPO / "scripts/vm/vm-run.sh"), "--host", host, "--transport", transport, "--vmid", guest,
               "--ready-cmd", READY, "--ready-timeout", "900", "--script", str(step), "--timeout", str(limit),
               "--collect", "/tmp/out", "--out", str(d / "vm-run")]
        print(f"{guest}: {c['persona']} seed={c['seed']} exit_policy={c['exit_policy']} "
              f"duration={c['duration'] or 'sequence'} (log {d}/vm-run.log)", flush=True)
        if not dry_run:
            procs.append((c, subprocess.Popen(cmd, stdout=open(d / "vm-run.log", "w"), stderr=subprocess.STDOUT)))
    if dry_run:
        return 0
    for c, p in procs:
        c["rc"] = p.wait()
        files = out / c["guest"] / "vm-run" / "files"
        v = files / "verdict.json"
        c["verdict"] = json.loads(v.read_text()) if v.exists() else None
        c["events"] = report.read_events(files / "events.jsonl")
        print(f"{c['guest']}: rc={c['rc']} {(c['verdict'] or {}).get('verdict', 'MISSING')}", flush=True)
    label = report.write_fleet(out, spec, todo)
    print(f"fleet {label}: {out}/fleet-report.md", flush=True)
    return {"PASS": 0, "FAIL": 1}.get(label, 3)
