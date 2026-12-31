//! The release's side of our own OCR (12 §12.5 Step 9, `--ocr-local`):
//! which of `ocr-local`'s readings replace LoC's text in the index.
//!
//! - **Loading.** The release lists `ocr-local/pages/` once ([`Listing`]).
//!   As it reaches a batch it loads the parts of that batch's titles
//!   ([`Listing::load`]), so memory holds one batch's titles; a title in
//!   several batches is read once for each. For each page it takes the row
//!   with the lowest stored damage rate (ties: the newest) from the stored
//!   scores alone, then reads the text of the chosen rows only and
//!   normalizes it again for the row's engine and language, so a rule added
//!   since the part was written (#1065) applies to pages already read.
//! - **Revocations.** `ocr-local/revoked/<stamp>.json` files, create-only,
//!   each naming a node, an engine, a time window, an import run or an
//!   explicit list of pages, with a reason and a reference
//!   ([`Revocation`]). Rows they match are left out
//!   before a page's row is chosen.
//! - **Host holds.** A revocation can name BOINC hosts (`hosts`). The pages
//!   a host read come from `quality.boinc_page_provenance`, read at release
//!   time ([`Provenance`], [`super::quality_db`], #1956).
//! - **Page holds.** Rows of `quality.boinc_page_holds` hold single readings
//!   of single pages, beside the revocation files ([`holds_as_revocations`]).
//! - **Rule.** [`super::rule`] on both texts scored again.
//! - **Records.** [`Tally`] for the version's `ocr_local.json`; the pages
//!   replaced for its `ocr_local_pages.bin` (`usnm_state::ocr_local`).
//!
//! Logs carry page ids, paths and counts, never text.

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

use anyhow::{bail, Context};
use bytes::Bytes;
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use usnm_store::ObjectStore;

use super::pages::{self, Scores, StoredRow};
use super::quality_db::{DbHolds, NewHold, PageHold, QualityHolds};
use super::report::{engine_key, Tally as Count};
use super::rule::{self, Keep};
use super::ROOT;
use usnm_core::digest::hex;
use usnm_core::text::normalize_ocr_for;
use usnm_state::ocr_local::doc_hash;

/// Where revocations are.
pub fn revoked_prefix() -> String {
    format!("{ROOT}/revoked")
}

/// Which BOINC host read which published reading: the rows of the quality
/// database's `quality.boinc_page_provenance`, read at release time. A row
/// has at least `doc_id`, `node`, `status` and (for `resolved`) `hostid`;
/// `candidate_host_ids` lists the hosts behind a reading whose job ran in two
/// workunits (`ambiguous_duplicate_wu`). A reading is identified as the
/// stored row is: its page and its `node` (`boinc-<first 12 hex of the job
/// id>`), so another reading of the same page, from a local worker or
/// another BOINC job, is never matched. The table keeps one row for each
/// reading, and never replaces a `resolved` row with a less complete one.
#[derive(Debug, Default, Clone, PartialEq, Eq)]
pub struct Provenance {
    /// How many rows were read.
    rows: usize,
    /// A reading (`doc_hash` of its page, its `node`) to the host that read it.
    host: HashMap<(u64, String), u64>,
    /// A reading to the hosts one of which read it.
    candidates: HashMap<(u64, String), Vec<u64>>,
}

/// The readings of hosts: each reading as `(doc_hash, node)`.
pub type Readings = HashSet<(u64, String)>;

/// One row of `quality.boinc_page_provenance`, as far as the release uses it.
#[derive(Debug, Clone, Deserialize)]
pub struct ProvenanceLine {
    pub doc_id: String,
    pub status: String,
    pub node: String,
    #[serde(default)]
    pub hostid: Option<u64>,
    #[serde(default)]
    pub candidate_host_ids: Option<Vec<u64>>,
}

impl Provenance {
    /// Adds one row.
    pub fn add_row(&mut self, l: ProvenanceLine) -> anyhow::Result<()> {
        self.rows += 1;
        let key = (doc_hash(&l.doc_id), l.node);
        match (l.status.as_str(), l.hostid) {
            ("resolved", Some(h)) => {
                self.candidates.remove(&key);
                self.host.insert(key, h);
            }
            ("resolved", None) => bail!("`{}`: `resolved` without a `hostid`", l.doc_id),
            _ if self.host.contains_key(&key) => {}
            _ => {
                if let Some(c) = l.candidate_host_ids.filter(|c| !c.is_empty()) {
                    self.candidates.insert(key, c);
                }
            }
        }
        Ok(())
    }

    /// Whether the table held no row. A table with only unresolved
    /// readings is valid, and matches nothing; an empty one is a table that
    /// was never filled, so a host hold stops the release.
    pub fn is_empty(&self) -> bool {
        self.rows == 0
    }

    /// The readings of `hosts`: those resolved to one of them, and those whose job ran in
    /// two workunits on different hosts when any of those hosts is one of them (the
    /// reading may be the held host's, so it is held).
    pub fn readings_of(&self, hosts: &[u64]) -> Readings {
        let mut out: Readings = self
            .host
            .iter()
            .filter(|(_, h)| hosts.contains(h))
            .map(|(k, _)| k.clone())
            .collect();
        out.extend(
            self.candidates
                .iter()
                .filter(|(_, c)| c.iter().any(|h| hosts.contains(h)))
                .map(|(k, _)| k.clone()),
        );
        out
    }
}

/// Every merged part in `ocr-local/pages/`, by title.
#[derive(Debug, Default, Clone)]
pub struct Listing {
    by_title: BTreeMap<String, Vec<String>>,
}

impl Listing {
    /// List `ocr-local/pages/` once. Paths that aren't
    /// `ocr-local/pages/<lccn>/<run>.parquet` are left out.
    pub async fn list(curated: &dyn ObjectStore) -> anyhow::Result<Self> {
        let prefix = format!("{ROOT}/pages");
        let mut by_title: BTreeMap<String, Vec<String>> = BTreeMap::new();
        for path in curated.list(&prefix).await? {
            let Some(rest) = path.strip_prefix(&format!("{prefix}/")) else {
                continue;
            };
            let Some((lccn, file)) = rest.split_once('/') else {
                continue;
            };
            if file.contains('/') || !file.ends_with(".parquet") {
                continue;
            }
            by_title.entry(lccn.to_owned()).or_default().push(path);
        }
        for paths in by_title.values_mut() {
            paths.sort();
        }
        Ok(Self { by_title })
    }

    pub fn parts(&self) -> usize {
        self.by_title.values().map(Vec::len).sum()
    }

    pub fn titles(&self) -> usize {
        self.by_title.len()
    }

    /// Whether any part is for one of `lccns`.
    pub fn has_any<'a>(&self, mut lccns: impl Iterator<Item = &'a str>) -> bool {
        lccns.any(|l| self.by_title.contains_key(l))
    }

    /// Load the pages of `lccns` for the release: per page, the chosen row
    /// with its text, after `revoked`.
    pub async fn load<'a>(
        &self,
        curated: &dyn ObjectStore,
        lccns: impl Iterator<Item = &'a str>,
        revoked: &[Revocation],
    ) -> anyhow::Result<Loaded> {
        let mut out = Loaded::default();
        let lccns: BTreeSet<&str> = lccns.collect();
        for lccn in lccns {
            let Some(paths) = self.by_title.get(lccn) else {
                continue;
            };
            // The stored scores alone choose each page's row: (row, part,
            // the row's place in the part).
            let mut best: HashMap<String, (StoredRow, usize, usize)> = HashMap::new();
            let mut withdrawn: HashSet<String> = HashSet::new();
            let mut bodies = Vec::with_capacity(paths.len());
            for (i, path) in paths.iter().enumerate() {
                let bytes = Bytes::from(
                    curated
                        .get(path)
                        .await?
                        .with_context(|| format!("`{path}` vanished"))?,
                );
                out.parts.push(InputPart {
                    path: path.clone(),
                    bytes: bytes.len() as u64,
                    sha256: hex(&Sha256::digest(&bytes)),
                });
                let run = run_of(path);
                let rows = pages::read_scores(bytes.clone()).with_context(|| path.clone())?;
                for (r, row) in rows.into_iter().enumerate() {
                    anyhow::ensure!(row.lccn == lccn, "`{path}` holds a page of `{}`", row.lccn);
                    if revoked.iter().any(|v| v.matches(&row, run)) {
                        withdrawn.insert(row.doc_id.clone());
                        continue;
                    }
                    let take = match best.get(&row.doc_id) {
                        None => true,
                        Some((b, j, q)) => prefer((&row, i, r), (b, *j, *q)),
                    };
                    if take {
                        best.insert(row.doc_id.clone(), (row, i, r));
                    }
                }
                bodies.push(bytes);
            }
            // Then the chosen rows' text, by their place in their part (a
            // part can hold a page twice), reading only that column.
            let mut wanted: HashMap<usize, HashSet<usize>> = HashMap::new();
            for (_, i, r) in best.values() {
                wanted.entry(*i).or_default().insert(*r);
            }
            let mut texts: HashMap<(usize, usize), (String, String)> = HashMap::new();
            for (i, rows) in wanted {
                for (r, found) in
                    pages::read_texts(bodies[i].clone(), &rows).with_context(|| paths[i].clone())?
                {
                    texts.insert((i, r), found);
                }
            }
            drop(bodies);
            for (id, (row, i, r)) in best {
                let (doc_id, text) = texts
                    .remove(&(i, r))
                    .with_context(|| format!("`{id}` has scores but no text"))?;
                anyhow::ensure!(doc_id == id, "`{}` row {r} changed between reads", paths[i]);
                withdrawn.remove(&id);
                // Stored text was normalized when the page was read, by the
                // rules of that day: rejoin the line-end marks the rules
                // since take, as a worker would now: `⸗`, `¬` and `‐` in any
                // text, and `—` before a lowercase letter in text read with
                // a Fraktur model or in German. A row has no language of its
                // own; the one its stored scores found in our text is the
                // page's (`StoredRow::hyphenation`). Where that is unknown
                // (`und`, no words, another metric version's scores), the
                // engine alone decides. Normalizing is idempotent, so text
                // that has nothing new to join stays as it is. The stored
                // scores chose the row; the release scores this text again.
                let text = normalize_ocr_for(&text, row.hyphenation());
                out.pages.insert(id, Candidate { row, text });
            }
            out.revoked.extend(withdrawn);
        }
        Ok(out)
    }

    /// How many pages of `ocr-local` would replace LoC's text in
    /// `published`, the batches the version keeps from its published
    /// indexes, by rule v1 on the scores `ocr-sync` stored: an estimate,
    /// for timing a full rebuild. Reads no text.
    pub async fn estimate(
        &self,
        curated: &dyn ObjectStore,
        published: &BTreeSet<&str>,
        title_languages: impl Fn(&str) -> Vec<String>,
        revoked: &[Revocation],
    ) -> anyhow::Result<u64> {
        let mut n = 0u64;
        for (lccn, paths) in &self.by_title {
            let langs = title_languages(lccn);
            let langs: Vec<&str> = langs.iter().map(String::as_str).collect();
            let mut best: HashMap<String, (StoredRow, usize, usize)> = HashMap::new();
            for (i, path) in paths.iter().enumerate() {
                let Some(bytes) = curated.get(path).await? else {
                    continue;
                };
                let run = run_of(path);
                let rows = pages::read_scores(Bytes::from(bytes)).with_context(|| path.clone())?;
                for (r, row) in rows.into_iter().enumerate() {
                    if !published.contains(row.batch.as_str())
                        || revoked.iter().any(|r| r.matches(&row, run))
                    {
                        continue;
                    }
                    let take = best
                        .get(&row.doc_id)
                        .is_none_or(|(b, j, q)| prefer((&row, i, r), (b, *j, *q)));
                    if take {
                        best.insert(row.doc_id.clone(), (row, i, r));
                    }
                }
            }
            n += best
                .values()
                .filter(|(r, _, _)| {
                    rule::line_merge::is_line_job(&r.ocr_engine)
                        || rule::verdict(&r.ours, &r.loc, Some(&langs)).is_ok()
                })
                .count() as u64;
        }
        Ok(n)
    }
}

/// The import run a merged part came from: its file name's stem.
pub(crate) fn run_of(path: &str) -> &str {
    path.rsplit('/')
        .next()
        .and_then(|f| f.strip_suffix(".parquet"))
        .unwrap_or_default()
}

/// Whether row `a` (the `r`th row of the `i`th part in path order) is
/// chosen over `b`, two readings of one page: a column-cut re-read (a row
/// with `column_cut_reread`, #2122) over any reading without it, whatever
/// their rates; then the lower stored damage rate, then the newer, then the
/// later part, then the later row. Only the BOINC controller marks a row,
/// and only for a page on the pinned re-read list of a column-cut plan, so
/// every other page is chosen as before. Revocations and holds remove rows
/// before this runs: a held or revoked re-read lets the page's other
/// readings compete again. `ocr-sync --report` tallies with it too.
pub(crate) fn prefer(a: (&StoredRow, usize, usize), b: (&StoredRow, usize, usize)) -> bool {
    let (ca, cb) = (
        a.0.column_cut_reread.is_some(),
        b.0.column_cut_reread.is_some(),
    );
    if ca != cb {
        return ca;
    }
    let rate = |r: &StoredRow| r.ours.damage_rate.unwrap_or(f64::INFINITY);
    let (ra, rb) = (rate(a.0), rate(b.0));
    if ra != rb {
        return ra < rb;
    }
    (a.0.ocred_at, a.1, a.2) > (b.0.ocred_at, b.1, b.2)
}

/// One page's chosen reading.
#[derive(Debug, Clone)]
pub struct Candidate {
    pub row: StoredRow,
    pub text: String,
}

impl Candidate {
    pub fn engine(&self) -> usnm_state::ocr_local::Engine {
        usnm_state::ocr_local::Engine {
            source: self.row.ocr_source.clone(),
            engine: engine_key(&self.row.ocr_engine),
        }
    }
}

/// One immutable input part, hashed from the bytes used by the release.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct InputPart {
    pub path: String,
    pub bytes: u64,
    pub sha256: String,
}

/// One batch's titles' pages.
#[derive(Debug, Default)]
pub struct Loaded {
    pub pages: HashMap<String, Candidate>,
    /// Pages whose every row a revocation matched.
    pub revoked: HashSet<String>,
    /// The exact bytes read, hashed before decoding.
    pub parts: Vec<InputPart>,
}

/// A create-only `ocr-local/revoked/<stamp>.json`: the rows it names are
/// left out of every release from then on. Each selector given must match
/// (at least one is required); a page whose rows are all withdrawn keeps
/// LoC's text. Published indexes keep our text until the next full rebuild.
/// `usnm-api`'s `revoked` module reads the same files, with its own copy of
/// these fields and checks: change them together.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Revocation {
    pub reason: String,
    /// An issue, an incident, a report.
    pub reference: String,
    /// The node that read the rows (the merged parts' `node`).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub node: Option<String>,
    /// The engine: its full tag, or its short key (`<family>/<version> <profile>`).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub engine: Option<String>,
    /// The `ocr-sync` import run (`ocr-local/pages/<lccn>/<run>.parquet`).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub run: Option<String>,
    /// Read at or after this time (`ocred_at`).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub from: Option<DateTime<Utc>>,
    /// Read before this time.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub to: Option<DateTime<Utc>>,
    /// An explicit page list: doc ids (`<lccn>_<date>_ed-<n>_seq-<n>`). A
    /// row matches when its page is listed here or in `doc_hashes`. Needs
    /// `at` and `source`. Combine with `engine` to withdraw only that
    /// engine's readings of the listed pages.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub doc_ids: Option<Vec<String>>,
    /// BOINC host ids (`quality.boinc_page_provenance.hostid`): only the
    /// rows those hosts read (a page's other readings stay in the race). Needs the quality database:
    /// without it the release stops. A reading whose job ran in two workunits on different
    /// hosts matches when any of them is listed. A reading the provenance can't give a host
    /// (`host_unknown`: its workunit is already purged) doesn't match.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub hosts: Option<Vec<u64>>,
    /// The same by `usnm_state::ocr_local::doc_hash`, 16 lowercase hex
    /// digits each, the keys `ocr_local_pages.bin` holds.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub doc_hashes: Option<Vec<String>>,
    /// When the decision was made (a page list's provenance).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub at: Option<DateTime<Utc>>,
    /// Where the page list came from: the table, query or comparison that
    /// produced it (a page list's provenance).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub source: Option<String>,
    /// A column-cut re-read list's sha256 (#2122): only the rows the BOINC
    /// controller marked as re-reads under that list. On its own it rolls
    /// the whole list back, and each page is served from its other
    /// readings again.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub column_cut_reread: Option<String>,
    #[serde(skip)]
    pub path: String,
    /// `doc_ids` and `doc_hashes` as hashes, built by `check`.
    #[serde(skip)]
    listed: HashSet<u64>,
    /// The readings of `hosts`, bound from the provenance by [`Self::bind`].
    #[serde(skip)]
    host_readings: Readings,
}

impl Revocation {
    pub fn matches(&self, row: &StoredRow, run: &str) -> bool {
        let at = super::from_micros(row.ocred_at);
        self.node.as_ref().is_none_or(|n| *n == row.node)
            && self
                .engine
                .as_ref()
                .is_none_or(|e| *e == row.ocr_engine || *e == engine_key(&row.ocr_engine))
            && self.run.as_ref().is_none_or(|r| r == run)
            && self
                .column_cut_reread
                .as_ref()
                .is_none_or(|l| row.column_cut_reread.as_ref() == Some(l))
            && self.from.is_none_or(|f| at >= f)
            && self.to.is_none_or(|t| at < t)
            && (!self.has_pages() || self.listed.contains(&doc_hash(&row.doc_id)))
            && (self.hosts.is_none()
                || self
                    .host_readings
                    .contains(&(doc_hash(&row.doc_id), row.node.clone())))
    }

    /// Resolves `hosts` to their pages. A revocation naming hosts matches
    /// nothing until this is called.
    pub fn bind(&mut self, provenance: &Provenance) {
        if let Some(h) = &self.hosts {
            self.host_readings = provenance.readings_of(h);
        }
    }

    /// Whether it names pages.
    pub fn has_pages(&self) -> bool {
        self.doc_ids.is_some() || self.doc_hashes.is_some()
    }

    /// How many distinct pages it names (with `hosts`, the pages of the
    /// readings they made, narrowed to the page list when it has one).
    pub fn page_count(&self) -> usize {
        if self.hosts.is_none() {
            return self.listed.len();
        }
        self.host_readings
            .iter()
            .map(|(page, _)| *page)
            .filter(|page| !self.has_pages() || self.listed.contains(page))
            .collect::<HashSet<_>>()
            .len()
    }

    fn check(&mut self) -> anyhow::Result<()> {
        if self.node.is_none()
            && self.engine.is_none()
            && self.run.is_none()
            && self.from.is_none()
            && self.to.is_none()
            && !self.has_pages()
            && self.hosts.is_none()
            && self.column_cut_reread.is_none()
        {
            bail!("names no node, engine, run, time, host, page or re-read list");
        }
        if self
            .column_cut_reread
            .as_ref()
            .is_some_and(|l| !pages::is_sha256(l))
        {
            bail!("has a `column_cut_reread` that isn't 64 lowercase hex digits");
        }
        if self.hosts.as_ref().is_some_and(|h| h.is_empty()) {
            bail!("has an empty host list, which would match every row instead of none");
        }
        self.listed.clear();
        for id in self.doc_ids.iter().flatten() {
            if id.trim().is_empty() || id.trim() != id {
                bail!("lists an empty doc id or one with spaces around it: `{id}`");
            }
            self.listed.insert(doc_hash(id));
        }
        for h in self.doc_hashes.iter().flatten() {
            if h.len() != 16 || !h.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')) {
                bail!("has a doc hash that isn't 16 lowercase hex digits: `{h}`");
            }
            self.listed
                .insert(u64::from_str_radix(h, 16).context("doc hash")?);
        }
        if self.has_pages() && self.listed.is_empty() {
            bail!("has an empty page list, which would match every row instead of none");
        }
        if self.has_pages()
            && (self.at.is_none() || self.source.as_ref().is_none_or(|s| s.trim().is_empty()))
        {
            bail!("lists pages without `at` (when) and `source` (where the list came from)");
        }
        if self.reason.trim().is_empty() || self.reference.trim().is_empty() {
            bail!("has no reason or reference");
        }
        for (name, v) in [
            ("node", &self.node),
            ("engine", &self.engine),
            ("run", &self.run),
            ("source", &self.source),
        ] {
            if v.as_ref().is_some_and(|v| v.trim().is_empty()) {
                bail!("has an empty `{name}`, which matches nothing");
            }
        }
        if let (Some(from), Some(to)) = (self.from, self.to) {
            if from >= to {
                bail!("has `from` at or after `to`, which matches nothing");
            }
        }
        Ok(())
    }
}

/// Every revocation: the files under `ocr-local/revoked/`, then the rows of
/// `quality.boinc_page_holds`. One that can't be read stops the release: a
/// withdrawn node's text mustn't go live because its file has a typo, or
/// because the database was out of reach. Without `db` only the files are
/// read, and a revocation that names `hosts` stops the release.
pub async fn revocations(
    curated: &dyn ObjectStore,
    db: Option<&dyn QualityHolds>,
) -> anyhow::Result<Vec<Revocation>> {
    Ok(revocations_with(curated, db, false).await?.0)
}

/// As [`revocations`], for a release by its [`DbHolds`] setting: `db` is `None` only when the
/// holds are skipped, and when they are required a table with no rows stops the release too
/// (31,786 rows live there as of #1956; an empty read means the wrong database or a lost table).
pub async fn release_revocations(
    curated: &dyn ObjectStore,
    db: Option<&dyn QualityHolds>,
    holds: DbHolds,
) -> anyhow::Result<Vec<Revocation>> {
    Ok(release_revocations_and_holds(curated, db, holds).await?.0)
}

/// As [`release_revocations`], with the hold rows the database revocations were made from, for
/// [`check_holds`].
pub async fn release_revocations_and_holds(
    curated: &dyn ObjectStore,
    db: Option<&dyn QualityHolds>,
    holds: DbHolds,
) -> anyhow::Result<(Vec<Revocation>, Vec<PageHold>)> {
    if db.is_none() && holds.requires_rows() {
        bail!("the database holds are required but there is no quality database");
    }
    revocations_with(curated, db, holds.requires_rows()).await
}

async fn revocations_with(
    curated: &dyn ObjectStore,
    db: Option<&dyn QualityHolds>,
    require_rows: bool,
) -> anyhow::Result<(Vec<Revocation>, Vec<PageHold>)> {
    let prefix = revoked_prefix();
    let mut out = Vec::new();
    let mut paths = curated.list(&prefix).await?;
    paths.sort();
    for path in paths.into_iter().filter(|p| p.ends_with(".json")) {
        let bytes = curated
            .get(&path)
            .await?
            .with_context(|| format!("`{path}` vanished"))?;
        let mut r: Revocation =
            serde_json::from_slice(&bytes).with_context(|| format!("revocation `{path}`"))?;
        r.check().with_context(|| format!("revocation `{path}`"))?;
        r.path = path;
        out.push(r);
    }
    let mut rows = Vec::new();
    match db {
        Some(db) => {
            let holds = db.page_holds().await.context("page holds")?;
            if require_rows && holds.is_empty() {
                bail!("quality.boinc_page_holds has no rows, but the release expects holds");
            }
            out.extend(holds_as_revocations(holds.clone())?);
            rows = holds;
        }
        None => tracing::warn!(
            "no quality database ({}): quality.boinc_page_holds is not applied",
            crate::quality_db::DSN_FILE_ENV
        ),
    }
    if out.iter().any(|r| r.hosts.is_some()) {
        let Some(db) = db else {
            bail!(
                "a revocation names hosts but there is no quality database to resolve them \
                 (set {})",
                crate::quality_db::DSN_FILE_ENV
            );
        };
        let provenance = db.provenance().await.context("host provenance")?;
        if provenance.is_empty() {
            bail!("a revocation names hosts but quality.boinc_page_provenance has no rows");
        }
        for r in out.iter_mut() {
            r.bind(&provenance);
        }
    }
    Ok((out, rows))
}

/// A digest of what a set of revocations effectively withdraws: each one's selectors, its
/// page list as hashes and, for host holds, the readings its hosts resolved to, in a fixed
/// order. A release logs it so a finish that reads the database again can tell that a hold
/// moved since the run began.
pub fn revocations_digest(revoked: &[Revocation]) -> String {
    let mut parts: Vec<Value> = revoked
        .iter()
        .map(|r| {
            let mut pages: Vec<u64> = r.listed.iter().copied().collect();
            pages.sort_unstable();
            let mut readings: Vec<(u64, &String)> =
                r.host_readings.iter().map(|(p, n)| (*p, n)).collect();
            readings.sort();
            let mut part = json!([
                r.path,
                r.reason,
                r.reference,
                r.node,
                r.engine,
                r.run,
                r.from,
                r.to,
                r.hosts,
                pages,
                readings
            ]);
            // Only when set (#2122), so a revocation without it keeps the digest it had.
            if let (Some(list), Value::Array(items)) = (&r.column_cut_reread, &mut part) {
                items.push(json!({ "column_cut_reread": list }));
            }
            part
        })
        .collect();
    parts.sort_by_key(Value::to_string);
    hex(&Sha256::digest(Value::Array(parts).to_string().as_bytes()))
}

/// The path the revocations built from holds carry in `ocr_local.json`.
pub const HOLDS_TABLE: &str = "quality.boinc_page_holds";

/// Holds as revocations: one per reason, engine, node and author, listing
/// their pages, so the release weighs a few selectors however many holds there
/// are. A hold names a reading by its page and its `node` or engine tag.
pub fn holds_as_revocations(holds: Vec<PageHold>) -> anyhow::Result<Vec<Revocation>> {
    type Key = (String, Option<String>, Option<String>, String);
    let mut groups: BTreeMap<Key, (Vec<String>, DateTime<Utc>)> = BTreeMap::new();
    for h in holds {
        if h.node.is_none() && h.engine.is_none() {
            bail!(
                "{HOLDS_TABLE}: the hold on `{}` names neither a node nor an engine",
                h.doc_id
            );
        }
        let e = groups
            .entry((h.reason, h.engine, h.node, h.created_by))
            .or_insert_with(|| (Vec::new(), h.created_at));
        e.0.push(h.doc_id);
        e.1 = e.1.max(h.created_at);
    }
    groups
        .into_iter()
        .map(|((reason, engine, node, by), (mut docs, at))| {
            docs.sort();
            docs.dedup();
            let mut r = Revocation {
                reason,
                reference: HOLDS_TABLE.to_owned(),
                node,
                engine,
                run: None,
                from: None,
                to: None,
                doc_ids: Some(docs),
                hosts: None,
                doc_hashes: None,
                at: Some(at),
                source: Some(format!("{HOLDS_TABLE}, created by {by}")),
                column_cut_reread: None,
                path: HOLDS_TABLE.to_owned(),
                listed: HashSet::new(),
                host_readings: Readings::new(),
            };
            r.check().with_context(|| HOLDS_TABLE.to_owned())?;
            Ok(r)
        })
        .collect()
}

/// The revocation one hold row makes alone.
fn hold_revocation(h: &PageHold) -> anyhow::Result<Revocation> {
    holds_as_revocations(vec![h.clone()])?
        .pop()
        .context("a hold made no revocation")
}

impl Listing {
    /// For each hold, how many stored rows (readings) it matches by [`Revocation::matches`]:
    /// the same test the release applies, on the scores of the parts of the held pages' titles.
    /// A hold on a page `ocr-local` has no part for matches 0.
    pub async fn hold_matches(
        &self,
        curated: &dyn ObjectStore,
        holds: &[PageHold],
    ) -> anyhow::Result<Vec<u64>> {
        let mut counts = vec![0u64; holds.len()];
        // By title, then page: the holds on it with their revocations.
        type Pages<'a> = HashMap<&'a str, Vec<(usize, Revocation)>>;
        let mut by_title: BTreeMap<&str, Pages> = BTreeMap::new();
        for (i, h) in holds.iter().enumerate() {
            let lccn = h.doc_id.split('_').next().unwrap_or_default();
            by_title
                .entry(lccn)
                .or_default()
                .entry(h.doc_id.as_str())
                .or_default()
                .push((i, hold_revocation(h)?));
        }
        for (lccn, pages) in by_title {
            for path in self.by_title.get(lccn).into_iter().flatten() {
                let bytes = curated
                    .get(path)
                    .await?
                    .with_context(|| format!("`{path}` vanished"))?;
                let run = run_of(path);
                let rows = pages::read_scores(Bytes::from(bytes)).with_context(|| path.clone())?;
                for row in rows {
                    for (i, rev) in pages.get(row.doc_id.as_str()).into_iter().flatten() {
                        if rev.matches(&row, run) {
                            counts[*i] += 1;
                        }
                    }
                }
            }
        }
        Ok(counts)
    }

    /// The readings stored for a page: each one's `ocr_engine` tag and `node`, in part order.
    pub async fn readings_of(
        &self,
        curated: &dyn ObjectStore,
        doc_id: &str,
    ) -> anyhow::Result<Vec<(String, String)>> {
        let lccn = doc_id.split('_').next().unwrap_or_default();
        let mut out = Vec::new();
        for path in self.by_title.get(lccn).into_iter().flatten() {
            let bytes = curated
                .get(path)
                .await?
                .with_context(|| format!("`{path}` vanished"))?;
            for row in pages::read_scores(Bytes::from(bytes)).with_context(|| path.clone())? {
                if row.doc_id == doc_id {
                    out.push((row.ocr_engine, row.node));
                }
            }
        }
        Ok(out)
    }
}

/// Checks a hold about to be written (`usnm-ingest holds add`) against the stored pages, with
/// the test the release applies. Returns the stored rows it matches. Refuses one that matches
/// none unless `allow_zero_match`, and says which readings the page does have.
pub async fn vet_new_hold(
    curated: &dyn ObjectStore,
    listing: &Listing,
    h: &NewHold,
) -> anyhow::Result<u64> {
    let hold = PageHold {
        doc_id: h.doc_id.clone(),
        node: h.node.clone(),
        engine: h.engine.clone(),
        reason: h.reason.clone(),
        created_at: Utc::now(),
        created_by: h.created_by.clone(),
        allow_zero_match: h.allow_zero_match,
    };
    let n = listing
        .hold_matches(curated, std::slice::from_ref(&hold))
        .await?[0];
    if n == 0 && !h.allow_zero_match {
        let stored = listing.readings_of(curated, &h.doc_id).await?;
        let seen = if stored.is_empty() {
            "the page has no stored reading".to_owned()
        } else {
            stored
                .iter()
                .map(|(e, n)| format!("engine `{e}` node `{n}`"))
                .collect::<Vec<_>>()
                .join("; ")
        };
        bail!(
            "the hold on `{}` matches no stored row, so it would revoke nothing ({seen}); give \
             the stored `ocr_engine` tag or its engine key, or pass --allow-zero-match for a \
             reading that isn't stored yet",
            h.doc_id
        );
    }
    Ok(n)
}

/// What the hold rows matched, grouped as [`holds_as_revocations`] groups them.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HoldGroupCount {
    pub reason: String,
    pub engine: Option<String>,
    pub node: Option<String>,
    pub created_by: String,
    /// Source rows.
    pub holds: u64,
    /// Stored rows the group matched, summed over its holds.
    pub rows_matched: u64,
    /// Holds that matched nothing and aren't marked `allow_zero_match`.
    pub unmatched: Vec<String>,
    /// Holds that matched nothing and are marked `allow_zero_match`.
    pub allowed_zero: u64,
}

/// Groups `holds` with their match `counts` (one per hold, from [`Listing::hold_matches`]).
pub fn hold_group_counts(holds: &[PageHold], counts: &[u64]) -> Vec<HoldGroupCount> {
    type Key = (String, Option<String>, Option<String>, String);
    let mut groups: BTreeMap<Key, HoldGroupCount> = BTreeMap::new();
    for (h, n) in holds.iter().zip(counts) {
        let g = groups
            .entry((
                h.reason.clone(),
                h.engine.clone(),
                h.node.clone(),
                h.created_by.clone(),
            ))
            .or_insert_with(|| HoldGroupCount {
                reason: h.reason.clone(),
                engine: h.engine.clone(),
                node: h.node.clone(),
                created_by: h.created_by.clone(),
                holds: 0,
                rows_matched: 0,
                unmatched: Vec::new(),
                allowed_zero: 0,
            });
        g.holds += 1;
        g.rows_matched += n;
        if *n == 0 {
            if h.allow_zero_match {
                g.allowed_zero += 1;
            } else {
                g.unmatched.push(h.doc_id.clone());
            }
        }
    }
    groups.into_values().collect()
}

/// Fails closed on holds that name nothing stored (#1956): a hold whose engine tag or node
/// matches no stored row of its page revokes nothing, and nothing would say so. Logs the
/// matches per group of holds, and stops the release, before it publishes, if any hold that
/// isn't marked `allow_zero_match` matched no stored row.
pub async fn check_holds(
    curated: &dyn ObjectStore,
    listing: &Listing,
    holds: &[PageHold],
) -> anyhow::Result<()> {
    let counts = listing.hold_matches(curated, holds).await?;
    report_holds(holds, &counts)
}

/// The logging and the verdict of [`check_holds`], on counts already made.
pub fn report_holds(holds: &[PageHold], counts: &[u64]) -> anyhow::Result<()> {
    let groups = hold_group_counts(holds, counts);
    for g in &groups {
        tracing::info!(
            reason = %g.reason,
            engine = g.engine.as_deref().unwrap_or("-"),
            node = g.node.as_deref().unwrap_or("-"),
            created_by = %g.created_by,
            holds = g.holds,
            rows_matched = g.rows_matched,
            unmatched = g.unmatched.len(),
            allowed_zero_match = g.allowed_zero,
            "{HOLDS_TABLE}: stored rows matched by a group of holds"
        );
    }
    let unmatched: Vec<&String> = groups.iter().flat_map(|g| &g.unmatched).collect();
    if !unmatched.is_empty() {
        let shown: Vec<&str> = unmatched.iter().take(20).map(|d| d.as_str()).collect();
        bail!(
            "{HOLDS_TABLE}: {} active hold(s) match no stored page, so they revoke nothing \
             (first: {}); fix the engine or node with `usnm-ingest holds add`, or mark a hold \
             for a reading not yet stored `allow_zero_match`; nothing is published",
            unmatched.len(),
            shown.join(", ")
        );
    }
    Ok(())
}

/// A page the completeness gate kept LoC's text on (`short` or `cover`).
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Gated {
    pub doc_id: String,
    pub reason: &'static str,
    pub ours_chars: usize,
    pub loc_chars: usize,
    /// Rounded to four places.
    pub len_ratio: f64,
    pub cover: f64,
}

/// What the release did with `ocr-local`, for `ocr_local.json`.
#[derive(Debug, Default, Clone, PartialEq, Serialize)]
pub struct Tally {
    /// Pages of the batches this release indexes, on the copy the version
    /// keeps, with a reading of ours.
    pub considered: u64,
    pub replaced: u64,
    /// Pages whose LoC text stays, by why: the rule's reasons, `revoked`
    /// and `japanese_ocr` (the Japanese overlay has the page).
    pub kept: BTreeMap<String, u64>,
    /// The pages the rule weighed, by our text's language and by engine.
    pub by_language: BTreeMap<String, Count>,
    pub by_engine: BTreeMap<String, Count>,
    /// Each page the completeness gate ([`rule::Completeness`]) kept LoC's text on, with what it
    /// measured: the per-page reason, in release order.
    pub gated: Vec<Gated>,
    /// The pages weighed by each rule: `v1`, or `line-merge-v1` for line jobs' pages (#1621).
    pub by_rule: BTreeMap<String, Count>,
    /// The parts read, with each title's read once per batch holding it.
    #[serde(skip)]
    parts: BTreeMap<String, InputPart>,
}

impl Tally {
    pub fn keep(&mut self, why: &str) {
        self.considered += 1;
        *self.kept.entry(why.to_owned()).or_default() += 1;
    }

    /// A page the rule weighed: rule v1, or the row's own rule ([`rule::rule_for`]).
    pub fn weighed(&mut self, c: &Candidate, ours: &Scores, verdict: Result<(), Keep>) {
        self.weighed_by(c, ours, verdict, rule::rule_for(&c.row.ocr_engine));
    }

    /// Record why the completeness gate kept LoC's text on `c`'s page, beside the `kept` count
    /// [`Tally::weighed_by`] made for it.
    pub fn gated(&mut self, c: &Candidate, why: Keep, m: &rule::Measure) {
        let r4 = |x: f64| (x * 1e4).round() / 1e4;
        self.gated.push(Gated {
            doc_id: c.row.doc_id.clone(),
            reason: why.as_str(),
            ours_chars: m.ours_chars,
            loc_chars: m.loc_chars,
            len_ratio: r4(m.len_ratio),
            cover: r4(m.cover),
        });
    }

    /// A page `rule` weighed.
    pub fn weighed_by(
        &mut self,
        c: &Candidate,
        ours: &Scores,
        verdict: Result<(), Keep>,
        rule: &str,
    ) {
        self.considered += 1;
        let ok = verdict.is_ok();
        self.replaced += u64::from(ok);
        if let Err(k) = verdict {
            *self.kept.entry(k.as_str().to_owned()).or_default() += 1;
        }
        let lang = ours.lang.clone().unwrap_or_else(|| "none".into());
        for t in [
            self.by_language.entry(lang).or_default(),
            self.by_engine
                .entry(engine_key(&c.row.ocr_engine))
                .or_default(),
            self.by_rule.entry(rule.to_owned()).or_default(),
        ] {
            t.considered += 1;
            t.replaced += u64::from(ok);
        }
    }

    /// Another tally's counts added to this one's (the release's parts,
    /// built in parallel, merged in order).
    pub fn merge(&mut self, other: Tally) -> anyhow::Result<()> {
        for part in other.parts.values() {
            self.add_part(part)?;
        }
        self.considered += other.considered;
        self.replaced += other.replaced;
        self.gated.extend(other.gated);
        for (k, n) in other.kept {
            *self.kept.entry(k).or_default() += n;
        }
        for (mine, theirs) in [
            (&mut self.by_language, other.by_language),
            (&mut self.by_engine, other.by_engine),
            (&mut self.by_rule, other.by_rule),
        ] {
            for (k, c) in theirs {
                let t = mine.entry(k).or_default();
                t.considered += c.considered;
                t.replaced += c.replaced;
            }
        }
        Ok(())
    }

    fn add_part(&mut self, part: &InputPart) -> anyhow::Result<()> {
        if let Some(previous) = self.parts.get(&part.path) {
            anyhow::ensure!(
                previous == part,
                "OCR input part `{}` changed between batch reads",
                part.path
            );
        } else {
            self.parts.insert(part.path.clone(), part.clone());
        }
        Ok(())
    }

    pub fn add_parts(&mut self, parts: &[InputPart]) -> anyhow::Result<()> {
        for part in parts {
            self.add_part(part)?;
        }
        Ok(())
    }

    /// Sorted, distinct inputs consumed by this run, not carried-forward pages.
    pub fn inputs(&self) -> Vec<&InputPart> {
        self.parts.values().collect()
    }

    /// The parts summary: count, bytes and the sha256 of the sorted path
    /// list (one path a line), for the manifest and `ocr_local.json`.
    pub fn parts_summary(&self) -> Value {
        let mut h = Sha256::new();
        for p in self.parts.keys() {
            h.update(p.as_bytes());
            h.update(b"\n");
        }
        json!({
            "count": self.parts.len(),
            "bytes": self.parts.values().map(|p| p.bytes).sum::<u64>(),
            "paths_sha256": hex(&h.finalize()),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use usnm_core::text::Hyphenation;

    #[test]
    fn input_evidence_deduplicates_and_rejects_changed_bytes_across_batches() {
        let part = InputPart {
            path: "ocr-local/pages/sn1/run.parquet".into(),
            bytes: 42,
            sha256: hex(&Sha256::digest(b"original")),
        };
        let mut tally = Tally::default();
        tally.add_parts(std::slice::from_ref(&part)).unwrap();
        let mut other = Tally::default();
        other.add_parts(std::slice::from_ref(&part)).unwrap();
        tally.merge(other).unwrap();
        assert_eq!(tally.inputs(), vec![&part]);
        assert_eq!(tally.parts_summary()["count"], 1);
        assert_eq!(tally.parts_summary()["bytes"], 42);
        assert_eq!(
            tally.parts_summary()["paths_sha256"],
            hex(&Sha256::digest(format!("{}\n", part.path).as_bytes()))
        );
        for changed in [
            InputPart {
                sha256: hex(&Sha256::digest(b"modified")),
                ..part.clone()
            },
            InputPart {
                bytes: 43,
                ..part.clone()
            },
        ] {
            assert!(tally.add_parts(std::slice::from_ref(&changed)).is_err());
            let mut other = Tally::default();
            other.add_parts(&[changed]).unwrap();
            assert!(tally.merge(other).is_err());
            assert_eq!(tally.inputs(), vec![&part]);
        }
    }

    #[test]
    fn a_page_the_gate_kept_is_recorded_with_its_measure_and_survives_a_merge() {
        let c = Candidate {
            row: row(Some(0.1), 1),
            text: String::new(),
        };
        let m = rule::Measure {
            ours_chars: 25_488,
            loc_chars: 69_836,
            len_ratio: 25_488.0 / 69_836.0,
            cover: 0.2046,
        };
        let mut a = Tally::default();
        a.weighed_by(&c, &Scores::default(), Err(Keep::Short), "v1");
        a.gated(&c, Keep::Short, &m);
        let mut b = Tally::default();
        b.weighed_by(&c, &Scores::default(), Err(Keep::Cover), "v1");
        b.gated(&c, Keep::Cover, &m);
        a.merge(b).unwrap();
        assert_eq!(a.kept["short"], 1);
        assert_eq!(a.kept["cover"], 1);
        let json = serde_json::to_value(&a).unwrap();
        assert_eq!(json["gated"][0]["reason"], "short");
        assert_eq!(json["gated"][1]["reason"], "cover");
        assert_eq!(json["gated"][0]["len_ratio"], 0.365);
        assert_eq!(json["gated"][0]["loc_chars"], 69_836);
        assert_eq!(json["gated"][0]["doc_id"], c.row.doc_id);
    }

    fn row(rate: Option<f64>, at: i64) -> StoredRow {
        StoredRow {
            doc_id: "sn1_1900-01-01_ed-1_seq-1".into(),
            lccn: "sn1".into(),
            batch: "batch_a".into(),
            ocr_source: "usnm-tesseract".into(),
            ocr_engine: "tesseract/5.5.1 profile=eng".into(),
            ocr_reason: "bulk".into(),
            node: "node1".into(),
            read: None,
            metric_version: usnm_core::damage::VERSION,
            ocred_at: at,
            ours: Scores {
                damage_rate: rate,
                ..Scores::default()
            },
            loc: Scores::default(),
            column_cut_reread: None,
        }
    }

    #[test]
    fn the_lowest_stored_rate_wins_then_the_newest() {
        assert!(prefer(
            (&row(Some(0.1), 1), 0, 0),
            (&row(Some(0.2), 9), 1, 0)
        ));
        assert!(!prefer(
            (&row(Some(0.2), 9), 1, 0),
            (&row(Some(0.1), 1), 0, 0)
        ));
        // Ties: the newest, then the later part.
        assert!(prefer(
            (&row(Some(0.1), 2), 0, 0),
            (&row(Some(0.1), 1), 1, 0)
        ));
        assert!(prefer(
            (&row(Some(0.1), 1), 1, 0),
            (&row(Some(0.1), 1), 0, 0)
        ));
        // An unscored row loses to any scored one.
        assert!(prefer((&row(Some(0.9), 0), 0, 0), (&row(None, 9), 1, 0)));
    }

    #[test]
    fn a_revocation_matches_every_selector_it_gives() {
        let r = |v: Value| -> Revocation { serde_json::from_value(v).unwrap() };
        let base = json!({"reason": "bad node", "reference": "#296"});
        let with = |k: &str, v: Value| {
            let mut b = base.clone();
            b[k] = v;
            r(b)
        };
        let x = row(Some(0.1), 1_000_000);
        assert!(with("node", "node1".into()).matches(&x, "run1"));
        assert!(!with("node", "node2".into()).matches(&x, "run1"));
        assert!(with("engine", "tesseract/5.5.1 eng".into()).matches(&x, "run1"));
        assert!(with("engine", "tesseract/5.5.1 profile=eng".into()).matches(&x, "run1"));
        assert!(!with("engine", "kraken/5 eng".into()).matches(&x, "run1"));
        assert!(with("run", "run1".into()).matches(&x, "run1"));
        assert!(!with("run", "run1".into()).matches(&x, "run2"));
        assert!(with("from", "1970-01-01T00:00:01Z".into()).matches(&x, "r"));
        assert!(!with("to", "1970-01-01T00:00:01Z".into()).matches(&x, "r"));
        let mut both = with("node", "node1".into());
        both.run = Some("other".into());
        assert!(!both.matches(&x, "run1"), "every selector must match");
        assert!(r(base.clone()).check().is_err(), "a selector is required");
        assert!(with("node", "node1".into()).check().is_ok());
        assert!(
            with("node", " ".into()).check().is_err(),
            "an empty selector"
        );
        let mut window = with("from", "2026-10-02T00:00:00Z".into());
        window.to = Some("2026-10-01T00:00:00Z".parse().unwrap());
        assert!(window.check().is_err(), "a reversed window");
        window.to = window.from;
        assert!(window.check().is_err(), "an empty window");
        assert!(serde_json::from_value::<Revocation>(json!({
            "reason": "x", "reference": "y", "nodes": "z"
        }))
        .is_err());
    }

    #[test]
    fn a_revocation_by_page_list_matches_listed_pages_only() {
        let checked = |v: Value| -> anyhow::Result<Revocation> {
            let mut r: Revocation = serde_json::from_value(v)?;
            r.check()?;
            Ok(r)
        };
        let x = row(Some(0.1), 1_000_000);
        let other = StoredRow {
            doc_id: "sn2_1900-01-02_ed-1_seq-1".into(),
            ..x.clone()
        };
        let by_id = checked(json!({
            "reason": "worse than LoC", "reference": "#835",
            "at": "2026-11-12T15:00:00Z", "source": "wf1415 table, band 1890/worst",
            "doc_ids": [x.doc_id],
        }))
        .unwrap();
        assert!(by_id.matches(&x, "r"));
        assert!(!by_id.matches(&other, "r"));
        assert_eq!(by_id.page_count(), 1);
        let by_hash = checked(json!({
            "reason": "r", "reference": "#835", "at": "2026-11-12T15:00:00Z",
            "source": "s",
            "doc_hashes": [format!("{:016x}", doc_hash(&x.doc_id))],
        }))
        .unwrap();
        assert!(by_hash.matches(&x, "r") && !by_hash.matches(&other, "r"));
        let scoped = checked(json!({
            "reason": "r", "reference": "#835", "at": "2026-11-12T15:00:00Z",
            "source": "s", "doc_ids": [x.doc_id], "engine": "kraken/5 eng",
        }))
        .unwrap();
        assert!(!scoped.matches(&x, "r"), "the engine must match too");
        // An empty list must not widen the revocation to the whole engine.
        for key in ["doc_ids", "doc_hashes"] {
            assert!(checked(json!({
                "reason": "r", "reference": "#835", "at": "2026-11-12T15:00:00Z",
                "source": "s", "engine": "tesseract/5.5.1 eng", (key): [],
            }))
            .is_err());
        }
        // Provenance is required, and hashes must be well formed.
        assert!(checked(json!({
            "reason": "r", "reference": "#835", "doc_ids": [x.doc_id],
        }))
        .is_err());
        assert!(checked(json!({
            "reason": "r", "reference": "#835", "at": "2026-11-12T15:00:00Z",
            "source": " ", "doc_ids": [x.doc_id],
        }))
        .is_err());
        assert!(checked(json!({
            "reason": "r", "reference": "#835", "at": "2026-11-12T15:00:00Z",
            "source": "s", "doc_hashes": ["ABC"],
        }))
        .is_err());
    }

    /// A part `ocr-sync` scored with another metric version: its stored
    /// scores read as none, so they rank last and estimate nothing.
    #[test]
    fn scores_of_another_metric_version_are_not_compared() {
        use std::sync::Arc;
        let text = "The city council met on Tuesday and voted for the new school on the hill \
            and the mayor said the railroad would bring more trade to the town and its farms.";
        let imported = pages::Imported {
            row: usnm_overlay::OverlayRow {
                key: usnm_core::ids::PageKey::new(
                    "sn1",
                    chrono::NaiveDate::from_ymd_opt(1900, 1, 1).unwrap(),
                    1,
                    1,
                )
                .unwrap(),
                batch: "batch_a".into(),
                ocr_source: "usnm-tesseract".into(),
                ocr_engine: "tesseract/5.5.1 profile=eng".into(),
                loc_text: "bulk".into(),
                text: text.into(),
                image_url: "https://tile.loc.gov/x".into(),
                ocred_at: chrono::DateTime::from_timestamp(1, 0).unwrap(),
            },
            batch_version: 1,
            source_part: "pages/x.parquet".into(),
            node: "node1".into(),
            reason: "bulk".into(),
            ours: Scores::of(text, &["eng"]),
            loc: Scores::of("", &["eng"]),
            column_cut_reread: None,
        };
        let bytes = Bytes::from(pages::encode(&[imported]).unwrap());
        let now = pages::read_scores(bytes.clone()).unwrap();
        assert_eq!(now[0].metric_version, usnm_core::damage::VERSION);
        assert!(now[0].ours.damage_rate.is_some());
        // The same part as an older metric wrote it.
        let builder =
            parquet::arrow::arrow_reader::ParquetRecordBatchReaderBuilder::try_new(bytes).unwrap();
        let schema = builder.schema().clone();
        let reader = builder.build().unwrap();
        let batch = reader.into_iter().next().unwrap().unwrap();
        let i = batch.schema().index_of("metric_version").unwrap();
        let mut cols = batch.columns().to_vec();
        cols[i] = Arc::new(arrow_array::Int32Array::from(vec![1]));
        let old = arrow_array::RecordBatch::try_new(schema, cols).unwrap();
        let mut w = parquet::arrow::ArrowWriter::try_new(Vec::new(), old.schema(), None).unwrap();
        w.write(&old).unwrap();
        let rows = pages::read_scores(Bytes::from(w.into_inner().unwrap())).unwrap();
        assert_eq!(rows[0].metric_version, 1);
        assert_eq!(rows[0].ours, Scores::default());
        assert!(
            prefer((&now[0], 0, 0), (&rows[0], 1, 0)),
            "the current metric's row wins"
        );
        assert!(rule::verdict(&rows[0].ours, &rows[0].loc, None).is_err());
    }

    /// An `Imported` page of title `sn1` with `text`, read by `ocr_engine`.
    fn imported(seq: u16, ocr_engine: &str, text: &str) -> pages::Imported {
        imported_scored(seq, ocr_engine, text, Scores::of(text, &["deu"]))
    }

    /// The same, with the scores `ocr-sync` stored for our text.
    fn imported_scored(seq: u16, ocr_engine: &str, text: &str, ours: Scores) -> pages::Imported {
        let loc = Scores::of("", &["deu"]);
        pages::Imported {
            row: usnm_overlay::OverlayRow {
                key: usnm_core::ids::PageKey::new(
                    "sn1",
                    chrono::NaiveDate::from_ymd_opt(1900, 1, 1).unwrap(),
                    1,
                    seq,
                )
                .unwrap(),
                batch: "batch_a".into(),
                ocr_source: "usnm-tesseract".into(),
                ocr_engine: ocr_engine.into(),
                loc_text: "bulk".into(),
                text: text.into(),
                image_url: "https://tile.loc.gov/x".into(),
                ocred_at: chrono::DateTime::from_timestamp(1, 0).unwrap(),
            },
            batch_version: 1,
            source_part: "pages/x.parquet".into(),
            node: "node1".into(),
            reason: "bulk".into(),
            ours,
            loc,
            column_cut_reread: None,
        }
    }

    /// Pages stored before the line-end `⸗`, `¬`, `‐` and `—` rules (#1065)
    /// are normalized again as they are loaded, for the engine that read them.
    #[tokio::test]
    async fn loads_text_normalized_again_for_its_engine() {
        const FRAKTUR: &str = "tesseract/5.5.1 profile=frak2021 image=sha256:3f9a0c1d2e4b \
            models=sha256:8c2d71aa09fe route=minimal@r1 contract=0";
        const ENGLISH: &str = "tesseract/5.5.1 profile=eng image=sha256:3f9a0c1d2e4b \
            models=sha256:8c2d71aa09fe route=minimal@r1 contract=0";
        // As a worker stored it before: only `-` was rejoined.
        let stored =
            "durch den engen Haus\u{2014}\ngang schritt, weiter und Draht\u{2E17}\nzaun,\n\
            Haus\u{2014}\nCunow";
        let fraktur =
            "durch den engen Hausgang schritt, weiter und Drahtzaun,\nHaus\u{2014}\nCunow";
        let other = "durch den engen Haus\u{2014}\ngang schritt, weiter und Drahtzaun,\nHaus\u{2014}\nCunow";
        let dir = tempfile::tempdir().unwrap();
        let curated = usnm_store::open(dir.path().to_str().unwrap()).unwrap();
        let rows = [
            imported(1, FRAKTUR, stored),
            imported(2, ENGLISH, stored),
            // A legacy tag that names a Fraktur model.
            imported(3, "tesseract-5.5.1/deu_latf+deu", stored),
            imported(4, "tesseract-5.5.1/eng", stored),
        ];
        let part = pages::encode(&rows).unwrap();
        let expected_input = InputPart {
            path: format!("{ROOT}/pages/sn1/20261011T000000Z-ab.parquet"),
            bytes: part.len() as u64,
            sha256: hex(&Sha256::digest(&part)),
        };
        curated
            .put_new(
                &format!("{ROOT}/pages/sn1/20261011T000000Z-ab.parquet"),
                part,
                "x",
            )
            .await
            .unwrap();
        let listing = Listing::list(curated.as_ref()).await.unwrap();
        let loaded = listing
            .load(curated.as_ref(), ["sn1"].into_iter(), &[])
            .await
            .unwrap();
        assert_eq!(loaded.parts, vec![expected_input]);
        let text = |seq: u16| {
            loaded.pages[&format!("sn1_1900-01-01_ed-1_seq-{seq}")]
                .text
                .as_str()
        };
        assert_eq!(text(1), fraktur);
        assert_eq!(text(2), other);
        assert_eq!(text(3), fraktur);
        assert_eq!(text(4), other);
        // The stored scores are the ones that chose the row.
        let row = &loaded.pages["sn1_1900-01-01_ed-1_seq-1"].row;
        assert_eq!(row.ours, Scores::of(stored, &["deu"]));
    }

    const NODE_A: &str = "boinc-aaaaaaaaaaaa";
    const NODE_B: &str = "boinc-bbbbbbbbbbbb";

    /// Adds rows as `quality.boinc_page_provenance` holds them.
    fn add_rows(p: &mut Provenance, rows: &[Value]) -> anyhow::Result<()> {
        for r in rows {
            p.add_row(serde_json::from_value(r.clone())?)?;
        }
        Ok(())
    }

    /// A database that answers from memory, or is out of reach.
    #[derive(Clone)]
    struct FakeDb {
        provenance: Vec<Value>,
        holds: Vec<PageHold>,
        down: bool,
    }

    #[async_trait::async_trait]
    impl QualityHolds for FakeDb {
        async fn provenance(&self) -> anyhow::Result<Provenance> {
            if self.down {
                bail!("connection refused");
            }
            let mut p = Provenance::default();
            add_rows(&mut p, &self.provenance)?;
            Ok(p)
        }
        async fn page_holds(&self) -> anyhow::Result<Vec<PageHold>> {
            if self.down {
                bail!("connection refused");
            }
            Ok(self.holds.clone())
        }
    }

    #[tokio::test]
    async fn a_release_requiring_holds_stops_when_they_cannot_be_read() {
        let dir = tempfile::tempdir().unwrap();
        let curated = usnm_store::open(dir.path().to_str().unwrap()).unwrap();
        let db = |holds: Vec<PageHold>, down: bool| FakeDb {
            provenance: vec![],
            holds,
            down,
        };
        let required = DbHolds::default();
        // No database, an unreachable one and an empty table all stop it.
        assert!(release_revocations(curated.as_ref(), None, required)
            .await
            .is_err());
        assert!(
            release_revocations(curated.as_ref(), Some(&db(vec![], true)), required)
                .await
                .is_err()
        );
        let empty = release_revocations(curated.as_ref(), Some(&db(vec![], false)), required)
            .await
            .unwrap_err();
        assert!(format!("{empty:#}").contains("no rows"), "{empty:#}");
        // A table with a row passes; the opt-out needs no database.
        let held = PageHold {
            doc_id: "sn1_1900-01-01_ed-1_seq-1".into(),
            node: Some("boinc-aaaaaaaaaaaa".into()),
            engine: None,
            reason: "test".into(),
            created_at: "2026-11-14T20:00:00Z".parse().unwrap(),
            created_by: "tester".into(),
            allow_zero_match: false,
        };
        let found = release_revocations(curated.as_ref(), Some(&db(vec![held], false)), required)
            .await
            .unwrap();
        assert_eq!(found.len(), 1);
        let skipped = release_revocations(curated.as_ref(), None, DbHolds::Skip)
            .await
            .unwrap();
        assert!(skipped.is_empty());
    }

    #[test]
    fn provenance_resolves_readings_to_hosts_and_a_resolved_row_is_never_degraded() {
        let mut p = Provenance::default();
        assert!(p.is_empty());
        add_rows(
            &mut p,
            &[
                json!({"doc_id": "a", "node": NODE_A, "status": "resolved", "hostid": 2}),
                json!({"doc_id": "b", "node": NODE_A, "status": "resolved", "hostid": 9}),
                json!({"doc_id": "c", "node": NODE_A, "status": "ambiguous_duplicate_wu",
                       "candidate_host_ids": [2, 4]}),
                json!({"doc_id": "d", "node": NODE_A, "status": "host_unknown"}),
            ],
        )
        .unwrap();
        // A row with less on a reading doesn't undo what an earlier one resolved.
        add_rows(
            &mut p,
            &[
                json!({"doc_id": "a", "node": NODE_A, "status": "no_canonical"}),
                json!({"doc_id": "c", "node": NODE_A, "status": "resolved", "hostid": 4}),
            ],
        )
        .unwrap();
        assert!(!p.is_empty());
        let h = |ids: &[(&str, &str)]| -> Readings {
            ids.iter()
                .map(|(d, n)| (doc_hash(d), n.to_string()))
                .collect()
        };
        assert_eq!(p.readings_of(&[2]), h(&[("a", NODE_A)]));
        assert_eq!(p.readings_of(&[2, 9]), h(&[("a", NODE_A), ("b", NODE_A)]));
        // `c` resolved later, so it is no longer ambiguous.
        assert_eq!(p.readings_of(&[4]), h(&[("c", NODE_A)]));
        assert!(p.readings_of(&[77]).is_empty());
        let mut q = Provenance::default();
        add_rows(
            &mut q,
            &[
                json!({"doc_id": "c", "node": NODE_B, "status": "ambiguous_duplicate_wu",
                     "candidate_host_ids": [2, 4]}),
            ],
        )
        .unwrap();
        // A page holds when any candidate host is held, whichever one it is.
        assert_eq!(q.readings_of(&[2]), h(&[("c", NODE_B)]));
        assert_eq!(q.readings_of(&[4, 77]), h(&[("c", NODE_B)]));
        assert!(q.readings_of(&[9]).is_empty());
        // A table of only unresolved rows is filled: it matches nothing.
        let mut only_unresolved = Provenance::default();
        add_rows(
            &mut only_unresolved,
            &[json!({"doc_id": "d", "node": NODE_A, "status": "host_unknown"})],
        )
        .unwrap();
        assert!(!only_unresolved.is_empty());
        assert!(only_unresolved.readings_of(&[2]).is_empty());
        // A resolved row without a host is refused.
        assert!(add_rows(
            &mut Provenance::default(),
            &[json!({"doc_id": "a", "node": NODE_A, "status": "resolved"})]
        )
        .is_err());
    }

    #[test]
    fn a_revocation_by_host_matches_only_the_readings_that_host_made() {
        let checked = |v: Value| -> anyhow::Result<Revocation> {
            let mut r: Revocation = serde_json::from_value(v)?;
            r.check()?;
            Ok(r)
        };
        let base = json!({"reason": "host 2 held (#1956)", "reference": "#1855"});
        let with = |k: &str, v: Value| {
            let mut b = base.clone();
            b[k] = v;
            b
        };
        let x = StoredRow {
            node: NODE_A.to_string(),
            ..row(Some(0.1), 1_000_000)
        };
        // The same page read by another BOINC job, and by a local worker.
        let retry = StoredRow {
            node: NODE_B.to_string(),
            ..x.clone()
        };
        let local = StoredRow {
            node: "node1".into(),
            ..x.clone()
        };
        let other = StoredRow {
            doc_id: "sn2_1900-01-02_ed-1_seq-1".into(),
            ..x.clone()
        };
        let mut p = Provenance::default();
        add_rows(
            &mut p,
            &[
                json!({"doc_id": x.doc_id, "node": NODE_A, "status": "resolved", "hostid": 2}),
                json!({"doc_id": x.doc_id, "node": NODE_B, "status": "resolved", "hostid": 9}),
                json!({"doc_id": other.doc_id, "node": NODE_A, "status": "resolved", "hostid": 9}),
                json!({"doc_id": x.doc_id, "node": "boinc-cccccccccccc",
                       "status": "ambiguous_duplicate_wu", "candidate_host_ids": [9, 2]}),
            ],
        )
        .unwrap();
        // The job of this reading ran on hosts 9 and 2: holding either holds it.
        let ambiguous = StoredRow {
            node: "boinc-cccccccccccc".to_string(),
            ..x.clone()
        };
        let mut by_host = checked(with("hosts", json!([2]))).unwrap();
        assert!(!by_host.matches(&x, "r"), "unbound, it matches nothing");
        by_host.bind(&p);
        assert!(by_host.matches(&x, "r"));
        assert!(by_host.matches(&ambiguous, "r"));
        assert!(
            !by_host.matches(&retry, "r") && !by_host.matches(&local, "r"),
            "the page's other readings stay in the race"
        );
        assert!(!by_host.matches(&other, "r"));
        assert_eq!(by_host.page_count(), 1);
        // Every selector must match: the engine, and a page list.
        let mut scoped = checked(with("hosts", json!([2, 9]))).unwrap();
        scoped.engine = Some("kraken/5 eng".into());
        scoped.bind(&p);
        assert!(!scoped.matches(&x, "r"));
        let mut listed = checked(json!({
            "reason": "r", "reference": "#1855", "hosts": [2, 9],
            "at": "2026-11-14T00:00:00Z", "source": "s", "doc_ids": [other.doc_id],
        }))
        .unwrap();
        listed.bind(&p);
        assert!(!listed.matches(&x, "r") && listed.matches(&other, "r"));
        assert_eq!(listed.page_count(), 1);
        // An empty list must not widen the revocation,.
        assert!(checked(with("hosts", json!([]))).is_err());
        assert!(checked(base.clone()).is_err());
    }

    /// A page of a held host falls back to LoC at release; another host's page of the same
    /// engine, and another reading of the held page, keep ours.
    #[tokio::test]
    async fn a_host_hold_withdraws_that_hosts_readings_in_the_release_load() {
        const ENGLISH: &str = "tesseract/5.5.1 profile=eng image=sha256:3f9a0c1d2e4b \
            models=sha256:8c2d71aa09fe route=boinc@r1 contract=0";
        let text = "durch den engen Hausgang schritt, weiter und Drahtzaun";
        let dir = tempfile::tempdir().unwrap();
        let curated = usnm_store::open(dir.path().to_str().unwrap()).unwrap();
        let held = "sn1_1900-01-01_ed-1_seq-1";
        let kept = "sn1_1900-01-01_ed-1_seq-2";
        let two_readers = "sn1_1900-01-01_ed-1_seq-3";
        let mut rows = [
            imported(1, ENGLISH, text),
            imported(2, ENGLISH, text),
            imported(3, ENGLISH, text),
            imported(3, ENGLISH, text),
        ];
        rows[0].node = NODE_A.to_string();
        rows[1].node = NODE_B.to_string();
        rows[2].node = NODE_A.to_string();
        rows[3].node = NODE_B.to_string();
        curated
            .put_new(
                &format!("{ROOT}/pages/sn1/20261011T000000Z-ab.parquet"),
                pages::encode(&rows).unwrap(),
                "x",
            )
            .await
            .unwrap();
        let revoke = json!({"reason": "host 2 held", "reference": "#1855", "hosts": [2]});
        curated
            .put_new(
                &format!("{ROOT}/revoked/host2.json"),
                serde_json::to_vec(&revoke).unwrap(),
                "application/json",
            )
            .await
            .unwrap();
        // With the database out of reach, or no database, or an empty table, the
        // release stops rather than revoking nothing.
        let db = |provenance: Vec<Value>, down: bool| FakeDb {
            provenance,
            holds: vec![],
            down,
        };
        assert!(revocations(curated.as_ref(), None).await.is_err());
        assert!(revocations(curated.as_ref(), Some(&db(vec![], false)))
            .await
            .is_err());
        assert!(revocations(curated.as_ref(), Some(&db(vec![], true)))
            .await
            .is_err());
        let up = db(
            vec![
                json!({"doc_id": held, "node": NODE_A, "status": "resolved", "hostid": 2}),
                json!({"doc_id": kept, "node": NODE_B, "status": "resolved", "hostid": 9}),
                json!({"doc_id": two_readers, "node": NODE_A, "status": "resolved", "hostid": 2}),
                json!({"doc_id": two_readers, "node": NODE_B, "status": "resolved", "hostid": 9}),
            ],
            false,
        );
        let revoked = revocations(curated.as_ref(), Some(&up)).await.unwrap();
        let listing = Listing::list(curated.as_ref()).await.unwrap();
        let loaded = listing
            .load(curated.as_ref(), ["sn1"].into_iter(), &revoked)
            .await
            .unwrap();
        assert!(
            !loaded.pages.contains_key(held),
            "the held host's page falls back to LoC"
        );
        assert!(loaded.revoked.contains(held));
        assert!(loaded.pages.contains_key(kept));
        // The other host's reading of a page the held host also read still wins it.
        assert_eq!(loaded.pages[two_readers].row.node, NODE_B.to_string());
    }

    /// A hold row on one page and one engine tag withdraws that reading only; another
    /// engine's reading of the page, and other pages of the engine, keep ours.
    #[tokio::test]
    async fn a_page_hold_in_the_database_withdraws_one_engines_reading_of_one_page() {
        const HELD_ENGINE: &str = "tesseract/5.5.0 profile=frak2021 image=sha256:9c8eac0485d5 \
            models=sha256:153518ad562f route=boinc@r1 contract=0";
        const NEWER_ENGINE: &str = "tesseract/5.5.0 profile=frak2021 image=sha256:247c131a5994 \
            models=sha256:153518ad562f route=boinc@r1 contract=0";
        let text = "durch den engen Hausgang schritt, weiter und Drahtzaun";
        let dir = tempfile::tempdir().unwrap();
        let curated = usnm_store::open(dir.path().to_str().unwrap()).unwrap();
        let mut rows = [
            imported(1, HELD_ENGINE, text),
            imported(2, HELD_ENGINE, text),
            imported(3, HELD_ENGINE, text),
            imported(3, NEWER_ENGINE, text),
        ];
        rows[0].node = NODE_A.to_string();
        rows[1].node = NODE_A.to_string();
        rows[2].node = NODE_A.to_string();
        rows[3].node = NODE_B.to_string();
        curated
            .put_new(
                &format!("{ROOT}/pages/sn1/20261011T000000Z-ab.parquet"),
                pages::encode(&rows).unwrap(),
                "x",
            )
            .await
            .unwrap();
        let hold = |doc: &str, engine: Option<&str>, node: Option<&str>| PageHold {
            doc_id: doc.into(),
            node: node.map(str::to_owned),
            engine: engine.map(str::to_owned),
            reason: "image dropped from gold trust 17 Oct (#1956)".into(),
            created_at: "2026-11-14T20:00:00Z".parse().unwrap(),
            created_by: "tester".into(),
            allow_zero_match: false,
        };
        let db = |holds: Vec<PageHold>, down: bool| FakeDb {
            provenance: vec![],
            holds,
            down,
        };
        // Held: page 1 by its engine tag, page 3 by the node of the first reading.
        let up = db(
            vec![
                hold("sn1_1900-01-01_ed-1_seq-1", Some(HELD_ENGINE), None),
                hold("sn1_1900-01-01_ed-1_seq-3", None, Some(NODE_A)),
            ],
            false,
        );
        let revoked = revocations(curated.as_ref(), Some(&up)).await.unwrap();
        assert_eq!(revoked.len(), 2);
        assert!(revoked.iter().all(|r| r.path == HOLDS_TABLE));
        let loaded = Listing::list(curated.as_ref())
            .await
            .unwrap()
            .load(curated.as_ref(), ["sn1"].into_iter(), &revoked)
            .await
            .unwrap();
        assert!(!loaded.pages.contains_key("sn1_1900-01-01_ed-1_seq-1"));
        assert!(loaded.pages.contains_key("sn1_1900-01-01_ed-1_seq-2"));
        // Page 3: the held node's reading goes, the other engine's reading wins it.
        assert_eq!(
            loaded.pages["sn1_1900-01-01_ed-1_seq-3"].row.node,
            NODE_B.to_string()
        );
        // The digest follows what is held, not the order it was read in.
        let moved = db(
            vec![
                hold("sn1_1900-01-01_ed-1_seq-3", None, Some(NODE_A)),
                hold("sn1_1900-01-01_ed-1_seq-2", Some(HELD_ENGINE), None),
            ],
            false,
        );
        let moved = revocations(curated.as_ref(), Some(&moved)).await.unwrap();
        assert_ne!(revocations_digest(&revoked), revocations_digest(&moved));
        let mut reversed = revoked.clone();
        reversed.reverse();
        assert_eq!(revocations_digest(&revoked), revocations_digest(&reversed));
        // A re-read selector (#2122) is part of the digest: revoking another list's re-reads
        // is another revocation, and one without it keeps the digest it had before.
        let unmarked = revocations_digest(&revoked);
        let mut marked = revoked.clone();
        marked[0].column_cut_reread = Some("a".repeat(64));
        let mut other = revoked.clone();
        other[0].column_cut_reread = Some("b".repeat(64));
        assert_ne!(revocations_digest(&marked), unmarked);
        assert_ne!(revocations_digest(&marked), revocations_digest(&other));
        assert_eq!(revocations_digest(&revoked), unmarked);
        // A database that can't be read stops the release.
        assert!(revocations(curated.as_ref(), Some(&db(vec![], true)))
            .await
            .is_err());
        // A hold must name a node or an engine, or it would match every reading of the page.
        assert!(holds_as_revocations(vec![hold("a", None, None)]).is_err());
        // Holds with one reason, engine and node share a selector.
        let grouped = holds_as_revocations(vec![
            hold("b", Some(HELD_ENGINE), None),
            hold("a", Some(HELD_ENGINE), None),
            hold("a", Some(HELD_ENGINE), None),
        ])
        .unwrap();
        assert_eq!(grouped.len(), 1);
        assert_eq!(grouped[0].page_count(), 2);
    }

    const LIST: &str = "5f1e9c0d2b7a4e3f8c6d1a0b9e8f7c6d5b4a3e2f1d0c9b8a7f6e5d4c3b2a1f0e";

    /// A marked column-cut re-read wins its page over every unmarked reading, whatever the
    /// rates; among marked reads, and for every other page, the old rule decides.
    #[test]
    fn a_column_cut_re_read_wins_its_page_then_the_old_rule_breaks_ties() {
        let cut = |rate: Option<f64>, at: i64| StoredRow {
            column_cut_reread: Some(LIST.into()),
            ..row(rate, at)
        };
        // Over a lower rate, a newer read and a later part, both ways round.
        assert!(prefer(
            (&cut(Some(0.4), 1), 0, 0),
            (&row(Some(0.1), 9), 1, 1)
        ));
        assert!(!prefer(
            (&row(Some(0.1), 9), 1, 1),
            (&cut(Some(0.4), 1), 0, 0)
        ));
        // And over a scored read when its own scores are another metric's.
        assert!(prefer((&cut(None, 1), 0, 0), (&row(Some(0.1), 9), 1, 0)));
        // Two re-reads: the lower rate, then the newer.
        assert!(prefer(
            (&cut(Some(0.2), 1), 0, 0),
            (&cut(Some(0.3), 9), 1, 0)
        ));
        assert!(prefer(
            (&cut(Some(0.2), 9), 0, 0),
            (&cut(Some(0.2), 1), 1, 0)
        ));
        // Unmarked reads keep the old rule.
        assert!(prefer(
            (&row(Some(0.1), 1), 0, 0),
            (&row(Some(0.2), 9), 1, 0)
        ));
    }

    /// The old read stays stored next to the re-read. The re-read is served; a hold on its
    /// node or a revocation file naming the list takes it out, and the old read is served
    /// again. A page the list doesn't hold is chosen as before.
    #[tokio::test]
    async fn a_held_or_revoked_re_read_gives_the_page_back_to_its_old_read() {
        let text = "durch den engen Hausgang schritt, weiter und Drahtzaun";
        let engine = "tesseract/5.5.0 profile=frak2021 image=sha256:9c8eac0485d5 \
            models=sha256:153518ad562f route=boinc@r1";
        let scored = |rate: f64| Scores {
            damage_rate: Some(rate),
            ..Scores::of(text, &["deu"])
        };
        let dir = tempfile::tempdir().unwrap();
        let curated = usnm_store::open(dir.path().to_str().unwrap()).unwrap();
        // The old reads: pages 1 and 2, by NODE_A, at a low rate.
        let mut old = [
            imported_scored(1, engine, text, scored(0.05)),
            imported_scored(2, engine, text, scored(0.05)),
        ];
        for r in &mut old {
            r.node = NODE_A.into();
        }
        // Later: page 1 re-read with the cut (NODE_B, a higher rate), and page 2 read again
        // by another unmarked job at a higher rate.
        let mut reread = imported_scored(1, engine, text, scored(0.30));
        reread.node = NODE_B.into();
        reread.column_cut_reread = Some(LIST.into());
        let mut again = imported_scored(2, engine, text, scored(0.30));
        again.node = "boinc-cccccccccccc".into();
        for (run, rows) in [
            ("20261011T000000Z-aa", old.to_vec()),
            ("20261212T000000Z-bb", vec![reread, again]),
        ] {
            curated
                .put_new(
                    &format!("{ROOT}/pages/sn1/{run}.parquet"),
                    pages::encode(&rows).unwrap(),
                    "x",
                )
                .await
                .unwrap();
        }
        // `ocr-sync --report` tallies the reading the release serves: the re-read of page 1.
        let report = |db: Option<FakeDb>| {
            let curated = curated.clone();
            async move {
                let holds = if db.is_some() {
                    DbHolds::default()
                } else {
                    DbHolds::Skip
                };
                let r = crate::report::run(
                    curated.as_ref(),
                    db.as_ref().map(|d| d as &dyn QualityHolds),
                    holds,
                )
                .await
                .unwrap();
                let considered = |node: &str| r.by_node.get(node).map_or(0, |t| t.considered);
                (
                    considered(NODE_A),
                    considered(NODE_B),
                    r.pages.considered,
                    r.kept.get("revoked").copied(),
                )
            }
        };
        assert_eq!(report(None).await, (1, 1, 2, None));
        let served = |revoked: Vec<Revocation>| {
            let curated = curated.clone();
            async move {
                let loaded = Listing::list(curated.as_ref())
                    .await
                    .unwrap()
                    .load(curated.as_ref(), ["sn1"].into_iter(), &revoked)
                    .await
                    .unwrap();
                ["seq-1", "seq-2"].map(|s| {
                    let row = &loaded.pages[&format!("sn1_1900-01-01_ed-1_{s}")].row;
                    (row.node.clone(), row.column_cut_reread.clone())
                })
            }
        };
        let page2 = (NODE_A.to_string(), None);
        assert_eq!(
            served(vec![]).await,
            [(NODE_B.to_string(), Some(LIST.to_string())), page2.clone()]
        );
        let old1 = (NODE_A.to_string(), None);
        // A hold on the re-read's node, as `usnm-ingest holds add --node` writes it.
        let held = FakeDb {
            provenance: vec![],
            holds: vec![PageHold {
                doc_id: "sn1_1900-01-01_ed-1_seq-1".into(),
                node: Some(NODE_B.into()),
                engine: None,
                reason: "cut read worse than the old read".into(),
                created_at: "2026-12-20T00:00:00Z".parse().unwrap(),
                created_by: "tester".into(),
                allow_zero_match: false,
            }],
            down: false,
        };
        let revoked = revocations(curated.as_ref(), Some(&held)).await.unwrap();
        assert_eq!(served(revoked).await, [old1.clone(), page2.clone()]);
        // The report applies the same holds: page 1 is tallied on its old read, and a page
        // whose every reading is held counts as revoked, as in the release.
        assert_eq!(report(Some(held.clone())).await, (2, 0, 2, None));
        let mut both = held.clone();
        both.holds.push(PageHold {
            node: Some(NODE_A.into()),
            ..held.holds[0].clone()
        });
        // The revoked page is considered, as the release counts it.
        assert_eq!(report(Some(both)).await, (1, 0, 2, Some(1)));
        // A revocation file naming the list.
        curated
            .put_new(
                &format!("{ROOT}/revoked/20261220T000000Z-reread.json"),
                serde_json::to_vec(&json!({
                    "reason": "roll the column-cut re-read list back",
                    "reference": "#2122",
                    "column_cut_reread": LIST,
                }))
                .unwrap(),
                "application/json",
            )
            .await
            .unwrap();
        let revoked = revocations(curated.as_ref(), None).await.unwrap();
        assert_eq!(revoked.len(), 1);
        assert_eq!(served(revoked).await, [old1, page2]);
        assert_eq!(report(None).await, (2, 0, 2, None));
        // Another list's sha256 matches nothing; a bad one is refused.
        let mut other: Revocation = serde_json::from_value(json!({
            "reason": "r", "reference": "#2122", "column_cut_reread": "0".repeat(64),
        }))
        .unwrap();
        other.check().unwrap();
        assert_eq!(served(vec![other]).await[0].0, NODE_B);
        let mut bad: Revocation = serde_json::from_value(json!({
            "reason": "r", "reference": "#2122", "column_cut_reread": "ABC",
        }))
        .unwrap();
        assert!(bad.check().is_err());
    }

    /// The stored tag of the 9c8e rows: no ` contract=0`, unlike the tag a job reports.
    const STORED: &str = "tesseract/5.5.0 profile=frak2021 image=sha256:9c8eac0485d5 \
        models=sha256:153518ad562f route=boinc@r1";

    fn hold_on(doc: &str, engine: &str, allow: bool) -> PageHold {
        PageHold {
            doc_id: doc.into(),
            node: None,
            engine: Some(engine.into()),
            reason: "9c8e image (#1956)".into(),
            created_at: "2026-11-14T20:00:00Z".parse().unwrap(),
            created_by: "tester".into(),
            allow_zero_match: allow,
        }
    }

    fn new_hold(doc: &str, engine: &str, allow: bool) -> NewHold {
        NewHold {
            doc_id: doc.into(),
            node: None,
            engine: Some(engine.into()),
            reason: "9c8e image (#1956)".into(),
            created_by: "tester".into(),
            allow_zero_match: allow,
        }
    }

    async fn store_with(
        engine: &str,
        pages_n: u16,
    ) -> (tempfile::TempDir, std::sync::Arc<dyn ObjectStore>) {
        let dir = tempfile::tempdir().unwrap();
        let curated = usnm_store::open(dir.path().to_str().unwrap()).unwrap();
        let text = "durch den engen Hausgang schritt, weiter und Drahtzaun";
        let ours = Scores::of(text, &["deu"]);
        let rows: Vec<_> = (1..=pages_n)
            .map(|n| imported_scored(n, engine, text, ours.clone()))
            .collect();
        curated
            .put_new(
                &format!("{ROOT}/pages/sn1/20261011T000000Z-ab.parquet"),
                pages::encode(&rows).unwrap(),
                "x",
            )
            .await
            .unwrap();
        (dir, curated)
    }

    /// The writer refuses a hold that matches no stored row, unless told the reading isn't
    /// stored yet; the full stored tag and the engine key both match.
    #[tokio::test]
    async fn the_writer_refuses_a_hold_that_matches_nothing() {
        let (_dir, curated) = store_with(STORED, 2).await;
        let listing = Listing::list(curated.as_ref()).await.unwrap();
        let doc = "sn1_1900-01-01_ed-1_seq-1";
        let job_tag = format!("{STORED} contract=0");
        let err = vet_new_hold(curated.as_ref(), &listing, &new_hold(doc, &job_tag, false))
            .await
            .unwrap_err()
            .to_string();
        assert!(
            err.contains("matches no stored row") && err.contains(STORED),
            "{err}"
        );
        // A page with no stored reading at all.
        let none = new_hold("sn9_1900-01-01_ed-1_seq-1", STORED, false);
        let err = vet_new_hold(curated.as_ref(), &listing, &none)
            .await
            .unwrap_err();
        assert!(err.to_string().contains("no stored reading"), "{err}");
        // For a reading that isn't stored yet, the opt-out lets it through.
        let n = vet_new_hold(curated.as_ref(), &listing, &new_hold(doc, &job_tag, true))
            .await
            .unwrap();
        assert_eq!(n, 0);
        for engine in [STORED, "tesseract/5.5.0 frak2021"] {
            let n = vet_new_hold(curated.as_ref(), &listing, &new_hold(doc, engine, false))
                .await
                .unwrap();
            assert_eq!(n, 1, "{engine}");
        }
    }

    /// The release stops before publishing on an active hold that matches nothing, unless the
    /// row is marked; the counts are by group, with the source rows.
    #[tokio::test]
    async fn the_release_stops_on_an_active_hold_that_matches_nothing() {
        let (_dir, curated) = store_with(STORED, 3).await;
        let listing = Listing::list(curated.as_ref()).await.unwrap();
        let job_tag = format!("{STORED} contract=0");
        let seq = |n: u16| format!("sn1_1900-01-01_ed-1_seq-{n}");
        let holds = vec![
            hold_on(&seq(1), "tesseract/5.5.0 frak2021", false),
            hold_on(&seq(2), &job_tag, false),
        ];
        let counts = listing
            .hold_matches(curated.as_ref(), &holds)
            .await
            .unwrap();
        assert_eq!(counts, vec![1, 0]);
        let groups = hold_group_counts(&holds, &counts);
        assert_eq!(groups.len(), 2);
        let g = groups
            .iter()
            .find(|g| g.engine.as_deref() == Some(&*job_tag))
            .unwrap();
        assert_eq!(
            (g.holds, g.rows_matched, g.unmatched.clone()),
            (1, 0, vec![seq(2)])
        );
        let err = check_holds(curated.as_ref(), &listing, &holds)
            .await
            .unwrap_err();
        assert!(err.to_string().contains(&seq(2)), "{err}");
        assert!(err.to_string().contains("nothing is published"), "{err}");
        // Marked for a reading not stored yet: the release goes on.
        let marked = vec![holds[0].clone(), hold_on(&seq(2), &job_tag, true)];
        check_holds(curated.as_ref(), &listing, &marked)
            .await
            .unwrap();
        let counts = listing
            .hold_matches(curated.as_ref(), &marked)
            .await
            .unwrap();
        let groups = hold_group_counts(&marked, &counts);
        assert_eq!(groups.iter().map(|g| g.allowed_zero).sum::<u64>(), 1);
        // The same through the release's loader: the rows come back with the revocations.
        let db = FakeDb {
            provenance: vec![],
            holds: holds.clone(),
            down: false,
        };
        let (revoked, rows) =
            release_revocations_and_holds(curated.as_ref(), Some(&db), DbHolds::default())
                .await
                .unwrap();
        assert_eq!((revoked.len(), rows.len()), (2, 2));
    }

    /// The 31,786 rows of the 9c8e engine key, held by key, all match.
    #[tokio::test]
    async fn the_frak2021_holds_by_engine_key_all_match() {
        const N: u16 = 31_786;
        let (_dir, curated) = store_with(STORED, N).await;
        let listing = Listing::list(curated.as_ref()).await.unwrap();
        let holds: Vec<PageHold> = (1..=N)
            .map(|n| {
                hold_on(
                    &format!("sn1_1900-01-01_ed-1_seq-{n}"),
                    "tesseract/5.5.0 frak2021",
                    false,
                )
            })
            .collect();
        let counts = listing
            .hold_matches(curated.as_ref(), &holds)
            .await
            .unwrap();
        assert!(counts.iter().all(|&n| n == 1));
        check_holds(curated.as_ref(), &listing, &holds)
            .await
            .unwrap();
        let groups = hold_group_counts(&holds, &counts);
        assert_eq!(
            (groups.len(), groups[0].holds, groups[0].rows_matched),
            (1, 31_786, 31_786)
        );
    }

    /// An engine tag for `profile`, as a worker writes it.
    fn tag(profile: &str) -> String {
        format!(
            "tesseract/5.5.1 profile={profile} image=sha256:3f9a0c1d2e4b \
            models=sha256:8c2d71aa09fe route=minimal@r1 contract=0"
        )
    }

    /// A row as `ocr-sync` read it, with our text's detected language.
    fn row_in(engine: &str, lang: Option<&str>) -> StoredRow {
        StoredRow {
            ocr_engine: engine.into(),
            ours: Scores {
                lang: lang.map(str::to_owned),
                ..Scores::default()
            },
            ..row(None, 0)
        }
    }

    #[test]
    fn a_stored_row_gives_its_page_the_language_it_was_scored_in() {
        let lang = |l: Option<&str>| row_in(&tag("eng"), l).language();
        assert_eq!(lang(Some("ger")), Some("deu"));
        assert_eq!(lang(Some("eng")), Some("eng"));
        assert_eq!(lang(Some("cze")), Some("ces"));
        // No language: not detected, no words, another metric version's
        // scores (read as none), or not a catalog code.
        assert_eq!(lang(Some("und")), None);
        assert_eq!(lang(None), None);
        assert_eq!(lang(Some("deu")), None);
        assert_eq!(lang(Some("")), None);
        assert_eq!(row(None, 0).language(), None);

        let rule = |engine: &str, l: Option<&str>| row_in(&tag(engine), l).hyphenation();
        // A German page takes the Fraktur rule with any model.
        assert_eq!(rule("deu", Some("ger")), Hyphenation::Fraktur);
        assert_eq!(rule("eng", Some("ger")), Hyphenation::Fraktur);
        // A Fraktur model does with any language, or none.
        for l in [Some("ger"), Some("eng"), Some("und"), None] {
            assert_eq!(rule("frak2021", l), Hyphenation::Fraktur, "{l:?}");
            assert_eq!(rule("deu_latf+deu", l), Hyphenation::Fraktur, "{l:?}");
        }
        // Otherwise the engine alone decides, as before a row had a language.
        for l in [Some("eng"), Some("fre"), Some("und"), None] {
            assert_eq!(rule("deu", l), Hyphenation::Hyphens, "{l:?}");
            assert_eq!(rule("eng", l), Hyphenation::Hyphens, "{l:?}");
        }
        assert_eq!(
            row_in("tesseract-5.5.1/deu", Some("ger")).hyphenation(),
            Hyphenation::Fraktur
        );
        assert_eq!(
            row_in("tesseract-5.5.1/deu", None).hyphenation(),
            Hyphenation::Hyphens
        );
    }

    /// A German page read with a model that isn't a Fraktur one gets the
    /// em-dash rule at load when the row's scores say the page is German,
    /// as a worker or an import gives it now; with no language, as before.
    #[tokio::test]
    async fn loads_a_german_page_with_the_language_it_was_scored_in() {
        const PAGE: &str = "Der Stadtrath hat am Dienstag beschlossen, dass die neue Schule auf dem \
            Grund{dash}\nstück gebaut werden soll, welches die Behörde im vorigen Jahre gekauft hat. \
            Es ist noch nicht bekannt, wann die Arbeiten beginnen werden, aber man hofft, dass es bald \
            sein wird und dass die Kinder im nächsten Jahre in das neue Schul{dash}\nhaus ziehen können. \
            Der Rath der Stadt{dash}\nCunow sprach dann über die Steuern. ";
        const ENGLISH: &str =
            "The city council met on Tuesday and voted for the new school on the \
            hill and the mayor said the railroad{dash}\nwould bring more trade to the town and its \
            farms, and the people of the county were glad of it. ";
        let dash = |s: &str| {
            s.replace("{dash}", "\u{2014}")
                .repeat(3)
                .trim_end()
                .to_owned()
        };
        let (stored, english) = (dash(PAGE), dash(ENGLISH));
        // What a worker stores now: the dash after a letter, before a
        // lowercase letter, joined; `Cunow` starts a new word.
        let joined = stored
            .replace("Grund\u{2014}\nstück", "Grundstück")
            .replace("Schul\u{2014}\nhaus", "Schulhaus");
        assert_ne!(joined, stored);
        assert!(joined.contains("Stadt\u{2014}\nCunow"));
        let (deu, frak, en) = (tag("deu"), tag("frak2021"), tag("eng"));
        assert_eq!(
            joined,
            normalize_ocr_for(&stored, Hyphenation::for_page(&deu, "deu")),
            "what a worker stores for a German page"
        );

        let german = Scores::of(&stored, &["ger"]);
        assert_eq!(german.lang.as_deref(), Some("ger"));
        let eng = Scores::of(&english, &["eng"]);
        assert_eq!(eng.lang.as_deref(), Some("eng"));
        let undecided = Scores {
            lang: Some("und".into()),
            ..german.clone()
        };
        let rows = [
            // German, read with a model that is not a Fraktur one.
            imported_scored(1, &deu, &stored, german.clone()),
            imported_scored(2, &en, &stored, german.clone()),
            imported_scored(3, "tesseract-5.5.1/deu", &stored, german.clone()),
            // The same text and engine with no language known: unchanged.
            imported_scored(4, &deu, &stored, Scores::default()),
            imported_scored(5, &deu, &stored, undecided.clone()),
            // A page scored as English keeps its dash.
            imported_scored(6, &deu, &english, eng.clone()),
            imported_scored(7, &en, &english, eng),
            // A Fraktur model, whatever the language.
            imported_scored(8, &frak, &stored, german.clone()),
            imported_scored(9, &frak, &stored, Scores::default()),
            imported_scored(10, &frak, &stored, undecided),
            // Text a worker stored with the language: nothing left to join.
            imported_scored(11, &deu, &joined, Scores::of(&joined, &["ger"])),
        ];
        let dir = tempfile::tempdir().unwrap();
        let curated = usnm_store::open(dir.path().to_str().unwrap()).unwrap();
        curated
            .put_new(
                &format!("{ROOT}/pages/sn1/20261011T000000Z-ab.parquet"),
                pages::encode(&rows).unwrap(),
                "x",
            )
            .await
            .unwrap();
        let listing = Listing::list(curated.as_ref()).await.unwrap();
        let loaded = listing
            .load(curated.as_ref(), ["sn1"].into_iter(), &[])
            .await
            .unwrap();
        let text = |seq: u16| {
            loaded.pages[&format!("sn1_1900-01-01_ed-1_seq-{seq}")]
                .text
                .as_str()
        };
        for seq in [1, 2, 3, 8, 9, 10] {
            assert_eq!(text(seq), joined, "seq {seq}");
        }
        for seq in [4, 5] {
            assert_eq!(text(seq), stored, "seq {seq}");
        }
        for seq in [6, 7] {
            assert_eq!(text(seq), english, "seq {seq}");
        }
        assert_eq!(text(11), joined);
        // Normalizing again, as a worker would have, changes nothing.
        for seq in 1..=11 {
            let row = &loaded.pages[&format!("sn1_1900-01-01_ed-1_seq-{seq}")].row;
            let once = text(seq);
            assert_eq!(
                normalize_ocr_for(once, row.hyphenation()),
                once,
                "seq {seq}"
            );
            assert_eq!(
                normalize_ocr_for(once, Hyphenation::Hyphens),
                once,
                "seq {seq}"
            );
        }
    }

    #[test]
    fn names_the_import_run_of_a_part() {
        assert_eq!(
            run_of("ocr-local/pages/sn1/20261011T000000Z-ab.parquet"),
            "20261011T000000Z-ab"
        );
    }
}
