//! `usnm-ingest ocr-readings-import`: page readings made outside the OCR
//! queue, into `ocr-out`, for `ocr-sync` to import like any node's part.
//!
//! The readings are Claude Haiku's, one per printed block, of scans the lake
//! already holds. A package is JSONL, one page per line ([`Reading`]). Each
//! page needs a ledger row, then its ALTO, then its one-row part, so every check
//! of [`checks`] and rule v1 apply to it as to any other read. A page the ledger
//! doesn't know gets a row, as [`crate::boinc::reserve`] writes one. A page already waiting for OCR
//! keeps the row it has and is answered with the reading: a queue message or a
//! BOINC job for it then ends as one a node imported first does. A page whose
//! OCR is settled is left out.
//!
//! The engine has no container image and no weights file. Its tag's `image`
//! and `models` digests are both the sha256 of the prompt the pages were read
//! with ([`PROMPT_SHA256`]), so a read with another prompt needs a new
//! profile.
//!
//! Names, stamps and bytes come from the package alone, so a run that stopped
//! part way can be repeated: it writes what is missing and refuses to replace
//! anything that differs.

use std::collections::{BTreeMap, HashMap, HashSet};
use std::path::{Path, PathBuf};

use anyhow::{ensure, Context as _};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use usnm_alto::{write_v4, BlockNote, Processing, Software, Step, PROC_LOC};
use usnm_alto::{Block, BlockKind, Granularity, Line, Page, Rect, Word};
use usnm_core::ids::PageKey;
use usnm_core::ocr_engine::{Digest, Fields, OcrEngineTag};
use usnm_overlay::OverlayRow;
use usnm_state::state::State;
use usnm_store::retry::{retryable, retrying, Retry};
use usnm_store::ObjectStore;

use crate::boinc::{Held, Snapshot, MAX_COHORT_PAGES};
use crate::checks::{self, Context, PartName};
use crate::held_pages::HeldPages;
use crate::ledger::{self, Ledger, Queued, Tracked};

pub const SOURCE: &str = "usnm-claude-haiku";
pub const NODE: &str = "haiku-readings";
/// The prompt every accepted page was read with.
pub const PROMPT_SHA256: &str = "309b7d2b4e0e3d67a5b5236f3ad0050831b1a016313309eba5984bdad1bbf13c";

const READER: &str = "PROC_READER";

/// Whose words a block holds.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum BlockSource {
    Haiku,
    /// The reader could not read the block, so it keeps LoC's words.
    Loc,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReadBlock {
    /// `[x0, y0, x1, y1]` in the scan's pixels.
    #[serde(rename = "box")]
    pub rect: [f64; 4],
    pub text: String,
    pub source: BlockSource,
}

/// One line of a package.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Reading {
    pub doc_id: String,
    pub batch: String,
    pub batch_version: u16,
    /// ISO 639-3.
    pub language: String,
    /// The page's IIIF base.
    pub image_url: String,
    /// The sha256 of the JP2 read.
    pub image_sha256: String,
    pub width: u32,
    pub height: u32,
    pub read_at: DateTime<Utc>,
    /// The reader's effort setting.
    pub effort: String,
    pub prompt_sha256: String,
    pub blocks: Vec<ReadBlock>,
}

#[derive(Debug, Clone)]
pub struct Options {
    pub plan: String,
    /// The scan archive's sets (its `keep` and `buffer` directories), or copies
    /// of their sidecars.
    pub scans: Vec<PathBuf>,
    /// Write. Without it the run only checks and counts.
    pub apply: bool,
    /// When the rows it reserves are queued.
    pub now: DateTime<Utc>,
}

#[derive(Debug, Default, PartialEq, Eq, Serialize)]
pub struct Report {
    pub applied: bool,
    pub pages: usize,
    /// Pages with no ledger row, which a run with `apply` reserves.
    pub fresh: usize,
    /// Pages already waiting for OCR, under any plan (an earlier run's too).
    pub waiting: usize,
    /// Pages whose reading an earlier run published and `ocr-sync` imported.
    pub imported: usize,
    /// Pages left out: their OCR is settled (in the ledger or on the BOINC
    /// controller's held-pages lists), or they wait for a deliberate
    /// retry or a column-cut re-read.
    pub prior_work: usize,
    /// Pages that fail a check here or one of `ocr-sync`'s, by reason code.
    pub refused: BTreeMap<String, usize>,
    /// Pages whose ALTO and part are in `ocr-out` after this run.
    pub written: usize,
}

/// The readings of a package. An error names the line, never its text.
pub fn parse(package: &str) -> anyhow::Result<Vec<Reading>> {
    let mut seen = HashSet::new();
    let mut readings = Vec::new();
    for (i, line) in package.lines().enumerate() {
        let n = i + 1;
        // serde_json's messages can quote the input, so only the position is kept.
        let r: Reading = serde_json::from_str(line)
            .map_err(|e| anyhow::anyhow!("line {n}: not a reading (column {})", e.column()))?;
        validate(&r).with_context(|| format!("line {n}"))?;
        ensure!(seen.insert(r.doc_id.clone()), "line {n}: repeated page");
        readings.push(r);
    }
    ensure!(!readings.is_empty(), "the package is empty");
    Ok(readings)
}

fn validate(r: &Reading) -> anyhow::Result<()> {
    let key = PageKey::from_doc_id(&r.doc_id).context("doc_id")?;
    ensure!(key.doc_id() == r.doc_id, "doc_id is not in its usual form");
    ensure!(
        r.language.len() == 3 && r.language.bytes().all(|b| b.is_ascii_lowercase()),
        "language is not an ISO 639-3 code"
    );
    ensure!(
        usnm_store::is_safe_segment(&r.batch),
        "batch is not a plain name"
    );
    ensure!(
        is_own_scan(r, &key),
        "image_url is not a scan of the page's issue in its batch"
    );
    ensure!(
        r.image_sha256.len() == 64
            && r.image_sha256
                .bytes()
                .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')),
        "image_sha256 is not a sha256"
    );
    ensure!(
        r.prompt_sha256 == PROMPT_SHA256,
        "read with another prompt than the engine's"
    );
    ensure!(
        matches!(r.effort.as_str(), "low" | "medium"),
        "unknown effort"
    );
    ensure!(r.width > 0 && r.height > 0, "the page has no size");
    let (w, h) = (f64::from(r.width), f64::from(r.height));
    for b in &r.blocks {
        let [x0, y0, x1, y1] = b.rect;
        ensure!(
            0.0 <= x0 && x0 < x1 && x1 <= w && 0.0 <= y0 && y0 < y1 && y1 <= h,
            "a block's box is not inside the page"
        );
    }
    ensure!(
        r.blocks
            .iter()
            .any(|b| b.source == BlockSource::Haiku && !b.text.trim().is_empty()),
        "no block was read"
    );
    Ok(())
}

const IIIF_ROOT: &str = "https://tile.loc.gov/image-services/iiif/service:";
const STORAGE_ROOT: &str = "https://tile.loc.gov/storage-services/service/";

/// Whether `path` is a part this module wrote (an imported outcome's source).
pub fn is_part(path: &str) -> bool {
    checks::parse_part_name(path).is_some_and(|name| name.node == NODE)
}

/// Whether `r.image_url` is the IIIF base of a scan of its page's issue
/// ([`scan_fault`] checks the page): its path is
/// `ndnp:<awardee>:batch_<batch>_ver<NN>:data:<lccn>:<reel>:<YYYYMMDDEE>:<NNNN>`.
fn is_own_scan(r: &Reading, key: &PageKey) -> bool {
    let Some(path) = r.image_url.strip_prefix(IIIF_ROOT) else {
        return false;
    };
    let plain = |s: &str| {
        !s.is_empty()
            && s.bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
    };
    let parts: Vec<&str> = path.split(':').collect();
    let [ndnp, awardee, batch, data, lccn, reel, issue, file] = parts[..] else {
        return false;
    };
    ndnp == "ndnp"
        && plain(awardee)
        && batch == format!("batch_{}_ver{:02}", r.batch, r.batch_version)
        && data == "data"
        && lccn == key.lccn
        && plain(reel)
        && issue == format!("{}{:02}", key.date.format("%Y%m%d"), key.edition)
        && plain(file)
}

/// What a scan's sidecar says of it. The fetcher wrote it, and took the page's
/// frame from the issue's METS.
#[derive(Deserialize)]
struct Sidecar {
    doc_id: String,
    batch: String,
    batch_version: u16,
    iiif_base: String,
    sha256: String,
}

/// Why `r` can't be tied to its page's archived scan. A reel frame isn't a page
/// number, so the package alone can't show that the scan is of this page.
fn scan_fault(r: &Reading, scans: &[PathBuf]) -> anyhow::Result<Option<&'static str>> {
    let key = PageKey::from_doc_id(&r.doc_id)?;
    let file = Path::new(&r.batch)
        .join(&key.lccn)
        .join(key.date.to_string())
        .join(key.edition.to_string())
        .join(format!("{}.jp2.json", key.seq));
    let mut fault = "no_scan";
    for set in scans {
        let bytes = match std::fs::read(set.join(&file)) {
            Ok(bytes) => bytes,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => continue,
            Err(e) => return Err(e).with_context(|| format!("{}: scan sidecar", r.doc_id)),
        };
        let side: Sidecar = serde_json::from_slice(&bytes)
            .with_context(|| format!("{}: scan sidecar", r.doc_id))?;
        if side.doc_id == r.doc_id
            && side.batch == r.batch
            && side.batch_version == r.batch_version
            && side.iiif_base == r.image_url
            && side.sha256 == r.image_sha256
        {
            return Ok(None);
        }
        fault = "other_scan";
    }
    Ok(Some(fault))
}

/// The JP2 the page was read from, which the ALTO names; the row keeps the
/// IIIF base. Both are one path, which [`is_own_scan`] has checked.
fn jp2_url(r: &Reading) -> anyhow::Result<String> {
    let path = r
        .image_url
        .strip_prefix(IIIF_ROOT)
        .context("image_url is not an IIIF base")?;
    Ok(format!("{STORAGE_ROOT}{}.jp2", path.replace(':', "/")))
}

fn engine() -> anyhow::Result<OcrEngineTag> {
    Ok(OcrEngineTag::new(Fields {
        family: "claude-haiku",
        version: "5.5",
        profile: "blocks",
        image: Digest::short(PROMPT_SHA256)?,
        models: Digest::short(PROMPT_SHA256)?,
        route: "readings",
        route_version: 1,
        contract: 0,
    })?)
}

/// The block as stored: every line and word has the block's box, the finest
/// position the reading has.
fn block(b: &ReadBlock) -> Option<Block> {
    let [x0, y0, x1, y1] = b.rect;
    let rect = Rect::new(x0, y0, x1, y1);
    let lines: Vec<Line> = b
        .text
        .lines()
        .map(|l| {
            l.split_whitespace()
                .map(|w| Word {
                    rect,
                    text: w.to_owned(),
                    conf: None,
                })
                .collect::<Vec<_>>()
        })
        .filter(|words| !words.is_empty())
        .map(|words| Line {
            rect,
            words,
            hyphen: None,
        })
        .collect();
    (!lines.is_empty()).then_some(Block {
        kind: BlockKind::Text,
        rect,
        lang: None,
        lines,
    })
}

struct Output {
    alto_path: String,
    alto: Vec<u8>,
    part_path: String,
    part: Vec<u8>,
}

/// `reason`: the ledger row's, which the part must repeat.
fn output(r: &Reading, reason: &str) -> anyhow::Result<Output> {
    let key = PageKey::from_doc_id(&r.doc_id)?;
    let (blocks, notes): (Vec<Block>, Vec<Option<BlockNote>>) = r
        .blocks
        .iter()
        .filter_map(|b| Some((block(b)?, b.source)))
        .enumerate()
        .map(|(i, (b, source))| {
            let processing = match source {
                BlockSource::Haiku => READER,
                BlockSource::Loc => PROC_LOC,
            };
            let note = BlockNote {
                id: format!("RB{}", i + 1),
                processing: processing.into(),
            };
            (b, Some(note))
        })
        .unzip();
    let page = Page {
        width: f64::from(r.width),
        height: f64::from(r.height),
        granularity: Granularity::Block,
        blocks,
    };
    let tag = engine()?.to_string();
    let mut steps = vec![Processing {
        id: READER.into(),
        category: "contentGeneration".into(),
        step: Step {
            date_time: Some(r.read_at.format("%Y-%m-%dT%H:%M:%SZ").to_string()),
            settings: vec![
                ("engine".into(), tag.clone()),
                ("effort".into(), r.effort.clone()),
                ("prompt_sha256".into(), r.prompt_sha256.clone()),
                ("granularity".into(), page.granularity.as_str().into()),
            ],
            software: Software {
                creator: "Anthropic".into(),
                name: "claude-haiku".into(),
                version: "5.5".into(),
            },
        },
    }];
    if notes.iter().flatten().any(|n| n.processing == PROC_LOC) {
        steps.push(Processing {
            id: PROC_LOC.into(),
            category: "contentGeneration".into(),
            step: Step {
                date_time: None,
                settings: vec![(
                    "note".into(),
                    "the reader could not read these blocks; they keep the Library's text".into(),
                )],
                software: Software {
                    creator: "Library of Congress".into(),
                    name: "Chronicling America OCR".into(),
                    version: String::new(),
                },
            },
        });
    }
    let alto = write_v4(
        &page,
        &jp2_url(r)?,
        &[("sha256".into(), r.image_sha256.clone())],
        &steps,
        &notes,
        &r.language,
    )
    .into_bytes();
    let text = usnm_core::text::stored_form(&usnm_alto::text(&page), &tag, &r.language);
    let part = usnm_overlay::write_part(&[OverlayRow {
        key: key.clone(),
        batch: r.batch.clone(),
        ocr_source: SOURCE.into(),
        ocr_engine: tag,
        loc_text: reason.into(),
        text,
        image_url: r.image_url.clone(),
        ocred_at: r.read_at,
    }])?;
    let name = PartName {
        lccn: key.lccn.clone(),
        date: key.date,
        edition: key.edition,
        node: NODE.into(),
        // The page's sequence stands in the stamp's microseconds: two pages of
        // one issue read in the same second would share a part name otherwise.
        stamp: format!("{}{:06}Z", r.read_at.format("%Y%m%dT%H%M%S"), key.seq),
    };
    Ok(Output {
        alto_path: checks::source_alto_path(&r.doc_id, &name),
        alto,
        part_path: format!(
            "pages/{}.{}.{}.parquet",
            name.issue(),
            name.node,
            name.stamp
        ),
        part,
    })
}

/// `ocr-sync`'s checks on `out`, as if `row` were in the ledger.
fn check(out: &Output, row: &Queued, snapshot: &Snapshot) -> Result<(), String> {
    let key = PageKey::from_doc_id(&row.doc_id).map_err(|_| "name".to_owned())?;
    let mut ledger = Ledger::default();
    ledger.add_queued(row.clone());
    let ctx = Context {
        published: snapshot
            .batch_version(&row.batch)
            .map(|v| HashMap::from([(row.batch.clone(), v)]))
            .unwrap_or_default(),
        titles: snapshot
            .titles
            .get(&key.lccn)
            .map(|l| HashMap::from([(key.lccn.clone(), l.clone())]))
            .unwrap_or_default(),
        ledger,
    };
    let name = checks::parse_part_name(&out.part_path).ok_or("name")?;
    if out.part.len() as u64 > checks::MAX_PART_BYTES {
        return Err("part_too_large".into());
    }
    checks::check_part(&name, out.part.clone(), &ctx).map_err(checks::Reject::code)?;
    checks::check_reread(&name, &row.doc_id, &out.alto, &ctx).map_err(checks::Reject::code)?;
    checks::check_alto(&out.alto).map_err(checks::Reject::code)?;
    Ok(())
}

/// Fails if `path` holds other bytes.
async fn free_or_same(store: &dyn ObjectStore, path: &str, bytes: &[u8]) -> anyhow::Result<()> {
    ensure!(
        store.get(path).await?.is_none_or(|b| b == bytes),
        "{path} is in ocr-out with other bytes"
    );
    Ok(())
}

async fn put_same(
    store: &dyn ObjectStore,
    path: &str,
    bytes: &[u8],
    mime: &str,
) -> anyhow::Result<()> {
    let created = retrying("put_new", path, Retry::PUT, retryable, |_| {
        store.put_new(path, bytes.to_vec(), mime)
    })
    .await?;
    ensure!(
        created || store.get(path).await?.as_deref() == Some(bytes),
        "{path} is in ocr-out with other bytes"
    );
    Ok(())
}

/// What to do with one reading, against a ledger.
enum Verdict {
    /// Publish against `row`, which the ledger lacks if `fresh`.
    Take {
        row: Box<Queued>,
        output: Output,
        fresh: bool,
    },
    Imported,
    PriorWork,
    Refused(String),
}

/// `fresh`: the row a page gets that the ledger doesn't know.
fn classify(
    r: &Reading,
    ledger: &Ledger,
    snapshot: &Snapshot,
    in_batch: &HashSet<String>,
    scan_faults: &HashMap<String, &'static str>,
    settled: &HeldPages,
    fresh: impl FnOnce() -> Queued,
) -> anyhow::Result<Verdict> {
    let held = ledger.queued.get(&r.doc_id);
    let reason = held.map_or("bulk", |q| q.reason.as_str());
    let output = output(r, reason).with_context(|| r.doc_id.clone())?;
    if ledger
        .outcomes
        .get(&r.doc_id)
        .is_some_and(|o| o.outcome == ledger::IMPORTED && o.source == output.part_path)
    {
        return Ok(Verdict::Imported);
    }
    // The ledger still has a page outstanding whose BOINC result a trust scope
    // holds: that work is done, and answering it would bar the held result.
    if settled.contains_key(&r.doc_id) {
        return Ok(Verdict::PriorWork);
    }
    let row = match held {
        None => fresh(),
        Some(q)
            if ledger.outstanding(&r.doc_id).is_some()
                && q.retry_run.is_none()
                && q.column_cut_reread.is_none() =>
        {
            q.clone()
        }
        Some(_) => return Ok(Verdict::PriorWork),
    };
    if snapshot.batch_version(&r.batch) != Some(r.batch_version) {
        return Ok(Verdict::Refused("batch_version".into()));
    }
    if !in_batch.contains(&r.doc_id) {
        return Ok(Verdict::Refused("not_in_batch".into()));
    }
    if let Some(fault) = scan_faults.get(&r.doc_id) {
        return Ok(Verdict::Refused((*fault).into()));
    }
    Ok(match check(&output, &row, snapshot) {
        Err(code) => Verdict::Refused(code),
        Ok(()) => Verdict::Take {
            row: Box::new(row),
            output,
            fresh: held.is_none(),
        },
    })
}

/// Checks every page of `readings` and, with `apply`, reserves and writes the
/// ones that pass, up to [`MAX_COHORT_PAGES`] at a time. Each cohort is
/// checked, reserved and written under the `ocr-sync` lock, against the ledger
/// as it is then: no page is settled, requeued or reserved by another job in
/// between.
pub async fn import(
    state: &State,
    curated: &dyn ObjectStore,
    reference: &dyn ObjectStore,
    out: &dyn ObjectStore,
    handoff: &dyn ObjectStore,
    readings: &[Reading],
    opts: &Options,
) -> anyhow::Result<Report> {
    ensure!(
        usnm_store::is_safe_segment(&opts.plan),
        "the plan name is not a plain name"
    );
    let snapshot = Snapshot::load(state, reference).await?;
    let mut by_batch: HashMap<String, HashSet<String>> = HashMap::new();
    for r in readings {
        by_batch
            .entry(r.batch.clone())
            .or_default()
            .insert(r.doc_id.clone());
    }
    let in_batch = snapshot.pages_in_batches(curated, &by_batch).await?;
    let mut scan_faults = HashMap::new();
    for r in readings {
        if let Some(fault) = scan_fault(r, &opts.scans)? {
            scan_faults.insert(r.doc_id.clone(), fault);
        }
    }
    // Read before the first lock, so that a refresh under it is short.
    let mut ledger = Tracked::default();
    ledger.refresh(curated).await?;
    let mut settled = settled_pages(handoff).await?;
    let mut report = Report {
        applied: opts.apply,
        pages: readings.len(),
        ..Report::default()
    };
    // The ledger keeps microseconds.
    let queued_at = DateTime::from_timestamp_micros(opts.now.timestamp_micros())
        .context("the time is out of range")?;
    let run = Run {
        curated,
        out,
        snapshot: &snapshot,
        in_batch: &in_batch,
        scan_faults: &scan_faults,
        plan: &opts.plan,
        queued_at,
    };
    for cohort in readings.chunks(MAX_COHORT_PAGES) {
        if !opts.apply {
            let (_, outputs) = run.classify(cohort, &ledger.ledger, &settled, &mut report)?;
            run.free_or_same(&outputs, None).await?;
            continue;
        }
        let held = Held::take(state).await?;
        let result = async {
            snapshot.ensure_current(state).await?;
            ledger.refresh(curated).await?;
            settled = settled_pages(handoff).await?;
            run.cohort(cohort, &held, &ledger.ledger, &settled, &mut report)
                .await
        }
        .await;
        let released = held.release(state).await;
        result?;
        released?;
    }
    Ok(report)
}

/// The pages on the BOINC controller's held-pages lists. An unreadable list
/// stops the import: any page might be on it.
async fn settled_pages(handoff: &dyn ObjectStore) -> anyhow::Result<HeldPages> {
    Ok(crate::held_pages::load_held_pages(handoff)
        .await
        .context("read the controller's held-pages lists")?
        .unwrap_or_default())
}

/// What every cohort of one import shares.
struct Run<'a> {
    curated: &'a dyn ObjectStore,
    out: &'a dyn ObjectStore,
    snapshot: &'a Snapshot,
    in_batch: &'a HashSet<String>,
    scan_faults: &'a HashMap<String, &'static str>,
    plan: &'a str,
    queued_at: DateTime<Utc>,
}

impl Run<'_> {
    /// Counts each reading in `report` and returns the pages to publish: the
    /// rows to reserve first, and every page's output.
    fn classify(
        &self,
        cohort: &[Reading],
        ledger: &Ledger,
        settled: &HeldPages,
        report: &mut Report,
    ) -> anyhow::Result<(Vec<Queued>, Vec<Output>)> {
        let (mut rows, mut outputs) = (Vec::new(), Vec::new());
        for r in cohort {
            let fresh = || Queued {
                doc_id: r.doc_id.clone(),
                batch: r.batch.clone(),
                batch_version: r.batch_version,
                reason: "bulk".into(),
                language: r.language.clone(),
                plan: self.plan.to_owned(),
                attempt: 1,
                request_day: None,
                queued_at: self.queued_at,
                retry_message_at: None,
                retry_run: None,
                column_cut_reread: None,
                message_score: None,
            };
            match classify(
                r,
                ledger,
                self.snapshot,
                self.in_batch,
                self.scan_faults,
                settled,
                fresh,
            )? {
                Verdict::Imported => report.imported += 1,
                Verdict::PriorWork => report.prior_work += 1,
                Verdict::Refused(code) => {
                    tracing::warn!(doc_id = %r.doc_id, code, "reading refused");
                    *report.refused.entry(code).or_default() += 1;
                }
                Verdict::Take { row, output, fresh } => {
                    if fresh {
                        report.fresh += 1;
                        rows.push(*row);
                    } else {
                        report.waiting += 1;
                    }
                    outputs.push(output);
                }
            }
        }
        Ok((rows, outputs))
    }

    /// Fails if `ocr-out` holds other bytes at any of the outputs' paths.
    async fn free_or_same(&self, outputs: &[Output], held: Option<&Held>) -> anyhow::Result<()> {
        for o in outputs {
            if let Some(held) = held {
                held.check()?;
            }
            free_or_same(self.out, &o.alto_path, &o.alto).await?;
            free_or_same(self.out, &o.part_path, &o.part).await?;
        }
        Ok(())
    }

    /// Reserves and writes a cohort under `held`; `ledger` was read under it.
    async fn cohort(
        &self,
        cohort: &[Reading],
        held: &Held,
        ledger: &Ledger,
        settled: &HeldPages,
        report: &mut Report,
    ) -> anyhow::Result<()> {
        let (rows, outputs) = self.classify(cohort, ledger, settled, report)?;
        // Before the rows are reserved: a conflict would leave the rest of them
        // waiting for a result nobody writes.
        self.free_or_same(&outputs, Some(held)).await?;
        if !rows.is_empty() {
            let run = crate::run_id(Utc::now());
            held.reserve(self.curated, self.snapshot, ledger, &rows, &run)
                .await?;
        }
        for o in outputs {
            held.check()?;
            // The ALTO first: a part without one is refused.
            put_same(self.out, &o.alto_path, &o.alto, "application/xml").await?;
            // Without the lock an `ocr-sync` may have taken an earlier run's
            // pair, and this part would come back without its ALTO.
            held.check()?;
            put_same(
                self.out,
                &o.part_path,
                &o.part,
                "application/vnd.apache.parquet",
            )
            .await?;
            report.written += 1;
        }
        Ok(())
    }
}
