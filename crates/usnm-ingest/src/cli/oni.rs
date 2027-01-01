//! `oni-fetch`: batches from Penn State's Open ONI site (#1592), made into retained archives that
//! `enqueue` and `curate` take as they take LoC's.
use std::collections::HashSet;
use std::path::PathBuf;
use std::time::Duration;

use anyhow::Context;
use chrono::NaiveDate;
use clap::Args;
use usnm_congress::fetch::Http;
use usnm_ingest::oni;
use usnm_ingest::release::Published;

use crate::Cli;

/// Copy batches from an Open ONI site, by default Penn State's Pennsylvania
/// Newspaper Archive (docs/design/04 §4.12), into a raw store: each batch's
/// BagIt payload checked against MD5, ALTO, and page OCR text as a retained
/// archive. With `--scans-root`, verified JP2s go to the on-prem scan archive
/// and a source-specific catalog, not into a duplicate copy in the raw store.
/// Writes the batches' list for `enqueue --list`; with USNM_RAW_URL at the
/// same store, `curate` reads the archives from there. Batches LoC lists (any
/// version) are left out, and so are issues from --issued-before on. Name all
/// versions of a batch in one run: an older one with pages no newer one has is
/// then listed as a batch of its own, so that `enqueue` keeps both. A batch
/// with a file that fails its own bag's MD5 is logged as an error and left out,
/// and the rest go on. Any other failure stops the run; running it again
/// resumes, and a batch fetched before is only listed.
#[derive(Args)]
pub(crate) struct OniFetchArgs {
    /// The site's batches, as its /batches/ page names them
    /// (`batch_pst_bonaDea_ver03`).
    #[arg(long, value_delimiter = ',', required = true)]
    batches: Vec<String>,
    /// The raw store to fetch into: a Blob container URL or a directory
    /// (default: USNM_RAW_URL).
    #[arg(long, env = "USNM_RAW_URL")]
    to: String,
    /// Optional storage-host scan archive root. JP2s go under keep/psu_* and are
    /// cataloged separately from the LoC-only OCR scan index.
    #[arg(long)]
    scans_root: Option<PathBuf>,
    /// Read and hash every stored scan again. By default a scan is not read
    /// when its sidecar has the bag's MD5 and the file's size.
    #[arg(long, requires = "scans_root")]
    rehash_scans: bool,
    /// Where to write the batch list (JSON) for `enqueue --list`.
    #[arg(long)]
    list_out: PathBuf,
    /// The Open ONI site.
    #[arg(long, default_value = oni::PSU_SITE)]
    site: String,
    /// Milliseconds between requests to the site.
    #[arg(long, default_value_t = 1000, value_parser = clap::value_parser!(u64).range(250..))]
    gap_ms: u64,
    /// The bag's files to copy, by extension: `jp2` (page images), `xml`
    /// (ALTO and METS), `pdf`, `tif`. Each issue's METS is copied anyway.
    #[arg(long = "ext", value_delimiter = ',', default_value = "jp2,xml")]
    exts: Vec<String>,
    /// Leave out issues from this day on, and their files.
    #[arg(long, default_value = "1931-01-01")]
    issued_before: NaiveDate,
    /// LoC's batch list, whose batches are left out (a file holding `[]`
    /// leaves out none).
    #[arg(long, default_value = usnm_ingest::source::LOC_DATASETS)]
    loc_list: String,
}

pub(crate) async fn oni_fetch_command(
    cli: &Cli,
    args: &OniFetchArgs,
) -> anyhow::Result<Option<Published>> {
    let loc: HashSet<String> = super::common::read_list(&args.loc_list, None)
        .await?
        .iter()
        .map(|b| oni::base_name(&b.name))
        .collect();
    let store = usnm_store::open(&args.to)?;
    let fetch = Http::new(
        Duration::from_millis(args.gap_ms),
        oni::USER_AGENT,
        "Open ONI",
    )?;
    let opts = oni::Options {
        site: args.site.trim_end_matches('/').to_owned(),
        exts: args.exts.clone(),
        issued_before: args.issued_before,
        scans_root: args.scans_root.clone(),
        rehash_scans: args.rehash_scans,
    };
    let tmp = cli.stores.work_dir.join("oni");
    let mut list = Vec::new();
    let mut bad = Vec::new();
    for batch in &args.batches {
        if loc.contains(&oni::base_name(batch)) {
            tracing::warn!(batch, "LoC lists this batch; left out");
            continue;
        }
        let fetched = match oni::fetch_batch(&fetch, store.as_ref(), &args.to, &opts, batch, &tmp)
            .await
        {
            Err(e) if oni::is_bad_bag(&e) => {
                tracing::error!(batch, error = %format!("{e:#}"), "the site's bag is faulty; left out");
                bad.push(batch.as_str());
                continue;
            }
            fetched => fetched.with_context(|| format!("fetching {batch}"))?,
        };
        match fetched {
            Some((listed, fetched)) => {
                tracing::info!(batch = %listed.name, ?fetched, "batch fetched");
                list.push(listed);
            }
            None => tracing::info!(
                batch,
                cutoff = %opts.issued_before,
                "batch has no in-scope issues; skipped"
            ),
        }
    }
    oni::keep_older_versions(store.as_ref(), &mut list).await?;
    std::fs::write(&args.list_out, serde_json::to_vec_pretty(&list)?)
        .with_context(|| args.list_out.display().to_string())?;
    if !bad.is_empty() {
        tracing::warn!(batches = %bad.join(","), "batches left out: files fail their own bag's MD5");
    }
    tracing::info!(batches = list.len(), list_out = %args.list_out.display(), "batch list written");
    Ok(None)
}
