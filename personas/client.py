"""The client under test, driven through `gnosis_vpn-ctl -o json` as e2e/run.sh drives it."""
import json
import os
import shlex
import subprocess
import time

CTL = shlex.split(os.environ.get("GVPN_CTL", "gnosis_vpn-ctl"))
WG_IFACE = os.environ.get("WG_IFACE", "wg0_gnosisvpn")


def ctl(*args, timeout=60):
    """stdout of a ctl call, or None when it fails or hangs."""
    try:
        r = subprocess.run([*CTL, *args], capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return None
    return r.stdout if r.returncode == 0 else None


def status():
    """The status `data` object, or None when the socket does not answer."""
    raw = ctl("-o", "json", "status")
    try:
        d = json.loads(raw or "")
    except ValueError:
        return None
    return d.get("data") if isinstance(d, dict) and d.get("type") == "status" else None


def pix_packets():
    """Return packets the main session got from the exit, each one PIX share; None when the client reports none."""
    try:
        stats = json.loads(ctl("-o", "json", "nerd-stats") or "")["data"]
        return stats["conn"]["main_surb"]["consumed"]
    except (ValueError, KeyError, TypeError):
        return None


def version():
    return (ctl("--version") or "unknown").strip()


def run_mode(st):
    return ((st or {}).get("run_mode") or {}).get("type")


def connected_to(st):
    conn = (st or {}).get("connection") or {}
    return conn.get("destination") if conn.get("type") == "connected" else None


# connecting and reconnecting are connection types too; a teardown can outlive the switch to disconnected
def is_disconnected(st):
    return ((st or {}).get("connection") or {}).get("type") == "disconnected" and not (st.get("disconnecting") or [])


def route_state(st, exit_id):
    for d in (st or {}).get("destinations") or []:
        if d["destination"]["id"] == exit_id:
            rh = d.get("route_health")
            if rh is None:
                return "no_route_health"
            state = rh.get("state") or {}
            if state.get("type") == "unrecoverable":
                return "unrecoverable: " + ((state.get("reason") or {}).get("type") or "?")
            return state.get("type") or "unknown"
    return "unknown"


def ranked_exits(st):
    """Exits as the app's Auto ranks them (gnosis_vpn-app destinations.ts sortByGrade, e2e/run.sh ranked_exits):
    routable and graded, a free slot when measured, most bars (percent_of_best cut at 90/60/25), then id.
    Protocol 11 (client 1.5) replaced percent_of_best with an absolute quality score: highest score first."""
    ranked = []
    for d in (st or {}).get("destinations") or []:
        rh = d.get("route_health") or {}
        pct, score = rh.get("percent_of_best"), (rh.get("quality") or {}).get("score")
        if (rh.get("state") or {}).get("type") != "routable" or pct is None and score is None:
            continue
        qp = rh.get("quick_probe") or {}
        check = qp if qp.get("type") == "checked" else qp.get("last") if qp.get("type") == "checking" else None
        slots = ((check or {}).get("load") or {}).get("slots")
        if check is not None and not ((slots or {}).get("available") or 0) > 0:
            continue
        bars = None if pct is None else 4 if pct >= 90 else 3 if pct >= 60 else 2 if pct >= 25 else 1
        ranked.append({"id": d["destination"]["id"], "percent_of_best": pct, "score": score, "bars": bars, "slots": slots})
    return sorted(ranked, key=lambda e: (-(e["bars"] if e["bars"] is not None else e["score"]), e["id"]))


def quick_probe(exit_id, timeout=35):
    """The client's one-shot check of an exit (`ctl quickprobe`), awaited in status as the app's Auto search does:
    its quick_probe once checked or failed after the request, None when the check was refused or never reported."""
    asked_ms = time.time() * 1000 - 1000
    if ctl("quickprobe", exit_id) is None:  # refused: not routable, a probe session already open, or an older ctl
        return None

    def result(st):
        for d in (st or {}).get("destinations") or []:
            qp = (d.get("route_health") or {}).get("quick_probe") or {}
            if d["destination"]["id"] == exit_id and qp.get("type") in ("checked", "failed") \
                    and (qp.get("checked_at") or 0) >= asked_ms:
                return qp
        return None

    return wait_for(result, timeout, every=2)


def wait_for(probe, timeout, every=3):
    """Polls probe(status) until it is truthy; returns its last value."""
    deadline = time.monotonic() + timeout
    while True:
        got = probe(status())
        if got or time.monotonic() >= deadline:
            return got
        time.sleep(every)


def ensure_running(keepalive, timeout):
    """The worker idles once its start-client keep-alive expires; a persona outlives any keep-alive."""
    if run_mode(status()) == "not_running":
        ctl("start-client", keepalive)
    return wait_for(lambda st: run_mode(st) == "running", timeout, every=5)


def connect(exit_id, ready_timeout, connect_timeout):
    """(ok, reason). Waits for the exit to be routable first, as run.sh does."""
    if not disconnect(60):
        return False, "previous session did not tear down"
    state = wait_for(lambda st: route_state(st, exit_id) == "routable" and "routable", ready_timeout, every=5)
    if not state:
        return False, f"not connectable (state: {route_state(status(), exit_id)})"
    if ctl("connect", exit_id) is None:
        return False, "connect rejected"
    if not wait_for(lambda st: connected_to(st) == exit_id, connect_timeout):
        disconnect(60)
        return False, "connect timeout"
    return True, ""


def disconnect(timeout):
    if is_disconnected(status()):
        return True
    ctl("disconnect")
    return wait_for(is_disconnected, timeout)


def rx_bytes():
    try:
        with open(f"/sys/class/net/{WG_IFACE}/statistics/rx_bytes") as f:
            return int(f.read())
    except (OSError, ValueError):
        return None
