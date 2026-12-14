"""Persona actions. Each takes the run context and returns (outcome, metrics); outcome "ok" or a failure label."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

E2E = Path(__file__).resolve().parent.parent / "e2e"
URL_100M = os.environ.get("DOWNLOAD_URL", "https://cachefly.cachefly.net/100mb.test")
URL_1G = os.environ.get("DOWNLOAD_1G_URL", "https://fsn1-speed.hetzner.com/1GB.bin")
UBUNTU = os.environ.get("UBUNTU_RELEASES", "https://releases.ubuntu.com")
# The release gate's rule (e2e/aggregate.mjs): the tour passes when these sites load.
GATE_REQUIRED_SITES = os.environ.get("GATE_REQUIRED_SITES", "wikipedia,bbc,github,amazon").split(",")


def harness(ctx, name, **env):
    """Runs e2e/harness.mjs once; returns its JSON record (a fatal_error record when it left none)."""
    out = ctx.raw / f"{ctx.next_index():04d}-{name}.json"
    full_env = {**os.environ, "EXIT": ctx.exit, "OUTFILE": str(out), "CDP": ctx.cdp, "PING_TARGETS": "", **env}
    try:
        r = subprocess.run(["node", str(E2E / "harness.mjs")], env=full_env, capture_output=True, text=True,
                           timeout=ctx.cap(ctx.cfg.get("harness_timeout_s", 1800)))
        log = r.stdout + r.stderr
    except subprocess.TimeoutExpired:
        log = "harness timed out"
    out.with_suffix(".log").write_text(log)
    try:
        return json.loads(out.read_text())
    except (OSError, ValueError):
        return {"fatal_error": f"harness left no record: {log.strip().splitlines()[-1:] or ''}"}


def browse(ctx):
    site = ctx.rng.choice(ctx.cfg["sites"])
    rec = harness(ctx, f"browse-{site}", HARNESS_ACTION="visit", SITE=site)
    if rec.get("fatal_error"):
        return "error", {"site": site, "error": rec["fatal_error"]}
    nav = rec["navigations"][0]
    keys = ("http_status", "dcl_ms", "load_ms", "total_ms", "failed_responses", "request_failures", "error")
    return nav["outcome"], {"site": site, **{k: nav[k] for k in keys if k in nav}}


def crawl(ctx):
    hops = ctx.cfg.get("crawl_hops", 5)
    rec = harness(ctx, "crawl", HARNESS_ACTION="crawl", CRAWL_HOPS=str(hops))
    if rec.get("fatal_error"):
        return "error", {"error": rec["fatal_error"]}
    done = rec.get("crawl") or []
    ok = [h["ms"] for h in done if h["outcome"] == "ok"]
    metrics = {"hops": hops, "ok_hops": len(ok), "avg_ms": round(sum(ok) / len(ok)) if ok else None}
    bad = next((h for h in done if h["outcome"] != "ok"), None)
    if bad:
        return bad["outcome"], {**metrics, "error": bad.get("error")}
    return ("ok" if len(ok) == hops else "short"), metrics


def classify(rc, code, size):
    """As e2e/download.sh: a --max-time abort with zero bytes is a stall, not a partial success."""
    if rc == 0:
        return "ok" if code == 200 else f"http:{code}"
    if rc == 28:
        return "truncated" if size > 0 else "stalled"
    return f"error:{rc}"


def curl_download(url, max_time):
    try:
        r = subprocess.run(["curl", "-sS", "-o", "/dev/null", "--max-time", str(max_time), "-w", "%{json}", url],
                           capture_output=True, text=True, timeout=max_time + 30)
        rc, w = r.returncode, json.loads(r.stdout or "{}")
    except (subprocess.TimeoutExpired, ValueError):
        rc, w = 28, {}
    size = int(w.get("size_download") or 0)
    outcome = classify(rc, int(w.get("http_code") or 0), size)
    return outcome, {"bytes": size, "mbps": round(float(w.get("speed_download") or 0) * 8 / 1e6, 2),
                     "secs": round(float(w.get("time_total") or 0), 1), "http_version": w.get("http_version"),
                     "ttfb_s": w.get("time_starttransfer")}


def http_1g(ctx):
    return curl_download(URL_1G, ctx.cap(ctx.cfg.get("http_1g_max_s", 1800)))


def http_parallel(ctx):
    n, max_s = ctx.cfg.get("parallel", 4), ctx.cap(ctx.cfg.get("http_parallel_max_s", 900))
    with ThreadPoolExecutor(n) as pool:
        runs = list(pool.map(lambda _: curl_download(URL_100M, max_s), range(n)))
    bad = [o for o, _ in runs if o != "ok"]
    return (bad[0] if bad else "ok"), {"transfers": n, "mbps_total": round(sum(m["mbps"] for _, m in runs), 2),
                                       "mbps_each": [m["mbps"] for _, m in runs], "outcomes": [o for o, _ in runs]}


# [#0be1c1 1.7MiB/3.7GiB(0%) CN:1 SD:0 DL:84KiB ETA:13h6m6s]
SUMMARY = re.compile(r"\[#\w+ (\S+)/(\S+)\((\d+)%\) CN:(\d+)(?: SD:\d+)?(?: DL:(\S+?))?(?: ETA:\S+)?\]")
UNITS = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3}


def to_bytes(s):
    m = re.fullmatch(r"([\d.]+)(B|KiB|MiB|GiB)", s or "")
    return float(m.group(1)) * UNITS[m.group(2)] if m else 0.0


def latest_iso(sums, flavour):
    """The newest <flavour> ISO in a SHA256SUMS file: (name, sha256), or None."""
    isos = re.findall(rf"^([0-9a-f]{{64}}) \*?(ubuntu-[\d.]+-{flavour}\.iso)$", sums, re.M)
    if not isos:
        return None
    sha, name = max(isos, key=lambda x: [int(p) for p in re.findall(r"\d+", x[1])])
    return name, sha


def torrent(ctx):
    """The newest Ubuntu ISO over BitTorrent through the tunnel, checked against SHA256SUMS, then deleted."""
    base = f"{UBUNTU}/{ctx.cfg.get('ubuntu_series', 'noble')}"
    try:
        sums = urllib.request.urlopen(f"{base}/SHA256SUMS", timeout=60).read().decode()
    except OSError as e:
        return "error", {"error": f"SHA256SUMS: {e}"}
    found = latest_iso(sums, ctx.cfg.get("ubuntu_flavour", "live-server-amd64"))
    if not found:
        return "error", {"error": "no ISO in SHA256SUMS"}
    name, sha = found
    work = Path(os.environ.get("TORRENT_WORK_DIR") or ctx.out / "torrent-work")  # 3.7 GiB: keep it off shares
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir()
    cmd = ["aria2c", f"--dir={work}", "--seed-time=0", f"--max-upload-limit={ctx.cfg.get('upload_limit', '1M')}",
           "--file-allocation=none", "--follow-torrent=mem", f"--bt-stop-timeout={int(ctx.stall_s)}",
           "--summary-interval=10", "--console-log-level=warn", "--show-console-readout=false",
           f"{base}/{name}.torrent"]
    t0, rates, peers, timed_out = time.monotonic(), [], [], False
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as p:
        cap = ctx.cap(ctx.cfg.get("torrent_max_s", 3600))
        for line in p.stdout:
            m = SUMMARY.search(line)
            if m:
                peers.append(int(m.group(4)))
                rates.append(to_bytes(m.group(5)))
            if time.monotonic() - t0 > cap:
                p.kill()
                timed_out = True
                break
        p.wait()
    secs = time.monotonic() - t0
    iso = work / name
    metrics = {"iso": name, "secs": round(secs), "peak_mbps": round(max(rates, default=0) * 8 / 1e6, 2),
               "max_peers": max(peers, default=0), "rc": p.returncode}
    if iso.exists() and not (work / f"{name}.aria2").exists():
        digest = hashlib.sha256()
        with open(iso, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                digest.update(chunk)
        size = iso.stat().st_size
        metrics.update(bytes=size, avg_mbps=round(size * 8 / secs / 1e6, 2))
        outcome = "ok" if digest.hexdigest() == sha else "checksum"
    else:
        outcome = "timeout" if timed_out else "stalled" if p.returncode in (0, 7) else f"error:{p.returncode}"
    shutil.rmtree(work, ignore_errors=True)
    return outcome, metrics


def tour(ctx):
    """The release-gate tour (e2e/run.sh): the whole harness pass, then 100 MB pulls; judged by its site rule."""
    rec = harness(ctx, "tour", HARNESS_ACTION="tour", PING_TARGETS=os.environ.get("PING_TARGETS", "1.1.1.1,10.128.0.1"),
                  YT_VIDEO_INDEX=str(ctx.rng.randrange(1000)),
                  **({"SPEEDTEST_RUNS": "1", "DOWNLOAD_SECS": "20", "UPLOAD_SECS": "10", "CRAWL_HOPS": "2"}
                     if ctx.cfg.get("quick") else {}))
    downloads, deadline = [], time.monotonic() + ctx.cfg.get("download_window_s", 840)
    for i in range(ctx.cfg.get("download_runs", 1 if ctx.cfg.get("quick") else 3)):
        if i:
            time.sleep(15)
        left = ctx.cap(int(deadline - time.monotonic()))
        downloads.append(curl_download(URL_100M, left) if left > 10 else ("window-exhausted", {}))
    navs = rec.get("navigations") or []
    reasons = [rec["fatal_error"]] if rec.get("fatal_error") else [
        f"{label}: {n['outcome'] if n else 'not visited'}" for label in GATE_REQUIRED_SITES
        for n in [next((x for x in navs if x["label"] == label), None)] if not n or n["outcome"] != "ok"]
    metrics = {"navs_ok": sum(n["outcome"] == "ok" for n in navs), "navs": len(navs),
               "crawl_ok": sum(h["outcome"] == "ok" for h in rec.get("crawl") or []),
               "speedtest_down_mbps": [s["download"].get("mbps") for s in rec.get("speedtests") or []],
               "downloads": [{"outcome": o, **m} for o, m in downloads], "reasons": reasons}
    return ("ok" if not reasons else "gate"), metrics


ACTIONS = {f.__name__: f for f in (browse, crawl, http_1g, http_parallel, torrent, tour)}
BROWSER_ACTIONS = {"browse", "crawl", "tour"}
