//! Stresses Curvy deposits on chain, with no VPN client, hoprd or exit. See README.md.

mod payer;
mod proxy;
mod report;

use std::{
    path::PathBuf,
    process::ExitCode,
    sync::Arc,
    time::{Duration, Instant, SystemTime},
};

use anyhow::{Context, bail, ensure};
use clap::{Args, Parser, Subcommand, ValueEnum};
use futures::{StreamExt, future::join_all, stream::FuturesUnordered};
use hopr_api::{
    chain::ChainValues,
    node::NodeOnchainIdentity,
    types::{
        crypto::prelude::Keypair,
        keypair::key_pair::HoprKeys,
        primitive::prelude::{Address, HoprBalance, XDaiBalance},
    },
};
use hopr_chain_connector::{
    BlockchainConnectorConfig, HoprBlokliClientConfig, create_blokli_client,
    create_trustful_hopr_blokli_connector_in_memory,
};
use payer::{Payer, Setup, state_file};
use report::{Report, Row};
use tokio::sync::{Mutex, mpsc, watch};

#[derive(Parser)]
struct Cli {
    #[command(subcommand)]
    command: Command,
}

#[derive(Args)]
struct NodeArgs {
    /// hoprd identity file; its chain key signs the shields.
    #[arg(long, env = "CURVY_STRESS_IDENTITY")]
    identity: PathBuf,
    #[arg(long, env = "CURVY_STRESS_IDENTITY_PASSWORD", hide_env_values = true)]
    identity_password: String,
    #[arg(long, env = "CURVY_STRESS_SAFE")]
    safe: Address,
    #[arg(long, env = "CURVY_STRESS_MODULE")]
    module: Address,
    #[arg(long, env = "CURVY_STRESS_BLOKLI_URL", default_value = "https://blokli.piz-palu.gnosisvpn.io")]
    blokli_url: String,
    /// Prod is https://api.curvy.box. No default, so that stressing it is always a decision.
    #[arg(long, env = "CURVY_STRESS_RELAYER_URL")]
    relayer_url: String,
    /// The payers' Curvy identities and notes. Losing it, or the password, loses what is in the pools.
    #[arg(long, env = "CURVY_STRESS_STATE_DIR")]
    state_dir: PathBuf,
    /// Seals the state and derives the payees' keys, so it must be strong and never change.
    #[arg(long, env = "CURVY_STRESS_STATE_PASSWORD", hide_env_values = true)]
    state_password: String,
    /// How long one deposit may wait for the committed tree, and then for its own note.
    #[arg(long, default_value = "5m")]
    timeout: humantime::Duration,
}

#[derive(Subcommand)]
enum Command {
    /// Shield, put load on Curvy, withdraw everything, write the report.
    Run(Box<RunArgs>),
    /// Withdraw what earlier runs left in the pools of the state directory.
    Drain(NodeArgs),
    /// One report from the `report.json` files of machines that ran the same load together.
    Merge {
        /// How many machines there were: a missing report makes the run inconclusive.
        #[arg(long)]
        machines: usize,
        #[arg(long)]
        out: PathBuf,
        reports: Vec<PathBuf>,
    },
}

#[derive(Clone, Copy, Debug, ValueEnum)]
enum Shape {
    /// One deposit of every payer at once.
    Burst,
    /// `step` deposits, then `step` more than before after each `every`, until the first failure.
    Ramp,
    /// `rate` deposits a minute for `duration`.
    Soak,
}

#[derive(Args)]
struct RunArgs {
    #[command(flatten)]
    node: NodeArgs,
    shape: Shape,
    #[arg(long, default_value_t = 50)]
    payers: usize,
    #[arg(long, default_value_t = 5)]
    step: usize,
    #[arg(long, default_value = "1m")]
    every: humantime::Duration,
    #[arg(long, default_value_t = 6)]
    rate: usize,
    #[arg(long, default_value = "1h")]
    duration: humantime::Duration,
    #[arg(long, default_value = "0.01 wxHOPR")]
    amount: HoprBalance,
    /// Room for the fees of one deposit; the relayer asked about 0.001 wxHOPR in December 2026.
    #[arg(long, default_value = "0.005 wxHOPR")]
    fee_allowance: HoprBalance,
    /// The most the run may shield from the Safe; it refuses to start above it.
    #[arg(long, default_value = "5 wxHOPR")]
    max_shield: HoprBalance,
    /// Wait after shielding, for Curvy to commit the funding notes. Too short, and the burst spreads out.
    #[arg(long, default_value = "2m")]
    settle: humantime::Duration,
    /// Hold the load until this moment (RFC 3339), so that several machines start together.
    #[arg(long, env = "CURVY_STRESS_START_AT")]
    start_at: Option<humantime::Timestamp>,
    #[arg(long, default_value_t = 30.0)]
    relay_p95_limit: f64,
    /// Leave the float in the pools for the next run.
    #[arg(long)]
    keep_float: bool,
    #[arg(long, default_value = "curvy-runs")]
    out: PathBuf,
}

/// When each deposit is due, from the start of the load. A ramp ends where its next step needs more than all payers.
fn schedule(args: &RunArgs) -> Vec<Duration> {
    match args.shape {
        Shape::Burst => vec![Duration::ZERO; args.payers],
        Shape::Ramp => (1..=args.payers / args.step.max(1))
            .flat_map(|step| std::iter::repeat_n(*args.every * (step as u32 - 1), step * args.step))
            .collect(),
        Shape::Soak => {
            let gap = Duration::from_secs(60) / args.rate.max(1) as u32;
            (0u32..).map(|n| gap * n).take_while(|due| *due < *args.duration).collect()
        }
    }
}

/// Exits 0 PASS, 1 FAIL, 2 cannot run, 3 INCONCLUSIVE, like the release gate, and 4 PASS with a failed withdrawal.
#[tokio::main]
async fn main() -> ExitCode {
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| "warn,curvy_stress=info,hopr_strategy=info".into()),
        )
        .with_writer(std::io::stderr)
        .init();
    execute(Cli::parse()).await.unwrap_or_else(|error| {
        eprintln!("Error: {error:#}");
        ExitCode::from(2)
    })
}

async fn execute(cli: Cli) -> anyhow::Result<ExitCode> {
    match cli.command {
        Command::Run(args) => run(&connect(&args.node).await?, &args).await,
        Command::Merge { machines, out, reports } => {
            let reports = reports.iter().map(|path| Report::read(path)).collect::<anyhow::Result<Vec<_>>>()?;
            // The launcher knows better which funds are left: a VM drains again after its report.
            finish(&Report::merge(reports, machines)?, &out, false)
        }
        Command::Drain(node) => {
            let setup = connect(&node).await?;
            let (mut payers, mut index) = (Vec::new(), 0);
            while state_file(&setup.state_dir, index).exists() {
                payers.push(Payer::open(&setup, index).await?);
                index += 1;
            }
            ensure!(!payers.is_empty(), "no payers in {}", setup.state_dir.display());
            let (left, errors) = drain(&mut payers).await;
            println!("left in the pools: {left}\n{}", errors.join("\n"));
            Ok(u8::from(!errors.is_empty()).into())
        }
    }
}

async fn connect(args: &NodeArgs) -> anyhow::Result<Setup> {
    std::fs::create_dir_all(&args.state_dir)?;
    let path = args.identity.to_str().context("the identity path is not UTF-8")?;
    let (keys, _) = HoprKeys::read_eth_keystore(path, &args.identity_password)
        .map_err(|error| anyhow::anyhow!("reading the identity {path}: {error}"))?;
    let client = create_blokli_client(HoprBlokliClientConfig::new(args.blokli_url.parse()?));
    let mut connector = create_trustful_hopr_blokli_connector_in_memory(
        &keys.chain_key,
        BlockchainConnectorConfig::default(),
        client,
        args.module,
    )
    .await?;
    connector.connect().await?;
    Ok(Setup {
        connector: Arc::new(connector),
        identity: NodeOnchainIdentity {
            node_address: keys.chain_key.public().to_address(),
            safe_address: args.safe,
            module_address: args.module,
        },
        blokli_url: args.blokli_url.clone(),
        relayer_url: args.relayer_url.clone(),
        state_dir: args.state_dir.clone(),
        password: args.state_password.clone(),
        timeout: *args.timeout,
    })
}

async fn balances(setup: &Setup) -> anyhow::Result<(HoprBalance, XDaiBalance)> {
    let safe = ChainValues::balance(&*setup.connector, setup.identity.safe_address).await?;
    let gas = ChainValues::balance(&*setup.connector, setup.identity.node_address).await?;
    Ok((safe, gas))
}

async fn run(setup: &Setup, args: &RunArgs) -> anyhow::Result<ExitCode> {
    ensure!(args.payers > 0, "a run needs payers");
    let due = schedule(args);
    ensure!(!due.is_empty(), "nothing to do: a ramp needs payers >= step");
    if let Some(start_at) = args.start_at {
        ensure!(until(*start_at) > *args.settle, "--start-at {start_at} leaves no time to shield and settle");
    }
    let quota = due.len().div_ceil(args.payers);
    // One more than the payer's share, which pays for withdrawing the rest.
    let float = (args.amount + args.fee_allowance) * (quota + 1) as u64;

    let mut payers = Vec::with_capacity(args.payers);
    for index in 0..args.payers {
        payers.push(Payer::open(setup, index).await?);
    }
    let mut short = 0u64;
    for payer in &payers {
        short += u64::from(payer.balance().await? < float);
    }
    let (safe_before, gas_before) = balances(setup).await?;
    let to_shield = float * short;
    tracing::info!(deposits = due.len(), payers = args.payers, %float, %to_shield, %safe_before, %gas_before, "starting");
    if to_shield > args.max_shield {
        bail!("the run would shield {to_shield}, more than --max-shield {}", args.max_shield);
    }
    ensure!(safe_before >= to_shield, "the Safe holds {safe_before}, the run shields {to_shield}");
    ensure!(short == 0 || !gas_before.is_zero(), "the node {} has no xDAI for gas", setup.identity.node_address);

    let mut report = Report {
        shape: format!("{:?}", args.shape).to_lowercase(),
        started: humantime::format_rfc3339_seconds(SystemTime::now()).to_string(),
        payers: args.payers,
        deposit_wxhopr: args.amount.to_string(),
        scheduled: due.len(),
        relay_p95_limit_s: args.relay_p95_limit,
        shields_s: Vec::new(),
        setup_errors: Vec::new(),
        drain_errors: Vec::new(),
        load_started_unix_s: None,
        safe_before_wxhopr: safe_before.to_string(),
        safe_after_wxhopr: None,
        gas_xdai: None,
        left_in_pools_wxhopr: None,
        rows: Vec::new(),
    };
    let out = args.out.join(format!("{}-{}", report.started.replace(':', ""), report.shape));
    // Before any money moves, so that an unwritable directory stops the run here.
    write_report(&report, &out)?;

    let shields = join_all(payers.iter().map(|payer| async move {
        let started = Instant::now();
        (payer.index, payer.top_up(float, float).await, started.elapsed().as_secs_f64())
    }))
    .await;
    let mut funded = vec![true; args.payers];
    for (index, result, secs) in shields {
        match result {
            Ok(true) => report.shields_s.push(secs),
            Ok(false) => {}
            Err(error) => {
                funded[index] = false;
                report.setup_errors.push(format!("payer {index}: {error:#}"));
            }
        }
    }

    let payers = payers.into_iter().map(|payer| Arc::new(Mutex::new(payer))).collect::<Vec<_>>();
    let idle = payers.iter().zip(&funded).filter(|(_, funded)| **funded).map(|(payer, _)| payer.clone()).collect();
    let interrupted = tokio::signal::ctrl_c();
    tokio::pin!(interrupted);
    let settle = if report.shields_s.is_empty() { Duration::ZERO } else { *args.settle };
    let settle = settle.max(args.start_at.map_or(Duration::ZERO, |start_at| until(*start_at)));
    let stopped = tokio::select! {
        _ = tokio::time::sleep(settle) => false,
        _ = &mut interrupted => true,
    };
    if !stopped {
        report.load_started_unix_s = Some(SystemTime::now().duration_since(SystemTime::UNIX_EPOCH)?.as_secs_f64());
        let stop = watch::Sender::new(false);
        let load = load(idle, &due, quota, args, stop.clone());
        tokio::pin!(load);
        report.rows = tokio::select! {
            rows = &mut load => rows,
            _ = &mut interrupted => {
                tracing::warn!("interrupted: no new deposits, waiting for the open ones, then withdrawing");
                stop.send_replace(true);
                load.await
            }
        };
    }
    if matches!(args.shape, Shape::Ramp) && report.rows.iter().any(|row| row.error.is_some()) {
        report.scheduled = report.rows.len();
    }
    if let Err(error) = write_report(&report, &out) {
        tracing::error!("the report before the withdrawal was not written: {error:#}");
    }

    let mut payers = payers
        .into_iter()
        .map(|payer| Arc::into_inner(payer).expect("the load is over").into_inner())
        .collect::<Vec<_>>();
    if args.keep_float {
        let mut left = HoprBalance::zero();
        for payer in &payers {
            left += payer.balance().await?;
        }
        report.left_in_pools_wxhopr = Some(left.to_string());
    } else {
        let (left, errors) = drain(&mut payers).await;
        report.left_in_pools_wxhopr = Some(left.to_string());
        report.drain_errors = errors;
    }
    let (safe_after, gas_after) = balances(setup).await?;
    report.safe_after_wxhopr = Some(safe_after.to_string());
    report.gas_xdai = Some((gas_before - gas_after).to_string());
    finish(&report, &out, !report.drain_errors.is_empty())
}

fn until(moment: SystemTime) -> Duration {
    moment.duration_since(SystemTime::now()).unwrap_or_default()
}

fn finish(report: &Report, out: &std::path::Path, undrained: bool) -> anyhow::Result<ExitCode> {
    write_report(report, out)?;
    let (verdict, reasons) = report.verdict();
    println!("{verdict} {}\n{}", reasons.join("; "), out.join("report.md").display());
    Ok(match verdict {
        "PASS" if undrained => 4,
        "PASS" => 0,
        "FAIL" => 1,
        _ => 3,
    }
    .into())
}

/// Starts each deposit when it is due, on the payer that has been idle longest, and collects them all.
/// No payer gets more than `quota`, which is what its float pays for.
async fn load(
    idle: Vec<Arc<Mutex<Payer>>>,
    due: &[Duration],
    quota: usize,
    args: &RunArgs,
    stop: watch::Sender<bool>,
) -> Vec<Row> {
    if idle.is_empty() {
        return Vec::new();
    }
    let affordable = idle.len() * quota;
    let (release, mut waiting) = mpsc::unbounded_channel();
    for payer in idle {
        let _ = release.send((payer, quota));
    }
    let mut stopped = stop.subscribe();
    let load_start = Instant::now();
    let running = FuturesUnordered::new();
    for offset in due.iter().take(affordable) {
        let due_at = load_start + *offset;
        let next = async {
            tokio::time::sleep_until(due_at.into()).await;
            waiting.recv().await.expect("`release` is still held here")
        };
        let (payer, quota) = tokio::select! {
            _ = stopped.wait_for(|stop| *stop) => break,
            next = next => next,
        };
        if *stop.borrow() {
            break;
        }
        let (release, stop, amount) = (release.clone(), stop.clone(), args.amount);
        let stop_on_failure = matches!(args.shape, Shape::Ramp);
        running.push(tokio::spawn(async move {
            let row = {
                let mut payer = payer.lock().await;
                payer.calls.lock().expect("not poisoned").clear();
                let deposit = payer.deposit(amount).await;
                let calls = std::mem::take(&mut *payer.calls.lock().expect("not poisoned"));
                Row::new(payer.index, load_start, due_at, &deposit, calls)
            };
            if let Some(error) = &row.error {
                tracing::warn!(payer = row.payer, %error, "deposit failed");
                if stop_on_failure {
                    stop.send_replace(true);
                }
            }
            if quota > 1 {
                let _ = release.send((payer, quota - 1));
            }
            row
        }));
    }
    let mut rows = running.map(|row| row.expect("a deposit task panicked")).collect::<Vec<_>>().await;
    rows.sort_by(|a, b| a.due_s.total_cmp(&b.due_s).then(a.payer.cmp(&b.payer)));
    rows
}

async fn drain(payers: &mut [Payer]) -> (HoprBalance, Vec<String>) {
    let mut errors = Vec::new();
    for result in join_all(payers.iter_mut().map(Payer::drain)).await {
        if let Err(error) = result {
            errors.push(format!("{error:#}"));
        }
    }
    let mut left = HoprBalance::zero();
    for payer in payers.iter() {
        match payer.balance().await {
            Ok(balance) => left += balance,
            Err(error) => errors.push(format!("payer {}: {error:#}", payer.index)),
        }
    }
    (left, errors)
}

fn write_report(report: &Report, out: &std::path::Path) -> anyhow::Result<()> {
    std::fs::create_dir_all(out)?;
    std::fs::write(out.join("report.json"), serde_json::to_vec_pretty(&report.json())?)?;
    Ok(std::fs::write(out.join("report.md"), report.markdown())?)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[derive(Parser)]
    struct Load {
        #[command(flatten)]
        args: RunArgs,
    }

    fn due_secs(args: &str) -> Vec<u64> {
        let zero = Address::default();
        let node = format!(
            "--identity i --identity-password p --safe {zero} --module {zero} --relayer-url r --state-dir s --state-password p"
        );
        let load =
            Load::try_parse_from(format!("test {node} {args}").split(' ')).unwrap_or_else(|error| panic!("{error}"));
        schedule(&load.args).iter().map(Duration::as_secs).collect()
    }

    #[test]
    fn shapes_schedule_their_deposits() {
        assert_eq!(due_secs("burst --payers 3"), [0, 0, 0]);
        assert_eq!(due_secs("ramp --payers 5 --step 2 --every 1m"), [0, 0, 60, 60, 60, 60]);
        assert_eq!(due_secs("soak --rate 2 --duration 90s"), [0, 30, 60]);
    }
}
