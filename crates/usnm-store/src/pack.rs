//! Packs: many small documents in a few immutable files, each read with one
//! seek (#1907). Built for a page's ALTO, where a directory of 24 million
//! files or a `tar.bz2` that can't be read at random won't do.
//!
//! A **pack** holds the documents of one source archive. Little-endian:
//!
//! - [`PACK_MAGIC`] (8 bytes);
//! - frames, one a document: `u16` id length, the id's UTF-8 bytes, then the
//!   body as one zstd frame;
//! - the pack's entries ([`ENTRY_BYTES`] each, sorted by hash, no hash twice,
//!   `pack` 0);
//! - a summary the builder chose (JSON, not read here);
//! - the tail ([`TAIL_BYTES`]): `u64` offset of the entries, `u32` entry
//!   count, `u32` summary length, [`PACK_END`].
//!
//! A pack is written whole to a temporary name and then given its name, so a
//! pack that has its name is complete; [`read_tail`] checks the tail.
//!
//! An **index** covers a set of packs. Little-endian:
//!
//! - [`INDEX_MAGIC`] (8 bytes);
//! - `u32` pack count, then per pack `u16` length and the UTF-8 bytes of its
//!   file name;
//! - `u32` entry count;
//! - the fanout, [`FANOUT`]` + 1` `u32`s: entry `b` is how many entries have a
//!   hash whose top 16 bits are below `b`, so bucket `b`'s entries are
//!   `fanout[b]..fanout[b + 1]`;
//! - the entries, sorted by hash, no hash twice.
//!
//! An entry is `u64` hash ([`key_hash`] of the id), `u64` offset of the frame
//! in its pack, `u32` frame length, `u16` pack (into the index's pack list),
//! `u8` kind (the builder's; what the document is) and a zero byte.
//!
//! A lookup reads the fanout from memory, one bucket of the index (about
//! entries / 65,536 entries) and one frame of one pack. The frame's id is
//! compared with the id asked for, so two ids with one hash can't be
//! mistaken for each other: the one the index doesn't hold reads as absent.

use std::collections::HashSet;
use std::fs::File;
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};

use sha2::{Digest, Sha256};

/// A pack's first 8 bytes; the last is the format's version.
pub const PACK_MAGIC: [u8; 8] = *b"USNMPAK\x01";
/// A pack's last 8 bytes.
pub const PACK_END: [u8; 8] = *b"USNMPAK\xff";
/// An index's first 8 bytes; the last is the format's version.
pub const INDEX_MAGIC: [u8; 8] = *b"USNMPIX\x01";
/// Bytes per entry, in a pack and in an index.
pub const ENTRY_BYTES: usize = 24;
/// Bytes of a pack's tail.
pub const TAIL_BYTES: usize = 24;
/// Buckets in an index's fanout: one per value of a hash's top 16 bits.
pub const FANOUT: usize = 1 << 16;
/// Longest id.
pub const MAX_ID_BYTES: usize = 512;
/// Largest pack summary [`read_tail`] reads.
pub const MAX_SUMMARY_BYTES: usize = 1 << 20;

/// An entry's kind: LoC's ALTO of a page, with at least one word. The kinds
/// in use are here so the builder and the readers agree; 3 and up are free.
pub const KIND_LOC_ALTO: u8 = 1;
/// An entry's kind: LoC's ALTO of a page, with no word in it.
pub const KIND_LOC_ALTO_NO_WORDS: u8 = 2;

#[derive(Debug, thiserror::Error)]
pub enum PackError {
    #[error("{0}")]
    Io(#[from] io::Error),
    /// The file isn't what the format says.
    #[error("{0}")]
    Corrupt(String),
    /// The document is larger than the caller's limit.
    #[error("the document is over {0} bytes")]
    TooLarge(usize),
}

/// Fills `buf` from `offset`, without moving a shared file position.
#[cfg(unix)]
fn read_exact_at(file: &File, buf: &mut [u8], offset: u64) -> io::Result<()> {
    std::os::unix::fs::FileExt::read_exact_at(file, buf, offset)
}

#[cfg(windows)]
fn read_exact_at(file: &File, mut buf: &mut [u8], mut offset: u64) -> io::Result<()> {
    use std::os::windows::fs::FileExt as _;
    while !buf.is_empty() {
        match file.seek_read(buf, offset) {
            Ok(0) => return Err(io::ErrorKind::UnexpectedEof.into()),
            Ok(n) => {
                buf = &mut buf[n..];
                offset += n as u64;
            }
            Err(e) if e.kind() == io::ErrorKind::Interrupted => {}
            Err(e) => return Err(e),
        }
    }
    Ok(())
}

fn corrupt(what: impl Into<String>) -> PackError {
    PackError::Corrupt(what.into())
}

/// An id's 64-bit key: the first 8 bytes of its SHA-256, read big-endian.
/// The same as `usnm_state::ocr_local::doc_hash`.
pub fn key_hash(id: &str) -> u64 {
    let d = Sha256::digest(id.as_bytes());
    u64::from_be_bytes(d[..8].try_into().expect("8 bytes"))
}

/// Where one document is.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Entry {
    pub hash: u64,
    /// Of the frame, in its pack.
    pub offset: u64,
    /// Of the frame: the id's header and the compressed body.
    pub length: u32,
    /// Into the index's pack list; 0 in a pack's own entries.
    pub pack: u16,
    /// What the document is; the builder's values.
    pub kind: u8,
}

impl Entry {
    fn encode(&self, out: &mut Vec<u8>) {
        out.extend_from_slice(&self.hash.to_le_bytes());
        out.extend_from_slice(&self.offset.to_le_bytes());
        out.extend_from_slice(&self.length.to_le_bytes());
        out.extend_from_slice(&self.pack.to_le_bytes());
        out.push(self.kind);
        out.push(0);
    }

    fn decode(b: &[u8]) -> Self {
        let at = |i: usize, n: usize| &b[i..i + n];
        Self {
            hash: u64::from_le_bytes(at(0, 8).try_into().expect("8 bytes")),
            offset: u64::from_le_bytes(at(8, 8).try_into().expect("8 bytes")),
            length: u32::from_le_bytes(at(16, 4).try_into().expect("4 bytes")),
            pack: u16::from_le_bytes(at(20, 2).try_into().expect("2 bytes")),
            kind: b[22],
        }
    }
}

fn decode_entries(bytes: &[u8]) -> Result<Vec<Entry>, PackError> {
    let entries: Vec<Entry> = bytes
        .as_chunks::<ENTRY_BYTES>()
        .0
        .iter()
        .map(|c| Entry::decode(c))
        .collect();
    if entries.windows(2).any(|w| w[0].hash >= w[1].hash) {
        return Err(corrupt(
            "entries aren't sorted by hash, or a hash is there twice",
        ));
    }
    Ok(entries)
}

/// Writes one pack.
pub struct PackWriter<W: Write> {
    out: W,
    offset: u64,
    entries: Vec<Entry>,
    seen: HashSet<u64>,
}

impl<W: Write> PackWriter<W> {
    pub fn new(mut out: W) -> io::Result<Self> {
        out.write_all(&PACK_MAGIC)?;
        Ok(Self {
            out,
            offset: PACK_MAGIC.len() as u64,
            entries: Vec::new(),
            seen: HashSet::new(),
        })
    }

    /// Whether a document with `id`'s hash is already in the pack.
    pub fn has(&self, id: &str) -> bool {
        self.seen.contains(&key_hash(id))
    }

    /// Documents added so far.
    pub fn len(&self) -> usize {
        self.entries.len()
    }

    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }

    /// Bytes written so far.
    pub fn bytes(&self) -> u64 {
        self.offset
    }

    /// Adds a document, compressed at zstd `level`. `Ok(false)`, and nothing
    /// written, if the pack already has a document with this id's hash.
    pub fn add(&mut self, id: &str, kind: u8, body: &[u8], level: i32) -> io::Result<bool> {
        let invalid = |m: &str| io::Error::new(io::ErrorKind::InvalidInput, m.to_owned());
        if id.is_empty() || id.len() > MAX_ID_BYTES {
            return Err(invalid("a document's id is empty or too long"));
        }
        let hash = key_hash(id);
        if !self.seen.insert(hash) {
            return Ok(false);
        }
        let packed = zstd::bulk::compress(body, level)?;
        let length = u32::try_from(2 + id.len() + packed.len())
            .map_err(|_| invalid("a document is too large for a pack"))?;
        let id_len = u16::try_from(id.len()).expect("checked against MAX_ID_BYTES");
        self.out.write_all(&id_len.to_le_bytes())?;
        self.out.write_all(id.as_bytes())?;
        self.out.write_all(&packed)?;
        self.entries.push(Entry {
            hash,
            offset: self.offset,
            length,
            pack: 0,
            kind,
        });
        self.offset += u64::from(length);
        Ok(true)
    }

    /// Writes the entries, `summary` and the tail, and hands the writer back
    /// (not flushed).
    pub fn finish(mut self, summary: &[u8]) -> io::Result<W> {
        let invalid = |m: &str| io::Error::new(io::ErrorKind::InvalidInput, m.to_owned());
        let count = u32::try_from(self.entries.len()).map_err(|_| invalid("too many documents"))?;
        let summary_len = u32::try_from(summary.len())
            .ok()
            .filter(|n| *n as usize <= MAX_SUMMARY_BYTES)
            .ok_or_else(|| invalid("the summary is too long"))?;
        self.entries.sort_unstable_by_key(|e| e.hash);
        let mut table = Vec::with_capacity(self.entries.len() * ENTRY_BYTES);
        for e in &self.entries {
            e.encode(&mut table);
        }
        self.out.write_all(&table)?;
        self.out.write_all(summary)?;
        self.out.write_all(&self.offset.to_le_bytes())?;
        self.out.write_all(&count.to_le_bytes())?;
        self.out.write_all(&summary_len.to_le_bytes())?;
        self.out.write_all(&PACK_END)?;
        Ok(self.out)
    }
}

/// What a finished pack says about itself.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PackTail {
    /// Sorted by hash; `pack` is 0.
    pub entries: Vec<Entry>,
    pub summary: Vec<u8>,
    /// The pack's size.
    pub bytes: u64,
}

/// Reads a pack's entries and summary, checking the magic numbers and that
/// every part is where the tail says.
pub fn read_tail(path: &Path) -> Result<PackTail, PackError> {
    let file = File::open(path)?;
    let bytes = file.metadata()?.len();
    let floor = (PACK_MAGIC.len() + TAIL_BYTES) as u64;
    if bytes < floor {
        return Err(corrupt("too short to be a pack"));
    }
    let mut magic = [0u8; 8];
    read_exact_at(&file, &mut magic, 0)?;
    let mut tail = [0u8; TAIL_BYTES];
    read_exact_at(&file, &mut tail, bytes - TAIL_BYTES as u64)?;
    if magic != PACK_MAGIC || tail[16..] != PACK_END {
        return Err(corrupt("not a pack, or not a finished one"));
    }
    let at = u64::from_le_bytes(tail[..8].try_into().expect("8 bytes"));
    let count = u32::from_le_bytes(tail[8..12].try_into().expect("4 bytes")) as u64;
    let summary_len = u32::from_le_bytes(tail[12..16].try_into().expect("4 bytes")) as u64;
    let table = count * ENTRY_BYTES as u64;
    if summary_len > MAX_SUMMARY_BYTES as u64
        || at < PACK_MAGIC.len() as u64
        || at.checked_add(table + summary_len + TAIL_BYTES as u64) != Some(bytes)
    {
        return Err(corrupt("the pack's tail doesn't match its size"));
    }
    let mut raw = vec![0u8; table as usize];
    read_exact_at(&file, &mut raw, at)?;
    let entries = decode_entries(&raw)?;
    if entries
        .iter()
        .any(|e| e.offset < PACK_MAGIC.len() as u64 || e.offset + u64::from(e.length) > at)
    {
        return Err(corrupt("an entry points outside the pack's frames"));
    }
    let mut summary = vec![0u8; summary_len as usize];
    read_exact_at(&file, &mut summary, at + table)?;
    Ok(PackTail {
        entries,
        summary,
        bytes,
    })
}

/// The id of the frame at `entry` in `pack`.
fn frame_id(pack: &File, entry: &Entry) -> Result<String, PackError> {
    let mut head = [0u8; 2];
    read_exact_at(pack, &mut head, entry.offset)?;
    let n = usize::from(u16::from_le_bytes(head));
    if n == 0 || n > MAX_ID_BYTES || 2 + n > entry.length as usize {
        return Err(corrupt("a frame's id length is out of range"));
    }
    let mut id = vec![0u8; n];
    read_exact_at(pack, &mut id, entry.offset + 2)?;
    String::from_utf8(id).map_err(|_| corrupt("a frame's id isn't UTF-8"))
}

/// The most bytes a frame takes for a document of `len` bytes: the id's
/// length and the id, then zstd's worst case for the body.
fn frame_bound(len: usize) -> usize {
    zstd::zstd_safe::compress_bound(len).saturating_add(2 + MAX_ID_BYTES)
}

/// What [`merge`] left out.
#[derive(Debug, Default, Clone, PartialEq, Eq)]
pub struct MergeCount {
    /// Documents an earlier pack held that a later pack holds again.
    pub superseded: u64,
    /// Documents left out because another id in a later pack has their hash.
    pub collisions: u64,
    /// The hashes of `collisions`: an entry with one of these may hold
    /// another id than the one asked for ([`entry_id`] tells).
    pub collided: Vec<u64>,
}

/// The id of the document `entry` points at, `entry.pack` being its place
/// in `names` (pack files in `dir`): one short read.
pub fn entry_id(dir: &Path, names: &[String], entry: &Entry) -> Result<String, PackError> {
    let name = names
        .get(usize::from(entry.pack))
        .ok_or_else(|| corrupt("an entry's pack isn't in the list"))?;
    frame_id(&File::open(dir.join(name))?, entry)
}

/// The entries of an index over `names` (pack files in `dir`), in that
/// order: a document in more than one pack is taken from the last. Entries
/// come back sorted by hash with `pack` set.
pub fn merge(dir: &Path, names: &[String]) -> Result<(Vec<Entry>, MergeCount), PackError> {
    if names.len() > usize::from(u16::MAX) {
        return Err(corrupt("too many packs for one index"));
    }
    let mut all = Vec::new();
    for (i, name) in names.iter().enumerate() {
        let tail = read_tail(&dir.join(name))?;
        let pack = u16::try_from(i).expect("checked above");
        all.extend(tail.entries.into_iter().map(|e| Entry { pack, ..e }));
    }
    // Stable, so documents with one hash stay in pack order.
    all.sort_by_key(|e| e.hash);
    let mut count = MergeCount::default();
    let mut out: Vec<Entry> = Vec::with_capacity(all.len());
    let id_of = |e: &Entry| -> Result<String, PackError> {
        frame_id(&File::open(dir.join(&names[usize::from(e.pack)]))?, e)
    };
    for e in all {
        match out.last_mut() {
            Some(last) if last.hash == e.hash => {
                if id_of(last)? == id_of(&e)? {
                    count.superseded += 1;
                } else {
                    count.collisions += 1;
                    count.collided.push(e.hash);
                }
                *last = e;
            }
            _ => out.push(e),
        }
    }
    Ok((out, count))
}

/// Writes an index over `packs` with `entries` (sorted by hash, no hash
/// twice, each `pack` in `packs`).
pub fn write_index<W: Write>(mut out: W, packs: &[String], entries: &[Entry]) -> io::Result<()> {
    let invalid = |m: &str| io::Error::new(io::ErrorKind::InvalidInput, m.to_owned());
    let pack_count = u16::try_from(packs.len()).map_err(|_| invalid("too many packs"))?;
    let count = u32::try_from(entries.len()).map_err(|_| invalid("too many documents"))?;
    if entries.windows(2).any(|w| w[0].hash >= w[1].hash) {
        return Err(invalid("entries aren't sorted by hash, or a hash repeats"));
    }
    if entries.iter().any(|e| e.pack >= pack_count) {
        return Err(invalid("an entry's pack isn't in the list"));
    }
    out.write_all(&INDEX_MAGIC)?;
    out.write_all(&u32::from(pack_count).to_le_bytes())?;
    for name in packs {
        let len = u16::try_from(name.len()).map_err(|_| invalid("a pack's name is too long"))?;
        out.write_all(&len.to_le_bytes())?;
        out.write_all(name.as_bytes())?;
    }
    out.write_all(&count.to_le_bytes())?;
    let mut fanout = vec![0u32; FANOUT + 1];
    for e in entries {
        fanout[(e.hash >> 48) as usize + 1] += 1;
    }
    for b in 1..=FANOUT {
        fanout[b] += fanout[b - 1];
    }
    let mut buf = Vec::with_capacity((FANOUT + 1) * 4);
    for n in &fanout {
        buf.extend_from_slice(&n.to_le_bytes());
    }
    out.write_all(&buf)?;
    buf.clear();
    for chunk in entries.chunks(1 << 16) {
        for e in chunk {
            e.encode(&mut buf);
        }
        out.write_all(&buf)?;
        buf.clear();
    }
    Ok(())
}

/// The document in the frame of `length` bytes at `offset` of `pack`,
/// decompressed, if it is `id`'s: one read. `None` if the frame holds another
/// id (two ids, one hash). A document over `max_bytes` is
/// [`PackError::TooLarge`].
pub fn read_frame(
    pack: &Path,
    id: &str,
    offset: u64,
    length: u32,
    max_bytes: usize,
) -> Result<Option<Vec<u8>>, PackError> {
    // The most a frame of a document of `max_bytes` can be: zstd's
    // bound for it, which grows with the size, and the id before it.
    if length as usize > frame_bound(max_bytes) {
        return Err(PackError::TooLarge(max_bytes));
    }
    let pack = File::open(pack)?;
    let mut frame = vec![0u8; length as usize];
    read_exact_at(&pack, &mut frame, offset)?;
    if frame.len() < 2 {
        return Err(corrupt("a frame is too short"));
    }
    let n = usize::from(u16::from_le_bytes([frame[0], frame[1]]));
    let Some(stored) = frame.get(2..2 + n) else {
        return Err(corrupt("a frame's id length is out of range"));
    };
    if stored != id.as_bytes() {
        return Ok(None);
    }
    let mut body = Vec::new();
    zstd::stream::read::Decoder::new(&frame[2 + n..])?
        .take(max_bytes as u64 + 1)
        .read_to_end(&mut body)
        .map_err(|e| corrupt(format!("a frame doesn't decompress: {e}")))?;
    if body.len() > max_bytes {
        return Err(PackError::TooLarge(max_bytes));
    }
    Ok(Some(body))
}

/// Whether the frame of `length` bytes at `offset` of `pack` is `id`'s: a
/// read of the id it starts with, and not of the document.
pub fn frame_is(pack: &Path, id: &str, offset: u64, length: u32) -> Result<bool, PackError> {
    let mut head = vec![0u8; 2 + id.len()];
    // Too short to hold the id, and maybe the pack's last.
    if (length as usize) < head.len() {
        return Ok(false);
    }
    read_exact_at(&File::open(pack)?, &mut head, offset)?;
    let n = usize::from(u16::from_le_bytes([head[0], head[1]]));
    Ok(n == id.len() && head[2..] == *id.as_bytes())
}

/// The directory of the packs that the index at `index` lists: `<out>/packs` for
/// `<out>/index/<label>.idx`. `None` if the path isn't of that form, so that a
/// reader given another path doesn't look for packs beside an unrelated
/// directory.
pub fn packs_dir_of(index: &Path) -> Option<PathBuf> {
    let dir = index.parent()?;
    if index.extension()? != "idx" || dir.file_name()? != "index" {
        return None;
    }
    Some(dir.parent()?.join("packs"))
}

/// An index, open for lookups. It holds the pack list and the fanout (about
/// 256 KiB) in memory and reads the entries from the file.
#[derive(Debug)]
pub struct PackIndex {
    file: File,
    dir: PathBuf,
    packs: Vec<String>,
    fanout: Vec<u32>,
    /// Offset of the first entry.
    entries_at: u64,
}

impl PackIndex {
    /// Opens the index at `index`, whose packs are in `dir`.
    pub fn open(index: &Path, dir: &Path) -> Result<Self, PackError> {
        let file = File::open(index)?;
        let size = file.metadata()?.len();
        let mut at = 0u64;
        let mut take = |n: usize| -> Result<Vec<u8>, PackError> {
            if at + n as u64 > size {
                return Err(corrupt("the index ends early"));
            }
            let mut b = vec![0u8; n];
            read_exact_at(&file, &mut b, at)?;
            at += n as u64;
            Ok(b)
        };
        if take(8)? != INDEX_MAGIC {
            return Err(corrupt("not a pack index"));
        }
        let pack_count = u32::from_le_bytes(take(4)?.try_into().expect("4 bytes"));
        if pack_count > u32::from(u16::MAX) {
            return Err(corrupt("the index lists too many packs"));
        }
        let mut packs = Vec::with_capacity(pack_count as usize);
        for _ in 0..pack_count {
            let n = usize::from(u16::from_le_bytes(take(2)?.try_into().expect("2 bytes")));
            let name =
                String::from_utf8(take(n)?).map_err(|_| corrupt("a pack's name isn't UTF-8"))?;
            // A name, never a path out of `dir`.
            if !crate::is_safe_segment(&name) {
                return Err(corrupt("a pack's name isn't a plain file name"));
            }
            packs.push(name);
        }
        let count = u32::from_le_bytes(take(4)?.try_into().expect("4 bytes"));
        let raw = take((FANOUT + 1) * 4)?;
        let fanout: Vec<u32> = raw
            .as_chunks::<4>()
            .0
            .iter()
            .map(|c| u32::from_le_bytes(*c))
            .collect();
        if fanout[0] != 0 || fanout[FANOUT] != count || fanout.windows(2).any(|w| w[0] > w[1]) {
            return Err(corrupt("the index's fanout doesn't add up"));
        }
        if at + u64::from(count) * ENTRY_BYTES as u64 != size {
            return Err(corrupt("the index's size doesn't match its entry count"));
        }
        Ok(Self {
            file,
            dir: dir.to_owned(),
            packs,
            fanout,
            entries_at: at,
        })
    }

    /// Documents in the index.
    pub fn len(&self) -> usize {
        self.fanout[FANOUT] as usize
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    /// The packs' file names.
    pub fn packs(&self) -> &[String] {
        &self.packs
    }

    /// The entry with `id`'s hash, if the index has one: one read of one
    /// bucket. The entry's document may still belong to another id with the
    /// same hash; [`PackIndex::read`] tells.
    pub fn find(&self, id: &str) -> Result<Option<Entry>, PackError> {
        let hash = key_hash(id);
        let bucket = (hash >> 48) as usize;
        let (from, to) = (self.fanout[bucket], self.fanout[bucket + 1]);
        if from == to {
            return Ok(None);
        }
        let mut raw = vec![0u8; (to - from) as usize * ENTRY_BYTES];
        read_exact_at(
            &self.file,
            &mut raw,
            self.entries_at + u64::from(from) * ENTRY_BYTES as u64,
        )?;
        let entries = decode_entries(&raw)?;
        let Ok(i) = entries.binary_search_by_key(&hash, |e| e.hash) else {
            return Ok(None);
        };
        if usize::from(entries[i].pack) >= self.packs.len() {
            return Err(corrupt("an entry's pack isn't in the index's list"));
        }
        Ok(Some(entries[i]))
    }

    /// The document at `entry`, decompressed, if it is `id`'s: one read of
    /// one pack. `None` if the frame holds another id (two ids, one hash).
    /// A document over `max_bytes` is [`PackError::TooLarge`].
    pub fn read(
        &self,
        id: &str,
        entry: &Entry,
        max_bytes: usize,
    ) -> Result<Option<Vec<u8>>, PackError> {
        let name = self
            .packs
            .get(usize::from(entry.pack))
            .ok_or_else(|| corrupt("an entry's pack isn't in the index's list"))?;
        read_frame(
            &self.dir.join(name),
            id,
            entry.offset,
            entry.length,
            max_bytes,
        )
    }

    /// [`PackIndex::find`] then [`PackIndex::read`]: the document's kind and
    /// bytes.
    pub fn get(&self, id: &str, max_bytes: usize) -> Result<Option<(u8, Vec<u8>)>, PackError> {
        let Some(entry) = self.find(id)? else {
            return Ok(None);
        };
        Ok(self
            .read(id, &entry, max_bytes)?
            .map(|body| (entry.kind, body)))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn pack(dir: &Path, name: &str, docs: &[(&str, u8, &[u8])]) {
        let mut w = PackWriter::new(Vec::new()).unwrap();
        for (id, kind, body) in docs {
            assert!(w.add(id, *kind, body, 3).unwrap());
        }
        std::fs::write(dir.join(name), w.finish(br#"{"n":1}"#).unwrap()).unwrap();
    }

    fn index(dir: &Path, names: &[&str]) -> (PackIndex, MergeCount) {
        let names: Vec<String> = names.iter().map(|n| (*n).to_owned()).collect();
        let (entries, count) = merge(dir, &names).unwrap();
        let mut out = Vec::new();
        write_index(&mut out, &names, &entries).unwrap();
        let path = dir.join("i.idx");
        std::fs::write(&path, out).unwrap();
        (PackIndex::open(&path, dir).unwrap(), count)
    }

    #[test]
    fn the_hash_is_the_first_eight_bytes_of_the_sha256() {
        // SHA-256("abc") starts ba7816bf 8f01cfea.
        assert_eq!(key_hash("abc"), 0xba78_16bf_8f01_cfea);
    }

    #[test]
    fn documents_round_trip_through_a_pack_and_an_index() {
        let dir = tempfile::tempdir().unwrap();
        let big = vec![b'x'; 200_000];
        pack(
            dir.path(),
            "a.pack",
            &[
                ("one", 1, b"<alto>1</alto>"),
                ("two", 2, b""),
                ("big", 1, &big),
            ],
        );
        let tail = read_tail(&dir.path().join("a.pack")).unwrap();
        assert_eq!(tail.entries.len(), 3);
        assert_eq!(tail.summary, br#"{"n":1}"#);
        let (idx, count) = index(dir.path(), &["a.pack"]);
        assert_eq!((idx.len(), count), (3, MergeCount::default()));
        assert_eq!(
            idx.get("one", 1 << 20).unwrap(),
            Some((1, b"<alto>1</alto>".to_vec()))
        );
        assert_eq!(idx.get("two", 1 << 20).unwrap(), Some((2, Vec::new())));
        assert_eq!(idx.get("big", 1 << 20).unwrap().unwrap().1, big);
        assert_eq!(idx.get("three", 1 << 20).unwrap(), None);
        assert!(matches!(
            idx.get("big", 1000),
            Err(PackError::TooLarge(1000))
        ));
    }

    #[test]
    fn a_frame_is_checked_by_the_id_it_starts_with() {
        let dir = tempfile::tempdir().unwrap();
        pack(dir.path(), "a.pack", &[("one", 1, b"1"), ("two", 1, b"2")]);
        let path = dir.path().join("a.pack");
        let entries = read_tail(&path).unwrap().entries;
        let find = |id| *entries.iter().find(|e| e.hash == key_hash(id)).unwrap();
        let (one, two) = (find("one"), find("two"));
        let is = |id, e: Entry| frame_is(&path, id, e.offset, e.length).unwrap();
        assert!(is("one", one) && is("two", two));
        assert!(!is("two", one) && !is("on", one) && !is("ones", one));
        // An id longer than the frame, at the end of the pack too.
        assert!(!is(&"x".repeat(5000), two));
        let read = |id, e: Entry| read_frame(&path, id, e.offset, e.length, 100).unwrap();
        assert_eq!(read("one", one), Some(b"1".to_vec()));
        assert_eq!(read("two", one), None);
    }

    #[test]
    fn a_document_in_two_packs_is_read_from_the_later_one() {
        let dir = tempfile::tempdir().unwrap();
        pack(
            dir.path(),
            "a_ver01.pack",
            &[("p", 1, b"old"), ("q", 1, b"q")],
        );
        pack(dir.path(), "a_ver02.pack", &[("p", 1, b"new")]);
        let (idx, count) = index(dir.path(), &["a_ver01.pack", "a_ver02.pack"]);
        assert_eq!((idx.len(), count.superseded, count.collisions), (2, 1, 0));
        assert_eq!(idx.get("p", 100).unwrap(), Some((1, b"new".to_vec())));
        assert_eq!(idx.get("q", 100).unwrap(), Some((1, b"q".to_vec())));
    }

    #[test]
    fn an_entry_whose_frame_holds_another_id_reads_as_absent() {
        let dir = tempfile::tempdir().unwrap();
        pack(dir.path(), "a.pack", &[("p", 1, b"body")]);
        let (idx, _) = index(dir.path(), &["a.pack"]);
        // As if "other" had p's hash.
        let entry = idx.find("p").unwrap().unwrap();
        assert_eq!(idx.read("other", &entry, 100).unwrap(), None);
    }

    #[test]
    fn a_document_that_doesnt_compress_reads_at_its_own_size() {
        // Bytes zstd can't shrink: the frame is larger than the document.
        let mut x = 0x9e37_79b9_7f4a_7c15u64;
        let body: Vec<u8> = (0..300_000)
            .map(|_| {
                x ^= x << 13;
                x ^= x >> 7;
                x ^= x << 17;
                (x >> 32) as u8
            })
            .collect();
        let id = "p".repeat(MAX_ID_BYTES);
        let dir = tempfile::tempdir().unwrap();
        pack(dir.path(), "a.pack", &[(&id, 1, &body)]);
        let (idx, _) = index(dir.path(), &["a.pack"]);
        let entry = idx.find(&id).unwrap().unwrap();
        assert!(entry.length as usize > body.len() + 2 + MAX_ID_BYTES);
        assert_eq!(
            idx.read(&id, &entry, body.len()).unwrap(),
            Some(body.clone())
        );
        assert!(matches!(
            idx.read(&id, &entry, body.len() - 1),
            Err(PackError::TooLarge(_))
        ));
        assert_eq!(
            entry_id(dir.path(), &["a.pack".to_owned()], &entry).unwrap(),
            id
        );
    }

    #[test]
    fn a_pack_takes_a_hash_once() {
        let mut w = PackWriter::new(Vec::new()).unwrap();
        assert!(w.add("p", 1, b"first", 3).unwrap());
        assert!(w.has("p") && !w.has("q"));
        assert!(!w.add("p", 1, b"second", 3).unwrap());
        assert_eq!(w.len(), 1);
        assert!(w.add("", 1, b"x", 3).is_err());
    }

    #[test]
    fn broken_files_are_refused() {
        let dir = tempfile::tempdir().unwrap();
        pack(dir.path(), "a.pack", &[("p", 1, b"body")]);
        let whole = std::fs::read(dir.path().join("a.pack")).unwrap();
        // Cut short: no tail.
        std::fs::write(dir.path().join("cut.pack"), &whole[..whole.len() - 3]).unwrap();
        assert!(matches!(
            read_tail(&dir.path().join("cut.pack")),
            Err(PackError::Corrupt(_))
        ));
        std::fs::write(dir.path().join("tiny.pack"), b"USNM").unwrap();
        assert!(read_tail(&dir.path().join("tiny.pack")).is_err());
        // An index cut short, and one that names a path.
        let names = vec!["a.pack".to_owned()];
        let (entries, _) = merge(dir.path(), &names).unwrap();
        let mut out = Vec::new();
        write_index(&mut out, &names, &entries).unwrap();
        let path = dir.path().join("cut.idx");
        std::fs::write(&path, &out[..out.len() - 1]).unwrap();
        assert!(PackIndex::open(&path, dir.path()).is_err());
        let mut out = Vec::new();
        write_index(&mut out, &["../a.pack".to_owned()], &entries).unwrap();
        std::fs::write(&path, &out).unwrap();
        assert!(PackIndex::open(&path, dir.path()).is_err());
        // Entries out of order.
        let two = [
            Entry {
                hash: 2,
                offset: 8,
                length: 4,
                pack: 0,
                kind: 1,
            },
            Entry {
                hash: 1,
                offset: 8,
                length: 4,
                pack: 0,
                kind: 1,
            },
        ];
        assert!(write_index(Vec::new(), &names, &two).is_err());
    }

    #[test]
    fn an_empty_index_finds_nothing() {
        let dir = tempfile::tempdir().unwrap();
        let (idx, _) = index(dir.path(), &[]);
        assert!(idx.is_empty());
        assert_eq!(idx.get("p", 100).unwrap(), None);
    }

    #[test]
    fn the_packs_are_beside_an_index_directory_only() {
        assert_eq!(
            packs_dir_of(Path::new("/out/index/2026-12.idx")),
            Some(PathBuf::from("/out/packs"))
        );
        assert_eq!(
            packs_dir_of(Path::new("index/t1.idx")),
            Some(PathBuf::from("packs"))
        );
        for other in [
            "t1.idx",
            "/out/t1.idx",
            "/out/other/t1.idx",
            "/out/index/t1.json",
            "/out/index/t1",
            "/out/index",
        ] {
            assert_eq!(packs_dir_of(Path::new(other)), None, "{other}");
        }
    }
}
