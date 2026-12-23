"""Persona actions. Each takes the run context and returns (outcome, metrics); outcome "ok" or a failure label."""
import base64
import hashlib
import json
import os
import re
import shutil
import socket
import ssl
import struct
import subprocess
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from pathlib import Path
from urllib.parse import urljoin, urlparse

from . import client

E2E = Path(__file__).resolve().parent.parent / "e2e"
URL_100M = os.environ.get("DOWNLOAD_URL", "https://cachefly.cachefly.net/100mb.test")
URL_1G = os.environ.get("DOWNLOAD_1G_URL", "https://fsn1-speed.hetzner.com/1GB.bin")
UBUNTU = os.environ.get("UBUNTU_RELEASES", "https://releases.ubuntu.com")
UBUNTU_IMAGE = os.environ.get("UBUNTU_IMAGE_URL", "")  # empty: the newest live-server ISO under UBUNTU
PIX_TOPUP_URL = os.environ.get("PIX_TOPUP_URL", "https://cdimage.ubuntu.com/ubuntu/releases/24.04/release/"
                               "ubuntu-24.04.5-preinstalled-server-arm64+raspi.img.xz")
# The exit recovers a 4096x(32+79) share chunk once 3584*111 + 32*512 shares are out; fewer packets pay it nothing.
PIX_PAID_PACKETS = 414_208
HLS = os.environ.get("HLS_URL", "https://test-streams.mux.dev/x36xhzz/x36xhzz.m3u8")
UPLOAD_URL = os.environ.get("UPLOAD_URL", "https://speed.cloudflare.com/__up")
HEARTBEAT_URL = os.environ.get("HEARTBEAT_URL", "https://www.gstatic.com/generate_204")
WS_URL = os.environ.get("WS_URL", "wss://echo.websocket.org/")
CHATTY_URLS = ["https://www.gstatic.com/generate_204", "https://www.cloudflare.com/cdn-cgi/trace",
               "https://www.google.com/robots.txt", "https://en.wikipedia.org/robots.txt", "https://github.com/robots.txt",
               "https://www.bbc.co.uk/robots.txt", "https://www.amazon.com/robots.txt"]
DNS_DOMAINS = ["google.com", "wikipedia.org", "github.com", "bbc.co.uk", "amazon.com", "cloudflare.com", "reddit.com",
               "youtube.com", "cnn.com", "microsoft.com", "apple.com", "netflix.com"]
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
    return curl_result(rc, w)


def curl_result(rc, w):
    size = int(w.get("size_download") or 0)
    outcome = classify(rc, int(w.get("http_code") or 0), size)
    return outcome, {"bytes": size, "mbps": round(float(w.get("speed_download") or 0) * 8 / 1e6, 2),
                     "secs": round(float(w.get("time_total") or 0), 1), "http_version": w.get("http_version"),
                     "ttfb_s": w.get("time_starttransfer")}


def pix_topup(exit_id, max_s, poll_s=10):
    """Downloads until the session's first PIX chunk is far enough for the exit to collect it, at most max_s."""
    t0 = time.monotonic()
    before = packets = client.pix_packets()
    outcome, curl = "ok", None
    try:
        while packets is None or packets < PIX_PAID_PACKETS:
            if time.monotonic() - t0 >= max_s:
                outcome = "no_counter" if packets is None else "short"
                break
            st = client.status()
            if st is not None and client.connected_to(st) != exit_id:
                outcome = "dropped"
                break
            if curl is None or curl.poll() is not None:
                curl = subprocess.Popen(["curl", "-sS", "-o", "/dev/null", PIX_TOPUP_URL])
            time.sleep(poll_s)
            packets = client.pix_packets()
    finally:
        if curl:
            curl.kill()
            curl.wait()
    return outcome, {"secs": round(time.monotonic() - t0, 1), "packets_before": before, "packets": packets,
                     "packets_needed": PIX_PAID_PACKETS}


def http_1g(ctx):
    return curl_download(URL_1G, ctx.cap(ctx.cfg.get("http_1g_max_s", 1800)))


def http_parallel(ctx):
    n, max_s = ctx.cfg.get("parallel", 4), ctx.cap(ctx.cfg.get("http_parallel_max_s", 900))
    with ThreadPoolExecutor(n) as pool:
        runs = list(pool.map(lambda _: curl_download(URL_100M, max_s), range(n)))
    bad = [o for o, _ in runs if o != "ok"]
    return (bad[0] if bad else "ok"), {"transfers": n, "mbps_total": round(sum(m["mbps"] for _, m in runs), 2),
                                       "mbps_each": [m["mbps"] for _, m in runs], "outcomes": [o for o, _ in runs]}


def ubuntu_image(ctx):
    """An Ubuntu image over HTTPS (`ubuntu_image`, default the newest 4 GB live-server ISO), hashed as it streams and
    checked against SHA256SUMS, nothing on disk. Big on purpose: a long pull spends the client's PIX allocation, so it
    has to allocate again mid-transfer. Judged on progress: still moving bytes when the time runs out is ok."""
    url = ctx.cfg.get("ubuntu_image") or UBUNTU_IMAGE or f"{UBUNTU}/{ctx.cfg.get('ubuntu_series', 'noble')}/"
    base, name = url.rsplit("/", 1)
    try:
        sums = urllib.request.urlopen(f"{base}/SHA256SUMS", timeout=60).read().decode()
    except OSError as e:
        return "error", {"image": name, "error": f"SHA256SUMS: {e}"}
    if name:
        m = re.search(rf"^([0-9a-f]{{64}}) \*?{re.escape(name)}$", sums, re.M)
        found = (name, m.group(1)) if m else None
    else:
        found = latest_iso(sums, ctx.cfg.get("ubuntu_flavour", "live-server-amd64"))
    if not found:
        return "error", {"image": name, "error": "not in SHA256SUMS"}
    name, sha = found
    url, max_s, digest = f"{base}/{name}", ctx.cap(ctx.cfg.get("ubuntu_image_max_s", 10800)), hashlib.sha256()
    stall = ["--speed-limit", "1", "--speed-time", str(int(ctx.stall_s))]
    with subprocess.Popen(["curl", "-sS", "--max-time", str(max_s), *stall, "-w", "%{stderr}%{json}", url],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as p:
        for chunk in iter(lambda: p.stdout.read(1 << 20), b""):
            digest.update(chunk)
        err = p.stderr.read().decode(errors="replace")
    try:
        w = json.loads(err[err.index("{"):])
    except ValueError:
        w = {}
    outcome, metrics = curl_result(p.returncode, w)
    if p.returncode == 28 and metrics["bytes"]:
        # curl's rc 28 is both limits: --max-time (out of time, still moving) and --speed-time (stalled)
        outcome = "ok" if metrics["secs"] >= max_s - 5 else "stalled"
    elif outcome == "ok" and digest.hexdigest() != sha:
        outcome = "checksum"
    return outcome, {"image": name, "complete": p.returncode == 0, **metrics}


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


def retry_required_sites(ctx, navs):
    """Visits each required site that didn't load once more, as a user would reload it: {label: outcome}."""
    loaded = {n["label"] for n in navs if n["outcome"] == "ok"}
    retried = {}
    for site in GATE_REQUIRED_SITES:
        if site not in loaded:
            rec = harness(ctx, f"retry-{site}", HARNESS_ACTION="visit", SITE=site)
            retried[site] = "error" if rec.get("fatal_error") else rec["navigations"][0]["outcome"]
    return retried


def tour(ctx):
    """The release-gate tour (e2e/run.sh): the whole harness pass, then 100 MB pulls; judged by its site rule,
    after one retry of a required site that didn't load."""
    rec = harness(ctx, "tour", HARNESS_ACTION="tour", PING_TARGETS=os.environ.get("PING_TARGETS", "1.1.1.1,10.128.0.1"),
                  YT_VIDEO_INDEX=str(ctx.rng.randrange(1000)),
                  **({"SPEEDTEST_RUNS": "1", "DOWNLOAD_SECS": "20", "UPLOAD_SECS": "10", "CRAWL_HOPS": "2"}
                     if ctx.cfg.get("quick") else {}))
    navs = rec.get("navigations") or []
    retried = {} if rec.get("fatal_error") else retry_required_sites(ctx, navs)
    downloads, deadline = [], time.monotonic() + ctx.cfg.get("download_window_s", 840)
    for i in range(ctx.cfg.get("download_runs", 1 if ctx.cfg.get("quick") else 3)):
        if i:
            time.sleep(15)
        left = ctx.cap(int(deadline - time.monotonic()))
        downloads.append(curl_download(URL_100M, left) if left > 10 else ("window-exhausted", {}))
    reasons = [rec["fatal_error"]] if rec.get("fatal_error") else [
        f"{site}: {outcome} on the retry" for site, outcome in retried.items() if outcome != "ok"]
    metrics = {"navs_ok": sum(n["outcome"] == "ok" for n in navs), "navs": len(navs), "retried": retried,
               "crawl_ok": sum(h["outcome"] == "ok" for h in rec.get("crawl") or []),
               "speedtest_down_mbps": [s["download"].get("mbps") for s in rec.get("speedtests") or []],
               "downloads": [{"outcome": o, **m} for o, m in downloads], "reasons": reasons}
    return ("ok" if not reasons else "gate"), metrics


def fetch(url, timeout=30):
    # Wikipedia refuses urllib's default User-Agent
    req = urllib.request.Request(url, headers={"User-Agent": "gnosis-vpn-testenv-persona/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def hls_segments(url, kbps):
    """[(secs, url)] of the variant with the highest bandwidth at or below kbps (else the lowest)."""
    text = fetch(url).decode()
    variants = re.findall(r"#EXT-X-STREAM-INF:.*?BANDWIDTH=(\d+).*\n(\S+)", text)
    if variants:
        fits = [v for v in variants if int(v[0]) <= kbps * 1000]
        bw, uri = max(fits, key=lambda v: int(v[0])) if fits else min(variants, key=lambda v: int(v[0]))
        url = urljoin(url, uri)
        text = fetch(url).decode()
    return [(float(d), urljoin(url, u)) for d, u in re.findall(r"#EXTINF:([\d.]+).*\n(\S+)", text)]


def stream(ctx):
    """A player on an HLS VOD at a fixed bitrate: starts after stream_buffer_s of media, keeps at most 30 s ahead.
    A segment that lands after the buffer ran dry is an underrun; the player stalls for as long."""
    play_s = ctx.cap(ctx.cfg.get("stream_s", 300))
    buffer_s = ctx.cfg.get("stream_buffer_s", 10)
    try:
        segs = hls_segments(HLS, ctx.cfg.get("stream_kbps", 2500))
    except (OSError, ValueError) as e:
        return "error", {"error": f"playlist: {e}"}
    if not segs:
        return "error", {"error": "playlist has no segments"}
    t0 = time.monotonic()
    media = got = 0.0
    started = stalled = None
    underruns, n, fetch_s = 0, 0, 0.0
    while started is None or time.monotonic() - started - stalled < play_s:
        if time.monotonic() >= ctx.end:
            return "cut", {"segments": n, "underruns": underruns}
        if started is not None:
            ahead = media - (time.monotonic() - started - stalled)
            if ahead > 30:
                time.sleep(ahead - 30)
        secs, url = segs[n % len(segs)]
        f0 = time.monotonic()
        try:
            got += len(fetch(url))
        except OSError as e:
            return "error", {"segments": n, "underruns": underruns, "error": f"segment {n}: {e}"}
        now = time.monotonic()
        fetch_s += now - f0
        if started is not None and (dry := (now - started - stalled) - media) > 0:
            underruns += 1
            stalled += dry
        media += secs
        n += 1
        if started is None and media >= buffer_s:
            started, stalled = now, 0.0
            startup_s = now - t0
    metrics = {"segments": n, "underruns": underruns, "rebuffer_s": round(stalled, 1), "startup_s": round(startup_s, 1),
               "mbps": round(got * 8 / fetch_s / 1e6, 2) if fetch_s else None}
    return ("ok" if underruns <= ctx.cfg.get("stream_max_underruns", 0) else "underrun"), metrics


def upload(ctx):
    """A large POST of upload_mb (a sparse file: no disk); no progress for `stall` aborts it as a stall."""
    mb = ctx.cfg.get("upload_mb", 200)
    src = ctx.out / "upload.bin"
    with open(src, "wb") as f:
        f.truncate(mb * 1_000_000)
    max_s = ctx.cap(ctx.cfg.get("upload_max_s", 900))
    try:
        r = subprocess.run(["curl", "-sS", "-o", "/dev/null", "-X", "POST", "-H", "Expect:", "-H",
                            "Content-Type: application/octet-stream", "-T", str(src), "--max-time", str(max_s),
                            "--speed-limit", "1", "--speed-time", str(int(ctx.stall_s)), "-w", "%{json}", UPLOAD_URL],
                           capture_output=True, text=True, timeout=max_s + 30)
        rc, w = r.returncode, json.loads(r.stdout or "{}")
    except (subprocess.TimeoutExpired, ValueError):
        rc, w = 28, {}
    finally:
        src.unlink(missing_ok=True)
    size = int(w.get("size_upload") or 0)
    return classify(rc, int(w.get("http_code") or 0), size), {
        "bytes": size, "mbps": round(float(w.get("speed_upload") or 0) * 8 / 1e6, 2),
        "secs": round(float(w.get("time_total") or 0), 1)}


def heartbeat(timeout=5):
    """ms of one tiny HTTPS request through the tunnel, or None."""
    t0 = time.monotonic()
    try:
        fetch(HEARTBEAT_URL, timeout)
    except OSError:
        return None
    return round((time.monotonic() - t0) * 1000)


def ws_frame(opcode, payload):
    """A client frame: masked, as RFC 6455 requires."""
    mask = os.urandom(4)
    n = len(payload)
    head = bytes([0x80 | opcode]) + (bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + struct.pack(">H", n))
    return head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload))


def ws_read(f):
    """(opcode, payload) of the next server frame (unmasked), from the socket's buffered reader."""
    def exact(k):
        buf = f.read(k)
        if len(buf) < k:
            raise ConnectionError("closed")
        return buf
    b0, b1 = exact(2)
    n = b1 & 0x7F
    n = struct.unpack(">H", exact(2))[0] if n == 126 else struct.unpack(">Q", exact(8))[0] if n == 127 else n
    return b0 & 0x0F, exact(n)


def ws_echo(url, stop, every, res):
    """One WebSocket held open, echoing a message every `every` s; res gets pings, rtt_ms and the drop reason."""
    u = urlparse(url)
    try:
        tls = ssl.create_default_context()
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        sock = tls.wrap_socket(socket.create_connection((u.hostname, u.port or 443), 10), server_hostname=u.hostname)
        sock.settimeout(10)
        key = base64.b64encode(os.urandom(16)).decode()
        sock.sendall(f"GET {u.path or '/'} HTTP/1.1\r\nHost: {u.hostname}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                     f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode())
        f = sock.makefile("rb")  # buffered: a frame sent right behind the handshake is not lost
        status = f.readline()
        if b" 101 " not in status:
            raise ConnectionError(status.decode(errors="replace").strip() or "closed during handshake")
        while f.readline() not in (b"\r\n", b""):
            pass
        n = 0
        while not stop.wait(0 if n == 0 else every):
            msg = f"persona {n}".encode()
            t0 = time.monotonic()
            sock.sendall(ws_frame(1, msg))
            while True:
                op, data = ws_read(f)
                if op == 8:
                    raise ConnectionError("server closed")
                if op == 9:
                    sock.sendall(ws_frame(10, data))
                if op == 1 and data == msg:
                    break
            res["rtt_ms"].append(round((time.monotonic() - t0) * 1000))
            n += 1
        sock.close()
    except (OSError, ConnectionError, ValueError) as e:
        res["drop"] = repr(e)[:200]


def resolve(pool, host):
    """True when the resolver answered (an address or NXDOMAIN), False on a timeout or a server failure."""
    try:
        pool.submit(socket.getaddrinfo, host, 443).result(timeout=10)
    except socket.gaierror as e:
        return e.errno in (socket.EAI_NONAME, getattr(socket, "EAI_NODATA", socket.EAI_NONAME))
    except (FutureTimeout, OSError):
        return False
    return True


def chatty(ctx):
    """chatty_s of small HTTPS requests and DNS lookups (a random label each: no cache hits) beside one WebSocket.
    Fail: the WebSocket drops, dns_burst lookups fail in a row, or more than 10 % of the requests fail."""
    end = time.monotonic() + ctx.cap(ctx.cfg.get("chatty_s", 120))
    stop, ws = threading.Event(), {"rtt_ms": [], "drop": None}
    t = threading.Thread(target=ws_echo, args=(WS_URL, stop, ctx.cfg.get("ws_ping_s", 10), ws), daemon=True)
    t.start()
    req = req_fail = dns = dns_fail = run = worst = 0
    with ThreadPoolExecutor(2) as pool:
        while time.monotonic() < end and not ws["drop"]:
            host = f"p{ctx.rng.randrange(1 << 30):x}.{ctx.rng.choice(DNS_DOMAINS)}"
            ok = resolve(pool, host)
            dns, dns_fail, run = dns + 1, dns_fail + (not ok), 0 if ok else run + 1
            worst = max(worst, run)
            req += 1
            try:
                fetch(ctx.rng.choice(CHATTY_URLS), 10)
            except OSError:
                req_fail += 1
            time.sleep(ctx.rng.uniform(0.2, 2))
        stop.set()
        t.join(15)
    rtt = sorted(ws["rtt_ms"])
    metrics = {"requests": req, "requests_failed": req_fail, "dns": dns, "dns_failed": dns_fail, "dns_worst_run": worst,
               "ws_pings": len(rtt), "ws_rtt_p50_ms": rtt[len(rtt) // 2] if rtt else None, "error": ws["drop"]}
    if ws["drop"]:
        return "ws_drop", metrics
    if worst >= ctx.cfg.get("dns_burst", 3):
        return "dns_burst", metrics
    return ("ok" if req_fail <= 0.1 * req else "requests"), metrics


def idle(ctx):
    """Connected and idle for idle_s with a heartbeat every heartbeat_s; heartbeat_fail misses in a row is a dead
    tunnel (silent death, SURBs run out), which ends the action."""
    end = time.monotonic() + ctx.cap(ctx.cfg.get("idle_s", 1800))
    every, dead_after = ctx.cfg.get("heartbeat_s", 30), ctx.cfg.get("heartbeat_fail", 3)
    ms, missed, run = [], 0, 0
    while time.monotonic() < end:
        hb = heartbeat()
        missed, run = missed + (hb is None), 0 if hb is not None else run + 1
        if hb is not None:
            ms.append(hb)
        if run >= dead_after:
            return "dead", {"heartbeats": len(ms) + missed, "missed": missed}
        time.sleep(max(0, min(every, end - time.monotonic())))
    ms.sort()
    return "ok", {"heartbeats": len(ms) + missed, "missed": missed, "hb_p50_ms": ms[len(ms) // 2] if ms else None,
                  "hb_max_ms": ms[-1] if ms else None}


# Chaos: each breaks the tunnel on purpose and is judged on recovery: a heartbeat through it within chaos_recover_s.
# The detector is off meanwhile (the break is no drop of ours); a tunnel that does not come back is reconnected.
def recovered(ctx, since):
    deadline = since + ctx.cfg.get("chaos_recover_s", 180)
    while time.monotonic() < min(deadline, ctx.end):
        if heartbeat() is not None:
            return round(time.monotonic() - since, 1)
        time.sleep(2)
    return None


def chaos(ctx, breaks):
    ctx.detector.arm(None)
    try:
        why = breaks()
    finally:
        if client.connected_to(client.status()) != ctx.exit:
            client.connect(ctx.exit, 180, 150)
        ctx.detector.arm(ctx.exit)
    return why


def background_download(res):
    res["outcome"], m = curl_download(URL_100M, 120)
    res["mbps"] = m.get("mbps")


def switch_exit(ctx):
    """Mid-download, the user picks another exit (connect while connected, as the app switches)."""
    others = [e["id"] for e in client.ranked_exits(client.status()) if e["id"] != ctx.exit]
    if not others:
        return "infra", {"error": "no other routable exit"}
    to, metrics = ctx.rng.choice(others), {}

    def breaks():
        dl = {}
        t = threading.Thread(target=background_download, args=(dl,), daemon=True)
        t.start()
        time.sleep(ctx.rng.uniform(*ctx.cfg.get("switch_after_s", [5, 20])))
        t0 = time.monotonic()
        if client.ctl("connect", to) is None:
            return "switch_rejected"
        if not client.wait_for(lambda st: client.connected_to(st) == to, ctx.cap(150)):
            return "switch_timeout"
        ctx.exit = to
        metrics.update(to=to, switch_s=round(time.monotonic() - t0, 1), recover_s=recovered(ctx, t0))
        t.join(130)
        metrics.update(download=dl.get("outcome"), download_mbps=dl.get("mbps"))
        return "ok" if metrics["recover_s"] is not None else "no_recovery"
    return chaos(ctx, breaks), metrics


def reconnect(ctx):
    metrics = {}

    def breaks():
        t0 = time.monotonic()
        ok, why = client.connect(ctx.exit, ctx.cap(180), ctx.cap(150))
        metrics.update(connect_s=round(time.monotonic() - t0, 1), recover_s=recovered(ctx, t0) if ok else None)
        return "ok" if metrics["recover_s"] is not None else why or "no_recovery"
    return chaos(ctx, breaks), metrics


def worker_restart(ctx):
    """stop-client then start-client: the worker (hoprd inside) boots again and the session is set up anew."""
    metrics = {}

    def breaks():
        t0 = time.monotonic()
        client.ctl("stop-client")
        client.wait_for(lambda st: client.run_mode(st) == "not_running", 60)
        if not client.ensure_running(ctx.cfg.get("keepalive", "2h"), ctx.cap(ctx.cfg.get("worker_start_timeout_s", 600))):
            return "worker_not_back"
        t1 = time.monotonic()
        metrics["worker_s"] = round(t1 - t0, 1)
        ok, why = client.connect(ctx.exit, ctx.cap(300), ctx.cap(150))
        metrics["recover_s"] = recovered(ctx, t1) if ok else None  # from the worker being back: its boot is worker_s
        return "ok" if metrics["recover_s"] is not None else why or "no_recovery"
    return chaos(ctx, breaks), metrics


def uplink():
    """The interface of the main table's default route: the one the HOPR transport uses, not the tunnel."""
    r = subprocess.run(["ip", "-o", "route", "show", "default"], capture_output=True, text=True)
    return next((ln.split(" dev ")[1].split()[0] for ln in r.stdout.splitlines()
                 if " dev " in ln and not ln.split(" dev ")[1].startswith("wg")), None)


def netem(ctx):
    """netem_s of loss and delay on the uplink (sudo tc, persona-run.sh allows it), then recovery once it is lifted."""
    loss, delay = ctx.cfg.get("netem_loss", "5%"), ctx.cfg.get("netem_delay", "100ms")
    tc = ["sudo", "-n", "tc", "qdisc"]
    try:
        dev = uplink()
        rc = subprocess.run([*tc, "replace", "dev", dev, "root", "netem", "loss", loss, "delay", delay],
                            capture_output=True).returncode if dev else 1
    except OSError:
        dev, rc = None, 1
    if rc:
        return "infra", {"error": f"cannot apply netem on {dev}"}
    metrics = {"dev": dev, "loss": loss, "delay": delay}
    try:
        end, ms = time.monotonic() + ctx.cap(ctx.cfg.get("netem_s", 60)), []
        while time.monotonic() < end:
            ms.append(heartbeat(10))
            time.sleep(5)
        metrics["during_ok"] = f"{sum(x is not None for x in ms)}/{len(ms)}"
    finally:
        subprocess.run([*tc, "del", "dev", dev, "root"], capture_output=True)
    metrics["recover_s"] = recovered(ctx, time.monotonic())
    return ("ok" if metrics["recover_s"] is not None else "no_recovery"), metrics


ACTIONS = {f.__name__: f for f in (browse, crawl, http_1g, http_parallel, ubuntu_image, torrent, tour, stream, upload, chatty,
                                       idle, switch_exit, reconnect, worker_restart, netem)}
BROWSER_ACTIONS = {"browse", "crawl", "tour"}
