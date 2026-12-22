"""Results from events: results.csv (one row per event) and report.md, for one persona or a whole fleet."""
import csv
import json
import statistics
from collections import defaultdict

COLUMNS = ["ts", "client", "persona", "network", "client_version", "exit", "action", "outcome", "detail", "secs",
           "mbps", "load_ms", "note", "error"]


def read_events(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []


def mbps(action, m):
    """The throughput the action achieved; for the tour the median of its 100 MB pulls."""
    if action == "http_parallel":
        return m.get("mbps_total")
    if action == "torrent":
        return m.get("avg_mbps")
    if action == "tour":
        ok = [d["mbps"] for d in m.get("downloads", []) if d.get("outcome") == "ok"]
        return statistics.median(ok) if ok else None
    return m.get("mbps")


def note(action, m):
    if action == "browse":
        return m.get("site")
    if action == "crawl":
        return f"{m.get('ok_hops')}/{m.get('hops')} hops"
    if action == "torrent":
        return f"{m.get('iso')} peers<={m.get('max_peers')} peak {m.get('peak_mbps')} Mbps"
    if action == "http_parallel":
        return f"{m.get('transfers')}x100MB {m.get('outcomes')}"
    if action == "ubuntu_image":
        return m.get("image")
    if action == "stream":
        return f"{m.get('underruns')} underruns, rebuffer {m.get('rebuffer_s')}s, startup {m.get('startup_s')}s"
    if action == "chatty":
        return (f"req {m.get('requests_failed')}/{m.get('requests')} failed, dns {m.get('dns_failed')}/{m.get('dns')}, "
                f"ws {m.get('ws_pings')} pings")
    if action == "idle":
        return f"{m.get('missed')}/{m.get('heartbeats')} heartbeats missed"
    if action in ("switch_exit", "reconnect", "worker_restart", "netem"):
        return f"recovered in {m.get('recover_s')}s" + (f" on {m['to']}" if m.get("to") else "")
    if action == "tour":
        return f"navs {m.get('navs_ok')}/{m.get('navs')}" + (f" {'; '.join(m['reasons'])}" if m.get("reasons") else "")
    return None


def to_row(ev):
    m = ev.get("metrics") or {}
    a = ev["action"]
    load = m.get("load_ms") if a == "browse" else m.get("avg_ms") if a == "crawl" else None
    return {**{k: ev.get(k) for k in COLUMNS}, "secs": m.get("secs"), "mbps": mbps(a, m), "load_ms": load,
            "note": note(a, m), "error": ev.get("error") or m.get("error")}


def write_csv(rows, path):
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, COLUMNS)
        w.writeheader()
        w.writerows(rows)


def p(values, q):
    v = sorted(x for x in values if x is not None)
    return v[min(len(v) - 1, int(q * len(v)))] if v else None


def fmt(x):
    return "" if x is None else f"{x:.1f}" if isinstance(x, float) else str(x)


def table(header, lines):
    out = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    return out + ["| " + " | ".join(fmt(c) for c in line) + " |" for line in lines]


def action_table(rows):
    groups = defaultdict(list)
    for r in rows:
        groups[(r["persona"], r["action"])].append(r)
    lines = []
    for (persona, action), rs in sorted(groups.items()):
        ok = [r for r in rs if r["outcome"] == "ok"]
        lines.append([persona, action, len(rs), len(ok), len(rs) - len(ok),
                      p([r["secs"] for r in ok], 0.5), p([r["secs"] for r in ok], 0.95),
                      p([r["mbps"] for r in ok], 0.5), p([r["mbps"] for r in ok], 0.05),
                      p([r["load_ms"] for r in ok], 0.5), p([r["load_ms"] for r in ok], 0.95)])
    return table(["persona", "action", "n", "ok", "not ok", "secs p50", "secs p95", "Mbps p50", "Mbps p5",
                  "load ms p50", "load ms p95"], lines)


def exit_table(rows):
    groups = defaultdict(list)
    for r in rows:
        if r["exit"]:
            groups[r["exit"]].append(r)
    lines = []
    for exit_id, rs in sorted(groups.items()):
        conns = [r for r in rs if r["action"] == "connect"]
        acts = [r for r in rs if r["action"] not in ("connect", "disconnect")]
        lines.append([exit_id, sum(r["outcome"] == "ok" for r in conns), sum(r["outcome"] != "ok" for r in conns),
                      len(acts), sum(r["outcome"] != "ok" for r in acts),
                      p([r["mbps"] for r in acts if r["outcome"] == "ok"], 0.5)])
    return table(["exit", "connects ok", "connects missed", "actions", "not ok", "Mbps p50"], lines)


def problems(rows, limit=30):
    bad = [r for r in rows if r["outcome"] != "ok" and r["action"] != "disconnect"]
    lines = [[r["ts"], r["client"], r["action"], r["exit"], r["outcome"], r["detail"], (r["error"] or "")[:120]]
             for r in bad[:limit]]
    more = ["", f"{len(bad) - limit} more in the CSV."] if len(bad) > limit else []
    return table(["ts", "client", "action", "exit", "outcome", "detail", "error"], lines) + more


def sections(rows):
    return ["## Actions", "", *action_table(rows), "", "## Exits", "", *exit_table(rows), "",
            "## Not ok", "", *(problems(rows) if any(r["outcome"] != "ok" for r in rows) else ["None."]), ""]


def write_persona(out, v):
    rows = [to_row(e) for e in read_events(out / "events.jsonl")]
    write_csv(rows, out / "results.csv")
    first = rows[0] if rows else {}
    head = [f"# Persona {v['persona']}: {v['verdict']}", "",
            f"network {v['network']}, client {first.get('client')}, version {first.get('client_version')}, "
            f"seed {v['seed']}, exit policy {v['exit_policy']}, duration {v['duration_s'] or 'one sequence'}", "",
            *([f"- {r}" for r in v["reasons"]] or ["- no failure reason"]), "",
            "counts: " + ", ".join(f"{k} {n}" for k, n in v["counts"].items()), ""]
    (out / "report.md").write_text("\n".join(head + sections(rows)))


def fleet_verdict(labels):
    if "FAIL" in labels:
        return "FAIL"
    return "PASS" if labels and all(x == "PASS" for x in labels) else "INCONCLUSIVE"


def write_fleet(out, spec, clients):
    """clients: dicts with guest, persona, seed, rc, verdict (dict or None), events (list)."""
    rows = [to_row(e) for c in clients for e in c["events"]]
    write_csv(rows, out / "fleet.csv")
    labels = [(c["verdict"] or {}).get("verdict", "MISSING") for c in clients]
    label = fleet_verdict(labels)
    lines = []
    for c, lab in zip(clients, labels):
        v = c["verdict"] or {}
        n = v.get("counts", {})
        exits = sorted({e["exit"] for e in c["events"] if e["action"] == "connect" and e["outcome"] == "ok"})
        lines.append([c["guest"], v.get("host"), c["persona"], c["seed"], lab, n.get("actions"), n.get("failed"),
                      n.get("session_drops"), n.get("rx_stalls"), n.get("infra"), ",".join(exits),
                      "; ".join(v.get("reasons", [])) or (f"rc {c['rc']}" if not v else "")])
    # a channel (snapshot, stable) can move during a run: what the clients reported is what was tested
    installed = sorted({r["client_version"] for r in rows if r.get("client_version")})
    head = [f"# Fleet {spec.get('network')}: {label}", "",
            f"client {spec.get('client_version', '?')} (installed: {', '.join(installed) or 'unknown'}), "
            f"duration {spec.get('duration', 'one sequence')}, seed {spec.get('seed')}, "
            f"exit policy {spec.get('exit_policy', 'auto')}, {len(clients)} clients", "", "## Clients", "",
            *table(["guest", "host", "persona", "seed", "verdict", "actions", "failed", "drops", "stalls", "infra", "exits",
                    "why"], lines), ""]
    (out / "fleet-report.md").write_text("\n".join(head + sections(rows)))
    (out / "fleet-verdict.json").write_text(json.dumps(
        {"verdict": label, "clients": [{"guest": c["guest"], "persona": c["persona"], "seed": c["seed"],
                                        "verdict": lab, "rc": c["rc"]} for c, lab in zip(clients, labels)],
         "spec": spec}, indent=2) + "\n")
    return label
