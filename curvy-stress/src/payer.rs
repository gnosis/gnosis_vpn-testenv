use std::{
    collections::BTreeSet,
    num::NonZeroU32,
    path::{Path, PathBuf},
    sync::Arc,
    time::{Duration, Instant},
};

use anyhow::{Context, bail};
use hopr_api::{
    chain::DepositPool,
    node::{HasChainApi, NodeOnchainIdentity, PixAddressId},
    types::{
        crypto::{
            prelude::{BjjKeypair, Keypair},
            types::Hash,
        },
        internal::prelude::HoprPseudonym,
        primitive::prelude::{BytesRepresentable, HoprBalance, U256},
    },
};
use hopr_chain_connector::{HoprBlockchainSafeInMemoryConnector, blokli_client::BlokliClient};
use hopr_strategy::{
    errors::StrategyError,
    pix::pools::curvy::{CurvyDepositPool, CurvyDepositPoolConfig, CurvyDepositPoolError, RsSdkCurvyAdapterError},
    testing::PixNode,
};
use serde::{Deserialize, Serialize};

use crate::proxy::{self, Calls};

pub type Connector = Arc<HoprBlockchainSafeInMemoryConnector<BlokliClient>>;

pub struct Setup {
    pub connector: Connector,
    pub identity: NodeOnchainIdentity,
    pub blokli_url: String,
    pub relayer_url: String,
    pub state_dir: PathBuf,
    pub password: String,
    pub timeout: Duration,
}

/// The deposits whose wxHOPR may still be in the shielded pool. Their owner keys derive from the password.
#[derive(Default, Serialize, Deserialize)]
struct Book {
    last: u32,
    open: BTreeSet<u32>,
}

/// One synthetic payer and its payee. A pool runs its deposits one at a time, so each payer has its own.
pub struct Payer {
    pub index: usize,
    pool: CurvyDepositPool<PixNode<Connector>>,
    node: Arc<PixNode<Connector>>,
    password: String,
    book_path: PathBuf,
    book: Book,
    pub calls: Calls,
}

/// Moments of one deposit; a missing one was not reached.
pub struct Deposit {
    pub started: Instant,
    pub aggregated: Option<Instant>,
    pub finalized: Option<Instant>,
    pub withdrawn: Option<Instant>,
    pub error: Option<String>,
}

pub fn state_file(state_dir: &Path, index: usize) -> PathBuf {
    state_dir.join(format!("payer-{index:03}.redb"))
}

impl Payer {
    pub async fn open(setup: &Setup, index: usize) -> anyhow::Result<Self> {
        let (relayer_url, calls) = proxy::start(&setup.relayer_url).await?;
        let node = Arc::new(PixNode::new(setup.connector.clone(), setup.identity));
        let config = CurvyDepositPoolConfig {
            blokli_url: setup.blokli_url.parse()?,
            relayer_url: Some(relayer_url.parse()?),
            state_path: Some(state_file(&setup.state_dir, index)),
            max_deposit_tracking_time: setup.timeout,
            ..Default::default()
        };
        let pool = CurvyDepositPool::new(node.clone(), config, &setup.password)?;
        let book_path = state_file(&setup.state_dir, index).with_extension("json");
        let book = match std::fs::read(&book_path) {
            Ok(bytes) => serde_json::from_slice(&bytes).with_context(|| book_path.display().to_string())?,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => Book::default(),
            Err(error) => return Err(error).with_context(|| book_path.display().to_string()),
        };
        Ok(Self { index, pool, node, password: setup.password.clone(), book_path, book, calls })
    }

    pub async fn balance(&self) -> anyhow::Result<HoprBalance> {
        Ok(self.pool.available_balance().await?)
    }

    /// Shields `float` when less than `needed` is left from earlier runs.
    pub async fn top_up(&self, needed: HoprBalance, float: HoprBalance) -> anyhow::Result<bool> {
        if self.balance().await? >= needed {
            return Ok(false);
        }
        self.pool.fund(float).await?;
        Ok(true)
    }

    pub async fn deposit(&mut self, amount: HoprBalance) -> Deposit {
        let mut deposit =
            Deposit { started: Instant::now(), aggregated: None, finalized: None, withdrawn: None, error: None };
        if let Err(error) = self.run_deposit(amount, &mut deposit).await {
            deposit.error = Some(format!("{error:#}"));
        }
        deposit
    }

    async fn run_deposit(&mut self, amount: HoprBalance, deposit: &mut Deposit) -> anyhow::Result<()> {
        // On disk before any money moves: a deposit missing from the book is never swept.
        self.book.last += 1;
        let number = self.book.last;
        self.book.open.insert(number);
        self.save_book()?;

        let (id, key) = self.owner(number)?;
        let data = self.pool.generate_deposit_data(&id).await?;
        let committed = self.pool.notify_deposit(id, *key.public(), amount)?;
        if let Err(error) = self.pool.deposit_funds_to(&id, key.public(), amount, data).await {
            if error.moved_no_funds() {
                self.close(number)?;
            }
            return Err(error.into());
        }
        deposit.aggregated = Some(Instant::now());
        committed.await.context("waiting for the committed note")?;
        deposit.finalized = Some(Instant::now());
        self.sweep(number).await.context("withdrawing")?;
        deposit.withdrawn = Some(Instant::now());
        Ok(())
    }

    async fn sweep(&mut self, number: u32) -> anyhow::Result<()> {
        let (id, key) = self.owner(number)?;
        self.pool.withdraw_deposit(&id, &key, self.node.identity().safe_address, None).await?;
        self.close(number)
    }

    /// Withdraws open deposits, then pays the rest of the float to itself: a pool cannot withdraw its funding.
    pub async fn drain(&mut self) -> anyhow::Result<HoprBalance> {
        let mut failures = Vec::new();
        for number in self.book.open.clone() {
            if let Err(error) = self.sweep(number).await {
                failures.push(format!("deposit {number}: {error:#}"));
            }
        }
        let mut amount = self.balance().await?;
        while !amount.is_zero() {
            let deposit = self.deposit_or_shortfall(amount).await;
            match deposit {
                Ok(None) => break,
                Ok(Some(short_by)) if short_by < amount => amount -= short_by,
                Ok(Some(_)) => break,
                Err(error) => {
                    failures.push(format!("float: {error:#}"));
                    break;
                }
            }
        }
        if !failures.is_empty() {
            bail!("payer {}: {}", self.index, failures.join("; "));
        }
        self.balance().await
    }

    /// `Some(shortfall)` when the fees do not fit next to `amount`.
    async fn deposit_or_shortfall(&mut self, amount: HoprBalance) -> anyhow::Result<Option<HoprBalance>> {
        let available = self.balance().await?;
        let mut deposit =
            Deposit { started: Instant::now(), aggregated: None, finalized: None, withdrawn: None, error: None };
        match self.run_deposit(amount, &mut deposit).await {
            Ok(()) => Ok(None),
            Err(error) => match required_funding(&error) {
                // The relayer's quote moves between two calls, so ask for a little less than what fits now.
                Some(required) if required > available => {
                    Ok(Some(HoprBalance::from((required - available).amount() * 11u32 / 10u32)))
                }
                _ => Err(error),
            },
        }
    }

    fn owner(&self, number: u32) -> anyhow::Result<(PixAddressId, BjjKeypair)> {
        let session = HoprPseudonym::try_from(
            &Hash::create(&[b"curvy-stress session", self.password.as_bytes(), &self.index.to_be_bytes()]).as_ref()
                [..HoprPseudonym::SIZE],
        )?;
        let id = PixAddressId::new(&session, NonZeroU32::new(number).context("deposits count from 1")?);
        // Not every hash is a valid scalar of the curve.
        let key = (0u8..=255)
            .find_map(|attempt| {
                let secret = Hash::create(&[b"curvy-stress owner", self.password.as_bytes(), id.as_ref(), &[attempt]]);
                BjjKeypair::from_secret(secret.as_ref()).ok()
            })
            .context("no valid owner key")?;
        Ok((id, key))
    }

    fn close(&mut self, number: u32) -> anyhow::Result<()> {
        self.book.open.remove(&number);
        self.save_book()
    }

    fn save_book(&self) -> anyhow::Result<()> {
        let temporary = self.book_path.with_extension("json.tmp");
        std::fs::write(&temporary, serde_json::to_vec(&self.book)?)?;
        Ok(std::fs::rename(&temporary, &self.book_path)?)
    }
}

fn required_funding(error: &anyhow::Error) -> Option<HoprBalance> {
    let StrategyError::Other(error) = error.downcast_ref::<StrategyError>()? else {
        return None;
    };
    let CurvyDepositPoolError::Adapter(error) = error.downcast_ref::<CurvyDepositPoolError>()? else {
        return None;
    };
    match error.downcast_ref::<RsSdkCurvyAdapterError>()? {
        RsSdkCurvyAdapterError::NoFunding { required } => Some(HoprBalance::from(U256::from(*required))),
        _ => None,
    }
}
