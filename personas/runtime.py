"""The persona loop: seeded RNG, sessions of weighted actions with think time, a detector beside it, events and a
verdict. One persona drives one client; see docs/personas-design.md."""
import json
import math
import os
import random
import re
import socket
import subprocess
import threading
import time
import tomllib
import urllib.request
from datetime import datetime, timezone

from . import actions as actions_mod
from . import client, report

DEFAULT_FAIL = {"action_fail_rate": 0.2, "session_drops": 0, "rx_stalls": 0}
EXIT_FALLBACKS = 2


def seconds(v):
    """90, "90s", "20m", "2h", "1h30m" -> seconds."""
    if isinstance(v, (int, float)):
        return float(v)
    parts = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", v.strip())
    if not v.strip() or not parts:
        raise ValueError(f"bad duration {v!r}")
    h, m, s = (int(x or 0) for x in parts.groups())
    return float(h * 3600 + m * 60 + s)


def span(rng, pair):
    lo, hi = (seconds(x) for x in pair)
    return rng.uniform(lo, hi)


def think(cfg, hour):
    """`night_think` replaces `think` in the `night` hours (UTC, [from, to)): a human slows down at night."""
    lo, hi = cfg.get("night", [0, 0])
    night = lo <= hour < hi if lo <= hi else hour >= lo or hour < hi
    return cfg["night_think"] if night and "night_think" in cfg else cfg["think"]


def pick(rng, weights):
    return rng.choices(list(weights), weights=list(weights.values()))[0]


def load_personas(path):
    with open(path, "rb") as f:
        personas = tomllib.load(f)
    for name, cfg in personas.items():
        unknown = (set(cfg.get("actions", {})) | set(cfg.get("sequence", []))) - set(actions_mod.ACTIONS)
        if unknown:
            raise ValueError(f"persona {name}: unknown actions {sorted(unknown)}")
        if not cfg.get("sequence") and not all(cfg.get(k) for k in ("actions", "think", "session")):
            raise ValueError(f"persona {name}: needs a sequence, or actions with think and session")
    return personas


class Events:
    """events.jsonl: one line per action, connect, disconnect and detector finding."""

    def __init__(self, path, **base):
        self.path, self.base, self.lock = path, base, threading.Lock()

    def emit(self, action, outcome, **fields):
        ev = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **self.base, "action": action,
              "outcome": outcome, **fields}
        with self.lock, open(self.path, "a") as f:
            f.write(json.dumps(ev) + "\n")
        print(f"{ev['ts']} {action} {outcome} {json.dumps(fields.get('metrics', fields.get('error', '')))[:160]}",
              flush=True)
        return ev


class Detector:
    """Watches the session the loop believes is up. step() is the logic; watch() runs it every 2 s in a thread."""

    def __init__(self, events, stall_s, recover_s=120):
        self.events, self.stall_s, self.recover_s = events, stall_s, recover_s
        self.expected = None   # exit the loop believes it is connected to
        self.busy = False      # an action is moving data
        self.dropped_at = None
        self.lost = False      # dropped and not back within recover_s: the loop tears the session down
        self.rx, self.rx_at, self.stalled = None, None, False

    def step(self, st, rx, now):
        if not self.expected:
            return
        seen = client.connected_to(st)
        # The client reconnects in place after ping or stall failures: count the drop, keep the session if it comes back.
        if st is not None and seen == self.expected and self.dropped_at is not None:
            self.events.emit("session_recovered", "ok", exit=self.expected,
                             metrics={"secs": round(now - self.dropped_at, 1)})  # report: secs p50/p95
            self.dropped_at = None
        elif st is not None and seen != self.expected and self.dropped_at is None and not self.lost:
            self.dropped_at = now
            conn = (st.get("connection") or {}).get("type")
            self.events.emit("session_drop", "fail", exit=self.expected, error=f"connection {conn}, not ours")
        elif self.dropped_at is not None and now - self.dropped_at > self.recover_s and not self.lost:
            self.lost = True
            self.events.emit("session_lost", "fail", exit=self.expected,
                             error=f"not back on {self.expected} within {self.recover_s:.0f}s")
        if rx is None or rx != self.rx or not self.busy:
            self.rx, self.rx_at, self.stalled = rx, now, False
        elif now - self.rx_at > self.stall_s and not self.stalled:
            self.stalled = True
            self.events.emit("rx_stall", "fail", exit=self.expected, error=f"wg rx flat for {self.stall_s:.0f}s")

    def arm(self, exit_id):
        self.expected, self.dropped_at, self.lost = exit_id, None, False
        self.rx, self.rx_at, self.stalled = None, None, False

    def watch(self, stop):
        while not stop.wait(2):
            self.step(client.status() if self.expected else None, client.rx_bytes(), time.monotonic())


def verdict(events, fail):
    """PASS / FAIL / INCONCLUSIVE from the events, against the persona's fail thresholds."""
    fail = {**DEFAULT_FAIL, **fail}
    acts = [e for e in events if e["action"] not in ("session_drop", "session_recovered", "session_lost", "rx_stall",
                                                     "disconnect", "pix_topup", "browser_restart", "quickprobe")]
    judged = [e for e in acts if e["outcome"] not in ("infra", "fallback", "cut")]
    failed = [e for e in judged if e["outcome"] != "ok"]
    counts = {"actions": len(judged), "failed": len(failed), "infra": sum(e["outcome"] == "infra" for e in acts),
              "fallbacks": sum(e["outcome"] == "fallback" for e in acts), "cut": sum(e["outcome"] == "cut" for e in acts),
              "session_drops": sum(e["action"] == "session_drop" for e in events),
              "rx_stalls": sum(e["action"] == "rx_stall" for e in events)}
    reasons = []
    if counts["session_drops"] > fail["session_drops"]:
        reasons.append(f"{counts['session_drops']} session drops (max {fail['session_drops']})")
    if counts["rx_stalls"] > fail["rx_stalls"]:
        reasons.append(f"{counts['rx_stalls']} rx stalls (max {fail['rx_stalls']})")
    if judged and len(failed) / len(judged) > fail["action_fail_rate"]:
        reasons.append(f"{len(failed)}/{len(judged)} actions failed (max rate {fail['action_fail_rate']})")
    if reasons:
        return "FAIL", reasons, counts
    if not judged or counts["infra"]:
        return "INCONCLUSIVE", ["infra events" if counts["infra"] else "nothing ran"], counts
    return "PASS", [], counts


class Ctx:
    def __init__(self, cfg, rng, out, cdp):
        self.cfg, self.rng, self.out, self.cdp, self.exit = cfg, rng, out, cdp, None
        self.detector = None   # chaos actions switch it off while they break the tunnel
        self.stall_s = seconds(cfg.get("stall", "60s"))
        self.recover_s = seconds(cfg.get("recover", "120s"))
        self.end = math.inf    # the run's end: no action may run past it
        self.raw = out / "raw"
        self.raw.mkdir(parents=True, exist_ok=True)
        self._n = 0

    def cap(self, secs):
        """An action's own limit, cut to the time left in the run."""
        return max(1, int(min(secs, self.end - time.monotonic())))

    def next_index(self):
        self._n += 1
        return self._n


def start_obscura(out, port):
    url = f"http://127.0.0.1:{port}/json/version"
    try:
        urllib.request.urlopen(url, timeout=3)
        return None
    except OSError:
        pass
    # obscura's own page.goto deadline (30 s) is below the harness's NAV_TIMEOUT_MS
    env = {"OBSCURA_NAV_TIMEOUT_MS": "90000", **os.environ}
    p = subprocess.Popen(["obscura", "serve", "--port", str(port), "--stealth"], env=env,
                         stdout=open(out / "obscura-serve.log", "a"), stderr=subprocess.STDOUT)
    for _ in range(40):
        try:
            urllib.request.urlopen(url, timeout=2)
            return p
        except OSError:
            time.sleep(0.5)
    return p


def quick_probe_top(events, exits, left):
    """Quick-probes the exits one at a time, as the app does before Auto trusts one; returns those that failed."""
    failed = set()
    for exit_id in exits:
        t0 = time.monotonic()
        qp = client.quick_probe(exit_id, left(35))
        secs = round(time.monotonic() - t0, 1)
        if qp is None:
            events.emit("quickprobe", "fail", exit=exit_id, detail="no result", metrics={"secs": secs})
        elif qp["type"] == "failed":
            failed.add(exit_id)
            events.emit("quickprobe", "fail", exit=exit_id, detail="failed", error=qp.get("error"), metrics={"secs": secs})
        else:
            slots = ((qp.get("load") or {}).get("slots") or {}).get("available")
            events.emit("quickprobe", "ok", exit=exit_id,
                        metrics={"secs": secs, "status_rtt": qp.get("status_rtt"), "slots": slots})
    return failed


def connect_auto(events, policy, cfg, end=math.inf):
    """Connects as a user would: the policy's exit, or Auto's pick falling back to the next ranked one."""
    left = lambda secs: max(1, int(min(secs, end - time.monotonic())))  # noqa: E731
    ready = cfg.get("dest_ready_timeout_s", 180)
    if policy == "auto" or policy.startswith("spread:"):
        client.wait_for(lambda st: client.ranked_exits(st), left(ready))
        ranked = [e["id"] for e in client.ranked_exits(client.status())]
        if policy.startswith("spread:") and ranked:  # client i of a fleet starts at rank i, so a group spreads out
            k = int(policy.split(":")[1]) % len(ranked)
            ranked = ranked[k:] + ranked[:k]
        failed = quick_probe_top(events, ranked[:cfg.get("quickprobe_top", 3)], left)
        if policy == "auto":  # the checks feed the quality score
            ranked = [e["id"] for e in client.ranked_exits(client.status())]
        candidates = [e for e in ranked if e not in failed][:EXIT_FALLBACKS + 1]
        if not candidates:
            events.emit("connect", "infra", error="no routable, graded exit")
            return None
    else:
        candidates = [policy]
    for i, exit_id in enumerate(candidates):
        if time.monotonic() >= end:
            return None
        t0 = time.monotonic()
        ok, reason = client.connect(exit_id, left(ready), left(cfg.get("connect_timeout_s", 150)))
        # a miss that the next ranked exit covers is reported, not judged: a user would just try the next one
        cut = time.monotonic() >= end - 1
        missed = "cut" if cut else "fallback" if i + 1 < len(candidates) else "fail"
        events.emit("connect", "ok" if ok else missed, exit=exit_id,
                    metrics={"secs": round(time.monotonic() - t0, 1)}, **({} if ok else {"error": reason}))
        if ok:
            return exit_id
    return None


def run(name, cfg, *, duration, seed, exit_policy, out, network, pix_timeout=0, cdp_port=9222):
    out.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)
    events = Events(out / "events.jsonl", client=socket.gethostname(), persona=name, network=network, seed=seed,
                    client_version=client.version())
    ctx = Ctx(cfg, rng, out, f"ws://127.0.0.1:{cdp_port}/devtools/browser")
    detector = ctx.detector = Detector(events, ctx.stall_s, ctx.recover_s)
    stop = threading.Event()
    threading.Thread(target=detector.watch, args=(stop,), daemon=True).start()
    sequence = list(cfg.get("sequence", []))
    uses_browser = (set(cfg.get("actions", {})) | set(sequence)) & actions_mod.BROWSER_ACTIONS
    obscura = start_obscura(out, cdp_port) if uses_browser else None
    end = ctx.end = time.monotonic() + duration if duration else math.inf
    print(f"persona {name} seed={seed} duration={duration or 'forever'} exit_policy={exit_policy} out={out}",
          flush=True)
    try:
        while time.monotonic() < end:
            if not client.ensure_running(cfg.get("keepalive", "2h"), cfg.get("worker_start_timeout_s", 600)):
                events.emit("preflight", "infra", error=f"worker not running: {client.run_mode(client.status())}")
                time.sleep(60)
                continue
            ctx.exit = connect_auto(events, exit_policy, cfg, end)
            if not ctx.exit:
                if sequence:
                    break
                time.sleep(max(0, min(span(rng, cfg.get("think", ["30s", "60s"])), end - time.monotonic())))
                continue
            detector.arm(ctx.exit)
            time.sleep(cfg.get("settle_s", 15))  # SURBs have to reach the exit before the tunnel is usable
            nerd_stats = client.ctl("-o", "json", "nerd-stats") or ""
            (ctx.raw / f"{ctx.next_index():04d}-nerdstats.json").write_text(nerd_stats)
            session_end = min(end, time.monotonic() + span(rng, cfg["session"])) if not sequence else end
            todo = list(sequence)
            while time.monotonic() < session_end and not detector.lost:
                action = todo.pop(0) if sequence else pick(rng, cfg["actions"])
                if action in actions_mod.BROWSER_ACTIONS and obscura and obscura.poll() is not None:
                    # obscura can crash on a page (stack overflow seen on wikipedia); a dead browser fails every later action
                    events.emit("browser_restart", "restart", exit=ctx.exit, error=f"obscura exited {obscura.returncode}")
                    obscura = start_obscura(out, cdp_port)
                t0 = time.monotonic()
                detector.busy = True
                try:
                    outcome, metrics = actions_mod.ACTIONS[action](ctx)
                except Exception as e:  # a broken action is a failed action, not a dead persona
                    outcome, metrics = "error", {"error": repr(e)}
                detector.busy = False
                cut = outcome != "ok" and time.monotonic() >= end - 1  # stopped by the run's end, not judged
                logged = "ok" if outcome == "ok" else "infra" if outcome == "infra" else "cut" if cut else "fail"
                events.emit(action, logged, exit=ctx.exit, detail=outcome,
                            metrics={"secs": round(time.monotonic() - t0, 1), **metrics})
                if sequence and not todo:
                    break
                if not sequence:
                    hour = datetime.now(timezone.utc).hour
                    time.sleep(max(0, min(span(rng, think(cfg, hour)), session_end - time.monotonic())))
            final = sequence or time.monotonic() >= end - 1
            lost = detector.lost
            detector.arm(None)
            if pix_timeout and final and not lost:
                # reported, not judged: the persona's own actions are over
                outcome, metrics = actions_mod.pix_topup(ctx.exit, pix_timeout)
                events.emit("pix_topup", "ok" if outcome == "ok" else "fail", exit=ctx.exit, detail=outcome, metrics=metrics)
            ok = client.disconnect(cfg.get("disconnect_timeout_s", 60))
            events.emit("disconnect", "ok" if ok else "fail", exit=ctx.exit)
            if sequence:
                break
    except KeyboardInterrupt:  # SIGTERM from a fleet stop or vm-run timeout: still leave a verdict behind
        events.emit("stopped", "infra", exit=ctx.exit, error="interrupted before the run's end")
    finally:
        stop.set()
        client.disconnect(60)
        if obscura:
            obscura.terminate()
    label, reasons, counts = verdict(report.read_events(out / "events.jsonl"), cfg.get("fail", {}))
    v = {"persona": name, "verdict": label, "reasons": reasons, "counts": counts, "seed": seed, "network": network,
         "exit_policy": exit_policy, "duration_s": duration, "host": os.environ.get("PERSONA_HOST") or None}
    (out / "verdict.json").write_text(json.dumps(v, indent=2) + "\n")
    report.write_persona(out, v)
    print(f"verdict {label} {'; '.join(reasons)} {counts}", flush=True)
    return label
