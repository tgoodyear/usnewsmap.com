//! `usnm-controller schedule | refill --shadow | report`: one service per worker.

use std::path::PathBuf;
use std::time::{Duration, Instant};

use anyhow::{ensure, Context};
use clap::{Args, Parser, Subcommand};
use usnm_controller::config::Config;
use usnm_controller::db::Db;
use usnm_controller::refill::{self, Step};
use usnm_controller::scheduler;
use usnm_controller::status::StatusPage;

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
    /// Take refill jobs.
    Refill {
        #[command(flatten)]
        worker: Worker,
        /// Only record what would be done. Required: nothing else is built yet.
        #[arg(long)]
        shadow: bool,
    },
    /// The low periods of the last days, as one JSON line per plan: how long the shadow worker
    /// took to decide, and how long the plan stayed low.
    Report {
        #[command(flatten)]
        database: Database,
        #[arg(long, default_value_t = 1, value_parser = clap::value_parser!(u16).range(1..=90))]
        days: u16,
    },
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
    let mut every = tokio::time::interval(Duration::from_secs(worker.poll_secs));
    every.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    loop {
        every.tick().await;
        let look = async {
            let apps = page.read().await?;
            scheduler::observe(&db, &config, &apps, again_after).await?;
            if pruned.is_none_or(|at| at.elapsed() > Duration::from_secs(86_400)) {
                scheduler::prune(&db).await?;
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

async fn refill(worker: &Worker) -> anyhow::Result<()> {
    let config = Config::read(&worker.config)?;
    let page = StatusPage::new(&config.server_status_url)?;
    let db = open(&worker.database)?;
    let who = format!("refill-{}", std::process::id());
    loop {
        let step = refill::step(&db, &config, &page, &who).await;
        if worker.once {
            return step.map(drop);
        }
        match step {
            // Another job may be waiting.
            Ok(Step::Decided(_) | Step::PutBack | Step::Lost) => continue,
            Ok(Step::Idle) => {}
            Err(error) => {
                tracing::warn!(
                    error = format!("{error:#}"),
                    "refill step failed; trying again"
                )
            }
        }
        db.wait(Duration::from_secs(worker.poll_secs)).await;
    }
}

async fn report(db: &Db, days: u16) -> anyhow::Result<()> {
    let rows = db
        .transaction(async |t| {
            Ok(t.query(
                "SELECT json_build_object('plan', plan, 'low_periods', count(*),
                   'still_low', count(*) FILTER (WHERE ended_at IS NULL),
                   'min_unsent', min(min_unsent),
                   'decided', count(decided_at),
                   'decide_secs_p50', percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM decided_at - started_at)),
                   'decide_secs_p90', percentile_cont(0.9) WITHIN GROUP (ORDER BY extract(epoch FROM decided_at - started_at)),
                   'low_secs_p50', percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM coalesce(ended_at, now()) - started_at)),
                   'low_secs_p90', percentile_cont(0.9) WITHIN GROUP (ORDER BY extract(epoch FROM coalesce(ended_at, now()) - started_at)))::text
                 FROM usnm_controller.low_periods
                 WHERE coalesce(ended_at, now()) > now() - make_interval(days => $1)
                 GROUP BY plan ORDER BY plan",
                &[&i32::from(days)],
            )
            .await?)
        })
        .await?;
    for row in rows {
        println!("{}", row.get::<_, String>(0));
    }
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
    let work = async {
        match &Cli::parse().command {
            Command::Schedule { worker, again_secs } => {
                schedule(worker, Duration::from_secs(*again_secs)).await
            }
            Command::Refill { worker, shadow } => {
                ensure!(
                    *shadow,
                    "only --shadow is built: this worker cannot refill yet"
                );
                refill(worker).await
            }
            Command::Report { database, days } => report(&open(database)?, *days).await,
        }
    };
    tokio::select! {
        done = work => done,
        signal = stopped() => signal,
    }
}
