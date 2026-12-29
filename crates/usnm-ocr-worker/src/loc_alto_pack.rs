//! `usnm-ocr-worker loc-alto-pack` (#1907): LoC's ALTO of every page, repacked from the bulk
//! OCR archives so one page can be read with one seek.
//!
//! The archives are `tar.bz2` and can't be read at random. This command streams each one, as
//! [`crate::loc_alto`] does, and writes `<out>/packs/<archive stem>.pack` (the format is
//! `usnm_store::pack`, described in `docs/ocr/loc-alto-packs.md`): each page's `ocr.xml`, byte
//! for byte, as one zstd frame under its doc id. With `--label` it then writes an index over
//! every pack, `<out>/index/<label>.idx`, and a manifest of counts, `<out>/index/<label>.json`.
//!
//! Nothing with a final name is ever replaced. A pack is written to a hidden `.part`, synced
//! and hard-linked to its name, its directory is synced after the link, and it carries its archive's size, so a rerun skips an archive
//! whose pack exists and fails one whose archive changed since. A label's files are written
//! once: a rerun with the same label and the same packs changes nothing, and with other packs
//! it is refused.
//!
//! A page whose ALTO has no word is packed and marked ([`KIND_LOC_ALTO_NO_WORDS`]); a page
//! whose ALTO breaks before its first word (an empty or cut-off file included), or is over
//! [`MAX_PAGE_BYTES`], is left out and counted. Pages the archives don't hold at all are counted as absent when `--expect` lists
//! the pages to look for. None of these fails the run.

use std::collections::HashSet;
use std::io::{BufRead, BufReader, BufWriter, Read, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::Mutex;

use anyhow::Context;
use quick_xml::events::Event;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use usnm_store::pack::{self, key_hash, PackWriter, KIND_LOC_ALTO, KIND_LOC_ALTO_NO_WORDS};

use crate::bulk::hold_lock;
use crate::loc_alto::{batch_of, doc_id_of};

/// The manifest's `format`.
pub const MANIFEST_FORMAT: u32 = 1;

/// A page's ALTO over this is left out. The same cap as `loc-alto-stats`.
pub const MAX_PAGE_BYTES: u64 = 64 << 20;

/// The default zstd level.
pub const DEFAULT_LEVEL: i32 = 9;

/// What a pack says about its archive, in the pack's tail.
#[derive(Debug, Default, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PackSummary {
    /// The archive's file name.
    pub archive: String,
    /// The archive's size when it was read.
    pub archive_bytes: u64,
    /// Pages packed, those with no word included.
    pub pages: u64,
    /// Of `pages`, those whose ALTO has no word.
    pub no_words: u64,
    /// Pages left out: the ALTO broke before its first word.
    pub unreadable: u64,
    /// Pages left out: the ALTO is over [`MAX_PAGE_BYTES`].
    pub too_large: u64,
    /// Entries left out: the archive already gave this page.
    pub duplicate: u64,
    /// Pages left out because an earlier page of the archive has their 64-bit hash: their ids.
    #[serde(default)]
    pub collided: Vec<String>,
    /// Bytes of ALTO packed, before compression.
    pub raw_bytes: u64,
    pub zstd_level: i32,
}

/// Whether the ALTO has a `String` element. Stops at the first one. A file with none is
/// wordless only if it is a whole document, a root element opened and closed: an empty or
/// cut-off file is an error.
pub fn has_words(xml: &[u8]) -> anyhow::Result<bool> {
    let mut reader = quick_xml::Reader::from_reader(xml);
    let mut buf = Vec::new();
    let (mut depth, mut root) = (0usize, false);
    loop {
        match reader.read_event_into(&mut buf)? {
            Event::Start(e) | Event::Empty(e) if e.local_name().as_ref() == "String" => {
                return Ok(true)
            }
            Event::Start(_) => {
                root = true;
                depth += 1;
            }
            Event::Empty(_) => root = true,
            Event::End(_) => depth = depth.saturating_sub(1),
            Event::Eof => {
                anyhow::ensure!(root, "no XML element");
                anyhow::ensure!(depth == 0, "the XML ends inside an element");
                return Ok(false);
            }
            _ => {}
        }
        buf.clear();
    }
}

/// Streams one archive into a pack at `part`.
pub fn write_pack(path: &Path, part: &Path, level: i32) -> anyhow::Result<PackSummary> {
    let file = std::fs::File::open(path).with_context(|| path.display().to_string())?;
    let mut n = PackSummary {
        archive: path
            .file_name()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_default(),
        archive_bytes: file.metadata()?.len(),
        zstd_level: level,
        ..PackSummary::default()
    };
    let bz = bzip2::read::MultiBzDecoder::new(BufReader::with_capacity(1 << 20, file));
    let mut tar = tar::Archive::new(bz);
    let out = BufWriter::with_capacity(1 << 20, std::fs::File::create(part)?);
    let mut w = PackWriter::new(out)?;
    let mut seen: HashSet<String> = HashSet::new();
    let mut xml = Vec::new();
    for entry in tar.entries()? {
        let mut entry = entry?;
        let p = entry.path()?.to_string_lossy().into_owned();
        let Some(doc) = doc_id_of(&p) else { continue };
        if seen.contains(&doc) {
            n.duplicate += 1;
            continue;
        }
        xml.clear();
        entry
            .by_ref()
            .take(MAX_PAGE_BYTES + 1)
            .read_to_end(&mut xml)?;
        if xml.len() as u64 > MAX_PAGE_BYTES {
            n.too_large += 1;
            tracing::warn!(archive = %n.archive, doc = %doc, "page left out: ALTO too large");
            continue;
        }
        let kind = match has_words(&xml) {
            Ok(true) => KIND_LOC_ALTO,
            Ok(false) => KIND_LOC_ALTO_NO_WORDS,
            Err(e) => {
                n.unreadable += 1;
                tracing::warn!(archive = %n.archive, doc = %doc, error = %e, "page left out");
                continue;
            }
        };
        // `false` is another page of this archive with the same hash (a page twice was
        // skipped above): it stays out, and a reader that asks for it finds the other page's
        // id in the frame and reports none.
        if !w.add(&doc, kind, &xml, level)? {
            n.collided.push(doc.clone());
            tracing::warn!(archive = %n.archive, doc = %doc, "page left out: its hash is taken");
            continue;
        }
        n.pages += 1;
        n.no_words += u64::from(kind == KIND_LOC_ALTO_NO_WORDS);
        n.raw_bytes += xml.len() as u64;
        seen.insert(doc);
    }
    // Tar stops at its end marker, which can be before bzip2's checksum and end of stream.
    std::io::copy(&mut tar.into_inner(), &mut std::io::sink())?;
    let out = w.finish(&serde_json::to_vec(&n)?)?;
    let file = out.into_inner().map_err(|e| e.into_error())?;
    file.sync_all()?;
    Ok(n)
}

/// A label's counts: `<out>/index/<label>.json`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Manifest {
    pub format: u32,
    pub label: String,
    /// Whether every archive in the directory had a pack when the index was written.
    pub complete: bool,
    /// Archives in the directory.
    pub archives: usize,
    /// Packs the index covers.
    pub packs: usize,
    /// SHA-256 of the packs' `<name> <bytes>` lines, in the index's order.
    pub pack_list_sha256: String,
    /// Pages in the index.
    pub pages: u64,
    /// Of `pages`, those whose ALTO has at least one word.
    pub with_words: u64,
    /// Of `pages`, those whose ALTO has no word.
    pub no_words: u64,
    /// Doc ids `--expect` listed; null without it.
    pub expected: Option<u64>,
    /// Of `expected`, those the index doesn't hold (`<label>.absent.txt`); null without it.
    pub absent: Option<u64>,
    /// Pages an earlier archive also gave; the later archive's copy is the one indexed.
    pub superseded: u64,
    /// Pages left out because another page has the same 64-bit hash.
    pub hash_collisions: u64,
    /// Pages left out: the ALTO broke before its first word.
    pub unreadable: u64,
    /// Pages left out: the ALTO is over [`MAX_PAGE_BYTES`].
    pub too_large: u64,
    /// Entries left out: their archive had already given the page.
    pub duplicate_in_archive: u64,
    /// Bytes of ALTO in the packs, before compression.
    pub raw_bytes: u64,
    pub pack_bytes: u64,
    pub index_bytes: u64,
}

#[derive(Debug, Clone)]
pub struct Options {
    pub archives: PathBuf,
    pub out: PathBuf,
    /// Write the index and manifest under this name once the packs are done.
    pub label: Option<String>,
    /// Archives read at once, each on one thread.
    pub workers: usize,
    pub limit: Option<usize>,
    /// Stops starting archives when the output's filesystem has less free than this.
    pub min_free_bytes: u64,
    pub level: i32,
    /// Doc ids to look for, one a line; those the index lacks are the manifest's `absent`.
    pub expect: Option<PathBuf>,
    /// Write the index although some archives have no pack.
    pub allow_partial: bool,
}

#[derive(Debug, Default, Serialize)]
pub struct Summary {
    pub archives: usize,
    pub packed: usize,
    pub already: usize,
    pub failed: usize,
    /// Of `failed`, archives whose size isn't the one their pack recorded.
    pub changed: usize,
    pub stopped_low_disk: bool,
    /// Pages packed this run.
    pub pages: u64,
    pub raw_bytes: u64,
    pub pack_bytes: u64,
    /// `written`, `already`, or why there is none.
    pub index: Option<String>,
    pub manifest: Option<Manifest>,
}

/// Syncs a directory, so the names added to it or taken from it outlast a crash of the host.
pub(crate) fn sync_dir(dir: &Path) -> anyhow::Result<()> {
    let dir = if dir.as_os_str().is_empty() {
        Path::new(".")
    } else {
        dir
    };
    std::fs::File::open(dir)
        .and_then(|d| d.sync_all())
        .with_context(|| format!("{}: syncing the directory", dir.display()))
}

/// Creates `dir` and the directories above it that are missing, then syncs each new one and
/// the directory that holds it. A file published in `dir` is then not lost with its directory.
fn make_dirs(dir: &Path) -> anyhow::Result<()> {
    make_dirs_with(dir, sync_dir)
}

fn make_dirs_with(dir: &Path, sync: impl Fn(&Path) -> anyhow::Result<()>) -> anyhow::Result<()> {
    let new: Vec<&Path> = dir.ancestors().take_while(|d| !d.is_dir()).collect();
    std::fs::create_dir_all(dir).with_context(|| dir.display().to_string())?;
    // From the top: a directory's name is synced before the names inside it.
    for d in new.into_iter().rev() {
        sync(d.parent().unwrap_or(Path::new("")))?;
        sync(d)?;
    }
    Ok(())
}

/// Gives `part` its final name, replacing nothing, and syncs the directory: when this returns,
/// the name outlasts a crash of the host, so a file published after it never stands without it.
fn publish(part: &Path, name: &Path) -> anyhow::Result<()> {
    publish_with(part, name, sync_dir)
}

fn publish_with(
    part: &Path,
    name: &Path,
    sync: impl Fn(&Path) -> anyhow::Result<()>,
) -> anyhow::Result<()> {
    std::fs::hard_link(part, name)
        .with_context(|| format!("{} exists, or can't be linked", name.display()))?;
    std::fs::remove_file(part).ok();
    sync(name.parent().unwrap_or(Path::new("")))
}

fn pack_name(stem: &str) -> String {
    format!("{stem}.pack")
}

fn summary_of(path: &Path) -> anyhow::Result<(PackSummary, u64, usize)> {
    let tail = pack::read_tail(path).with_context(|| path.display().to_string())?;
    let s: PackSummary = serde_json::from_slice(&tail.summary)
        .with_context(|| format!("{}: summary", path.display()))?;
    Ok((s, tail.bytes, tail.entries.len()))
}

fn one_archive(
    opts: &Options,
    packs: &Path,
    name: &str,
    stem: &str,
) -> anyhow::Result<(PackSummary, u64)> {
    let part = packs.join(format!(".{stem}.pack.part"));
    let path = opts.archives.join(name);
    let got = write_pack(&path, &part, opts.level);
    let n = match got {
        Ok(n) => n,
        Err(e) => {
            std::fs::remove_file(&part).ok();
            return Err(e);
        }
    };
    // An archive replaced under us isn't what the pack says.
    if std::fs::metadata(&path)?.len() != n.archive_bytes {
        std::fs::remove_file(&part).ok();
        anyhow::bail!("{name} changed while being read");
    }
    let bytes = std::fs::metadata(&part)?.len();
    publish(&part, &packs.join(pack_name(stem)))?;
    Ok((n, bytes))
}

/// The archives among a directory's entries, sorted by name. An entry that can't be read, or
/// whose name isn't UTF-8, is an error: the run can't tell whether it is an archive, and a
/// label written without it would read as complete (#2327).
fn archive_names(
    dir: &Path,
    entries: impl Iterator<Item = std::io::Result<std::ffi::OsString>>,
) -> anyhow::Result<Vec<String>> {
    let mut names = Vec::new();
    for entry in entries {
        let name = entry.with_context(|| format!("reading an entry of {}", dir.display()))?;
        let name = name.into_string().map_err(|name| {
            anyhow::anyhow!(
                "{}: the name of the entry {name:?} isn't UTF-8",
                dir.display()
            )
        })?;
        if name.ends_with(".tar.bz2") && !name.starts_with('.') && batch_of(&name).is_some() {
            names.push(name);
        }
    }
    names.sort();
    Ok(names)
}

/// Packs every archive in `archives` that has no pack yet, in `workers` threads, then writes
/// the label's index if one was asked for. A failed archive doesn't stop the others.
pub fn run(opts: &Options) -> anyhow::Result<Summary> {
    anyhow::ensure!(opts.workers > 0, "--workers: at least 1");
    anyhow::ensure!((1..=19).contains(&opts.level), "--level: 1 to 19");
    if let Some(label) = &opts.label {
        anyhow::ensure!(
            usnm_store::is_safe_segment(label),
            "--label: letters, digits, `.`, `_` and `-`"
        );
    }
    let packs = opts.out.join("packs");
    make_dirs(&packs)?;
    // Two runs on one directory would write the same `.part` files.
    let _lock = hold_lock(&opts.out.join(".pack.lock"))?;
    let names = archive_names(
        &opts.archives,
        std::fs::read_dir(&opts.archives)
            .with_context(|| opts.archives.display().to_string())?
            .map(|e| e.map(|e| e.file_name())),
    )?;
    let mut s = Summary {
        archives: names.len(),
        ..Summary::default()
    };
    let mut jobs = Vec::new();
    // Archives whose pack isn't of the archive as it is now, or can't be read: no label
    // covers such a pack.
    let mut rejected: HashSet<&str> = HashSet::new();
    for name in &names {
        let stem = name.trim_end_matches(".tar.bz2");
        let pack = packs.join(pack_name(stem));
        if pack.is_file() {
            let size = std::fs::metadata(opts.archives.join(name))?.len();
            match summary_of(&pack) {
                Ok((p, _, _)) if p.archive_bytes == size => s.already += 1,
                Ok((p, _, _)) => {
                    s.failed += 1;
                    s.changed += 1;
                    rejected.insert(name.as_str());
                    tracing::error!(archive = %name, packed = p.archive_bytes, now = size,
                        "the archive changed since it was packed; its pack is left as it is");
                }
                Err(e) => {
                    s.failed += 1;
                    rejected.insert(name.as_str());
                    tracing::error!(archive = %name, error = %format!("{e:#}"),
                        "the pack can't be read; it is left as it is");
                }
            }
            continue;
        }
        if opts.limit.is_none_or(|l| jobs.len() < l) {
            jobs.push((name.as_str(), stem));
        }
    }
    let next = AtomicUsize::new(0);
    let low_disk = AtomicBool::new(false);
    let total = Mutex::new(s);
    std::thread::scope(|scope| {
        for _ in 0..opts.workers.min(jobs.len()) {
            scope.spawn(|| loop {
                let Some((name, stem)) = jobs.get(next.fetch_add(1, Ordering::Relaxed)) else {
                    return;
                };
                let free = crate::disk::free_bytes(&opts.out);
                if !free.as_ref().is_ok_and(|f| *f >= opts.min_free_bytes) {
                    tracing::error!(free = ?free, "stopping: too little disk free, or no reading");
                    low_disk.store(true, Ordering::Relaxed);
                    next.store(jobs.len(), Ordering::Relaxed);
                    return;
                }
                let got = one_archive(opts, &packs, name, stem);
                let mut t = total.lock().expect("no thread panics holding it");
                match got {
                    Ok((n, bytes)) => {
                        t.packed += 1;
                        t.pages += n.pages;
                        t.raw_bytes += n.raw_bytes;
                        t.pack_bytes += bytes;
                        tracing::info!(archive = %name, pages = n.pages, no_words = n.no_words,
                            unreadable = n.unreadable, raw_bytes = n.raw_bytes, bytes,
                            "LoC ALTO packed");
                    }
                    Err(e) => {
                        t.failed += 1;
                        tracing::error!(archive = %name, error = %format!("{e:#}"),
                            "archive failed");
                    }
                }
            });
        }
    });
    let mut s = total.into_inner().expect("no thread panicked");
    s.stopped_low_disk = low_disk.load(Ordering::Relaxed);
    if let Some(label) = &opts.label {
        let missing = s.archives - s.already - s.packed;
        if missing > 0 && !opts.allow_partial {
            s.index = Some(format!("not written: {missing} archives have no pack"));
        } else {
            let (state, manifest) = write_label(opts, &packs, label, &names, &rejected)?;
            s.index = Some(state.to_owned());
            s.manifest = Some(manifest);
        }
    }
    Ok(s)
}

/// Whether the index entries hold page `id`. A hash in `collided` is shared by two pages and
/// the index holds one of them: `id_of` reads which, from the entry's frame.
fn holds(
    entries: &[pack::Entry],
    collided: &HashSet<u64>,
    id: &str,
    id_of: impl Fn(&pack::Entry) -> Result<String, pack::PackError>,
) -> anyhow::Result<bool> {
    let hash = key_hash(id);
    let Ok(i) = entries.binary_search_by_key(&hash, |e| e.hash) else {
        return Ok(false);
    };
    Ok(!collided.contains(&hash) || id_of(&entries[i])? == id)
}

/// Writes `<out>/index/<label>.idx`, `.absent.txt` (with `--expect`) and `.json`, the manifest
/// last. If the manifest is already there, it must be of the same packs. The packs of the
/// `rejected` archives are left out, so a label written without them is not `complete`.
fn write_label(
    opts: &Options,
    packs: &Path,
    label: &str,
    archives: &[String],
    rejected: &HashSet<&str>,
) -> anyhow::Result<(&'static str, Manifest)> {
    write_label_with(opts, packs, label, archives, rejected, sync_dir)
}

fn write_label_with(
    opts: &Options,
    packs: &Path,
    label: &str,
    archives: &[String],
    rejected: &HashSet<&str>,
    sync: impl Fn(&Path) -> anyhow::Result<()>,
) -> anyhow::Result<(&'static str, Manifest)> {
    let dir = opts.out.join("index");
    make_dirs(&dir)?;
    // A file here may have its name from a publish whose sync failed, in this run or an
    // earlier one: the name is there and may not outlast a crash. Both directories are synced
    // before a pack is listed or an old manifest is answered with, and a failure stops the
    // label.
    sync(packs)?;
    sync(&dir)?;
    let mut list = Vec::new();
    let mut sums = Vec::new();
    let mut hasher = Sha256::new();
    let mut pack_bytes = 0u64;
    for name in archives {
        let pack = pack_name(name.trim_end_matches(".tar.bz2"));
        let path = packs.join(&pack);
        if rejected.contains(name.as_str()) || !path.is_file() {
            continue;
        }
        let (sum, bytes, _) = summary_of(&path)?;
        hasher.update(format!("{pack} {bytes}\n"));
        pack_bytes += bytes;
        list.push(pack);
        sums.push(sum);
    }
    let pack_list_sha256: String = hasher
        .finalize()
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect();
    let json = dir.join(format!("{label}.json"));
    // Only a manifest that isn't there lets the label be written: one that can't be read
    // may be of other packs.
    let old = match std::fs::read(&json) {
        Ok(old) => Some(old),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => None,
        Err(e) => return Err(e).with_context(|| format!("{}: reading", json.display())),
    };
    if let Some(old) = old {
        let old: Manifest = serde_json::from_slice(&old)
            .with_context(|| format!("{}: not a manifest", json.display()))?;
        anyhow::ensure!(
            old.pack_list_sha256 == pack_list_sha256,
            "label `{label}` was written over other packs; choose a new label"
        );
        return Ok(("already", old));
    }
    let (entries, merged) = pack::merge(packs, &list)?;
    let idx = dir.join(format!("{label}.idx"));
    let part = dir.join(format!(".{label}.idx.part"));
    {
        let mut out = BufWriter::with_capacity(1 << 20, std::fs::File::create(&part)?);
        pack::write_index(&mut out, &list, &entries)?;
        out.into_inner().map_err(|e| e.into_error())?.sync_all()?;
    }
    let index_bytes = std::fs::metadata(&part)?.len();
    // An index without a manifest is one an interrupted run left: it is of no published label.
    if idx.is_file() {
        std::fs::remove_file(&idx)?;
    }
    publish(&part, &idx)?;
    // Hashes two pages share. The index holds one of the two, so an entry with one of these
    // hashes is checked against its frame before a page is counted as there.
    let collided: HashSet<u64> = merged
        .collided
        .iter()
        .copied()
        .chain(sums.iter().flat_map(|s| &s.collided).map(|id| key_hash(id)))
        .collect();
    let (mut expected, mut absent) = (None, None);
    if let Some(expect) = &opts.expect {
        let source = BufReader::new(
            std::fs::File::open(expect).with_context(|| expect.display().to_string())?,
        );
        let name = dir.join(format!("{label}.absent.txt"));
        let part = dir.join(format!(".{label}.absent.txt.part"));
        let mut out = BufWriter::new(std::fs::File::create(&part)?);
        let (mut n, mut gone) = (0u64, 0u64);
        for line in source.lines() {
            let line = line?;
            let id = line.trim();
            if id.is_empty() {
                continue;
            }
            n += 1;
            if !holds(&entries, &collided, id, |e| pack::entry_id(packs, &list, e))? {
                gone += 1;
                writeln!(out, "{id}")?;
            }
        }
        out.into_inner().map_err(|e| e.into_error())?.sync_all()?;
        if name.is_file() {
            std::fs::remove_file(&name)?;
        }
        publish(&part, &name)?;
        (expected, absent) = (Some(n), Some(gone));
    }
    let no_words = entries
        .iter()
        .filter(|e| e.kind == KIND_LOC_ALTO_NO_WORDS)
        .count() as u64;
    let manifest = Manifest {
        format: MANIFEST_FORMAT,
        label: label.to_owned(),
        complete: list.len() == archives.len(),
        archives: archives.len(),
        packs: list.len(),
        pack_list_sha256,
        pages: entries.len() as u64,
        with_words: entries.len() as u64 - no_words,
        no_words,
        expected,
        absent,
        superseded: merged.superseded,
        hash_collisions: merged.collisions
            + sums.iter().map(|s| s.collided.len() as u64).sum::<u64>(),
        unreadable: sums.iter().map(|s| s.unreadable).sum(),
        too_large: sums.iter().map(|s| s.too_large).sum(),
        duplicate_in_archive: sums.iter().map(|s| s.duplicate).sum(),
        raw_bytes: sums.iter().map(|s| s.raw_bytes).sum(),
        pack_bytes,
        index_bytes,
    };
    // As the index: whole under a `.part` name, then linked. A manifest that has its name is
    // complete, so an interrupted run leaves none and the label can be written again.
    let part = dir.join(format!(".{label}.json.part"));
    {
        let mut out = std::fs::File::create(&part)?;
        out.write_all(&serde_json::to_vec_pretty(&manifest)?)?;
        out.write_all(b"\n")?;
        out.sync_all()?;
    }
    publish(&part, &json)?;
    Ok(("written", manifest))
}

#[cfg(test)]
mod tests {
    use usnm_store::pack::PackIndex;

    use super::*;

    const ALTO: &str = r#"<?xml version="1.0"?><alto xmlns="http://www.loc.gov/standards/alto/ns-v2#">
<Layout><Page><PrintSpace><TextBlock><TextLine>
<String CONTENT="The" WC="0.9"/><SP/><String CONTENT="mayor" WC="0.3"/>
</TextLine></TextBlock></PrintSpace></Page></Layout></alto>"#;
    const NO_WORDS: &str = r#"<?xml version="1.0"?><alto xmlns="http://www.loc.gov/standards/alto/ns-v2#">
<Layout><Page><PrintSpace/></Page></Layout></alto>"#;

    fn archive(dir: &Path, name: &str, pages: &[(&str, &str)]) {
        let mut tarbuf = tar::Builder::new(Vec::new());
        for (p, body) in pages {
            let mut h = tar::Header::new_gnu();
            h.set_size(body.len() as u64);
            h.set_mode(0o644);
            h.set_cksum();
            tarbuf.append_data(&mut h, p, body.as_bytes()).unwrap();
        }
        let raw = tarbuf.into_inner().unwrap();
        let mut bz = bzip2::write::BzEncoder::new(Vec::new(), bzip2::Compression::fast());
        bz.write_all(&raw).unwrap();
        std::fs::write(dir.join(name), bz.finish().unwrap()).unwrap();
    }

    fn options(dir: &Path) -> Options {
        Options {
            archives: dir.join("in"),
            out: dir.join("out"),
            label: Some("t1".into()),
            workers: 2,
            limit: None,
            min_free_bytes: 0,
            level: 3,
            expect: None,
            allow_partial: false,
        }
    }

    #[test]
    fn words_are_found_with_or_without_a_prefix() {
        assert!(has_words(ALTO.as_bytes()).unwrap());
        assert!(!has_words(NO_WORDS.as_bytes()).unwrap());
        assert!(has_words(br#"<a:alto xmlns:a="x"><a:String CONTENT="w"/></a:alto>"#).unwrap());
        assert!(has_words(b"<alto><Layout></Wrong></alto>").is_err());
    }

    #[test]
    fn a_file_with_no_word_is_wordless_only_when_it_is_a_whole_document() {
        assert!(!has_words(b"<alto/>").unwrap());
        for cut in [
            "",
            "  \n",
            "<?xml version=\"1.0\"?>",
            "<alto><Layout>",
            "<!-- c -->",
        ] {
            assert!(has_words(cut.as_bytes()).is_err(), "{cut:?}");
        }
        // A word before the cut is still a word: the page is packed as it is.
        assert!(has_words(b"<alto><String CONTENT=\"w\"/>").unwrap());
    }

    #[test]
    fn an_empty_page_is_unreadable_and_absent_not_wordless() {
        let dir = tempfile::tempdir().unwrap();
        let opts = Options {
            expect: Some(dir.path().join("expect.txt")),
            ..options(dir.path())
        };
        std::fs::create_dir(&opts.archives).unwrap();
        std::fs::write(dir.path().join("expect.txt"), "sn1_1900-01-02_ed-1_seq-1\n").unwrap();
        archive(
            &opts.archives,
            "a_x_ver01.tar.bz2",
            &[("sn1/1900/01/02/ed-1/seq-1/ocr.xml", "")],
        );
        let m = run(&opts).unwrap().manifest.unwrap();
        assert_eq!((m.pages, m.no_words, m.unreadable), (0, 0, 1));
        assert_eq!((m.expected, m.absent), (Some(1), Some(1)));
    }

    #[test]
    fn new_directories_are_synced_from_the_top_and_old_ones_are_left() {
        let dir = tempfile::tempdir().unwrap();
        let seen = Mutex::new(Vec::new());
        let note = |d: &Path| {
            assert!(d.is_dir(), "{}", d.display());
            seen.lock().unwrap().push(d.to_owned());
            Ok(())
        };
        let (out, packs) = (dir.path().join("out"), dir.path().join("out/packs"));
        make_dirs_with(&packs, note).unwrap();
        assert_eq!(
            *seen.lock().unwrap(),
            [dir.path(), out.as_path(), out.as_path(), packs.as_path()]
        );
        seen.lock().unwrap().clear();
        make_dirs_with(&packs, note).unwrap();
        assert!(seen.lock().unwrap().is_empty());
        let index = out.join("index");
        make_dirs_with(&index, note).unwrap();
        assert_eq!(*seen.lock().unwrap(), [out.as_path(), index.as_path()]);
        let failed = make_dirs_with(&out.join("more"), |_| anyhow::bail!("no sync"));
        assert!(failed.is_err());
    }

    #[test]
    fn a_published_file_has_its_directory_synced_after_the_link() {
        let dir = tempfile::tempdir().unwrap();
        let (part, name) = (dir.path().join(".a.part"), dir.path().join("a"));
        std::fs::write(&part, b"x").unwrap();
        let seen = Mutex::new(Vec::new());
        publish_with(&part, &name, |d| {
            // The sync comes after the name is there and the `.part` is gone.
            assert!(name.is_file() && !part.exists());
            seen.lock().unwrap().push(d.to_owned());
            Ok(())
        })
        .unwrap();
        assert_eq!(*seen.lock().unwrap(), [dir.path()]);
        // A directory that can't be synced fails the publish: the caller writes nothing after.
        std::fs::write(&part, b"y").unwrap();
        let other = dir.path().join("b");
        assert!(publish_with(&part, &other, |_| anyhow::bail!("no sync")).is_err());
        // A name that is taken is not replaced, and nothing is synced.
        std::fs::write(&part, b"z").unwrap();
        assert!(publish_with(&part, &name, |_| panic!("synced")).is_err());
        assert_eq!(std::fs::read(&name).unwrap(), b"x");
    }

    #[test]
    fn a_label_waits_for_both_directories_to_be_synced() {
        let dir = tempfile::tempdir().unwrap();
        let opts = Options {
            label: None,
            ..options(dir.path())
        };
        std::fs::create_dir(&opts.archives).unwrap();
        archive(
            &opts.archives,
            "a_x_ver01.tar.bz2",
            &[("sn1/1900/01/02/ed-1/seq-1/ocr.xml", ALTO)],
        );
        assert_eq!(run(&opts).unwrap().packed, 1);
        let (packs, index) = (opts.out.join("packs"), opts.out.join("index"));
        let names = ["a_x_ver01.tar.bz2".to_owned()];
        let label = |sync: &dyn Fn(&Path) -> anyhow::Result<()>| {
            write_label_with(&opts, &packs, "t1", &names, &HashSet::new(), sync)
        };
        // The pack has its name, but its directory can't be synced: no label is written.
        let failed = label(&|d| {
            anyhow::ensure!(d != packs, "no sync");
            Ok(())
        });
        assert!(failed.is_err());
        assert!(!index.join("t1.idx").exists() && !index.join("t1.json").exists());
        let seen = Mutex::new(Vec::new());
        let note = |d: &Path| {
            seen.lock().unwrap().push(d.to_owned());
            Ok(())
        };
        assert_eq!(label(&note).unwrap().0, "written");
        assert_eq!(*seen.lock().unwrap(), [packs.as_path(), index.as_path()]);
        // A manifest that is there is answered with only after the same syncs.
        assert_eq!(label(&note).unwrap().0, "already");
        assert_eq!(seen.lock().unwrap().len(), 4);
        assert!(label(&|_| anyhow::bail!("no sync")).is_err());
    }

    #[test]
    fn a_manifest_left_part_written_does_not_block_its_label() {
        let dir = tempfile::tempdir().unwrap();
        let opts = options(dir.path());
        std::fs::create_dir(&opts.archives).unwrap();
        archive(
            &opts.archives,
            "a_x_ver01.tar.bz2",
            &[("sn1/1900/01/02/ed-1/seq-1/ocr.xml", ALTO)],
        );
        // What a run stopped while writing the manifest leaves: an index, and a cut-off
        // manifest under its `.part` name only.
        let index = opts.out.join("index");
        std::fs::create_dir_all(&index).unwrap();
        std::fs::write(index.join("t1.idx"), b"half").unwrap();
        std::fs::write(index.join(".t1.json.part"), b"{\"format\": 1,").unwrap();
        let s = run(&opts).unwrap();
        assert_eq!(s.index.as_deref(), Some("written"));
        let m: Manifest =
            serde_json::from_slice(&std::fs::read(index.join("t1.json")).unwrap()).unwrap();
        assert_eq!(Some(m), s.manifest);
        assert!(!index.join(".t1.json.part").exists());
        assert_eq!(run(&opts).unwrap().index.as_deref(), Some("already"));
    }

    #[test]
    fn archives_become_packs_and_an_index_that_reads_each_page() {
        let dir = tempfile::tempdir().unwrap();
        let opts = options(dir.path());
        std::fs::create_dir(&opts.archives).unwrap();
        let newer = ALTO.replace("mayor", "Mayor");
        archive(
            &opts.archives,
            "b_x_ver01.tar.bz2",
            &[
                ("sn1/1900/01/02/ed-1/seq-1/ocr.xml", ALTO),
                ("sn1/1900/01/02/ed-1/seq-1/ocr.txt", "The mayor"),
                ("sn1/1900/01/02/ed-1/seq-2/ocr.xml", NO_WORDS),
                (
                    "sn1/1900/01/02/ed-1/seq-3/ocr.xml",
                    "<alto><Layout></Wrong>",
                ),
                ("sn1/1900/01/02/ed-1/seq-1/ocr.xml", "<alto>again</alto>"),
                ("sn1/1900/01/02/ed-1/seq-4/ocr.xml", ALTO),
            ],
        );
        archive(
            &opts.archives,
            "b_x_ver02.tar.bz2",
            &[("sn1/1900/01/02/ed-1/seq-4/ocr.xml", &newer)],
        );
        std::fs::write(opts.archives.join("notes.tar.bz2"), b"not a batch").unwrap();
        let expect = dir.path().join("expect.txt");
        std::fs::write(
            &expect,
            "sn1_1900-01-02_ed-1_seq-1\n\nsn1_1900-01-02_ed-1_seq-2\nghn_1828-02-21_ed-1_seq-1\n",
        )
        .unwrap();
        let opts = Options {
            expect: Some(expect),
            ..opts
        };
        let s = run(&opts).unwrap();
        assert_eq!((s.archives, s.packed, s.failed, s.pages), (2, 2, 0, 4));
        assert_eq!(s.index.as_deref(), Some("written"));
        let m = s.manifest.unwrap();
        assert!(m.complete);
        assert_eq!((m.packs, m.pages, m.with_words, m.no_words), (2, 3, 2, 1));
        assert_eq!((m.expected, m.absent), (Some(3), Some(1)));
        assert_eq!((m.superseded, m.hash_collisions), (1, 0));
        assert_eq!(
            (m.unreadable, m.too_large, m.duplicate_in_archive),
            (1, 0, 1)
        );
        let index = opts.out.join("index");
        assert_eq!(
            std::fs::read_to_string(index.join("t1.absent.txt")).unwrap(),
            "ghn_1828-02-21_ed-1_seq-1\n"
        );
        let on_disk: Manifest =
            serde_json::from_slice(&std::fs::read(index.join("t1.json")).unwrap()).unwrap();
        assert_eq!(on_disk, m);

        let idx = PackIndex::open(&index.join("t1.idx"), &opts.out.join("packs")).unwrap();
        assert_eq!(
            idx.get("sn1_1900-01-02_ed-1_seq-1", 1 << 20).unwrap(),
            Some((KIND_LOC_ALTO, ALTO.as_bytes().to_vec())),
            "byte for byte, and the archive's first copy"
        );
        assert_eq!(
            idx.get("sn1_1900-01-02_ed-1_seq-2", 1 << 20).unwrap(),
            Some((KIND_LOC_ALTO_NO_WORDS, NO_WORDS.as_bytes().to_vec()))
        );
        assert_eq!(idx.get("sn1_1900-01-02_ed-1_seq-3", 1 << 20).unwrap(), None);
        assert_eq!(
            idx.get("sn1_1900-01-02_ed-1_seq-4", 1 << 20).unwrap(),
            Some((KIND_LOC_ALTO, newer.into_bytes())),
            "the later archive's copy"
        );

        // A rerun reads no archive and writes nothing.
        let before = std::fs::read(index.join("t1.idx")).unwrap();
        let again = run(&opts).unwrap();
        assert_eq!((again.packed, again.already, again.failed), (0, 2, 0));
        assert_eq!(again.index.as_deref(), Some("already"));
        assert_eq!(std::fs::read(index.join("t1.idx")).unwrap(), before);
    }

    #[test]
    fn a_label_is_written_once_and_only_over_every_archive() {
        let dir = tempfile::tempdir().unwrap();
        let opts = options(dir.path());
        std::fs::create_dir(&opts.archives).unwrap();
        let page = [("sn1/1900/01/02/ed-1/seq-1/ocr.xml", ALTO)];
        archive(&opts.archives, "a_x_ver01.tar.bz2", &page);
        archive(&opts.archives, "b_x_ver01.tar.bz2", &page);
        let limited = Options {
            limit: Some(1),
            workers: 1,
            ..opts.clone()
        };
        let s = run(&limited).unwrap();
        assert_eq!(s.packed, 1);
        assert_eq!(
            s.index.as_deref(),
            Some("not written: 1 archives have no pack")
        );
        assert!(!opts.out.join("index/t1.json").exists());
        let partial = Options {
            limit: Some(0),
            allow_partial: true,
            label: Some("part".into()),
            ..opts.clone()
        };
        let m = run(&partial).unwrap().manifest.unwrap();
        assert_eq!((m.complete, m.packs, m.pages), (false, 1, 1));
        // The rest, then the label; the partial label can't be reused over more packs.
        let s = run(&opts).unwrap();
        assert_eq!((s.packed, s.already), (1, 1));
        assert_eq!(s.manifest.unwrap().superseded, 1);
        let reuse = Options {
            label: Some("part".into()),
            ..opts.clone()
        };
        assert!(run(&reuse)
            .unwrap_err()
            .to_string()
            .contains("choose a new label"));
        assert!(run(&Options {
            label: Some("../x".into()),
            ..opts.clone()
        })
        .is_err());
    }

    #[test]
    fn a_changed_archive_fails_and_its_pack_stays() {
        let dir = tempfile::tempdir().unwrap();
        let opts = options(dir.path());
        std::fs::create_dir(&opts.archives).unwrap();
        archive(
            &opts.archives,
            "a_x_ver01.tar.bz2",
            &[("sn1/1900/01/02/ed-1/seq-1/ocr.xml", ALTO)],
        );
        run(&opts).unwrap();
        let pack = opts.out.join("packs/a_x_ver01.pack");
        let before = std::fs::read(&pack).unwrap();
        archive(
            &opts.archives,
            "a_x_ver01.tar.bz2",
            &[
                ("sn1/1900/01/02/ed-1/seq-1/ocr.xml", ALTO),
                ("sn1/1900/01/02/ed-1/seq-2/ocr.xml", ALTO),
            ],
        );
        let s = run(&Options {
            label: None,
            ..opts.clone()
        })
        .unwrap();
        assert_eq!((s.packed, s.failed, s.changed), (0, 1, 1));
        assert_eq!(std::fs::read(&pack).unwrap(), before);
        // No label covers the stale pack, with or without --allow-partial.
        let s = run(&opts).unwrap();
        assert_eq!(
            s.index.as_deref(),
            Some("not written: 1 archives have no pack")
        );
        let s = run(&Options {
            label: Some("t2".into()),
            allow_partial: true,
            ..opts.clone()
        })
        .unwrap();
        assert_eq!((s.failed, s.changed), (1, 1));
        let m = s.manifest.unwrap();
        assert_eq!((m.complete, m.archives, m.packs, m.pages), (false, 1, 0, 0));
    }

    #[test]
    fn a_page_that_lost_its_hash_to_another_is_not_counted_as_there() {
        // As if "loser" had the hash of "winner", the page the index holds.
        let entry = |id: &str| pack::Entry {
            hash: key_hash(id),
            offset: 0,
            length: 0,
            pack: 0,
            kind: KIND_LOC_ALTO,
        };
        let mut entries = vec![entry("winner"), entry("other")];
        entries.sort_by_key(|e| e.hash);
        let none = HashSet::new();
        let unread = |_: &pack::Entry| -> Result<String, pack::PackError> {
            panic!("no frame is read for a hash only one page has")
        };
        assert!(holds(&entries, &none, "winner", unread).unwrap());
        assert!(!holds(&entries, &none, "missing", unread).unwrap());
        let collided = HashSet::from([key_hash("winner")]);
        assert!(holds(&entries, &collided, "other", unread).unwrap());
        assert!(holds(&entries, &collided, "winner", |_| Ok("winner".into())).unwrap());
        // The entry found for the loser's hash holds the winner.
        assert!(!holds(&entries, &collided, "winner", |_| Ok("another".into())).unwrap());
    }

    #[test]
    fn a_manifest_that_cant_be_read_stops_the_label() {
        let dir = tempfile::tempdir().unwrap();
        let opts = options(dir.path());
        std::fs::create_dir(&opts.archives).unwrap();
        archive(
            &opts.archives,
            "a_x_ver01.tar.bz2",
            &[("sn1/1900/01/02/ed-1/seq-1/ocr.xml", ALTO)],
        );
        // Something at the manifest's name that reading fails on, and not as "not found".
        std::fs::create_dir_all(opts.out.join("index/t1.json")).unwrap();
        let err = run(&opts).unwrap_err();
        assert!(format!("{err:#}").contains("t1.json"), "{err:#}");
        assert!(!opts.out.join("index/t1.idx").exists());
    }

    #[test]
    fn an_entry_that_cant_be_read_fails_the_listing() {
        let entries = vec![
            Ok("a_x_ver01.tar.bz2".into()),
            Err(std::io::Error::other("the entry went away")),
        ];
        let e = archive_names(Path::new("in"), entries.into_iter()).unwrap_err();
        let text = format!("{e:#}");
        assert!(text.contains("reading an entry of in"), "{text}");
        assert!(text.contains("the entry went away"), "{text}");
    }

    #[test]
    fn the_listing_keeps_archives_only_and_sorts_them() {
        let entries = [
            "b_x_ver02.tar.bz2",
            "notes.txt",
            ".a_x_ver01.tar.bz2",
            "a_x_ver01.tar.bz2",
            "x.tar.bz2",
        ]
        .map(|n| Ok(n.into()));
        assert_eq!(
            archive_names(Path::new("in"), entries.into_iter()).unwrap(),
            ["a_x_ver01.tar.bz2", "b_x_ver02.tar.bz2"]
        );
    }

    #[cfg(unix)]
    #[test]
    fn a_name_that_isnt_utf8_fails_the_run_and_writes_no_label() {
        use std::os::unix::ffi::OsStrExt;

        let dir = tempfile::tempdir().unwrap();
        let opts = options(dir.path());
        std::fs::create_dir(&opts.archives).unwrap();
        archive(
            &opts.archives,
            "a_x_ver01.tar.bz2",
            &[("sn1/1900/01/01/ed-1/seq-1/ocr.xml", ALTO)],
        );
        let odd = std::ffi::OsStr::from_bytes(b"b_x\xff_ver01.tar.bz2");
        if std::fs::write(opts.archives.join(odd), b"x").is_err() {
            // A filesystem that refuses such a name can't hold the case.
            return;
        }
        let e = run(&opts).unwrap_err();
        assert!(format!("{e:#}").contains("isn't UTF-8"), "{e:#}");
        assert!(!opts.out.join("index").join("t1.json").exists());
        assert!(!opts.out.join("index").join("t1.idx").exists());
    }

    #[test]
    fn an_archive_that_breaks_leaves_no_pack() {
        let dir = tempfile::tempdir().unwrap();
        let opts = options(dir.path());
        std::fs::create_dir(&opts.archives).unwrap();
        std::fs::write(opts.archives.join("a_x_ver01.tar.bz2"), b"not bzip2").unwrap();
        let s = run(&opts).unwrap();
        assert_eq!((s.packed, s.failed), (0, 1));
        assert_eq!(
            s.index.as_deref(),
            Some("not written: 1 archives have no pack")
        );
        let left: Vec<_> = std::fs::read_dir(opts.out.join("packs")).unwrap().collect();
        assert!(left.is_empty());
    }
}
