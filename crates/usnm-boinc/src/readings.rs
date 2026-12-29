//! One table of every reading attempt, failures included (docs/boinc/server/readings-table.md).
//!
//! A row is one page of one attempt: what was read, with which reader, model and settings, how
//! the attempt ended and why. The sources are the files `db_purge` writes when it removes
//! finished work from the BOINC database, and the page lists that were sent with the jobs.
//!
//! [`update`] reads only the exports the table doesn't hold yet, writes a new dated table with
//! the old rows and the new ones, reads it back and compares it with what the exports hold, and
//! only then moves the pointer `current.json`. When anything is unreachable or a count differs,
//! it fails and the pointer stays where it was.
//!
//! Work that `boinc/scripts/archive_history.py db` took out of the database never reaches
//! `db_purge`, so it isn't in the table.
//!
//! No text from a volunteer's computer is kept: a failure is one fixed word ([`purged::reason`]).
use anyhow::{ensure, Context};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::File,
    path::{Path, PathBuf},
};

pub mod lists;
pub mod purged;
pub mod table;

use purged::{Attempt, Workunit};
use table::Row;

/// The pointer to the table in use.
pub const CURRENT: &str = "current.json";
/// Attempts written at a time.
const CHUNK: usize = 2_000;

#[derive(Debug, Clone, clap::Args)]
pub struct ReadingsArgs {
    /// The project's `archives` directory, where `db_purge` writes. Only read. Work that
    /// `archive_history.py db` removed instead isn't there, and the table lacks it.
    #[arg(long)]
    pub archives: PathBuf,
    /// The project's download directory, for the jobs' page lists. Only read, and only by the
    /// paths the workunits name: it is never listed.
    #[arg(long)]
    pub download: PathBuf,
    /// Where the dated tables and `current.json` go.
    #[arg(long)]
    pub out: PathBuf,
    /// A file of workunit names, one per line, whose attempts stay out of the table, for a
    /// study that must not be looked at yet. Repeatable.
    #[arg(long = "withhold")]
    pub withhold: Vec<PathBuf>,
    /// Dated tables that stay, the new one included. At least two: someone may have read
    /// `current.json` just before it changed and still have to open the table it named.
    #[arg(long, default_value_t = 7, value_parser = clap::value_parser!(u32).range(2..))]
    pub keep: u32,
    /// Ignore the table in use and read every export again. The exports it was made from must
    /// all still be there. Jobs whose page lists are gone by now lose their pages, so look at
    /// the counts before relying on the new table.
    #[arg(long)]
    pub from_scratch: bool,
    /// Take no further export once this run has added this many attempts, so that the first load
    /// is spread over several runs. Exports are taken whole, oldest first, and `waiting` in
    /// `current.json` counts those left.
    #[arg(long, conflicts_with = "from_scratch", value_parser = clap::value_parser!(u64).range(1..))]
    pub max_attempts: Option<u64>,
}

/// The sizes of an export's result file and workunit file.
type Sizes = (u64, u64);

/// What one `db_purge` export held and what the table took from it.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct Export {
    pub result_bytes: u64,
    pub workunit_bytes: u64,
    /// Every attempt in the export, by outcome.
    pub attempts: BTreeMap<String, u64>,
    /// The attempts in the table, by outcome.
    pub kept: BTreeMap<String, u64>,
    /// Attempts at work that reads no page (quality estimates, checks of a computer).
    pub other_work: u64,
    pub withheld: u64,
    /// Attempts an earlier export already gave: `db_purge` stopped between writing and deleting.
    pub repeated: u64,
    /// Attempts whose workunit is in another export: `db_purge` stopped between the two.
    #[serde(default)]
    pub unit_elsewhere: u64,
    /// The exports those workunits came from, with the sizes of each one's result file and
    /// workunit file. Such an export was finished then, so it may lose neither.
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub units_from: BTreeMap<u64, Sizes>,
    /// Records cut off at the end of the file.
    pub cut_off: u64,
    /// Kept attempts whose page list is gone: one row each, with no page.
    pub list_gone: u64,
    /// Kept attempts whose page list can't be understood: one row each, with no page.
    pub list_unreadable: u64,
    pub rows: u64,
}

/// `current.json`: the table in use and what it was made from.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct Pointer {
    /// The table's file name, beside the pointer.
    pub table: String,
    pub made_at: DateTime<Utc>,
    pub rows: u64,
    /// Finished exports the table doesn't hold yet, because of `--max-attempts`.
    #[serde(default)]
    pub waiting: u64,
    /// The attempts (`result_id`) that `--withhold` kept out. `db_purge` can write one again in
    /// a later export, and it stays out then too, whatever the list says by that time.
    #[serde(default)]
    pub withheld: BTreeSet<i64>,
    /// The attempts of work that isn't a reading, which were read whole and have no rows.
    #[serde(default)]
    pub other: BTreeSet<i64>,
    /// Attempts an export names but doesn't hold whole, because `db_purge` was stopped while it
    /// wrote them, and that no other export has given. The table lacks them.
    #[serde(default)]
    pub missing: BTreeSet<i64>,
    /// By the number in the export's file names, the time `db_purge` opened it.
    pub exports: BTreeMap<u64, Export>,
}

fn add(into: &mut BTreeMap<String, u64>, from: &BTreeMap<String, u64>) {
    for (k, n) in from {
        *into.entry(k.clone()).or_default() += n;
    }
}

/// The exports in `dir`, oldest first, without the newest while `db_purge` may still write it.
fn finished_exports(dir: &Path) -> anyhow::Result<Vec<u64>> {
    let mut stamps = BTreeSet::new();
    for entry in std::fs::read_dir(dir).with_context(|| format!("reading {}", dir.display()))? {
        let name = entry?.file_name();
        let name = name.to_string_lossy();
        // `db_purge` writes an index beside each of the two files. All four count, so an export
        // that lost one or both of the files read here is noticed.
        let rest = [
            "result_archive_",
            "wu_archive_",
            "result_index_",
            "wu_index_",
        ]
        .iter()
        .find_map(|kind| name.strip_prefix(kind));
        if let Some(rest) = rest {
            let stamp = rest.strip_suffix(".xml").and_then(|s| s.parse().ok());
            // A compressed export, say, must not be passed over in silence.
            stamps.insert(stamp.with_context(|| format!("unexpected export name {name}"))?);
        }
    }
    ensure!(!stamps.is_empty(), "no exports in {}", dir.display());
    let mut stamps: Vec<u64> = stamps.into_iter().collect();
    let newest = *stamps.last().expect("not empty");
    // A finished export normally ends in `</archive>`. An older one without it was left behind
    // when `db_purge` was stopped, and nothing writes to it any more. The newest may also have
    // only one of its two files yet.
    let has_both = |stamp| result_file(dir, stamp).exists() && workunit_file(dir, stamp).exists();
    if !has_both(newest)
        || !purged::is_closed(&result_file(dir, newest))?
        || !purged::is_closed(&workunit_file(dir, newest))?
    {
        stamps.pop();
    }
    for &stamp in &stamps {
        ensure!(has_both(stamp), "export {stamp} has lost one of its files");
    }
    Ok(stamps)
}

fn result_file(dir: &Path, stamp: u64) -> PathBuf {
    dir.join(format!("result_archive_{stamp}.xml"))
}

fn result_index(dir: &Path, stamp: u64) -> PathBuf {
    dir.join(format!("result_index_{stamp}.xml"))
}

fn workunit_file(dir: &Path, stamp: u64) -> PathBuf {
    dir.join(format!("wu_archive_{stamp}.xml"))
}

fn size(path: &Path) -> anyhow::Result<u64> {
    Ok(std::fs::metadata(path)
        .with_context(|| format!("reading {}", path.display()))?
        .len())
}

fn sizes(dir: &Path, stamp: u64) -> anyhow::Result<Sizes> {
    Ok((
        size(&result_file(dir, stamp))?,
        size(&workunit_file(dir, stamp))?,
    ))
}

/// The pointer in `out`, or none before the first run.
pub fn pointer(out: &Path) -> anyhow::Result<Option<Pointer>> {
    let path = out.join(CURRENT);
    match std::fs::read(&path) {
        Ok(bytes) => {
            Ok(Some(serde_json::from_slice(&bytes).with_context(|| {
                format!("{} is not a pointer", path.display())
            })?))
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e).with_context(|| format!("reading {}", path.display())),
    }
}

fn withheld_names(files: &[PathBuf]) -> anyhow::Result<BTreeSet<String>> {
    let mut names = BTreeSet::new();
    for path in files {
        let text =
            std::fs::read_to_string(path).with_context(|| format!("reading {}", path.display()))?;
        let mut named = text
            .lines()
            .map(str::trim)
            .filter(|l| !l.is_empty())
            .map(str::to_owned)
            .peekable();
        // An empty list would let a closed study into the table.
        ensure!(named.peek().is_some(), "{} names nothing", path.display());
        names.extend(named);
    }
    Ok(names)
}

/// One attempt's rows: one per page, or a single one with no page when the list can't be had.
fn rows_of(
    stamp: u64,
    attempt: &Attempt,
    unit: &Workunit,
    list: &str,
    download: &Path,
    export: &mut Export,
) -> anyhow::Result<Vec<Row>> {
    let pages = match lists::load(download, list)? {
        lists::List::Pages(pages) => pages,
        lists::List::Gone => {
            export.list_gone += 1;
            Vec::new()
        }
        lists::List::Unreadable => {
            export.list_unreadable += 1;
            Vec::new()
        }
    };
    let count = (!pages.is_empty()).then_some(pages.len() as i64);
    let row = |page: Option<lists::Page>| Row {
        export: stamp as i64,
        workunit: unit.name.clone(),
        accepted: unit.canonical == Some(attempt.id),
        pages_in_job: count,
        attempt: attempt.clone(),
        page,
    };
    Ok(if pages.is_empty() {
        vec![row(None)]
    } else {
        pages.into_iter().map(|p| row(Some(p))).collect()
    })
}

/// The jobs of `attempts`, which export `stamp` doesn't hold, from the other finished exports.
/// `db_purge` writes a job after its attempts, so one that is stopped in between leaves the job
/// to the next export. Until that one is finished this fails, and a later run succeeds. Also
/// returns the exports the jobs came from, with the sizes of each one's two files.
fn units_elsewhere(
    archives: &Path,
    stamp: u64,
    attempts: &[Attempt],
) -> anyhow::Result<(BTreeMap<i64, Workunit>, BTreeMap<u64, Sizes>)> {
    let mut missing: BTreeSet<i64> = attempts.iter().map(|a| a.workunit).collect();
    let (mut found, mut from) = (BTreeMap::new(), BTreeMap::new());
    let others = finished_exports(archives)?;
    // The later ones first, from the nearest on.
    let (before, after): (Vec<u64>, Vec<u64>) = others
        .into_iter()
        .filter(|s| *s != stamp)
        .partition(|s| *s < stamp);
    for other in after.into_iter().chain(before.into_iter().rev()) {
        if missing.is_empty() {
            break;
        }
        let path = workunit_file(archives, other);
        let (bytes, before) = (sizes(archives, other)?, found.len());
        purged::workunits(File::open(&path)?, |unit| {
            if missing.remove(&unit.id) {
                found.insert(unit.id, unit);
            }
            Ok(())
        })
        .with_context(|| format!("reading {}", path.display()))?;
        ensure!(
            sizes(archives, other)? == bytes,
            "export {other} changed while it was read"
        );
        if found.len() > before {
            from.insert(other, bytes);
        }
    }
    ensure!(
        missing.is_empty(),
        "export {stamp} has attempts at {} jobs that no finished export holds, such as {:?}",
        missing.len(),
        missing.first()
    );
    Ok((found, from))
}

/// Attempts (`result_id`) by what became of them in the exports read so far.
#[derive(Default)]
struct Known {
    /// In the table.
    seen: BTreeSet<i64>,
    /// As in [`Pointer`].
    withheld: BTreeSet<i64>,
    other: BTreeSet<i64>,
    missing: BTreeSet<i64>,
}

impl Known {
    fn read(&self, id: i64) -> bool {
        [&self.seen, &self.withheld, &self.other]
            .iter()
            .any(|ids| ids.contains(&id))
    }
}

/// Reads one export into `writer`. `missing` gains the attempts it names and doesn't hold, and
/// loses the ones it does hold.
fn take_export(
    args: &ReadingsArgs,
    stamp: u64,
    withhold: &BTreeSet<String>,
    known: &mut Known,
    writer: &mut table::Writer,
) -> anyhow::Result<Export> {
    let (result_bytes, workunit_bytes) = sizes(&args.archives, stamp)?;
    let mut export = Export {
        result_bytes,
        workunit_bytes,
        ..Export::default()
    };
    let mut units: BTreeMap<i64, Workunit> = BTreeMap::new();
    let path = workunit_file(&args.archives, stamp);
    export.cut_off += purged::workunits(File::open(&path)?, |unit| {
        units.insert(unit.id, unit);
        Ok(())
    })
    .with_context(|| format!("reading {}", path.display()))?;

    let mut rows: Vec<Row> = Vec::new();
    let mut take = |attempt: &Attempt, unit: &Workunit, export: &mut Export| {
        if known.read(attempt.id) {
            export.repeated += 1;
            return Ok(());
        }
        if withhold.contains(&unit.name) {
            known.withheld.insert(attempt.id);
            export.withheld += 1;
            return Ok(());
        }
        let Some(list) = &unit.list else {
            known.other.insert(attempt.id);
            export.other_work += 1;
            return Ok(());
        };
        known.seen.insert(attempt.id);
        let new = rows_of(stamp, attempt, unit, list, &args.download, export)?;
        *export.kept.entry(attempt.outcome.to_owned()).or_default() += 1;
        export.rows += new.len() as u64;
        rows.extend(new);
        if rows.len() >= CHUNK {
            writer.write(&rows)?;
            rows.clear();
        }
        anyhow::Ok(())
    };
    let mut apart: Vec<Attempt> = Vec::new();
    let mut ids: Vec<i64> = Vec::new();
    let path = result_file(&args.archives, stamp);
    let read = purged::attempts(File::open(&path)?, |attempt| {
        let outcome = attempt.outcome.to_owned();
        *export.attempts.entry(outcome).or_default() += 1;
        ids.push(attempt.id);
        match units.get(&attempt.workunit) {
            Some(unit) => take(&attempt, unit, &mut export),
            None => {
                apart.push(attempt);
                Ok(())
            }
        }
    })
    .with_context(|| format!("reading {}", path.display()))?;
    if !apart.is_empty() {
        let (units, from) = units_elsewhere(&args.archives, stamp, &apart)?;
        export.units_from = from;
        export.unit_elsewhere = apart.len() as u64;
        for attempt in &apart {
            take(attempt, &units[&attempt.workunit], &mut export)?;
        }
    }
    writer.write(&rows)?;
    export.cut_off += read.cut_off.len() as u64;
    // Only a stopped `db_purge` cuts a record off. In a finished file it would mean that a
    // document was taken to go on past its end, over the records after it.
    let closed = purged::is_closed(&path)?;
    ensure!(
        read.cut_off.is_empty() || !closed,
        "{}: a record has no end",
        path.display()
    );
    // The index is written beside the results and holds nothing a computer sent. A stopped
    // `db_purge` may have got further in one of the two files than in the other.
    let mut named = purged::index(&result_index(&args.archives, stamp))?;
    named.sort_unstable();
    ids.sort_unstable();
    ensure!(
        named == ids || !closed && read.uncertain_ends == 0,
        "{}: {} attempts were read and its index has {}, or others",
        path.display(),
        ids.len(),
        named.len()
    );
    let lacking: Vec<i64> = named
        .into_iter()
        .chain(read.cut_off.into_iter().flatten())
        .filter(|id| !known.read(*id))
        .collect();
    known.missing.extend(lacking);
    for id in &ids {
        known.missing.remove(id);
    }
    ensure!(
        read.source == export.attempts,
        "{}: the file holds {:?}, {:?} were read",
        path.display(),
        read.source,
        export.attempts
    );
    ensure!(
        sizes(&args.archives, stamp)? == (result_bytes, workunit_bytes),
        "export {stamp} changed while it was read"
    );
    Ok(export)
}

/// Adds the exports the table lacks. Returns the new pointer, or none when there was nothing
/// to add and nothing was written.
pub fn update(args: &ReadingsArgs, now: DateTime<Utc>) -> anyhow::Result<Option<Pointer>> {
    ensure!(
        std::fs::metadata(&args.download)
            .with_context(|| format!("reading {}", args.download.display()))?
            .is_dir(),
        "{} is not a directory",
        args.download.display()
    );
    let withhold = withheld_names(&args.withhold)?;
    let _lock = crate::Lock::take(&args.out)?;
    let old = pointer(&args.out)?;
    // Every export the table came from, whether or not it still counts as finished. A table made
    // from scratch without one of them would silently lack what the old one has.
    for (stamp, e) in old.iter().flat_map(|p| &p.exports) {
        ensure!(
            sizes(&args.archives, *stamp)? == (e.result_bytes, e.workunit_bytes),
            "export {stamp} changed after it was read"
        );
        for (other, bytes) in &e.units_from {
            ensure!(
                sizes(&args.archives, *other)? == *bytes,
                "export {other} changed after jobs of export {stamp} were read from it"
            );
        }
    }
    let old = old.filter(|_| !args.from_scratch);
    let mut exports = old.as_ref().map(|p| p.exports.clone()).unwrap_or_default();
    let mut new = Vec::new();
    for stamp in finished_exports(&args.archives)? {
        if !exports.contains_key(&stamp) {
            new.push(stamp);
        }
    }
    if new.is_empty() {
        return Ok(None);
    }

    let name = format!("readings-{}.parquet", now.format("%Y%m%dT%H%M%SZ"));
    let path = args.out.join(&name);
    ensure!(!path.exists(), "{} exists", path.display());
    let temporary = tempfile::NamedTempFile::new_in(&args.out)?;
    let mut writer = table::Writer::new(temporary.reopen()?)?;
    let mut known = match &old {
        Some(p) => Known {
            seen: writer
                .copy(&args.out.join(&p.table))
                .with_context(|| format!("copying {}", p.table))?,
            withheld: p.withheld.clone(),
            other: p.other.clone(),
            missing: p.missing.clone(),
        },
        None => Known::default(),
    };
    let mut waiting = new.len() as u64;
    let mut added = 0;
    for stamp in new {
        if args.max_attempts.is_some_and(|most| added >= most) {
            break;
        }
        let export = take_export(args, stamp, &withhold, &mut known, &mut writer)?;
        added += export.kept.values().sum::<u64>();
        waiting -= 1;
        exports.insert(stamp, export);
    }
    writer.close()?;

    // The table is read back and held against the exports before anything points at it.
    let mut want = BTreeMap::new();
    let mut rows = 0;
    for e in exports.values() {
        add(&mut want, &e.kept);
        rows += e.rows;
    }
    let got = table::count(temporary.path())?;
    ensure!(
        got.attempts == want && got.rows == rows,
        "the new table holds {} rows and {:?}, the exports gave {rows} rows and {want:?}",
        got.rows,
        got.attempts
    );
    if let Some(p) = readable() {
        temporary.as_file().set_permissions(p)?;
    }
    temporary.as_file().sync_all()?;
    temporary.persist_noclobber(&path).map_err(|e| e.error)?;
    let pointer = Pointer {
        table: name,
        made_at: now,
        rows,
        waiting,
        withheld: known.withheld,
        other: known.other,
        missing: known.missing,
        exports,
    };
    crate::atomic_with_permissions(
        &args.out.join(CURRENT),
        &serde_json::to_vec_pretty(&pointer)?,
        readable(),
    )?;
    prune(&args.out, args.keep as usize, &pointer.table)?;
    Ok(Some(pointer))
}

/// The table and its pointer are for others to read.
fn readable() -> Option<std::fs::Permissions> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        Some(std::fs::Permissions::from_mode(0o644))
    }
    #[cfg(not(unix))]
    None
}

/// Removes the oldest dated tables beyond `keep`, never the one in use.
fn prune(out: &Path, keep: usize, current: &str) -> anyhow::Result<()> {
    let mut tables: Vec<String> = Vec::new();
    for entry in std::fs::read_dir(out)? {
        let name = entry?.file_name().to_string_lossy().into_owned();
        let dated = name
            .strip_prefix("readings-")
            .and_then(|n| n.strip_suffix(".parquet"))
            .is_some_and(|n| chrono::NaiveDateTime::parse_from_str(n, "%Y%m%dT%H%M%SZ").is_ok());
        if dated && name != current {
            tables.push(name);
        }
    }
    tables.sort_unstable();
    for name in tables.iter().rev().skip(keep.saturating_sub(1)) {
        std::fs::remove_file(out.join(name))?;
    }
    Ok(())
}

pub fn run(args: ReadingsArgs) -> anyhow::Result<()> {
    let Some(p) = update(&args, Utc::now())? else {
        println!("no new exports");
        return Ok(());
    };
    let mut total = Export::default();
    for e in p.exports.values() {
        add(&mut total.attempts, &e.attempts);
        add(&mut total.kept, &e.kept);
        total.other_work += e.other_work;
        total.withheld += e.withheld;
        total.repeated += e.repeated;
        total.unit_elsewhere += e.unit_elsewhere;
        total.cut_off += e.cut_off;
        total.list_gone += e.list_gone;
        total.list_unreadable += e.list_unreadable;
        total.rows += e.rows;
        total.result_bytes += e.result_bytes;
        total.workunit_bytes += e.workunit_bytes;
    }
    println!(
        "{}",
        serde_json::json!({ "table": p.table, "exports": p.exports.len(), "waiting": p.waiting, "total": total })
    );
    Ok(())
}

#[cfg(test)]
mod tests;
