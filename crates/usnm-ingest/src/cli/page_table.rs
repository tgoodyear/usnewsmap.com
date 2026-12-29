//! `page-table`: filling the page table in the queue database from the OCR ledger, and comparing
//! the two (docs/boinc/server/page-table.md). Nothing takes work from the table.
use clap::Args;
use usnm_ocr_local::page_table::{run, PageTable};

use crate::Cli;

/// Bring the page table up to date with the OCR ledger and the queues' messages, and print what
/// changed as JSON. It writes only that table: not the ledger, and not the queues.
#[derive(Args)]
pub(crate) struct PageTableArgs {
    /// The queue database, as for `ocr-seed`. PostgreSQL only.
    #[arg(long, env = "USNM_OCR_QUEUE_URL")]
    queue_url: String,
    /// Also read the whole ledger, compare every page with the table, and record the result.
    /// The command fails if a page differs and no change made meanwhile explains it.
    #[arg(long)]
    check: bool,
    /// Keep copies of the ledger's files here between runs, so that `--check`, which reads every
    /// file each time, fetches only the new ones.
    #[arg(long, env = "USNM_LEDGER_CACHE")]
    ledger_cache: Option<std::path::PathBuf>,
}

pub(crate) async fn page_table_command(cli: &Cli, args: &PageTableArgs) -> anyhow::Result<()> {
    let curated = usnm_store::open(&cli.stores.curated)?;
    let mut table = PageTable::connect(&args.queue_url).await?;
    if let Some(dir) = &args.ledger_cache {
        std::fs::create_dir_all(dir)?;
    }
    let report = run(
        curated.as_ref(),
        &mut table,
        args.ledger_cache.as_deref(),
        args.check,
    )
    .await?;
    println!("{}", serde_json::to_string(&report)?);
    let differing: usize = report
        .check
        .iter()
        .flat_map(|c| c.differences.values())
        .sum();
    anyhow::ensure!(
        differing == 0,
        "{differing} pages differ between the page table and the ledger, with no known reason"
    );
    Ok(())
}
