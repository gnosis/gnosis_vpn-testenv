//! One fleet run directory as `python3 -m personas gvpn-e2e` leaves it, read again on every refresh:
//! `spec.json`, one `NN-group-I-persona.log` per gvpn-e2e-run, `<workflow>/vm-<i>/` once its results are downloaded,
//! `fleet-verdict.json` at the end.

use std::collections::{BTreeMap, HashMap};
use std::fs::{self, File};
use std::io::{BufRead, BufReader, Read};
use std::path::{Path, PathBuf};

use anyhow::{Context, Result};
use base64::Engine;
use chrono::{DateTime, NaiveDateTime, Utc};
use flate2::read::GzDecoder;
use serde_json::Value;

const BEGIN: &str = "==PERSONA-RESULTS-BEGIN==";
const END: &str = "==PERSONA-RESULTS-END==";
const RESULT_FILES: [&str; 6] = [
    "events.jsonl",
    "verdict.json",
    "results.csv",
    "report.md",
    "worker.log.gz",
    "gnosisvpn.log.gz",
];
// events that are not actions of the persona (same list as runtime.verdict)
const NOT_ACTIONS: [&str; 6] = [
    "session_drop",
    "session_recovered",
    "session_lost",
    "rx_stall",
    "disconnect",
    "browser_restart",
];

pub struct Launch {
    pub log: String,
    pub workflow: Option<String>,
    pub state: String,
    pub expected: Option<usize>,
}

#[derive(Clone)]
pub struct Event {
    pub ts: String,
    pub action: String,
    pub outcome: String,
    pub exit: String,
    pub secs: Option<f64>,
    pub note: String,
}

#[derive(Default, Clone)]
pub struct Curvy {
    pub buffered: usize,
    pub aggregated: usize,
    pub failed: usize,
    pub not_in_tree: usize,
    pub wait_s: Vec<f64>,
}

#[derive(Clone)]
pub struct Client {
    pub id: String,
    pub persona: String,
    pub verdict: String,
    pub why: String,
    pub seed: String,
    pub site: String,
    pub events: Vec<Event>,
    pub curvy: Curvy,
    pub reconnects: Vec<String>,
    pub phases: Vec<String>,
}

pub struct Fleet {
    pub dir: PathBuf,
    pub spec: Option<Value>,
    pub launches: Vec<Launch>,
    pub clients: Vec<Client>,
    pub verdict: Option<String>,
    pub started: Option<DateTime<Utc>>,
    pub ended: Option<DateTime<Utc>>,
}

/// Results never change once a VM's directory is complete: each VM is read once.
#[derive(Default)]
pub struct Cache(HashMap<PathBuf, Client>);

impl Client {
    pub fn connects(&self) -> impl Iterator<Item = &Event> {
        self.events.iter().filter(|e| e.action == "connect")
    }

    pub fn connect_ok_secs(&self) -> Vec<f64> {
        self.connects()
            .filter(|e| e.outcome == "ok")
            .filter_map(|e| e.secs)
            .collect()
    }

    pub fn connect_misses(&self) -> usize {
        self.connects().filter(|e| e.outcome != "ok").count()
    }

    /// Every attempt until the first one that worked, misses on other exits included.
    pub fn first_connect_s(&self) -> Option<f64> {
        let mut total = 0.0;
        for e in self.connects() {
            total += e.secs.unwrap_or(0.0);
            if e.outcome == "ok" {
                return Some(total);
            }
        }
        None
    }

    pub fn exits(&self) -> Vec<&str> {
        let mut exits: Vec<&str> = self
            .connects()
            .filter(|e| e.outcome == "ok")
            .map(|e| e.exit.as_str())
            .collect();
        exits.dedup();
        exits
    }

    pub fn drops(&self) -> usize {
        self.events
            .iter()
            .filter(|e| e.action == "session_drop")
            .count()
    }

    /// (actions, failed): connects and browsing, as the verdict judges them
    pub fn actions(&self) -> (usize, usize) {
        let acts: Vec<&Event> = self
            .events
            .iter()
            .filter(|e| !NOT_ACTIONS.contains(&e.action.as_str()))
            .collect();
        let failed = acts.iter().filter(|e| e.outcome == "fail").count();
        (acts.len(), failed)
    }
}

impl Fleet {
    pub fn expected(&self) -> Option<usize> {
        let per_launch: Option<Vec<usize>> = self.launches.iter().map(|l| l.expected).collect();
        per_launch.map(|v| v.iter().sum()).filter(|n| *n > 0)
    }

    pub fn count(&self, verdict: &str) -> usize {
        self.clients.iter().filter(|c| c.verdict == verdict).count()
    }

    pub fn spec_str(&self, key: &str) -> String {
        match self.spec.as_ref().and_then(|s| s.get(key)) {
            Some(Value::String(s)) => s.clone(),
            Some(v) => v.to_string(),
            None => "?".into(),
        }
    }

    pub fn personas(&self) -> String {
        let groups = self
            .spec
            .as_ref()
            .and_then(|s| s["group"].as_array().cloned())
            .unwrap_or_default();
        groups
            .iter()
            .map(|g| {
                format!(
                    "{} x{}",
                    g["persona"].as_str().unwrap_or("?"),
                    g["count"].as_u64().unwrap_or(1)
                )
            })
            .collect::<Vec<_>>()
            .join(", ")
    }
}

/// The newest `gvpn-e2e-*` run under `root`, or `root` itself when it is a run.
pub fn newest_run(root: &Path) -> PathBuf {
    let runs = fs::read_dir(root)
        .into_iter()
        .flatten()
        .flatten()
        .map(|e| e.path());
    let newest = runs.filter(|p| p.is_dir() && started_at(p).is_some()).max();
    newest.unwrap_or_else(|| root.to_path_buf())
}

pub fn load(dir: &Path, cache: &mut Cache) -> Fleet {
    let spec = read_json(&dir.join("spec.json"));
    let expected: Vec<usize> = spec
        .as_ref()
        .and_then(|s| s["launches"].as_array().cloned())
        .map(|v| v.iter().map(|n| n.as_u64().unwrap_or(1) as usize).collect())
        .unwrap_or_default();
    let mut logs: Vec<PathBuf> = list(dir)
        .filter(|p| name_of(p).ends_with(".log") && p.is_file())
        .collect();
    logs.sort();
    let launches = logs
        .iter()
        .enumerate()
        .map(|(n, log)| launch(log, expected.get(n).copied()))
        .collect::<Vec<_>>();

    let mut clients = Vec::new();
    for l in &launches {
        let Some(wf) = &l.workflow else { continue };
        let mut vms: Vec<PathBuf> = list(&dir.join(wf))
            .filter(|p| p.is_dir() && name_of(p).starts_with("vm-"))
            .collect();
        vms.sort_by_key(|p| {
            name_of(p)
                .trim_start_matches("vm-")
                .parse::<usize>()
                .unwrap_or(usize::MAX)
        });
        for vm in &vms {
            if let Some(c) = cache.0.get(vm) {
                clients.push(c.clone());
            } else if let Ok(c) = read_vm(vm, &format!("{wf}/{}", name_of(vm))) {
                clients.push(c.clone());
                cache.0.insert(vm.clone(), c);
            } else {
                clients.push(pending(&format!("{wf}/{}", name_of(vm)), "Collecting"));
            }
        }
        // a VM without results: still running, or MISSING once its workflow is done (one per launch when no spec.json says)
        for i in vms.len()..l.expected.unwrap_or(1) {
            clients.push(pending(&format!("{wf}/vm-{i}"), &l.state));
        }
    }
    let verdict_file = dir.join("fleet-verdict.json");
    let verdict = read_json(&verdict_file).and_then(|v| v["verdict"].as_str().map(String::from));
    let ended = verdict
        .as_ref()
        .and_then(|_| fs::metadata(&verdict_file).ok()?.modified().ok())
        .map(DateTime::<Utc>::from);
    Fleet {
        dir: dir.to_path_buf(),
        spec,
        launches,
        clients,
        verdict,
        started: started_at(dir),
        ended,
    }
}

/// A run directory's time; None for a workflow directory inside one, whose random name can start with a digit too.
fn started_at(dir: &Path) -> Option<DateTime<Utc>> {
    let time = name_of(dir).strip_prefix("gvpn-e2e-")?;
    let t = NaiveDateTime::parse_from_str(time, "%Y%m%dT%H%M%SZ").ok()?;
    Some(t.and_utc())
}

fn launch(log: &Path, expected: Option<usize>) -> Launch {
    let text = fs::read_to_string(log).unwrap_or_default();
    let lines: Vec<&str> = text.lines().filter(|l| !l.trim().is_empty()).collect();
    let workflow = lines
        .first()
        .filter(|l| l.starts_with("gvpn-e2e-") && !l.contains(' '))
        .map(|l| l.to_string());
    let mut state = if workflow.is_some() {
        "Submitted"
    } else {
        "Starting"
    }
    .to_string();
    for l in &lines {
        if let Some(s) = l
            .split(" is ")
            .nth(1)
            .filter(|_| l.starts_with("gvpn-e2e-run:"))
        {
            state = s.trim().to_string();
        }
        if l.starts_with("gvpn-e2e-run: logs in") {
            state = format!("{state}, collected");
        }
    }
    Launch {
        log: name_of(log).to_string(),
        workflow,
        state,
        expected,
    }
}

fn pending(id: &str, state: &str) -> Client {
    let done = state.ends_with("collected") || ["Failed", "Error", "Succeeded"].contains(&state);
    Client {
        id: id.into(),
        persona: "?".into(),
        verdict: if done {
            "MISSING".into()
        } else {
            state.to_string()
        },
        why: if done {
            format!("workflow {state}, no VM results")
        } else {
            String::new()
        },
        seed: String::new(),
        site: "-".into(),
        events: vec![],
        curvy: Curvy::default(),
        reconnects: vec![],
        phases: vec![],
    }
}

/// A VM directory: unpacks `results.tgz`, then the persona files from `results/run.out`, then reads them.
/// Errors while the download is still being written: the next refresh tries again.
fn read_vm(vm: &Path, id: &str) -> Result<Client> {
    let summary = vm.join("results/summary.json");
    if !summary.exists() {
        let tgz = vm.join("results.tgz");
        tar::Archive::new(GzDecoder::new(File::open(&tgz).context("no results yet")?))
            .unpack(vm)?;
    }
    let run_out = fs::read_to_string(vm.join("results/run.out")).unwrap_or_default();
    if !vm.join("events.jsonl").exists() {
        unpack_persona_files(&run_out, vm)?;
    }
    let v = read_json(&vm.join("verdict.json"));
    let (verdict, why) = match &v {
        Some(v) => {
            let reasons: Vec<&str> = v["reasons"]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(|r| r.as_str())
                .collect();
            (
                v["verdict"].as_str().unwrap_or("?").to_string(),
                reasons.join("; "),
            )
        }
        None => ("MISSING".into(), failed_phase(&summary)),
    };
    let events = fs::read_to_string(vm.join("events.jsonl"))
        .unwrap_or_default()
        .lines()
        .filter_map(|l| serde_json::from_str::<Value>(l).ok())
        .map(|e| event(&e))
        .collect();
    let (curvy, reconnects) = scan_worker_log(&vm.join("worker.log.gz"));
    let phases = run_out
        .lines()
        .filter(|l| l.starts_with("== "))
        .map(|l| l[3..].chars().take(60).collect())
        .collect();
    Ok(Client {
        id: id.into(),
        persona: v
            .as_ref()
            .and_then(|v| v["persona"].as_str())
            .unwrap_or("?")
            .into(),
        verdict,
        why,
        seed: v
            .as_ref()
            .map(|v| v["seed"].to_string())
            .unwrap_or_default(),
        site: site_of(vm, &summary, v.as_ref()),
        events,
        curvy,
        reconnects,
        phases,
    })
}

/// The persona prints its files as a base64 tar.gz between two markers at the end of run.out.
fn unpack_persona_files(run_out: &str, vm: &Path) -> Result<()> {
    let Some(block) = run_out
        .split(BEGIN)
        .nth(1)
        .and_then(|b| b.split(END).next())
    else {
        return Ok(());
    };
    let b64: String = block.split_whitespace().collect();
    let blob = base64::engine::general_purpose::STANDARD.decode(b64)?;
    for entry in tar::Archive::new(GzDecoder::new(blob.as_slice())).entries()? {
        let mut entry = entry?;
        let name = entry
            .path()?
            .to_string_lossy()
            .trim_start_matches("./")
            .to_string();
        if RESULT_FILES.contains(&name.as_str()) {
            let mut data = Vec::new();
            entry.read_to_end(&mut data)?;
            fs::write(vm.join(&name), data)?;
        }
    }
    Ok(())
}

/// Where a gitops host (values-prod.yaml `proxmoxHosts`) is: its name, its geo, the city or state.
const HOSTS: [(&str, &str, &str); 4] = [
    ("proxmox-01", "eu/fi-hel", "Helsinki"),
    ("gcp-hopr-prod", "eu/de-fra", "Frankfurt"),
    ("gcp-us-east1", "us/us-east", "South Carolina"),
    ("gcp-asia-southeast1", "asia/sg", "Singapore"),
];

/// The client's place, from its host's geo or name; a run older than `host` in verdict.json shows only the backend
/// its VM id gives away (a Proxmox VMID is at most 999999999).
fn site_of(vm: &Path, summary: &Path, verdict: Option<&Value>) -> String {
    let placement = read_json(&vm.join("results/placement.json")).unwrap_or_default();
    let geo = match (
        placement["geo"]["continent"].as_str(),
        placement["geo"]["region"].as_str(),
    ) {
        (Some(c), Some(r)) => Some(format!("{c}/{r}")),
        _ => None,
    };
    let host = placement["host"]
        .as_str()
        .or_else(|| verdict.and_then(|v| v["host"].as_str()));
    let known = HOSTS
        .iter()
        .find(|(name, g, _)| geo.as_deref().map_or(host == Some(*name), |geo| geo == *g));
    if let Some((_, geo, place)) = known {
        return format!("{place} {geo}");
    }
    if let Some(site) = geo.or(host.map(Into::into)) {
        return site;
    }
    match read_json(summary).and_then(|s| s["vmid"].as_u64()) {
        Some(id) if id > 999_999_999 => "gcp".into(),
        Some(_) => "proxmox".into(),
        None => "-".into(),
    }
}

fn failed_phase(summary: &Path) -> String {
    let Some(s) = read_json(summary) else {
        return "no summary.json".into();
    };
    let phases = s["phases"].as_object().cloned().unwrap_or_default();
    let failed = ["identity", "pre_run", "run", "post_run"]
        .iter()
        .find_map(|name| {
            let exit = phases.get(*name)?.get("exit")?;
            (exit != &Value::from(0) && exit != &Value::from("skipped"))
                .then(|| format!("{name}={exit}"))
        });
    failed.unwrap_or_else(|| "no results in run.out".into())
}

fn event(e: &Value) -> Event {
    let s = |k: &str| e[k].as_str().unwrap_or("").to_string();
    Event {
        ts: s("ts").get(11..19).unwrap_or("").to_string(),
        action: s("action"),
        outcome: s("outcome"),
        exit: s("exit"),
        secs: e["metrics"]["secs"].as_f64(),
        note: [s("error"), s("detail")]
            .into_iter()
            .filter(|x| !x.is_empty() && x != "ok")
            .collect::<Vec<_>>()
            .join(" "),
    }
}

/// Curvy PIX deposits and what made the client reconnect, from its worker log.
fn scan_worker_log(path: &Path) -> (Curvy, Vec<String>) {
    let mut c = Curvy::default();
    let mut reconnects = Vec::new();
    let Ok(file) = File::open(path) else {
        return (c, reconnects);
    };
    let mut pending: Option<DateTime<Utc>> = None;
    let mut reader = BufReader::new(GzDecoder::new(file));
    let mut buf = Vec::new();
    while reader.read_until(b'\n', &mut buf).unwrap_or(0) > 0 {
        let line = String::from_utf8_lossy(&buf);
        let ts = line
            .get(..27)
            .and_then(|t| DateTime::parse_from_rfc3339(t.trim()).ok())
            .map(|t| t.to_utc());
        if line.contains("deposit buffered") {
            c.buffered += 1;
            pending = pending.or(ts);
        } else if line.contains("aggregated Curvy PIX allocations") {
            c.aggregated += 1;
            if let (Some(p), Some(t)) = (pending.take(), ts) {
                c.wait_s.push((t - p).num_milliseconds() as f64 / 1000.0);
            }
        } else if line.contains("deposit flush failed") {
            c.failed += 1;
        } else if line.contains("PIX aggregation input not found in committed tree") {
            c.not_in_tree += 1;
        }
        let trigger = [
            ("tunnel ping exceeded max failures", "3 pings failed"),
            ("inbound counters stalled", "rx stalled"),
            ("wg pump exited - requesting reconnect", "session closed"),
        ]
        .iter()
        .find(|(needle, _)| line.contains(needle));
        if let Some((_, label)) = trigger {
            reconnects.push(format!("{} {label}", line.get(11..19).unwrap_or("")));
        }
        buf.clear();
    }
    (c, reconnects)
}

pub fn percentile(v: &[f64], p: f64) -> Option<f64> {
    let mut v = v.to_vec();
    v.sort_by(|a, b| a.total_cmp(b));
    (!v.is_empty()).then(|| v[((p * (v.len() - 1) as f64).round() as usize).min(v.len() - 1)])
}

fn read_json(path: &Path) -> Option<Value> {
    serde_json::from_str(&fs::read_to_string(path).ok()?).ok()
}

fn list(dir: &Path) -> impl Iterator<Item = PathBuf> {
    fs::read_dir(dir)
        .into_iter()
        .flatten()
        .flatten()
        .map(|e| e.path())
}

fn name_of(p: &Path) -> &str {
    p.file_name().and_then(|n| n.to_str()).unwrap_or("")
}

fn secs(v: Option<f64>) -> String {
    v.map(|s| format!("{s:.0}s")).unwrap_or_else(|| "-".into())
}

pub fn p50_p95(v: &[f64]) -> String {
    format!(
        "{} / {}",
        secs(percentile(v, 0.5)),
        secs(percentile(v, 0.95))
    )
}

/// The state of the run in one line: `Running ...` until fleet-verdict.json exists, then `Finished ...`.
pub fn status(f: &Fleet, now: DateTime<Utc>) -> String {
    let elapsed = f
        .started
        .map(|s| (f.ended.unwrap_or(now) - s).num_minutes())
        .map(|m| format!("{m} min"))
        .unwrap_or("?".into());
    let expected = f.expected().map(|n| n.to_string()).unwrap_or("?".into());
    let done = f
        .clients
        .iter()
        .filter(|c| ["PASS", "FAIL", "INCONCLUSIVE", "MISSING"].contains(&c.verdict.as_str()))
        .count();
    let counts = format!(
        "{} PASS  {} FAIL  {} INCONCLUSIVE  {} MISSING",
        f.count("PASS"),
        f.count("FAIL"),
        f.count("INCONCLUSIVE"),
        f.count("MISSING")
    );
    match &f.verdict {
        Some(v) => format!("Finished {v} · {counts} · {elapsed}"),
        None => {
            let collected = f
                .launches
                .iter()
                .filter(|l| l.state.ends_with("collected"))
                .count();
            format!(
                "Running · launches {}/{} collected · results {done}/{expected} · {counts} · {elapsed}",
                collected,
                f.launches.len()
            )
        }
    }
}

pub struct Summary {
    pub connect_ok: Vec<f64>,
    pub first_connect: Vec<f64>,
    pub misses: usize,
    pub never: usize,
    pub actions: usize,
    pub failed: usize,
    pub drops: usize,
    pub curvy: Curvy,
}

pub fn summary(f: &Fleet) -> Summary {
    let mut s = Summary {
        connect_ok: vec![],
        first_connect: vec![],
        misses: 0,
        never: 0,
        actions: 0,
        failed: 0,
        drops: 0,
        curvy: Curvy::default(),
    };
    for c in f.clients.iter().filter(|c| !c.events.is_empty()) {
        s.connect_ok.extend(c.connect_ok_secs());
        match c.first_connect_s() {
            Some(t) => s.first_connect.push(t),
            None => s.never += 1,
        }
        s.misses += c.connect_misses();
        let (a, failed) = c.actions();
        s.actions += a;
        s.failed += failed;
        s.drops += c.drops();
        s.curvy.buffered += c.curvy.buffered;
        s.curvy.aggregated += c.curvy.aggregated;
        s.curvy.failed += c.curvy.failed;
        s.curvy.not_in_tree += c.curvy.not_in_tree;
        s.curvy.wait_s.extend(&c.curvy.wait_s);
    }
    s
}

pub fn summary_lines(f: &Fleet) -> Vec<String> {
    let s = summary(f);
    let mut lines = vec![
        format!(
            "connect ok p50/p95 {} · to first connected p50/p95 {} · misses {} · never connected {}",
            p50_p95(&s.connect_ok),
            p50_p95(&s.first_connect),
            s.misses,
            s.never
        ),
        format!(
            "actions {} failed {} · session drops {}",
            s.actions, s.failed, s.drops
        ),
        format!(
            "Curvy deposits {} aggregated {} flush failed {} not-in-tree {} · buffered->aggregated p50/p95 {}",
            s.curvy.buffered,
            s.curvy.aggregated,
            s.curvy.failed,
            s.curvy.not_in_tree,
            p50_p95(&s.curvy.wait_s)
        ),
    ];
    let mut sites: BTreeMap<&str, (usize, Vec<f64>)> = BTreeMap::new();
    for c in f.clients.iter().filter(|c| c.site != "-") {
        let e = sites.entry(&c.site).or_default();
        e.0 += 1;
        e.1.extend(c.first_connect_s());
    }
    if !sites.is_empty() {
        let per: Vec<String> = sites
            .iter()
            .map(|(site, (n, first))| {
                let p50 = secs(percentile(first, 0.5));
                let place = site.rsplit_once(' ').map_or(*site, |(place, _)| place);
                format!("{place} {}/{n} connected, p50 {p50}", first.len())
            })
            .collect();
        lines.push(format!("sites: {}", per.join(" · ")));
    }
    lines
}

pub const COLUMNS: [&str; 11] = [
    "client",
    "persona",
    "state",
    "site",
    "exit",
    "conn ok/miss",
    "1st conn",
    "actions/fail",
    "drops",
    "PIX agg/buf",
    "why",
];

pub fn row(c: &Client) -> [String; 11] {
    let (actions, failed) = c.actions();
    let has = !c.events.is_empty();
    let or_dash = |s: String| if has { s } else { "-".into() };
    [
        c.id.clone(),
        c.persona.clone(),
        c.verdict.clone(),
        c.site.clone(),
        c.exits().join(","),
        or_dash(format!(
            "{}/{}",
            c.connect_ok_secs().len(),
            c.connect_misses()
        )),
        secs(c.first_connect_s()),
        or_dash(format!("{actions}/{failed}")),
        or_dash(c.drops().to_string()),
        or_dash(format!("{}/{}", c.curvy.aggregated, c.curvy.buffered)),
        c.why.clone(),
    ]
}

pub fn markdown(f: &Fleet, now: DateTime<Utc>) -> String {
    let name = name_of(&f.dir);
    let mut md = format!("# Fleet {name}\n\n{}\n\n", status(f, now));
    md += &format!(
        "network {}, duration {}, client {}, personas {}, stagger {}, geo dispersion {}\n\n",
        f.spec_str("network"),
        f.spec_str("duration"),
        f.spec_str("client_version"),
        f.personas(),
        f.spec_str("stagger"),
        f.spec_str("geo_dispersion")
    );
    md += "## Summary\n\n";
    for l in summary_lines(f) {
        md += &format!("- {l}\n");
    }
    md += &format!(
        "\n## Clients\n\n| {} |\n|{}\n",
        COLUMNS.join(" | "),
        "---|".repeat(COLUMNS.len())
    );
    for c in &f.clients {
        md += &format!("| {} |\n", row(c).map(|s| s.replace('|', "/")).join(" | "));
    }
    md += "\n## Not ok\n\n| client | time | action | outcome | exit | secs | note |\n|---|---|---|---|---|---|---|\n";
    for c in &f.clients {
        for e in c.events.iter().filter(|e| e.outcome != "ok") {
            md += &format!(
                "| {} | {} | {} | {} | {} | {} | {} |\n",
                c.id,
                e.ts,
                e.action,
                e.outcome,
                e.exit,
                secs(e.secs),
                e.note.replace('|', "/")
            );
        }
    }
    md
}

#[cfg(test)]
mod tests {
    use super::*;
    use flate2::{Compression, write::GzEncoder};
    use std::io::Write;

    fn targz(files: &[(&str, &[u8])]) -> Vec<u8> {
        let mut tar = tar::Builder::new(GzEncoder::new(Vec::new(), Compression::fast()));
        for (name, data) in files {
            let mut h = tar::Header::new_gnu();
            h.set_size(data.len() as u64);
            h.set_mode(0o644);
            h.set_cksum();
            tar.append_data(&mut h, name, *data).unwrap();
        }
        tar.into_inner().unwrap().finish().unwrap()
    }

    fn gz(text: &str) -> Vec<u8> {
        let mut e = GzEncoder::new(Vec::new(), Compression::fast());
        e.write_all(text.as_bytes()).unwrap();
        e.finish().unwrap()
    }

    fn run_dir(name: &str) -> PathBuf {
        let d = std::env::temp_dir()
            .join(format!("fleet-tui-{}-{name}", std::process::id()))
            .join("gvpn-e2e-20261211T100000Z");
        let _ = fs::remove_dir_all(&d);
        fs::create_dir_all(&d).unwrap();
        d
    }

    const EVENTS: &str = concat!(
        r#"{"ts": "2026-12-11T10:30:00+00:00", "action": "connect", "outcome": "fallback", "exit": "a", "metrics": {"secs": 150.0}, "error": "connect timeout"}"#,
        "\n",
        r#"{"ts": "2026-12-11T10:31:00+00:00", "action": "connect", "outcome": "ok", "exit": "b", "metrics": {"secs": 40.5}}"#,
        "\n",
        r#"{"ts": "2026-12-11T10:32:00+00:00", "action": "browse", "outcome": "fail", "exit": "b", "metrics": {"secs": 9.0}, "error": "timeout"}"#,
        "\n",
        r#"{"ts": "2026-12-11T10:33:00+00:00", "action": "session_drop", "outcome": "fail", "exit": "b"}"#,
        "\n",
    );

    /// A VM's results as gvpn-e2e-run downloads them: results.tgz, with the persona files inside run.out.
    fn vm_results(verdict: &str) -> Vec<u8> {
        vm_results_with(
            verdict,
            r#"{"phases": {"identity": {"exit": 0}, "pre_run": {"exit": 0}, "run": {"exit": 0}, "post_run": {"exit": 0}}}"#,
            &[],
        )
    }

    fn vm_results_with(verdict: &str, summary: &str, extra: &[(&str, &[u8])]) -> Vec<u8> {
        let worker = gz(concat!(
            "2026-12-11T10:30:10.000000Z  INFO hopr_strategy::pix::strategy: deposit buffered, pending flush\n",
            "2026-12-11T10:30:40.500000Z  INFO hopr_strategy::pix::pools::curvy::sdk: aggregated Curvy PIX allocations request_id=x\n",
            "2026-12-11T10:33:00.000000Z  WARN gnosis_vpn_lib::core: inbound counters stalled - reconnecting\n",
        ));
        let verdict = format!(
            r#"{{"persona": "browser", "verdict": "{verdict}", "reasons": ["1 session drops (max 0)"], "seed": 7}}"#
        );
        let persona = targz(&[
            ("./events.jsonl", EVENTS.as_bytes()),
            ("./verdict.json", verdict.as_bytes()),
            ("./worker.log.gz", &worker),
            ("./escaped.sh", b"x"),
        ]);
        let b64 = base64::engine::general_purpose::STANDARD.encode(persona);
        let run_out =
            format!("== 10:25:00 packages\n== 10:28:00 persona browser\n{BEGIN}\n{b64}\n{END}\n");
        let mut files = vec![
            ("results/run.out", run_out.as_bytes()),
            ("results/summary.json", summary.as_bytes()),
        ];
        files.extend_from_slice(extra);
        targz(&files)
    }

    #[test]
    fn a_running_fleet_shows_one_row_per_expected_client_and_its_launch_state() {
        let d = run_dir("running");
        fs::write(d.join("spec.json"), r#"{"network": "piz-palu-prod", "duration": "10m", "group": [{"persona": "browser", "count": 3}], "launches": [3]}"#).unwrap();
        fs::write(d.join("00-group-0-browser.log"), "gvpn-e2e-abcde\ngvpn-e2e-run: gvpn-e2e-abcde is Pending\ngvpn-e2e-run: gvpn-e2e-abcde is Running\n").unwrap();
        let f = load(&d, &mut Cache::default());
        assert_eq!(f.expected(), Some(3));
        assert_eq!(
            f.clients
                .iter()
                .map(|c| c.verdict.as_str())
                .collect::<Vec<_>>(),
            ["Running"; 3]
        );
        assert!(
            status(&f, Utc::now()).starts_with("Running · launches 0/1 collected · results 0/3")
        );
    }

    #[test]
    fn collected_results_are_unpacked_and_read_and_a_vm_without_results_is_missing() {
        let d = run_dir("done");
        fs::write(
            d.join("spec.json"),
            r#"{"group": [{"persona": "browser", "count": 2}], "launches": [2]}"#,
        )
        .unwrap();
        fs::write(
            d.join("00-group-0-browser.log"),
            "gvpn-e2e-abcde\ngvpn-e2e-run: gvpn-e2e-abcde is Failed\ngvpn-e2e-run: logs in x\n",
        )
        .unwrap();
        let vm = d.join("gvpn-e2e-abcde/vm-0");
        fs::create_dir_all(&vm).unwrap();
        fs::write(vm.join("results.tgz"), vm_results("FAIL")).unwrap();
        fs::write(d.join("fleet-verdict.json"), r#"{"verdict": "FAIL"}"#).unwrap();

        let f = load(&d, &mut Cache::default());
        let c = &f.clients[0];
        assert_eq!(
            (c.id.as_str(), c.verdict.as_str(), c.seed.as_str()),
            ("gvpn-e2e-abcde/vm-0", "FAIL", "7")
        );
        assert!(vm.join("events.jsonl").exists() && !vm.join("escaped.sh").exists());
        assert_eq!(
            (c.first_connect_s(), c.connect_misses(), c.exits()),
            (Some(190.5), 1, vec!["b"])
        );
        assert_eq!((c.actions(), c.drops()), ((3, 1), 1));
        assert_eq!(
            (c.curvy.buffered, c.curvy.aggregated, c.curvy.wait_s.clone()),
            (1, 1, vec![30.5])
        );
        assert_eq!(c.reconnects, ["10:33:00 rx stalled"]);
        assert_eq!(c.phases, ["10:25:00 packages", "10:28:00 persona browser"]);
        assert_eq!(
            (f.clients[1].verdict.as_str(), f.count("MISSING")),
            ("MISSING", 1)
        );
        assert!(
            status(&f, Utc::now())
                .starts_with("Finished FAIL · 0 PASS  1 FAIL  0 INCONCLUSIVE  1 MISSING")
        );

        let md = markdown(&f, Utc::now());
        assert!(md.contains("| gvpn-e2e-abcde/vm-0 | browser | FAIL | - | b | 1/1 | 190s | 3/1 | 1 | 1/1 | 1 session drops (max 0) |"), "{md}");
        assert!(
            md.contains("| gvpn-e2e-abcde/vm-0 | 10:32:00 | browse | fail | b | 9s | timeout |"),
            "{md}"
        );
    }

    #[test]
    fn a_clients_site_is_its_hosts_geo_else_the_backend_its_vm_id_shows() {
        let d = run_dir("sites");
        fs::write(
            d.join("00-group-0-browser.log"),
            "gvpn-e2e-abcde\ngvpn-e2e-run: gvpn-e2e-abcde is Succeeded\n",
        )
        .unwrap();
        let summary =
            |vmid: &str| format!(r#"{{"vmid": {vmid}, "phases": {{"run": {{"exit": 0}}}}}}"#);
        let placement = br#"{"host": "proxmox-01", "kind": "proxmox", "geo": {"continent": "eu", "region": "fi-hel"}}"#;
        let vms = [
            vm_results_with(
                "PASS",
                &summary("101"),
                &[("results/placement.json", placement)],
            ),
            vm_results_with("PASS", &summary("3344532963914260493"), &[]),
            vm_results_with("FAIL", &summary("102"), &[]),
        ];
        for (i, tgz) in vms.iter().enumerate() {
            let vm = d.join(format!("gvpn-e2e-abcde/vm-{i}"));
            fs::create_dir_all(&vm).unwrap();
            fs::write(vm.join("results.tgz"), tgz).unwrap();
        }
        let f = load(&d, &mut Cache::default());
        let sites: Vec<&str> = f.clients.iter().map(|c| c.site.as_str()).collect();
        assert_eq!(sites, ["Helsinki eu/fi-hel", "gcp", "proxmox"]);
        assert!(row(&f.clients[0]).contains(&"Helsinki eu/fi-hel".to_string()));
        let line = summary_lines(&f).join("\n");
        assert!(line.contains("Helsinki 1/1 connected, p50 190s"), "{line}");
        assert!(line.contains("gcp 1/1 connected"), "{line}");
    }

    #[test]
    fn a_workflow_directory_is_not_taken_for_a_run() {
        let root = run_dir("newest");
        let run = root.join("gvpn-e2e-20261223T014410Z");
        fs::create_dir_all(run.join("gvpn-e2e-2q8jd")).unwrap();
        assert_eq!(newest_run(&root), run);
        assert_eq!(newest_run(&run), run);
    }

    #[test]
    fn a_clients_site_comes_from_the_host_in_its_verdict() {
        let none = Path::new("/nonexistent");
        let site = |host: &str| site_of(none, none, Some(&serde_json::json!({ "host": host })));
        assert_eq!(site("gcp-us-east1"), "South Carolina us/us-east");
        assert_eq!(site("gcp-hopr-prod"), "Frankfurt eu/de-fra");
        assert_eq!(site("new-host-1"), "new-host-1");
        assert_eq!(site_of(none, none, None), "-");
    }

    #[test]
    fn a_half_downloaded_vm_is_read_on_a_later_refresh() {
        let d = run_dir("partial");
        fs::write(
            d.join("00-group-0-browser.log"),
            "gvpn-e2e-abcde\ngvpn-e2e-run: gvpn-e2e-abcde is Succeeded\n",
        )
        .unwrap();
        let vm = d.join("gvpn-e2e-abcde/vm-0");
        fs::create_dir_all(&vm).unwrap();
        let full = vm_results("PASS");
        fs::write(vm.join("results.tgz"), &full[..full.len() / 2]).unwrap();
        let mut cache = Cache::default();
        assert_eq!(load(&d, &mut cache).clients[0].verdict, "Collecting");
        fs::write(vm.join("results.tgz"), &full).unwrap();
        assert_eq!(load(&d, &mut cache).clients[0].verdict, "PASS");
    }
}
