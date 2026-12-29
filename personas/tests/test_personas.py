"""Offline tests of the persona runtime: no client, no network."""
import json
import random
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from personas import actions, client, report, runtime

HERE = Path(__file__).resolve().parent


def dest(id, state="routable", pct=100, probe=None):
    rh = {"state": {"type": state}, "percent_of_best": pct}
    if probe is not None:
        rh["quick_probe"] = probe
    return {"destination": {"id": id}, "route_health": rh}


def slots(n):
    return {"load": {"slots": {"available": n}}}


def test_durations():
    assert runtime.seconds("90s") == 90
    assert runtime.seconds("1h30m") == 5400
    assert runtime.seconds(20) == 20
    with pytest.raises(ValueError):
        runtime.seconds("soon")


def test_the_same_seed_picks_the_same_actions():
    def picks(seed):
        rng = random.Random(seed)
        return [runtime.pick(rng, {"browse": 6, "crawl": 3}) for _ in range(20)]

    assert picks(7) == picks(7)
    assert set(picks(7)) == {"browse", "crawl"}


def test_exits_rank_as_the_apps_auto():
    st = {"destinations": [
        dest("zeta", pct=95),
        dest("alpha", pct=91),
        dest("full", pct=99, probe={"type": "checked", **slots(0)}),
        dest("probing", pct=70, probe={"type": "checking", "last": slots(2)}),
        dest("down", state="not_routable"),
        dest("ungraded", pct=None),
    ]}
    assert [e["id"] for e in client.ranked_exits(st)] == ["alpha", "zeta", "probing"]
    scored = lambda id, score, state="routable": {"destination": {"id": id},  # noqa: E731
                                                  "route_health": {"state": {"type": state}, "quality": {"score": score}}}
    st = {"destinations": [scored("berlin", 72), scored("paris", 88), scored("oslo", 90, "check_failed"), dest("old", pct=None)]}
    assert [e["id"] for e in client.ranked_exits(st)] == ["paris", "berlin"]  # protocol 11: highest score first


def test_route_state_names_unrecoverable_reasons():
    st = {"destinations": [{"destination": {"id": "x"},
                            "route_health": {"state": {"type": "unrecoverable", "reason": {"type": "not_allowed"}}}}]}
    assert client.route_state(st, "x") == "unrecoverable: not_allowed"
    assert client.route_state(st, "y") == "unknown"


def ev(action, outcome):
    return {"action": action, "outcome": outcome}


def test_verdicts():
    assert runtime.verdict([ev("connect", "ok"), ev("browse", "ok")], {})[0] == "PASS"
    assert runtime.verdict([ev("connect", "fallback"), ev("connect", "ok"), ev("tour", "ok")],
                           {"action_fail_rate": 0})[0] == "PASS"
    label, reasons, _ = runtime.verdict([ev("connect", "ok"), ev("tour", "fail")], {"action_fail_rate": 0})
    assert label == "FAIL" and "1/2 actions failed" in reasons[0]
    assert runtime.verdict([ev("connect", "ok"), ev("browse", "ok"), ev("session_drop", "fail")], {})[0] == "FAIL"
    assert runtime.verdict([ev("preflight", "infra")], {})[0] == "INCONCLUSIVE"
    assert runtime.verdict([], {})[0] == "INCONCLUSIVE"


class Sink:
    def __init__(self):
        self.seen = []

    def emit(self, action, outcome, **fields):
        self.seen.append(action)


def connected(exit_id):
    return {"connection": {"type": "connected", "destination": exit_id}}


def test_detector_reports_a_drop_once_and_gives_up_after_recover_s():
    sink = Sink()
    d = runtime.Detector(sink, stall_s=60, recover_s=120)
    d.arm("a")
    d.step(connected("a"), 1, 0)
    for t in range(2, 120, 2):
        d.step({"connection": {"type": "reconnecting"}}, 1, t)
    assert sink.seen == ["session_drop"] and not d.lost
    d.step({"connection": {"type": "disconnected"}}, 1, 124)
    assert sink.seen == ["session_drop", "session_lost"] and d.lost


def test_detector_keeps_a_session_the_client_recovered_in_place():
    sink = Sink()
    d = runtime.Detector(sink, stall_s=60, recover_s=120)
    d.arm("a")
    d.step(connected("a"), 1, 0)
    d.step({"connection": {"type": "reconnecting"}}, 1, 2)
    d.step(connected("a"), 1, 30)
    d.step({"connection": {"type": "reconnecting"}}, 1, 40)
    d.step(connected("a"), 1, 44)
    assert sink.seen == ["session_drop", "session_recovered"] * 2 and not d.lost


def test_detector_reports_flat_rx_only_while_an_action_runs():
    sink = Sink()
    d = runtime.Detector(sink, stall_s=60)
    d.arm("a")
    for t in range(0, 200, 2):     # idle, think time: flat rx is fine
        d.step(connected("a"), 5, t)
    d.busy = True
    for t in range(200, 400, 2):
        d.step(connected("a"), 5, t)
    assert sink.seen == ["rx_stall"]


def test_download_outcomes_match_download_sh():
    assert actions.classify(0, 200, 10) == "ok"
    assert actions.classify(0, 404, 10) == "http:404"
    assert actions.classify(28, 0, 5) == "truncated"
    assert actions.classify(28, 0, 0) == "stalled"
    assert actions.classify(6, 0, 0) == "error:6"


def test_the_newest_iso_is_torrented():
    sums = ("aa" * 32 + " *ubuntu-24.04.4-live-server-amd64.iso\n"
            + "bb" * 32 + " *ubuntu-24.04.5-live-server-amd64.iso\n"
            + "cc" * 32 + " *ubuntu-24.04.5.1-desktop-amd64.iso\n")
    assert actions.latest_iso(sums, "live-server-amd64") == ("ubuntu-24.04.5-live-server-amd64.iso", "bb" * 32)
    assert actions.latest_iso(sums, "wsl") is None


def test_the_ubuntu_image_streams_through_curl_and_is_checked_against_its_sha256sums(tmp_path, monkeypatch):
    import hashlib
    import io
    import os

    curl = tmp_path / "curl"
    curl.write_text("#!/bin/sh\nprintf image-bytes\n"
                    "printf '{\"http_code\":200,\"size_download\":11,\"speed_download\":1000,\"time_total\":%s}' "
                    "\"${FAKE_SECS:-0.1}\" >&2\nexit \"${FAKE_RC:-0}\"\n")
    curl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    sums = {"line": ""}
    monkeypatch.setattr(actions.urllib.request, "urlopen", lambda url, timeout: io.BytesIO(sums["line"].encode()))
    ctx = runtime.Ctx({"ubuntu_image": "https://x/noble/u.img"}, random.Random(1), tmp_path, "")

    sums["line"] = hashlib.sha256(b"image-bytes").hexdigest() + " *u.img\n"
    outcome, m = actions.ubuntu_image(ctx)
    assert outcome == "ok" and m["image"] == "u.img" and m["bytes"] == 11
    sums["line"] = "ab" * 32 + " *u.img\n"
    assert actions.ubuntu_image(ctx)[0] == "checksum"
    sums["line"] = "ab" * 32 + " *other.img\n"
    assert actions.ubuntu_image(ctx)[0] == "error"
    sums["line"] = (hashlib.sha256(b"image-bytes").hexdigest() + " *ubuntu-24.04.5-live-server-amd64.iso\n"
                    + "ab" * 32 + " *ubuntu-24.04.4-live-server-amd64.iso\n")
    outcome, m = actions.ubuntu_image(runtime.Ctx({}, random.Random(1), tmp_path, ""))
    assert outcome == "ok" and m["image"] == "ubuntu-24.04.5-live-server-amd64.iso"  # the newest ISO by default

    sums["line"] = hashlib.sha256(b"image-bytes").hexdigest() + " *u.img\n"
    timed = runtime.Ctx({"ubuntu_image": "https://x/noble/u.img", "ubuntu_image_max_s": 100}, random.Random(1), tmp_path, "")
    monkeypatch.setenv("FAKE_RC", "28")
    monkeypatch.setenv("FAKE_SECS", "100")
    outcome, m = actions.ubuntu_image(timed)
    assert outcome == "ok" and not m["complete"]  # out of time while still moving: progress is what counts
    monkeypatch.setenv("FAKE_SECS", "30")
    assert actions.ubuntu_image(timed)[0] == "stalled"  # curl's --speed-time gave up long before --max-time


def test_the_release_gate_launches_one_downloader_on_proxmox_then_basic_in_pairs():
    from personas import gvpn_e2e

    personas = runtime.load_personas(HERE.parent / "personas.toml")
    spec = gvpn_e2e.load_spec(HERE.parent / "fleets" / "gvpn-e2e-release-gate.toml", personas)
    runs = [(g["persona"], g["count"], g["geo_dispersion"]) for _, g in gvpn_e2e.launches(spec)]
    assert runs == [("downloader", 1, 0)] + [("basic", 2, 2)] * 10  # the downloader first: its pull spans the whole gate
    assert personas["downloader"]["sequence"] == ["ubuntu_image"] and personas["torrent"]["actions"] == {"torrent": 1}


def test_aria2_summary_line():
    m = actions.SUMMARY.search("[#0be1c1 1.7MiB/3.7GiB(0%) CN:12 SD:0 DL:2.5MiB ETA:13h6m6s]")
    assert m.group(4) == "12" and actions.to_bytes(m.group(5)) == 2.5 * 1024**2


def test_shipped_personas_load_and_unknown_actions_are_refused(tmp_path):
    assert {"basic", "browser", "downloader"} <= set(runtime.load_personas(HERE.parent / "personas.toml"))
    bad = tmp_path / "p.toml"
    bad.write_text('[x]\nactions = { fly = 1 }\nthink = ["1s", "2s"]\nsession = ["1m", "2m"]\n')
    with pytest.raises(ValueError, match="fly"):
        runtime.load_personas(bad)


@pytest.fixture
def fake_client(tmp_path, monkeypatch):
    monkeypatch.setattr(client, "CTL", [sys.executable, str(HERE / "fake_ctl.py")])
    monkeypatch.setenv("FAKE_CTL_STATE", str(tmp_path / "ctl-state.json"))
    monkeypatch.setattr(runtime.time, "sleep", lambda s: None)
    monkeypatch.setattr(client.time, "sleep", lambda s: None)
    ran = []
    monkeypatch.setitem(actions.ACTIONS, "tour", lambda ctx: (ran.append(ctx.exit), ("ok", {}))[1])
    return ran


@pytest.mark.parametrize("per_read, timeout, outcome, packets", [
    (500_000, 60, "ok", 1_000_000),   # the persona's own traffic was enough: no download
    (150_000, 60, "ok", 450_000),
    (1, 0.5, "short", None),
])
def test_the_last_session_downloads_until_the_exit_can_collect(fake_client, tmp_path, monkeypatch, per_read, timeout, outcome, packets):
    monkeypatch.setenv("FAKE_CTL_PACKETS", str(per_read))
    monkeypatch.setattr(actions, "PIX_TOPUP_URL", "file:///dev/null")
    cfg = {"sequence": ["tour"], "settle_s": 0, "quickprobe_top": 0}
    label = runtime.run("basic", cfg, duration=None, seed=1, exit_policy="auto", out=tmp_path / "o", network="t", pix_timeout=timeout)
    events = [json.loads(line) for line in (tmp_path / "o" / "events.jsonl").read_text().splitlines()]
    assert [e["action"] for e in events][-3:] == ["tour", "pix_topup", "disconnect"] and label == "PASS"
    assert events[-2]["detail"] == outcome and packets in (None, events[-2]["metrics"]["packets"])


def test_pix_topup_stops_when_the_session_is_gone(fake_client, monkeypatch):
    monkeypatch.setattr(actions, "PIX_TOPUP_URL", "file:///dev/null")
    assert actions.pix_topup("a", 60)[0] == "dropped"


def test_a_sequence_persona_falls_back_when_auto_pick_does_not_connect(fake_client, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_CTL_DEAD", "a")
    cfg = {"sequence": ["tour"], "settle_s": 0, "connect_timeout_s": 0, "dest_ready_timeout_s": 0, "quickprobe_top": 0,
           "fail": {"action_fail_rate": 0}}
    label = runtime.run("basic", cfg, duration=None, seed=1, exit_policy="auto", out=tmp_path / "out", network="t")
    events = [json.loads(line) for line in (tmp_path / "out" / "events.jsonl").read_text().splitlines()]
    assert [(e["action"], e["outcome"], e.get("exit")) for e in events] == [
        ("connect", "fallback", "a"), ("connect", "ok", "b"), ("tour", "ok", "b"), ("disconnect", "ok", "b")]
    assert fake_client == ["b"] and label == "PASS"
    assert json.loads((tmp_path / "out" / "verdict.json").read_text())["seed"] == 1
    csv_lines = (tmp_path / "out" / "results.csv").read_text().splitlines()
    assert csv_lines[0].startswith("ts,client,persona") and len(csv_lines) == 5
    assert "# Persona basic: PASS" in (tmp_path / "out" / "report.md").read_text()


def test_rows_carry_each_actions_throughput():
    def ev(action, outcome="ok", **m):
        return {"ts": "t", "client": "c", "persona": "p", "exit": "x", "action": action, "outcome": outcome,
                "metrics": m}

    rows = [report.to_row(e) for e in (
        ev("http_parallel", mbps_total=40.5, transfers=4, outcomes=["ok"] * 4),
        ev("torrent", avg_mbps=12.0, peak_mbps=30.0, iso="u.iso", max_peers=40),
        ev("tour", downloads=[{"outcome": "ok", "mbps": 10}, {"outcome": "stalled", "mbps": 0},
                              {"outcome": "ok", "mbps": 30}], navs_ok=9, navs=9),
        ev("browse", load_ms=812, site="bbc"),
        ev("connect", "fallback", secs=150))]
    assert [r["mbps"] for r in rows] == [40.5, 12.0, 20.0, None, None]
    assert rows[3]["load_ms"] == 812 and rows[3]["note"] == "bbc"
    md = "\n".join(report.sections(rows))
    assert "| p | http_parallel | 1 | 1 | 0 |" in md and "| x | 0 | 1 | 4 | 0 |" in md


def test_fleet_verdict():
    assert report.fleet_verdict(["PASS", "PASS"]) == "PASS"
    assert report.fleet_verdict(["PASS", "INCONCLUSIVE", "FAIL"]) == "FAIL"
    assert report.fleet_verdict(["PASS", "MISSING"]) == "INCONCLUSIVE"
    assert report.fleet_verdict([]) == "INCONCLUSIVE"


def test_spread_starts_client_i_at_rank_i(fake_client, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_CTL_EXITS", "a,b,c")
    events = runtime.Events(tmp_path / "events.jsonl")
    cfg = {"connect_timeout_s": 0, "dest_ready_timeout_s": 0}
    assert runtime.connect_auto(events, "spread:4", cfg) == "b"


def test_connects_stop_at_the_run_end_and_a_cut_one_is_not_judged(fake_client, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_CTL_EXITS", "a,b,c")
    now, calls = [0.0], []
    monkeypatch.setattr(runtime.time, "monotonic", lambda: now[0])

    def slow_miss(exit_id, ready, timeout):
        calls.append((exit_id, ready, timeout))
        now[0] += 150
        return False, "connect timeout"

    monkeypatch.setattr(runtime.client, "connect", slow_miss)
    events = runtime.Events(tmp_path / "events.jsonl")
    assert runtime.connect_auto(events, "auto", {}, end=100) is None
    assert calls == [("a", 100, 100)]
    evs = [json.loads(l) for l in (tmp_path / "events.jsonl").read_text().splitlines()]
    assert [e["outcome"] for e in evs if e["action"] == "connect"] == ["cut"]


def test_auto_quick_probes_the_top_exits_and_skips_one_that_fails(fake_client, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_CTL_EXITS", "a,b,c,d")
    monkeypatch.setenv("FAKE_CTL_QP_FAIL", "a")
    events = runtime.Events(tmp_path / "events.jsonl")
    assert runtime.connect_auto(events, "auto", {"connect_timeout_s": 0, "dest_ready_timeout_s": 0}) == "b"
    evs = [json.loads(l) for l in (tmp_path / "events.jsonl").read_text().splitlines()]
    assert [(e["exit"], e["outcome"]) for e in evs if e["action"] == "quickprobe"] == [("a", "fail"), ("b", "ok"), ("c", "ok")]
    assert runtime.verdict(evs, {})[2]["actions"] == 1  # a quick probe is not judged


def test_a_dead_browser_is_restarted_and_not_judged(fake_client, tmp_path, monkeypatch):
    class Proc:
        def __init__(self, rc):
            self.returncode = rc

        def poll(self):
            return self.returncode

        def terminate(self):
            pass

    started = [Proc(-6), Proc(None)]
    monkeypatch.setattr(runtime, "start_obscura", lambda out, port: started.pop(0))
    monkeypatch.setitem(actions.ACTIONS, "browse", lambda ctx: ("ok", {}))
    cfg = {"actions": {"browse": 1}, "think": ["0s", "0s"], "session": ["1h", "1h"], "settle_s": 0,
           "connect_timeout_s": 0, "dest_ready_timeout_s": 0, "quickprobe_top": 0}
    label = runtime.run("browser", cfg, duration=1, seed=1, exit_policy="auto", out=tmp_path / "o", network="t")
    events = report.read_events(tmp_path / "o" / "events.jsonl")
    assert [e["action"] for e in events].count("browser_restart") == 1 and not started
    assert label == "PASS"


def test_actions_are_capped_at_the_run_end_and_a_cut_one_is_not_judged(fake_client, tmp_path, monkeypatch):
    caps = []

    def long_tour(ctx):
        caps.append(ctx.cap(3600))
        if len(caps) == 1:
            return "ok", {}
        while time.monotonic() < ctx.end:  # runs into the end of the run, as a torrent would
            pass
        return "timeout", {}

    monkeypatch.setitem(actions.ACTIONS, "tour", long_tour)
    cfg = {"sequence": ["tour", "tour"], "settle_s": 0, "connect_timeout_s": 0, "dest_ready_timeout_s": 0}
    label = runtime.run("basic", cfg, duration=0.5, seed=1, exit_policy="auto", out=tmp_path / "o", network="t")
    events = report.read_events(tmp_path / "o" / "events.jsonl")
    assert [e["outcome"] for e in events if e["action"] == "tour"] == ["ok", "cut"]
    assert caps == [1, 1] and label == "PASS"
    assert runtime.verdict(events, {})[2]["cut"] == 1


def test_an_interrupted_run_still_writes_an_inconclusive_verdict(fake_client, tmp_path, monkeypatch):
    def interrupted(ctx):
        raise KeyboardInterrupt

    monkeypatch.setitem(actions.ACTIONS, "tour", interrupted)
    cfg = {"sequence": ["tour"], "settle_s": 0, "connect_timeout_s": 0, "dest_ready_timeout_s": 0}
    label = runtime.run("basic", cfg, duration=None, seed=1, exit_policy="auto", out=tmp_path / "o", network="t")
    assert label == "INCONCLUSIVE" and (tmp_path / "o" / "report.md").exists()


def test_a_gvpn_e2e_group_becomes_one_run_with_the_persona_in_its_env():
    from personas import gvpn_e2e

    personas = runtime.load_personas(HERE.parent / "personas.toml")
    spec = gvpn_e2e.load_spec(HERE.parent / "fleets" / "gvpn-e2e-one-each.toml", personas)
    cmd = gvpn_e2e.command(spec, spec["group"][2], "gvpn-e2e-run", Path("res"))
    env = dict(kv.split("=", 1) for kv in cmd[cmd.index("--client-env") + 1].split(","))
    assert env["PERSONA"] == "downloader" and env["PERSONA_DURATION"] == "20m" and env["TESTENV_REF"]
    assert env["GNOSISVPN_HOPR_BLOKLI_URL"].startswith("https://")
    assert cmd[cmd.index("--clients") + 1] == "1" and "--lifetime" not in cmd  # the workflow's 2 h covers 20 min
    long = gvpn_e2e.command({**spec, "duration": "4h"}, spec["group"][2], "x", Path("r"))
    assert long[long.index("--lifetime") + 1] == "5h"
    short = gvpn_e2e.command({**spec, "lifetime": "1h"}, spec["group"][2], "x", Path("r"))
    assert short[short.index("--lifetime") + 1] == "1h"
    assert len(gvpn_e2e.STEP.read_text()) <= 8000  # the workflow's limit per script
    assert [len(gvpn_e2e.launches(spec)), len(gvpn_e2e.launches({**spec, "stagger": "1m"}))] == [3, 3]
    mix = {**spec, "stagger": "15s", "group": [{"persona": "browser", "count": 3}, {"persona": "basic"}]}
    assert [(i, g["count"]) for i, g in gvpn_e2e.launches(mix)] == [(0, 1), (0, 1), (0, 1), (1, 1)]
    with pytest.raises(ValueError, match="TESTENV_REF"):
        gvpn_e2e.command({**spec, "testenv_ref": "main,PERSONA=x"}, spec["group"][2], "gvpn-e2e-run", Path("res"))


def test_collect_reads_each_vms_results_from_its_run_out(tmp_path):
    import base64
    import io
    import tarfile

    from personas import gvpn_e2e

    def run_out(verdict, events):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name, data in (("verdict.json", json.dumps(verdict)), ("events.jsonl", events), ("worker.log.gz", "w"),
                               ("a/../../escaped", "x")):
                info = tarfile.TarInfo(name)
                info.size = len(data.encode())
                tar.addfile(info, io.BytesIO(data.encode()))
        return f"log\n{gvpn_e2e.BEGIN}\n{base64.b64encode(buf.getvalue()).decode()}\n{gvpn_e2e.END}\n"

    ev = json.dumps({"ts": "t", "client": "vm", "persona": "browser", "exit": "x", "action": "browse",
                     "outcome": "ok", "metrics": {"load_ms": 900}}) + "\n"
    half_written = '{"phases": {"run"'
    for i, (label, text, summary) in enumerate([("PASS", None, None), (None, "cut off, no block", None),
                                                ("PASS", None, half_written)]):
        d = tmp_path / "gvpn-e2e-abc" / f"vm-{i}" / "results"
        d.mkdir(parents=True)
        (d / "run.out").write_text(text or run_out({"persona": "browser", "verdict": label, "seed": 3, "counts": {}}, ev))
        (d / "summary.json").write_text(summary or json.dumps({"phases": {"run": {"exit": 0 if label else 1}}}))
    (tmp_path / "gvpn-e2e-def" / "vm-0" / "results").mkdir(parents=True)  # pre_run failed: no run.out
    (tmp_path / "gvpn-e2e-def" / "vm-0" / "results" / "summary.json").write_text(
        json.dumps({"phases": {"pre_run": {"exit": 100}, "run": {"exit": "skipped"}}}))
    rc = gvpn_e2e.collect(tmp_path, {"network": "t", "group": [{"persona": "browser", "count": 5}]})
    md = (tmp_path / "fleet-report.md").read_text()
    assert rc == 3 and "gvpn-e2e-abc/vm-0 |  | browser | 3 | PASS" in md
    assert "rc pre_run=100" in md and "rc no VM results" in md and "unreadable results" in md and md.count("MISSING") == 4
    assert (tmp_path / "gvpn-e2e-abc" / "vm-0" / "events.jsonl").exists()
    assert (tmp_path / "gvpn-e2e-abc" / "vm-0" / "worker.log.gz").read_text() == "w"
    assert not (tmp_path / "gvpn-e2e-abc" / "escaped").exists()


def test_a_fleet_runs_the_newest_stable_client_unless_the_spec_names_one(monkeypatch):
    import io

    from personas import gvpn_e2e

    manifest = {"channels": {"stable": {"version": "1.4.1"}, "snapshot": {"version": "1.3.2-0.1"}}}
    monkeypatch.setattr(gvpn_e2e.urllib.request, "urlopen",
                        lambda url, timeout: io.BytesIO(json.dumps(manifest).encode()))
    assert gvpn_e2e.client_version({}) == "1.4.1"
    assert gvpn_e2e.client_version({"client_version": "stable"}) == "1.4.1"
    assert gvpn_e2e.client_version({"client_version": "snapshot"}) == "snapshot"  # pre_run resolves the channel itself
    assert gvpn_e2e.client_version({"client_version": "1.3.1"}) == "1.3.1"


def test_client_bin_puts_the_merge_build_of_the_newest_built_commit_on_a_testenv_prerelease(tmp_path, monkeypatch):
    import subprocess

    from personas import gvpn_e2e

    head, built, calls = "a" * 40, "b" * 40, []

    def gh(*args):
        calls.append(args)
        if args[:2] == ("run", "list"):
            return json.dumps([{"headSha": "pr-b", "databaseId": 7}])
        if args[0] == "api" and "commits?sha=main" in args[1]:
            return json.dumps([{"sha": head}, {"sha": built}])
        if args[0] == "api":  # HEAD's PR is still building
            sha = args[1].split("/")[-2]
            return json.dumps([{"merge_commit_sha": sha, "head": {"sha": "pr-a" if sha == head else "pr-b"}}])
        if args[:2] == ("release", "view"):
            raise subprocess.CalledProcessError(1, "gh")
        if args[:2] == ("run", "download"):
            for b in ("ctl", "root", "worker"):
                (Path(args[args.index("-D") + 1]) / f"gnosis_vpn-{b}-x86_64-linux").write_text(b)
        return ""

    monkeypatch.setattr(gvpn_e2e, "gh", gh)
    commit, url, digest = gvpn_e2e.client_bin("main", dry_run=False)
    assert commit == built and url.endswith(f"/client-bin-{built[:12]}/gnosis_vpn-client-x86_64-linux.tar.gz")
    create = next(c for c in calls if c[:2] == ("release", "create"))
    assert len(digest) == 64 and create[create.index("--notes") + 1].startswith(digest) and "--prerelease" in create
    assert gvpn_e2e.client_bin("main", dry_run=True)[2] == ""  # a dry run publishes nothing
    bad = tmp_path / "bad.toml"
    bad.write_text('network = "t"\nclient_bin = "main,X=y"\n[[group]]\npersona = "downloader"\n')
    with pytest.raises(ValueError, match="client_bin"):
        gvpn_e2e.load_spec(bad, runtime.load_personas(HERE.parent / "personas.toml"))
    spec = {"network": "piz-palu-prod", "client_bin_url": url, "client_bin_sha256": digest}
    cmd = gvpn_e2e.command(spec, {"persona": "downloader"}, "x", Path("r"))
    env = dict(kv.split("=", 1) for kv in cmd[cmd.index("--client-env") + 1].split(","))
    assert env["PERSONA_CLIENT_BIN_URL"] == url and env["PERSONA_CLIENT_BIN_SHA256"] == digest


def test_a_fleet_without_access_stops_before_any_launch(tmp_path, monkeypatch):
    import subprocess

    from personas import gvpn_e2e

    no = subprocess.CompletedProcess([], 1, stdout="", stderr="Install gke-gcloud-auth-plugin for use with kubectl")
    monkeypatch.setattr(gvpn_e2e.subprocess, "run", lambda *a, **k: no)
    monkeypatch.setattr(gvpn_e2e.subprocess, "Popen", lambda *a, **k: pytest.fail("launched without access"))
    personas = runtime.load_personas(HERE.parent / "personas.toml")
    spec = HERE.parent / "fleets" / "gvpn-e2e-one-each.toml"
    (script := tmp_path / "gvpn-e2e-run").touch()
    assert gvpn_e2e.run(spec, personas, gvpn_e2e_run=str(script), results=tmp_path / "r", dry_run=False) == 2
    assert "missing" in gvpn_e2e.preflight(str(tmp_path / "no-gitops"))


def test_a_fleet_with_an_unpushed_testenv_ref_stops_before_any_launch(tmp_path, monkeypatch):
    import subprocess

    from personas import gvpn_e2e

    def run(cmd, **k):
        ok = cmd[0] in ("kubectl", "gcloud") or cmd[-1] == "main"
        out = {"kubectl": "yes", "gcloud": "someone@example.org"}.get(cmd[0], "")
        return subprocess.CompletedProcess(cmd, 0 if ok else 2, stdout=out)

    monkeypatch.setattr(gvpn_e2e.subprocess, "run", run)
    monkeypatch.setattr(gvpn_e2e.subprocess, "Popen", lambda *a, **k: pytest.fail("launched an unpushed ref"))
    personas = runtime.load_personas(HERE.parent / "personas.toml")
    spec = tmp_path / "s.toml"
    spec.write_text('network = "piz-palu-prod"\ntestenv_ref = "em/not-pushed"\n[[group]]\npersona = "browser"\n')
    (script := tmp_path / "gvpn-e2e-run").touch()
    assert gvpn_e2e.preflight(str(script)) is None
    assert gvpn_e2e.run(spec, personas, gvpn_e2e_run=str(script), results=tmp_path / "r", dry_run=False) == 2
    assert gvpn_e2e.ref_pushed("main")


def test_a_fleet_gives_the_client_time_to_finish_a_pix_chunk():
    from personas import gvpn_e2e

    spec = {"network": "piz-palu-prod", "duration": "10m", "pix_timeout": "90s"}
    cmd = gvpn_e2e.command(spec, {"persona": "browser", "count": 2}, "x", Path("r"))
    env = cmd[cmd.index("--client-env") + 1]
    assert "PERSONA_PIX_TIMEOUT_S=90" in env.split(",")
    assert cmd[cmd.index("--phase-timeout") + 1] == str(600 + 1800 + 90)
    default = gvpn_e2e.command({**spec, "pix_timeout": ""}, {"persona": "browser"}, "x", Path("r"))
    assert "PERSONA_PIX_TIMEOUT_S=1500" in default[default.index("--client-env") + 1].split(",")


def test_a_fleet_leaves_its_spec_with_the_clients_per_launch(tmp_path, monkeypatch):
    from personas import gvpn_e2e

    monkeypatch.setattr(gvpn_e2e, "client_version", lambda spec: "1.4.1")
    personas = runtime.load_personas(HERE.parent / "personas.toml")
    spec = HERE.parent / "fleets" / "gvpn-e2e-one-each.toml"
    assert gvpn_e2e.run(spec, personas, gvpn_e2e_run="x", results=tmp_path / "r", dry_run=True) == 0
    written = json.loads((tmp_path / "r" / "spec.json").read_text())
    assert written["launches"] == [1, 1, 1] and written["client_version"] == "1.4.1" and written["duration"] == "20m"
    gvpn_e2e.run(spec, personas, gvpn_e2e_run="x", results=tmp_path / "o", dry_run=True, testenv_ref_override="em/x")
    assert json.loads((tmp_path / "o" / "spec.json").read_text())["testenv_ref"] == "em/x"  # a branch, the spec untouched


def test_a_fleet_spreads_each_group_over_locations_and_refuses_a_spread_it_cannot_make(tmp_path):
    from personas import gvpn_e2e

    personas = runtime.load_personas(HERE.parent / "personas.toml")
    spec = gvpn_e2e.load_spec(HERE.parent / "fleets" / "gvpn-e2e-browsers-36-geo.toml", personas)
    assert [g["count"] for g in spec["group"]] == [18, 18]  # one claim per group, and the operator binds at most 30
    cmd = gvpn_e2e.command(spec, spec["group"][0], "x", Path("r"))
    assert cmd[cmd.index("--clients") + 1] == "18" and cmd[cmd.index("--geo-dispersion") + 1] == "2"
    assert gvpn_e2e.command(spec, {**spec["group"][0], "geo_dispersion": 0}, "x", Path("r")).count("--geo-dispersion") == 1
    assert "--geo-dispersion" not in gvpn_e2e.command({"network": "piz-palu-prod"}, {"persona": "browser"}, "x", Path("r"))

    def load(text):
        (tmp_path / "s.toml").write_text('network = "piz-palu-prod"\n' + text)
        return gvpn_e2e.load_spec(tmp_path / "s.toml", personas)

    pairs = load('stagger = "5m"\ngeo_dispersion = 2\n[[group]]\npersona = "downloader"\ncount = 4\n')
    assert [g["count"] for _, g in gvpn_e2e.launches(pairs)] == [2, 2]  # each staggered launch: one client per location
    with pytest.raises(ValueError, match="multiple"):
        load('stagger = "15s"\ngeo_dispersion = 2\n[[group]]\npersona = "browser"\ncount = 3\n')
    with pytest.raises(ValueError, match="more locations than clients"):
        load('[[group]]\npersona = "browser"\ncount = 2\ngeo_dispersion = 3\n')
    with pytest.raises(ValueError, match="at most 30"):
        load('[[group]]\npersona = "browser"\ncount = 31\n')
    with pytest.raises(ValueError, match="lifetime"):
        load('duration = "1h"\nlifetime = "1h"\n[[group]]\npersona = "browser"\n')
    with pytest.raises(ValueError, match="lifetime"):
        load('lifetime = "2d"\n[[group]]\npersona = "browser"\n')
    with pytest.raises(ValueError, match="0 to 50"):
        load('geo_dispersion = "2"\n[[group]]\npersona = "browser"\ncount = 4\n')


def test_geo_places_every_client_and_a_staggered_launch_keeps_its_proportions(tmp_path):
    from personas import gvpn_e2e

    personas = runtime.load_personas(HERE.parent / "personas.toml")
    spec = gvpn_e2e.load_spec(HERE.parent / "fleets" / "gvpn-e2e-browsers-50-geo.toml", personas)
    runs = gvpn_e2e.launches(spec)
    assert len(runs) == 10 and all(g["count"] == 5 for _, g in runs)
    cmd = gvpn_e2e.command(spec, runs[0][1], "x", Path("r"))
    assert cmd[cmd.index("--geo") + 1] == "eu/fi-hel=2,eu/de-fra=1,us/us-east=1,asia/sg=1" and "--geo-dispersion" not in cmd
    one = {**spec, "stagger": None}
    assert [g["count"] for _, g in gvpn_e2e.launches(one)] == [25, 25]

    def load(text):
        (tmp_path / "s.toml").write_text('network = "piz-palu-prod"\n' + text)
        return gvpn_e2e.load_spec(tmp_path / "s.toml", personas)

    with pytest.raises(ValueError, match="sum to 3"):
        load('geo = { "us" = 3 }\n[[group]]\npersona = "browser"\ncount = 4\n')
    with pytest.raises(ValueError, match="don't go together"):
        load('geo_dispersion = 2\ngeo = { "us" = 2, "asia" = 2 }\n[[group]]\npersona = "browser"\ncount = 4\n')
    with pytest.raises(ValueError, match="continent"):
        load('geo = { "US East" = 4 }\n[[group]]\npersona = "browser"\ncount = 4\n')


MASTER = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=6000000\nhi/p.m3u8\n#EXT-X-STREAM-INF:BANDWIDTH=2000000\nmid/p.m3u8\n"
MEDIA = "#EXTM3U\n" + "".join(f"#EXTINF:0.1,\ns{i}.ts\n" for i in range(3))


def test_a_stream_plays_the_best_fitting_variant_and_counts_a_late_segment_as_an_underrun(tmp_path, monkeypatch):
    got, slow = [], {"https://x/mid/s1.ts"}

    def fetch(url, timeout=30):
        got.append(url)
        if url in slow:
            slow.discard(url)
            time.sleep(0.4)  # the buffer holds 0.1 s of media: playback runs dry
        return {"https://x/m.m3u8": MASTER.encode(), "https://x/mid/p.m3u8": MEDIA.encode()}.get(url, b"x" * 1000)

    monkeypatch.setattr(actions, "fetch", fetch)
    monkeypatch.setattr(actions, "HLS", "https://x/m.m3u8")
    ctx = runtime.Ctx({"stream_s": 0.4, "stream_buffer_s": 0.1, "stream_kbps": 2500}, random.Random(1), tmp_path, "")
    outcome, m = actions.stream(ctx)
    assert got[1] == "https://x/mid/p.m3u8" and "https://x/hi/p.m3u8" not in got
    assert outcome == "underrun" and m["underruns"] == 1 and m["rebuffer_s"] >= 0.2
    assert actions.stream(ctx)[0] == "ok"


def test_websocket_frames_are_masked_out_and_read_back_in():
    import io
    frame = actions.ws_frame(1, b"hello")
    mask, body = frame[2:6], frame[6:]
    assert frame[:2] == bytes([0x81, 0x80 | 5]) and bytes(b ^ mask[i % 4] for i, b in enumerate(body)) == b"hello"
    server = io.BytesIO(bytes([0x81, 126]) + (300).to_bytes(2, "big") + b"y" * 300 + bytes([0x88, 0]))
    assert actions.ws_read(server) == (1, b"y" * 300) and actions.ws_read(server) == (8, b"")
    with pytest.raises(ConnectionError):
        actions.ws_read(server)


def test_an_idle_tunnel_is_dead_after_heartbeat_fail_misses_in_a_row(tmp_path, monkeypatch):
    beats = iter([40, None, None, 50, None, None, None])
    monkeypatch.setattr(actions, "heartbeat", lambda timeout=5: next(beats))
    ctx = runtime.Ctx({"idle_s": 60, "heartbeat_s": 0, "heartbeat_fail": 3}, random.Random(1), tmp_path, "")
    assert actions.idle(ctx) == ("dead", {"heartbeats": 7, "missed": 5})


def test_a_human_thinks_longer_at_night():
    cfg = {"think": ["1s", "2s"], "night": [22, 7], "night_think": ["10m", "40m"]}
    assert [runtime.think(cfg, h) for h in (21, 22, 3, 7)] == [cfg["think"], cfg["night_think"], cfg["night_think"],
                                                               cfg["think"]]
    assert runtime.think({"think": ["1s", "2s"]}, 3) == ["1s", "2s"]


def test_chaos_switches_exit_mid_download_and_restarts_the_worker(fake_client, tmp_path, monkeypatch):
    monkeypatch.setattr(actions, "heartbeat", lambda timeout=5: 30)
    monkeypatch.setattr(actions, "curl_download", lambda url, max_s: ("truncated", {"mbps": 1.0}))
    client.connect("a", 1, 1)
    ctx = runtime.Ctx({"switch_after_s": [0, 0]}, random.Random(1), tmp_path, "")
    ctx.exit, ctx.detector = "a", runtime.Detector(None, 60)
    ctx.detector.arm("a")
    outcome, m = actions.switch_exit(ctx)
    assert outcome == "ok" and m["to"] == "b" and ctx.exit == "b" and m["download"] == "truncated"
    assert client.connected_to(client.status()) == "b" and ctx.detector.expected == "b"
    outcome, m = actions.worker_restart(ctx)
    assert outcome == "ok" and client.connected_to(client.status()) == "b" and m["recover_s"] is not None


def test_an_infra_action_is_not_judged(fake_client, tmp_path, monkeypatch):
    monkeypatch.setitem(actions.ACTIONS, "netem", lambda ctx: ("infra", {"error": "no tc"}))
    cfg = {"sequence": ["netem"], "settle_s": 0, "connect_timeout_s": 0, "dest_ready_timeout_s": 0}
    label = runtime.run("chaos", cfg, duration=None, seed=1, exit_policy="auto", out=tmp_path / "o", network="t")
    events = report.read_events(tmp_path / "o" / "events.jsonl")
    assert [e["outcome"] for e in events if e["action"] == "netem"] == ["infra"] and label == "INCONCLUSIVE"


@pytest.mark.parametrize("second_try, outcome, reasons", [("ok", "ok", []), ("timeout", "gate", ["bbc: timeout on the retry"])])
def test_the_tour_retries_a_required_site_once_before_it_fails(monkeypatch, second_try, outcome, reasons):
    visits = []

    def harness(ctx, name, **env):
        if env["HARNESS_ACTION"] == "visit":
            visits.append(env["SITE"])
            return {"navigations": [{"label": env["SITE"], "outcome": second_try}]}
        return {"navigations": [{"label": s, "outcome": "timeout" if s in ("bbc", "reddit") else "ok"}
                                for s in ("wikipedia", "bbc", "github", "amazon", "reddit")]}

    monkeypatch.setattr(actions, "harness", harness)
    ctx = SimpleNamespace(rng=random.Random(1), cfg={"download_runs": 0})
    got, metrics = actions.tour(ctx)
    assert visits == ["bbc"]  # reddit is not required
    assert (got, metrics["reasons"], metrics["retried"]) == (outcome, reasons, {"bbc": second_try})


def test_a_dead_harness_fails_the_tour_without_retries(monkeypatch):
    monkeypatch.setattr(actions, "harness", lambda ctx, name, **env: {"fatal_error": "no browser"})
    got, metrics = actions.tour(SimpleNamespace(rng=random.Random(1), cfg={"download_runs": 0}))
    assert (got, metrics["reasons"], metrics["retried"]) == ("gate", ["no browser"], {})
