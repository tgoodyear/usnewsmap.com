//! `usnm-controller schedule | refill | collect | hold | restore | report`: one service per worker.

use std::cell::Cell;
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use anyhow::{ensure, Context};
use clap::{Args, Parser, Subcommand, ValueEnum};
use usnm_controller::collect;
use usnm_controller::config::{Config, Refill};
use usnm_controller::db::Db;
use usnm_controller::host::Commands;
use usnm_controller::lease::{self, Taken};
use usnm_controller::ledger::{self, Mode};
use usnm_controller::refill::{self, Live, Refusals, Step};
use usnm_controller::report;
use usnm_controller::restore::{self, Input};
use usnm_controller::scheduler;
use usnm_controller::status::StatusPage;
use usnm_controller::store;

#[derive(Parser)]
#[command(about = "The BOINC controller's scheduler and workers", version)]
struct Cli {
    #[command(subcommand)]
    command: Command,
}

#[derive(Args)]
struct Database {
    /// A file with the controller database's location:
    /// postgres://host/db?user=&sslcert=&sslkey=&sslrootcert=
    #[arg(long, value_name = "FILE")]
    database_file: PathBuf,
}

#[derive(Args)]
struct Worker {
    #[command(flatten)]
    database: Database,
    /// The plans to watch (JSON).
    #[arg(long, value_name = "FILE")]
    config: PathBuf,
    /// Seconds between looks when nothing wakes the worker.
    #[arg(long, default_value_t = 30, value_parser = clap::value_parser!(u64).range(5..=300))]
    poll_secs: u64,
    /// Look once and exit; a failed look is a failed exit.
    #[arg(long)]
    once: bool,
}

#[derive(Subcommand)]
enum Command {
    /// Read BOINC's counts and add a job for each plan that runs low.
    Schedule {
        #[command(flatten)]
        worker: Worker,
        /// While a plan stays low, add another job this many seconds after the last one ended.
        #[arg(long, default_value_t = 600, value_parser = clap::value_parser!(u64).range(30..=86_400))]
        again_secs: u64,
    },
    /// Take refill jobs. A plan whose configuration has `refill.live` is refilled: its pages are
    /// claimed, exported and submitted. For any other plan it only records what would be done.
    Refill {
        #[command(flatten)]
        worker: Worker,
        /// Only record what would be done, for every plan.
        #[arg(long)]
        shadow: bool,
        /// Settle once what the last holds of every live plan left, refill nothing, and exit. For
        /// the way back to the tick.
        #[arg(long, conflicts_with = "shadow")]
        settle: bool,
    },
    /// Publish the finished pages of every plan whose configuration has `collect.live`. It needs no
    /// database.
    Collect {
        /// The plans (JSON).
        #[arg(long, value_name = "FILE")]
        config: PathBuf,
        /// Seconds between looks once nothing is left to collect.
        #[arg(long, default_value_t = 30, value_parser = clap::value_parser!(u64).range(5..=300))]
        poll_secs: u64,
        /// Give every plan one turn and exit. A failed turn is a failed exit.
        #[arg(long)]
        once: bool,
    },
    /// Hold the lease of every plan in the configuration, for the workers to join.
    Hold {
        #[command(flatten)]
        database: Database,
        /// The plans (JSON).
        #[arg(long, value_name = "FILE")]
        config: PathBuf,
        /// This holder's name. A holder that comes back under its name goes on with its leases.
        #[arg(long, default_value = "hold", value_parser = clap::builder::NonEmptyStringValueParser::new())]
        holder: String,
        /// Another holder may take a lease over when it was not renewed for this many seconds.
        #[arg(long, default_value_t = 120, value_parser = clap::value_parser!(u64).range(30..=3600))]
        lease_secs: u64,
        /// Where this holder notes how far the ledger has come. It must not be on the database's
        /// disk: a ledger that is behind the note was put back, and the holder closes it.
        #[arg(long, value_name = "FILE")]
        seen_file: PathBuf,
    },
    /// Close the reservation ledger, or open it from what is true now. Without --apply it only
    /// says what it would do.
    Restore {
        #[command(flatten)]
        database: Database,
        /// Close the ledger and raise every lease generation. Every worker stops.
        #[arg(long, required_unless_present = "mode", conflicts_with_all = ["mode", "input"])]
        begin: bool,
        /// Open the closed ledger in this mode.
        #[arg(long)]
        mode: Option<OpenMode>,
        /// The page owners and charges to open it with (JSON), for the live mode.
        #[arg(long, value_name = "FILE", required_if_eq("mode", "live"))]
        input: Option<PathBuf>,
        #[arg(long)]
        apply: bool,
    },
    /// The last days as one JSON line per plan: how long the worker took to decide and until
    /// the first submit, how long the plan stayed low, and the refill's speed and lock waits.
    Report {
        #[command(flatten)]
        database: Database,
        #[arg(long, default_value_t = 1, value_parser = clap::value_parser!(u16).range(1..=90))]
        days: u16,
    },
}

#[derive(Clone, Copy, PartialEq, Eq, ValueEnum)]
enum OpenMode {
    /// Record what would be reserved, and hold nothing.
    Shadow,
    Live,
}

fn open(database: &Database) -> anyhow::Result<Db> {
    let path = &database.database_file;
    let location =
        std::fs::read_to_string(path).with_context(|| format!("reading {}", path.display()))?;
    Db::new(&location)
}

async fn stopped() -> anyhow::Result<()> {
    let mut term = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())?;
    tokio::select! {
        _ = term.recv() => {}
        r = tokio::signal::ctrl_c() => r?,
    }
    Ok(())
}

async fn schedule(worker: &Worker, again_after: Duration) -> anyhow::Result<()> {
    let config = Config::read(&worker.config)?;
    let page = StatusPage::new(&config.server_status_url)?;
    let db = open(&worker.database)?;
    let mut pruned: Option<Instant> = None;
    let mut retired = false;
    let mut every = tokio::time::interval(Duration::from_secs(worker.poll_secs));
    every.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    loop {
        every.tick().await;
        let look = async {
            if !retired {
                scheduler::retire(&db, &config).await?;
                retired = true;
            }
            let apps = page.read().await?;
            scheduler::observe(&db, &config, &apps, again_after).await?;
            if pruned.is_none_or(|at| at.elapsed() > Duration::from_secs(86_400)) {
                scheduler::prune(&db).await?;
                store::prune(&db).await?;
                pruned = Some(Instant::now());
            }
            anyhow::Ok(())
        }
        .await;
        match look {
            Err(error) if !worker.once => {
                tracing::warn!(error = format!("{error:#}"), "look failed; trying again")
            }
            other if worker.once => return other,
            _ => {}
        }
    }
}

/// Refills until a signal. A step that runs on the BOINC host then is not cut off: the worker
/// ends after it, and the next one goes on from there.
async fn refill(worker: &Worker, shadow: bool, settle: bool) -> anyhow::Result<()> {
    let config = Config::read(&worker.config)?;
    let page = StatusPage::new(&config.server_status_url)?;
    let db = open(&worker.database)?;
    let who = format!("refill-{}", std::process::id());
    let stopping = Cell::new(false);
    let bell = tokio::sync::Notify::new();
    let runner = |refill: &Refill| Commands::new(refill.repo.clone());
    let refusals = Refusals::default();
    let live = Live {
        runner: &runner,
        stopping: &stopping,
        refusals: &refusals,
    };
    let work = async {
        if settle {
            return refill::settle_plans(&db, &config, &page, &who, &live, true).await;
        }
        while !stopping.get() {
            let step = refill::step_with(&db, &config, &page, &who, (!shadow).then_some(&live));
            let step = step.await;
            if worker.once {
                return step?.settled();
            }
            match step {
                // Another job may be waiting.
                Ok(Step::Decided(_) | Step::PutBack | Step::Lost) => continue,
                Ok(Step::Idle) if shadow => {}
                Ok(Step::Idle) => {
                    let settled =
                        refill::settle_plans(&db, &config, &page, &who, &live, false).await;
                    if let Err(error) = settled {
                        tracing::warn!(error = format!("{error:#}"), "trying again later");
                    }
                }
                Err(error) => {
                    tracing::warn!(
                        error = format!("{error:#}"),
                        "refill step failed; trying again"
                    )
                }
            }
            tokio::select! {
                () = db.wait(Duration::from_secs(worker.poll_secs)) => {}
                () = bell.notified() => {}
            }
        }
        Ok(())
    };
    tokio::pin!(work);
    tokio::select! {
        done = &mut work => return done,
        signal = stopped() => signal?,
    }
    tracing::info!("stopping after the running steps");
    stopping.set(true);
    bell.notify_one();
    work.await
}

/// Collects until a signal, and ends after the running step.
async fn collect(config: &Path, poll: Duration, once: bool) -> anyhow::Result<()> {
    let config = Config::read(config)?;
    let stopping = Cell::new(false);
    let runners: Vec<_> = config
        .plans
        .iter()
        .filter_map(|plan| {
            let collect = plan.collect.as_ref().filter(|c| c.live)?;
            Some((plan, collect, Commands::new(collect.repo.clone())))
        })
        .collect();
    if runners.is_empty() {
        tracing::info!("no plan has its collection here");
    }
    let workers: Vec<_> = runners
        .iter()
        .map(|(plan, collect, runner)| collect::Worker::new(runner, plan, collect, &stopping))
        .collect();
    let work = collect::run(&workers, poll, once);
    tokio::pin!(work);
    tokio::select! {
        done = &mut work => return done,
        signal = stopped() => signal?,
    }
    tracing::info!("stopping after the running step");
    stopping.set(true);
    work.await
}

/// Renews every lease three times in its length, until a signal; then gives back those that no
/// worker works under. The others run out unless this holder comes back first.
async fn hold(
    database: &Database,
    config: &Path,
    holder: &str,
    ttl: Duration,
    seen: &Path,
) -> anyhow::Result<()> {
    let config = Config::read(config)?;
    let db = open(database)?;
    let mut held: BTreeMap<&str, i64> = BTreeMap::new();
    let mut last: BTreeMap<&str, Taken> = BTreeMap::new();
    let mut pruned: Option<Instant> = None;
    let stop = stopped();
    tokio::pin!(stop);
    let mut every = tokio::time::interval(ttl / 3);
    every.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    loop {
        tokio::select! {
            signal = &mut stop => {
                signal?;
                break;
            }
            _ = every.tick() => {}
        }
        match restore::close_if_behind(&db, seen).await {
            Ok(false) => {}
            Ok(true) => tracing::error!(
                "the ledger went back in time, so the database was restored: closed it. Rebuild it \
                 with `usnm-controller restore`"
            ),
            // Without the check no lease is renewed.
            Err(error) => {
                tracing::warn!(
                    error = format!("{error:#}"),
                    "cannot compare the ledger with the last look; trying again"
                );
                continue;
            }
        }
        for plan in config.plans.iter().map(|p| p.plan.as_str()) {
            let look = async {
                if let Some(generation) = held.get(plan) {
                    if lease::renew(&db, plan, holder, *generation, ttl).await? {
                        return Ok(Taken::Held(*generation));
                    }
                }
                lease::acquire(&db, plan, holder, ttl).await
            }
            .await;
            match look {
                Ok(taken) => {
                    match taken {
                        Taken::Held(generation) => held.insert(plan, generation),
                        Taken::Busy | Taken::Closed => held.remove(plan),
                    };
                    if last.insert(plan, taken) != Some(taken) {
                        tracing::info!(plan, ?taken, "lease");
                    }
                }
                // The lease may still be held, so it is renewed at the next look.
                Err(error) => {
                    tracing::warn!(
                        plan,
                        error = format!("{error:#}"),
                        "lease look failed; trying again"
                    )
                }
            }
        }
        if pruned.is_none_or(|at| at.elapsed() > Duration::from_secs(86_400)) {
            match ledger::prune(&db).await {
                Ok(_) => pruned = Some(Instant::now()),
                Err(error) => {
                    tracing::warn!(error = format!("{error:#}"), "prune failed; trying again")
                }
            }
        }
    }
    for (plan, generation) in held {
        let released = lease::release(&db, plan, holder, generation).await?;
        tracing::info!(plan, generation, released, "stopping");
    }
    Ok(())
}

async fn restore(
    database: &Database,
    mode: Option<OpenMode>,
    input: Option<&Path>,
    apply: bool,
) -> anyhow::Result<()> {
    let input = input
        .map(|path| {
            let text = std::fs::read_to_string(path)
                .with_context(|| format!("reading {}", path.display()))?;
            Input::parse(&text).with_context(|| format!("in {}", path.display()))
        })
        .transpose()?;
    let mode = mode.map(|mode| match mode {
        OpenMode::Shadow => Mode::Shadow,
        OpenMode::Live => Mode::Live,
    });
    ensure!(
        input.is_none() || mode == Some(Mode::Live),
        "--input is for --mode live: in shadow nothing is held"
    );
    let db = open(database)?;
    let before = restore::state(&db).await?;
    if mode.is_some() {
        restore::openable(&before, input.as_ref())?;
    }
    let after = match (apply, mode) {
        (false, _) => None,
        (true, None) => Some(restore::close(&db).await?),
        (true, Some(mode)) => Some(restore::open(&db, mode, input.as_ref()).await?),
    };
    println!(
        "{}",
        serde_json::json!({
            "step": if mode.is_some() { "open" } else { "begin" },
            "applied": apply,
            "before": before,
            "input": input.map(|i| serde_json::json!({
                "pages": i.pages.len(), "charges": i.charges.len(),
            })),
            "after": after,
        })
    );
    Ok(())
}

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    tracing_subscriber::fmt()
        .json()
        .with_writer(std::io::stderr)
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env().unwrap_or_else(|_| "info".into()),
        )
        .init();
    let command = Cli::parse().command;
    // These have something to do after the signal.
    if let Command::Hold {
        database,
        config,
        holder,
        lease_secs,
        seen_file,
    } = &command
    {
        let ttl = Duration::from_secs(*lease_secs);
        return hold(database, config, holder, ttl, seen_file).await;
    }
    if let Command::Refill {
        worker,
        shadow,
        settle,
    } = &command
    {
        return refill(worker, *shadow, *settle).await;
    }
    if let Command::Collect {
        config,
        poll_secs,
        once,
    } = &command
    {
        return collect(config, Duration::from_secs(*poll_secs), *once).await;
    }
    let work = async {
        match &command {
            Command::Hold { .. } | Command::Refill { .. } | Command::Collect { .. } => {
                unreachable!("handled above")
            }
            Command::Restore {
                database,
                begin: _,
                mode,
                input,
                apply,
            } => restore(database, *mode, input.as_deref(), *apply).await,
            Command::Schedule { worker, again_secs } => {
                schedule(worker, Duration::from_secs(*again_secs)).await
            }
            Command::Report { database, days } => {
                for line in report::lines(&open(database)?, *days).await? {
                    println!("{line}");
                }
                Ok(())
            }
        }
    };
    tokio::select! {
        done = work => done,
        signal = stopped() => signal,
    }
}
