use std::{collections::BTreeMap, fmt::Write, path::Path, time::Instant};

use anyhow::Context;
use hopr_api::types::primitive::prelude::{HoprBalance, XDaiBalance};
use serde::{Deserialize, Serialize};

use crate::{payer::Deposit, proxy::Call};

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Row {
    pub payer: usize,
    /// Seconds from the start of the load to the moment the deposit was due.
    pub due_s: f64,
    /// Waiting for an idle payer: the harness is short of payers, not Curvy.
    pub queued_s: f64,
    /// Fee quotes and any wait for the funding note in the committed tree.
    pub quote_s: Option<f64>,
    pub proof_s: Option<f64>,
    /// From the first submit to the aggregation being on chain, which is when the pending note exists.
    pub relay_s: Option<f64>,
    /// Pending to committed and final. Blokli serves only final notes, so the two are one step.
    pub commit_final_s: Option<f64>,
    pub withdraw_s: Option<f64>,
    pub submits: usize,
    pub submitted_at_s: Option<f64>,
    pub aggregated_at_s: Option<f64>,
    /// Failed relayer requests by class, including those the pool retried.
    pub request_errors: BTreeMap<String, usize>,
    pub error_class: Option<String>,
    pub error: Option<String>,
    /// Not read back: a merged report leaves them in the report of each machine.
    #[serde(skip_deserializing)]
    pub calls: Vec<TimedCall>,
}

#[derive(Clone, Debug, Serialize)]
pub struct TimedCall {
    pub at_s: f64,
    pub secs: f64,
    #[serde(flatten)]
    pub call: Call,
}

fn secs(from: Instant, to: Instant) -> f64 {
    to.saturating_duration_since(from).as_secs_f64()
}

impl Row {
    pub fn new(payer: usize, load_start: Instant, due: Instant, deposit: &Deposit, calls: Vec<Call>) -> Self {
        let submit = calls.iter().find(|call| call.is_submit()).map(|call| call.started);
        let relay_calls = calls
            .iter()
            .filter(|call| call.is_submit() && deposit.aggregated.is_none_or(|end| call.started < end))
            .count();
        // The proof is the silence between the last quote and the first submit.
        let quoted = submit.and_then(|submit| calls.iter().filter(|call| call.ended <= submit).map(|c| c.ended).max());
        let mut request_errors = BTreeMap::new();
        for class in calls.iter().filter_map(Call::error_class) {
            *request_errors.entry(class.to_owned()).or_default() += 1;
        }
        let gap = |from: Option<Instant>, to: Option<Instant>| Some(secs(from?, to?));
        Self {
            payer,
            due_s: secs(load_start, due),
            queued_s: secs(due, deposit.started),
            quote_s: gap(Some(deposit.started), quoted),
            proof_s: gap(quoted, submit),
            relay_s: gap(submit, deposit.aggregated),
            commit_final_s: gap(deposit.aggregated, deposit.finalized),
            withdraw_s: gap(deposit.finalized, deposit.withdrawn),
            submits: relay_calls,
            submitted_at_s: gap(Some(load_start), submit),
            aggregated_at_s: gap(Some(load_start), deposit.aggregated),
            request_errors,
            error_class: deposit.error.as_deref().map(|error| classify(error).to_owned()),
            error: deposit.error.clone(),
            calls: calls
                .into_iter()
                .map(|call| TimedCall {
                    at_s: secs(load_start, call.started),
                    secs: secs(call.started, call.ended),
                    call,
                })
                .collect(),
        }
    }
}

/// The class of the error that ended a deposit. Order matters: a wrapped message can match several.
pub fn classify(error: &str) -> &'static str {
    const CLASSES: &[(&str, &str)] = &[
        ("no committed note large enough", "out_of_funding"),
        ("not found in committed tree", "not_in_committed_tree"),
        ("index did not reconcile", "not_in_committed_tree"),
        ("outputs to become finalized", "not_final"),
        ("timed out waiting for a Curvy deposit to be committed", "commit_timeout"),
        ("relay/paymaster", "paymaster_timeout"),
        ("relayer is unreachable", "relayer_unreachable"),
        ("rate limited", "rate_limited"),
        ("holds another submission", "relayer_conflict"),
        ("timed out waiting for the Curvy relayer", "relayer_timeout"),
        ("relayer rejected", "relayer_refusal"),
        ("relayer denied access", "relayer_refusal"),
        ("reported a failed submission", "relayer_refusal"),
    ];
    CLASSES.iter().find(|(needle, _)| error.contains(needle)).map_or("other", |(_, class)| class)
}

#[derive(Clone, Copy, Debug, Default, Serialize)]
pub struct Stats {
    pub n: usize,
    pub p50: f64,
    pub p95: f64,
    pub max: f64,
}

/// Nearest-rank percentiles.
pub fn stats(values: impl Iterator<Item = f64>) -> Stats {
    let mut values = values.collect::<Vec<_>>();
    values.sort_by(f64::total_cmp);
    let rank = |p: f64| values.get(((p * values.len() as f64).ceil() as usize).max(1) - 1).copied().unwrap_or(0.0);
    Stats { n: values.len(), p50: rank(0.5), p95: rank(0.95), max: rank(1.0) }
}

/// The most deposits between submit and aggregation at once; a deposit that never landed is not counted.
pub fn peak_at_relayer(rows: &[Row]) -> usize {
    let mut edges = rows
        .iter()
        .filter_map(|row| Some([(row.submitted_at_s?, 1), (row.aggregated_at_s?, -1)]))
        .flatten()
        .collect::<Vec<(f64, i64)>>();
    edges.sort_by(|a, b| a.0.total_cmp(&b.0).then(a.1.cmp(&b.1)));
    let mut now = 0;
    edges
        .iter()
        .map(|(_, step)| {
            now += step;
            now
        })
        .max()
        .unwrap_or(0) as usize
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Report {
    pub shape: String,
    pub started: String,
    pub payers: usize,
    pub deposit_wxhopr: String,
    pub scheduled: usize,
    pub relay_p95_limit_s: f64,
    /// Seconds of each shield made for this run, from the call until it is confirmed.
    pub shields_s: Vec<f64>,
    pub setup_errors: Vec<String>,
    pub drain_errors: Vec<String>,
    /// The zero of every `_at_s` and `due_s`.
    pub load_started_unix_s: Option<f64>,
    pub safe_before_wxhopr: String,
    pub safe_after_wxhopr: Option<String>,
    pub gas_xdai: Option<String>,
    pub left_in_pools_wxhopr: Option<String>,
    pub rows: Vec<Row>,
}

impl Report {
    pub fn read(path: &Path) -> anyhow::Result<Self> {
        #[derive(Deserialize)]
        struct File {
            report: Report,
        }
        let bytes = std::fs::read(path).with_context(|| path.display().to_string())?;
        Ok(serde_json::from_slice::<File>(&bytes).with_context(|| path.display().to_string())?.report)
    }

    /// One load that several machines put on Curvy together, on the clock of the first that started.
    pub fn merge(reports: Vec<Self>, machines: usize) -> anyhow::Result<Self> {
        let found = reports.len();
        let origin = reports.iter().filter_map(|report| report.load_started_unix_s).min_by(f64::total_cmp);
        let mut reports = reports.into_iter();
        let mut merged = reports.next().context("no reports to merge")?;
        let first = merged.clone();
        (merged.payers, merged.scheduled) = (0, 0);
        merged.load_started_unix_s = origin;
        for list in [&mut merged.setup_errors, &mut merged.drain_errors] {
            list.clear();
        }
        (merged.rows, merged.shields_s) = (Vec::new(), Vec::new());
        // The machines share the Safe: it is fullest before the first shield and after the last withdrawal.
        let mut before = HoprBalance::zero();
        // A sum without one of the machines would read as the whole, so it is then unknown.
        let complete = found >= machines;
        let mut after = complete.then(HoprBalance::zero);
        let (mut gas, mut left) = (complete.then(XDaiBalance::zero), complete.then(HoprBalance::zero));
        for (machine, report) in std::iter::once(first).chain(reports).enumerate() {
            let shift = report.load_started_unix_s.zip(origin).map_or(0.0, |(start, origin)| start - origin);
            merged.rows.extend(report.rows.into_iter().map(|row| Row {
                payer: row.payer + merged.payers,
                due_s: row.due_s + shift,
                submitted_at_s: row.submitted_at_s.map(|at| at + shift),
                aggregated_at_s: row.aggregated_at_s.map(|at| at + shift),
                ..row
            }));
            merged.payers += report.payers;
            merged.scheduled += report.scheduled;
            merged.shields_s.extend(report.shields_s);
            merged.setup_errors.extend(report.setup_errors.iter().map(|error| format!("machine {machine}: {error}")));
            merged.drain_errors.extend(report.drain_errors.iter().map(|error| format!("machine {machine}: {error}")));
            before = before.max(report.safe_before_wxhopr.parse()?);
            let safe = report.safe_after_wxhopr.map(|safe| safe.parse()).transpose()?;
            after = after.zip(safe).map(|(after, safe)| after.max(safe));
            let amount = report.gas_xdai.map(|amount| amount.parse::<XDaiBalance>()).transpose()?;
            gas = gas.zip(amount).map(|(gas, amount)| gas + amount);
            let amount = report.left_in_pools_wxhopr.map(|amount| amount.parse::<HoprBalance>()).transpose()?;
            left = left.zip(amount).map(|(left, amount)| left + amount);
        }
        if found < machines {
            merged.setup_errors.push(format!("{} of {machines} machines returned no report", machines - found));
        }
        merged.safe_before_wxhopr = before.to_string();
        merged.safe_after_wxhopr = after.map(|after| after.to_string());
        merged.gas_xdai = gas.map(|gas| gas.to_string());
        merged.left_in_pools_wxhopr = left.map(|left| left.to_string());
        Ok(merged)
    }

    fn net_cost(&self) -> Option<String> {
        let before = self.safe_before_wxhopr.parse::<HoprBalance>().ok()?;
        let after = self.safe_after_wxhopr.as_ref()?.parse::<HoprBalance>().ok()?;
        Some(if after > before { format!("-{}", after - before) } else { (before - after).to_string() })
    }

    pub fn verdict(&self) -> (&'static str, Vec<String>) {
        let mut reasons = Vec::new();
        let failed = self.rows.iter().filter(|row| row.error.is_some()).count();
        if failed > 0 {
            reasons.push(format!("{failed} of {} deposits failed", self.rows.len()));
        }
        let refusals: usize = self.rows.iter().filter_map(|row| row.request_errors.get("relayer_refusal")).sum();
        if refusals > 0 {
            reasons.push(format!("{refusals} refusals by the relayer"));
        }
        let relay = self.phase(|row| row.relay_s);
        if relay.p95 > self.relay_p95_limit_s {
            reasons.push(format!("relayer p95 {:.1} s, limit {:.1} s", relay.p95, self.relay_p95_limit_s));
        }
        if !reasons.is_empty() {
            return ("FAIL", reasons);
        }
        if self.rows.is_empty() || !self.setup_errors.is_empty() || self.rows.len() < self.scheduled {
            let reason = format!(
                "{} of {} deposits ran, {} setup errors",
                self.rows.len(),
                self.scheduled,
                self.setup_errors.len()
            );
            return ("INCONCLUSIVE", vec![reason]);
        }
        ("PASS", reasons)
    }

    fn phase(&self, get: impl Fn(&Row) -> Option<f64>) -> Stats {
        stats(self.rows.iter().filter_map(get))
    }

    pub fn json(&self) -> serde_json::Value {
        let (verdict, reasons) = self.verdict();
        serde_json::json!({
            "verdict": verdict,
            "reasons": reasons,
            "peak_at_relayer": peak_at_relayer(&self.rows),
            "net_cost_wxhopr": self.net_cost(),
            "phases": self.phases().into_iter().collect::<BTreeMap<_, _>>(),
            "report": self,
        })
    }

    fn phases(&self) -> [(&'static str, Stats); 7] {
        [
            ("shield", stats(self.shields_s.iter().copied())),
            ("queued", self.phase(|row| Some(row.queued_s))),
            ("quote", self.phase(|row| row.quote_s)),
            ("proof", self.phase(|row| row.proof_s)),
            ("relay", self.phase(|row| row.relay_s)),
            ("commit_final", self.phase(|row| row.commit_final_s)),
            ("withdraw", self.phase(|row| row.withdraw_s)),
        ]
    }

    pub fn markdown(&self) -> String {
        let (verdict, reasons) = self.verdict();
        let unknown = || "not measured".to_owned();
        let mut out = String::new();
        let submitted = self.rows.iter().filter_map(|row| row.submitted_at_s);
        let spread = submitted.clone().fold(0.0, f64::max) - submitted.fold(f64::MAX, f64::min);
        let done = self.rows.iter().filter(|row| row.error.is_none()).count();
        let _ = write!(
            out,
            "# Curvy stress: {}, {} payers, {}\n\n**{verdict}**{}{}\n\n\
             - Deposits: {done} of {} completed, {} scheduled, {} each\n\
             - At the relayer at once: {}\n\
             - First to last submit: {:.1} s\n\
             - Net cost: {} (Safe before minus after, wrong if others use the Safe), gas {}\n\
             - Left in the pools: {}\n\n\
             | phase | n | p50 s | p95 s | max s |\n|---|---|---|---|---|\n",
            self.shape,
            self.payers,
            self.started,
            if reasons.is_empty() { "" } else { ": " },
            reasons.join("; "),
            self.rows.len(),
            self.scheduled,
            self.deposit_wxhopr,
            peak_at_relayer(&self.rows),
            spread.max(0.0),
            self.net_cost().unwrap_or_else(unknown),
            self.gas_xdai.clone().unwrap_or_else(unknown),
            self.left_in_pools_wxhopr.clone().unwrap_or_else(unknown),
        );
        for (name, s) in self.phases() {
            let _ = writeln!(out, "| {name} | {} | {:.1} | {:.1} | {:.1} |", s.n, s.p50, s.p95, s.max);
        }
        let mut errors = BTreeMap::<String, (usize, usize)>::new();
        for row in &self.rows {
            for (class, n) in &row.request_errors {
                errors.entry(class.clone()).or_default().0 += n;
            }
            if let Some(class) = &row.error_class {
                errors.entry(class.clone()).or_default().1 += 1;
            }
        }
        out.push_str("\n| error class | failed requests, retries included | failed deposits |\n|---|---|---|\n");
        for (class, (requests, deposits)) in errors {
            let _ = writeln!(out, "| {class} | {requests} | {deposits} |");
        }
        out.push_str(
            "\n| payer | due s | quote | proof | relay | commit+final | withdraw | submits | error |\n\
             |---|---|---|---|---|---|---|---|---|\n",
        );
        let cell = |value: Option<f64>| value.map_or("-".to_owned(), |value| format!("{value:.1}"));
        for row in &self.rows {
            let _ = writeln!(
                out,
                "| {} | {:.1} | {} | {} | {} | {} | {} | {} | {} |",
                row.payer,
                row.due_s,
                cell(row.quote_s),
                cell(row.proof_s),
                cell(row.relay_s),
                cell(row.commit_final_s),
                cell(row.withdraw_s),
                row.submits,
                row.error.as_deref().unwrap_or("").replace(['|', '\n'], " "),
            );
        }
        for (title, list) in [("Setup errors", &self.setup_errors), ("Drain errors", &self.drain_errors)] {
            if !list.is_empty() {
                let _ = write!(out, "\n## {title}\n\n- {}\n", list.join("\n- "));
            }
        }
        out
    }
}

#[cfg(test)]
mod tests {
    use std::time::Duration;

    use super::*;

    fn call(start: Instant, path: &str, at: u64, ended: u64, status: Option<u16>) -> Call {
        Call {
            started: start + Duration::from_secs(at),
            ended: start + Duration::from_secs(ended),
            path: path.to_owned(),
            status,
            error: None,
        }
    }

    fn row(start: Instant, error: Option<&str>, submit_status: Option<u16>) -> Row {
        let at = |secs| Some(start + Duration::from_secs(secs));
        let deposit = Deposit {
            started: start + Duration::from_secs(1),
            aggregated: at(20),
            finalized: at(50),
            withdrawn: at(65),
            error: error.map(str::to_owned),
        };
        let calls = vec![
            call(start, "/relay/paymaster", 1, 2, None),
            call(start, "/protocol", 2, 3, Some(200)),
            call(start, "/relay/submit", 8, 9, submit_status),
            call(start, "/relay/submission/x/status", 10, 11, Some(200)),
            call(start, "/relay/submit", 55, 56, Some(200)),
        ];
        Row::new(0, start, start, &deposit, calls)
    }

    fn report(rows: Vec<Row>) -> Report {
        Report {
            shape: "burst".into(),
            started: "2026-12-28T00:00:00Z".into(),
            payers: 1,
            deposit_wxhopr: "0.01 wxHOPR".into(),
            scheduled: 1,
            relay_p95_limit_s: 30.0,
            shields_s: vec![],
            setup_errors: vec![],
            drain_errors: vec![],
            load_started_unix_s: Some(1000.0),
            safe_before_wxhopr: "10 wxHOPR".into(),
            safe_after_wxhopr: None,
            gas_xdai: None,
            left_in_pools_wxhopr: None,
            rows,
        }
    }

    #[test]
    fn a_deposit_splits_into_its_phases() {
        let row = row(Instant::now(), None, Some(200));
        assert_eq!(
            [row.quote_s, row.proof_s, row.relay_s, row.commit_final_s, row.withdraw_s],
            [2.0, 5.0, 12.0, 30.0, 15.0].map(Some)
        );
        assert_eq!((row.queued_s, row.submits), (1.0, 1), "the submit of the withdrawal is not the deposit's");
        assert_eq!(row.request_errors, BTreeMap::from([("paymaster_timeout".to_owned(), 1)]));
    }

    #[test]
    fn the_verdict_follows_the_thresholds() {
        let start = Instant::now();
        assert_eq!(report(vec![row(start, None, Some(200))]).verdict().0, "PASS");
        assert_eq!(report(vec![row(start, Some("boom"), Some(200))]).verdict().0, "FAIL");
        assert_eq!(report(vec![row(start, None, Some(422))]).verdict().0, "FAIL");
        assert_eq!(report(vec![]).verdict().0, "INCONCLUSIVE");
        let slow = Report { relay_p95_limit_s: 11.0, ..report(vec![row(start, None, Some(200))]) };
        assert_eq!(slow.verdict().0, "FAIL");
    }

    #[test]
    fn machines_merge_on_one_clock_and_one_safe() {
        let start = Instant::now();
        let machine = |started: f64, before: &str, after: &str| Report {
            load_started_unix_s: Some(started),
            safe_before_wxhopr: before.into(),
            safe_after_wxhopr: Some(after.into()),
            gas_xdai: Some("0.1 xDai".into()),
            ..report(vec![row(start, None, Some(200))])
        };
        // Through JSON, as the machines hand them over.
        let path = std::env::temp_dir().join(format!("curvy-stress-merge-{}.json", std::process::id()));
        std::fs::write(&path, machine(1005.0, "9 wxHOPR", "9.5 wxHOPR").json().to_string()).unwrap();
        let late = Report::read(&path).unwrap();
        std::fs::remove_file(&path).unwrap();
        let reports = vec![late, machine(1000.0, "10 wxHOPR", "9.25 wxHOPR")];

        let merged = Report::merge(reports.clone(), 2).unwrap();
        assert_eq!(merged.verdict().0, "PASS");
        assert_eq!((merged.payers, merged.scheduled, peak_at_relayer(&merged.rows)), (2, 2, 2));
        assert_eq!(merged.rows.iter().map(|row| (row.payer, row.due_s)).collect::<Vec<_>>(), [(0, 5.0), (1, 0.0)]);
        assert_eq!(merged.net_cost().as_deref(), Some("0.5 wxHOPR"));
        assert_eq!(merged.gas_xdai.as_deref(), Some("0.2 xDai"));
        assert_eq!(merged.left_in_pools_wxhopr, None, "no machine measured it");

        let unmeasured = |report: &Report| (report.net_cost(), report.gas_xdai.clone()) == (None, None);
        let missing = Report::merge(reports.clone(), 3).unwrap();
        assert_eq!(missing.verdict().0, "INCONCLUSIVE");
        assert!(unmeasured(&missing));
        let interrupted = Report { safe_after_wxhopr: None, gas_xdai: None, ..reports[0].clone() };
        assert!(unmeasured(&Report::merge(vec![interrupted, reports[1].clone()], 2).unwrap()));
    }

    #[test]
    fn overlap_counts_only_simultaneous_deposits() {
        let start = Instant::now();
        let at = |from: f64, to: f64| Row {
            submitted_at_s: Some(from),
            aggregated_at_s: Some(to),
            ..row(start, None, Some(200))
        };
        assert_eq!(peak_at_relayer(&[at(0.0, 10.0), at(5.0, 15.0), at(10.0, 20.0)]), 2);
        assert_eq!(peak_at_relayer(&[]), 0);
    }

    #[test]
    fn percentiles_are_nearest_rank() {
        let s = stats((1..=20).map(f64::from));
        assert_eq!((s.n, s.p50, s.p95, s.max), (20, 10.0, 19.0, 20.0));
        assert_eq!(stats(std::iter::empty()).max, 0.0);
    }

    #[test]
    fn errors_of_the_fleet_runs_are_classified() {
        for (error, class) in [
            ("PIX aggregation input not found in committed tree", "not_in_committed_tree"),
            ("the Curvy relayer is unreachable: HTTP 502: (http://x/relay/paymaster?chainId=100)", "paymaster_timeout"),
            ("the Curvy relayer is unreachable: HTTP 502: (http://x/relay/submit)", "relayer_unreachable"),
            ("the Curvy relayer rejected the submission: HTTP 422", "relayer_refusal"),
            ("something new", "other"),
        ] {
            assert_eq!(classify(error), class, "{error}");
        }
    }
}
