"""Fleet on the gitops gvpn-e2e workflow (Proxmox DynamicVMs): one `gvpn-e2e-run` per spec group, all in parallel, then the
fleet report from what each VM printed (scripts/gvpn-e2e/persona-run.sh)."""
import base64
import io
import json
import math
import subprocess
import tarfile
import time
import tomllib
import urllib.request
from pathlib import Path

from . import report
from .runtime import seconds

REPO = Path(__file__).resolve().parent.parent
STEP = REPO / "scripts/gvpn-e2e/persona-run.sh"
BLOKLI = {"piz-palu-prod": "https://blokli.piz-palu.gnosisvpn.io"}
MANIFEST = "https://download.gnosisvpn.io/manifests/linux-amd64.json"
BEGIN, END = "==PERSONA-RESULTS-BEGIN==", "==PERSONA-RESULTS-END=="
MAX_CLAIM = 30
DEFAULT_LIFETIME_S = 7200  # gvpn-e2e-run's --lifetime default: the VMs are deleted 2 h after placement
TESTENV_REPO = "https://github.com/gnosis/gnosis_vpn-testenv.git"  # what persona-run.sh clones
# what persona-run.sh tars; the logs are ~100 KB per 20 min, far below the guest agent's 16 MiB output cap
RESULT_FILES = {"events.jsonl", "verdict.json", "results.csv", "report.md", "worker.log.gz", "gnosisvpn.log.gz"}


def load_spec(path, personas):
    with open(path, "rb") as f:
        spec = tomllib.load(f)
    if not spec.get("group"):
        raise ValueError("the spec has no [[group]]")
    for g in spec["group"]:
        if g.get("persona") not in personas:
            raise ValueError(f"unknown persona {g.get('persona')!r}; known: {', '.join(personas)}")
        # one gvpn-e2e-run claims a group's identities at once, and the hoprd-operator refuses a claim above 30
        if g.get("count", 1) > MAX_CLAIM:
            raise ValueError(f"group {g['persona']} has {g['count']} clients, a claim holds at most {MAX_CLAIM}: split it into groups")
        lifetime, duration = spec.get("lifetime"), g.get("duration", spec.get("duration"))
        if lifetime is not None and (type(lifetime) is not str or not lifetime[:-1].isdigit() or lifetime[-1] not in "hm"
                                     or (duration and seconds(lifetime) <= seconds(duration))):
            raise ValueError(f"lifetime is whole hours or minutes (\"1h\", \"90m\") past the duration: {lifetime!r}")
        geo = g.get("geo_dispersion", spec.get("geo_dispersion"))
        if geo is None:
            continue
        if type(geo) is not int or not 0 <= geo <= 50:
            raise ValueError(f"geo_dispersion is a whole number of locations, 0 to 50: {geo!r}")
        if geo > 1 and spec.get("stagger") and g.get("count", 1) % geo:
            raise ValueError(f"with stagger each launch starts {geo} clients, one per location: count {g.get('count', 1)} must be a multiple")
        if geo > g.get("count", 1):
            raise ValueError(f"geo_dispersion {geo} asks for more locations than clients in group {g['persona']} ({g.get('count', 1)})")
    return spec


def client_version(spec):
    """The spec's client_version; `stable` (the default) becomes the newest release, so the workflow's pinned default never applies."""
    v = spec.get("client_version", "stable")
    if v != "stable":
        return v
    with urllib.request.urlopen(MANIFEST, timeout=30) as r:
        return json.load(r)["channels"]["stable"]["version"]


def cluster_access():
    """None when kubectl may start gvpn-e2e runs, else why not: checked once, not 30 times over a stagger."""
    try:
        r = subprocess.run(["kubectl", "auth", "can-i", "create", "workflows.argoproj.io", "-n", "gvpn-e2e-tests"],
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return str(e)
    return None if r.stdout.strip() == "yes" else (r.stderr.strip().splitlines() or [r.stdout.strip()])[-1]


def command(spec, g, gvpn_e2e_run, results):
    """The gvpn-e2e-run call of one group: every VM of the group runs the same persona with the same env."""
    net = spec["network"]
    duration = g.get("duration", spec.get("duration"))
    env = {"GNOSISVPN_NETWORK": net, "GNOSISVPN_HOPR_BLOKLI_URL": spec.get("blokli_url", BLOKLI.get(net, "")),
           "PERSONA": g["persona"], "PERSONA_DURATION": duration or "", "PERSONA_SEED": spec.get("seed", ""),
           "PERSONA_EXIT_POLICY": g.get("exit_policy", spec.get("exit_policy", "auto")),
           "TESTENV_REF": spec.get("testenv_ref", "main"),
           "PERSONA_LINGER_S": int(seconds(spec["linger"])) if spec.get("linger") else ""}
    # gvpn-e2e-run splits --client-env on "," and "=": such a value would shift every field after it
    if bad := [k for k, v in env.items() if any(c in str(v) for c in ",= \t\n")]:
        raise ValueError(f"spec values for {', '.join(bad)} contain a comma, '=' or whitespace")
    run_s = (int(seconds(duration)) + 1800 if duration else 10800) + int(seconds(spec.get("linger") or "120s"))  # duration is a hard cap; setup, report and slack on top
    cmd = [gvpn_e2e_run, "--run", str(STEP), "--clients", str(g.get("count", 1)),
           "--client-env", ",".join(f"{k}={v}" for k, v in env.items() if v != ""),
           "--phase-timeout", str(run_s), "--timeout", str(run_s + 3600), "--results", str(results)]
    # the workflow's 2 h lifetime unless the spec sets one; a run that needs longer gets it
    if spec.get("lifetime"):
        cmd += ["--lifetime", spec["lifetime"]]
    elif run_s > DEFAULT_LIFETIME_S:
        cmd += ["--lifetime", f"{min(24, math.ceil(run_s / 3600))}h"]
    if spec.get("client_version"):
        cmd += ["--client-version", spec["client_version"]]
    # the workflow splits the group's clients evenly over this many host locations (gitops #622)
    geo = g.get("geo_dispersion", spec.get("geo_dispersion"))
    if geo is not None:
        cmd += ["--geo-dispersion", str(geo)]
    return cmd


def results_of(run_out):
    """The persona's files from a VM's run.out: {name: bytes}, empty when the run printed none."""
    text = run_out.read_text(errors="replace") if run_out.exists() else ""
    if BEGIN not in text or END not in text:
        return {}
    try:  # the agent cuts long output (summary.json out_truncated): a cut block is no results, not a crash
        blob = base64.b64decode("".join(text.split(BEGIN, 1)[1].split(END, 1)[0].split()))
        with tarfile.open(fileobj=io.BytesIO(blob)) as tar:
            return {m.name.removeprefix("./"): tar.extractfile(m).read() for m in tar.getmembers()
                    if m.isfile() and m.name.removeprefix("./") in RESULT_FILES}
    except (ValueError, tarfile.TarError, EOFError):
        return {}


def failed_phase(summary):
    """`pre_run=100`: the first phase that did not end with 0, from the workflow's summary.json."""
    if not summary.exists():
        return "no summary.json"
    phases = json.loads(summary.read_text())["phases"]
    return next((f"{name}={p['exit']}" for name, p in phases.items() if p["exit"] not in (0, "skipped")), None)


def collect(results, spec):
    """Every <results>/<workflow>/vm-<i>/: the persona files from results/run.out next to it, then the fleet report.
    A VM the spec asked for and the results lack (no workflow, a failed phase) counts as MISSING, never as a pass."""
    clients = []
    for vm in sorted(p for p in results.glob("*/vm-*") if p.is_dir()):
        files = results_of(vm / "results" / "run.out")
        for name, data in files.items():
            (vm / name).write_bytes(data)
        try:  # a half-written file makes this VM MISSING, not the whole fleet report a crash
            v = json.loads(files["verdict.json"]) if "verdict.json" in files else None
            events = [json.loads(line) for line in files.get("events.jsonl", b"").decode().splitlines() if line.strip()]
            rc = failed_phase(vm / "results" / "summary.json")
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            v, events, rc = None, [], f"unreadable results: {e!r}"[:200]
        clients.append({"guest": f"{vm.parent.name}/{vm.name}", "persona": (v or {}).get("persona", "?"),
                        "seed": (v or {}).get("seed"), "rc": rc, "verdict": v, "events": events})
    expected = sum(g.get("count", 1) for g in spec.get("group", []))
    clients += [{"guest": "none", "persona": "?", "seed": None, "rc": "no VM results", "verdict": None, "events": []}
                for _ in range(expected - len(clients))]
    label = report.write_fleet(results, spec, clients)
    print(f"fleet {label}: {results}/fleet-report.md ({len(clients)} clients)", flush=True)
    return {"PASS": 0, "FAIL": 1}.get(label, 3)


def launches(spec):
    """(group index, group) per gvpn-e2e-run: one per group, or with `stagger` one per client (one per location with geo_dispersion)."""
    if not spec.get("stagger"):
        return list(enumerate(spec["group"]))
    size = lambda g: max(1, g.get("geo_dispersion", spec.get("geo_dispersion")) or 1)
    return [(i, {**g, "count": size(g)}) for i, g in enumerate(spec["group"]) for _ in range(g.get("count", 1) // size(g))]


def ref_pushed(ref):
    """The VMs clone testenv_ref from GitHub: an unpushed branch fails every VM after its boot (rc 128)."""
    try:
        return subprocess.run(["git", "ls-remote", "--exit-code", TESTENV_REPO, ref], capture_output=True,
                              timeout=60).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def run(spec_path, personas, *, gvpn_e2e_run, results, dry_run):
    spec = load_spec(spec_path, personas)
    if not dry_run and (why := cluster_access()):
        print(f"cannot start gvpn-e2e runs (run in the gitops dev shell, VPN on): {why}", flush=True)
        return 2
    if not dry_run and not ref_pushed(ref := spec.get("testenv_ref", "main")):
        print(f"testenv_ref {ref} is not on {TESTENV_REPO}: push it first", flush=True)
        return 2
    spec = {**spec, "client_version": client_version(spec)}
    print(f"client {spec['client_version']}", flush=True)
    results.mkdir(parents=True, exist_ok=True)
    # what a watcher (tools/fleet-tui) needs before any result: clients expected per gvpn-e2e-run, in launch order
    (results / "spec.json").write_text(json.dumps({**spec, "launches": [g.get("count", 1) for _, g in launches(spec)]}))
    # stagger = "1m": clients start one after another, not in one burst on the payment relayer
    stagger = seconds(spec["stagger"]) if spec.get("stagger") else 0
    procs = []
    for n, (i, g) in enumerate(launches(spec)):
        if stagger and n and not dry_run:
            time.sleep(stagger)
        cmd = command(spec, g, gvpn_e2e_run, results)
        print(" ".join(cmd), flush=True)
        if not dry_run:
            log = results / f"{n:02d}-group-{i}-{g['persona']}.log"
            with open(log, "w") as out:
                procs.append((log, subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT)))
    if dry_run:
        return 0
    for log, p in procs:
        last = (log.read_text().strip().splitlines() or [""])[-1] if p.wait() else ""
        print(f"{log.name}: gvpn-e2e-run exit {p.returncode} {last}", flush=True)
    return collect(results, spec)
