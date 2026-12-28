//! LoC's ALTO for a page, read from the packs `usnm-ocr-worker
//! loc-alto-pack` writes (#1907, `docs/ocr/loc-alto-packs.md`).
//!
//! The packs are files on a local or mounted filesystem: a page is one
//! positional read of the index and one of a pack, which the object store's
//! interface (whole blobs and streams) doesn't give. Both reads block, so
//! they run on the blocking pool.
//!
//! LoC's ALTO is the fallback for pages we hold no text of our own for. It
//! is served as LoC's and labelled so; nothing here compares it with ours.
//!
//! Which index is served is fixed by the release: the label named after the
//! served index version ([`open_for`]), held with that version's snapshot
//! ([`Pinned`]). A release with no label of its own serves no LoC ALTO.

use std::collections::HashSet;
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, OnceLock};
use std::time::{Duration, Instant};

use serde::Deserialize;

use tokio::sync::Semaphore;
use usnm_store::pack::{Entry, PackError, PackIndex, KIND_LOC_ALTO};

use crate::error::ApiError;

/// Opens the index at `index` (`<out>/index/<label>.idx`), whose packs are
/// in `<out>/packs`.
pub fn open(index: &Path) -> Result<PackIndex, String> {
    let packs = usnm_store::pack::packs_dir_of(index).ok_or_else(|| {
        format!(
            "`{}` isn't `<out>/index/<label>.idx`: the packs are looked for in `<out>/packs`",
            index.display()
        )
    })?;
    PackIndex::open(index, &packs).map_err(|e| format!("LoC ALTO index {}: {e}", index.display()))
}

/// What [`open_for`] reads of a label's manifest, `<out>/index/<label>.json`.
#[derive(Deserialize)]
struct Label {
    label: String,
    complete: bool,
    index_bytes: u64,
}

/// Opens the index a release is served with: the label named after
/// `release` under `dir` (the pack builder's `--out`), which is
/// `<dir>/index/<release>.idx` with the manifest `<dir>/index/<release>.json`.
///
/// `Ok(None)` when the label has no manifest: the builder writes it last, so
/// a label without one isn't finished, or was never written. An error when
/// the label is there but isn't the whole, finished index of that name: its
/// manifest names another label, it was written with `--allow-partial`, or
/// the index isn't the size the manifest gives.
pub fn open_for(dir: &Path, release: &str) -> Result<Option<PackIndex>, String> {
    // A version is a name, never a path out of `dir`.
    if !usnm_store::is_safe_segment(release) {
        return Err(format!("`{release}` can't name a label"));
    }
    let manifest = dir.join("index").join(format!("{release}.json"));
    let bytes = match std::fs::read(&manifest) {
        Ok(bytes) => bytes,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(e) => return Err(format!("{}: {e}", manifest.display())),
    };
    let label: Label =
        serde_json::from_slice(&bytes).map_err(|e| format!("{}: {e}", manifest.display()))?;
    if label.label != release {
        return Err(format!(
            "{}: the manifest is of the label `{}`",
            manifest.display(),
            label.label
        ));
    }
    if !label.complete {
        return Err(format!(
            "{}: the label doesn't cover every archive (`complete` is false)",
            manifest.display()
        ));
    }
    let index = manifest.with_extension("idx");
    let size = std::fs::metadata(&index)
        .map_err(|e| format!("{}: {e}", index.display()))?
        .len();
    if size != label.index_bytes {
        return Err(format!(
            "{}: {size} bytes, and its manifest says {}",
            index.display(),
            label.index_bytes
        ));
    }
    open(&index).map(Some)
}

/// The index of LoC's ALTO that one snapshot serves with: set once, for the
/// snapshot's version, and never replaced, so a request that captured the
/// snapshot reads the index that goes with the version in its `ETag` and
/// cache keys.
#[derive(Debug, Default)]
pub struct Pinned {
    index: OnceLock<Arc<PackIndex>>,
    /// The label was looked for and wasn't there: said once in the log.
    missed: AtomicBool,
    /// The label was there and was refused: not tried again.
    refused: AtomicBool,
}

impl Pinned {
    /// The index, if the version has one on this replica.
    pub fn get(&self) -> Option<Arc<PackIndex>> {
        self.index.get().cloned()
    }

    /// Serve with `index`, unless an index is set already.
    pub fn set(&self, index: Arc<PackIndex>) {
        // A second index for the same snapshot is dropped: the first stands.
        let _ = self.index.set(index);
    }

    /// Whether [`pin`] has anything left to try.
    fn settled(&self) -> bool {
        self.index.get().is_some() || self.refused.load(Ordering::Relaxed)
    }
}

/// Gives `pinned` the index of the label named after `release` under `dir`,
/// if it has none yet. Without `dir` (`USNM_LOC_ALTO_DIR` unset), and for a
/// release with no label, there is none: `source=loc` answers 422. A label
/// that is refused is an error in the log and isn't tried again for this
/// snapshot; one that isn't there yet is looked for again at each call, so
/// a label written after the release went live is picked up by the next
/// refresh. Reads files: call it off the async workers.
pub fn pin(dir: Option<&Path>, release: &str, pinned: &Pinned) {
    let Some(dir) = dir else { return };
    if pinned.settled() {
        return;
    }
    match open_for(dir, release) {
        Ok(Some(index)) => {
            tracing::info!(
                release,
                pages = index.len(),
                packs = index.packs().len(),
                "LoC ALTO packs: serving the release's label"
            );
            pinned.set(Arc::new(index));
        }
        Ok(None) => {
            if !pinned.missed.swap(true, Ordering::Relaxed) {
                tracing::warn!(
                    release,
                    dir = %dir.display(),
                    "LoC ALTO packs: no label is named after the release; serving it without \
                     LoC's ALTO until there is one"
                );
            }
        }
        Err(error) => {
            pinned.refused.store(true, Ordering::Relaxed);
            tracing::error!(
                release,
                error,
                "LoC ALTO packs: the release's label is refused; serving it without LoC's ALTO"
            );
        }
    }
}

fn problem(e: PackError) -> ApiError {
    match e {
        PackError::TooLarge(max) => {
            ApiError::PageTooLarge(format!("this page's ALTO is over {max} bytes"))
        }
        e => ApiError::Backend(format!("LoC ALTO packs: {e}")),
    }
}

/// The longest a page of hits waits for [`held`]. The index is a file that
/// can be on a mounted filesystem, and a search never waits long for a link.
const HELD_TIMEOUT: Duration = Duration::from_secs(1);

/// How many of [`held`]'s lookups run at once. A read that has started can't
/// be stopped, so one that outlives [`HELD_TIMEOUT`] keeps its permit until
/// it ends, and [`with_words`] starts no other: on a filesystem that hangs,
/// at most this many threads of the blocking pool wait for it, however many
/// searches ask.
const HELD_AT_ONCE: usize = 8;
static HELD_PERMITS: Semaphore = Semaphore::const_new(HELD_AT_ONCE);

/// The pages of `doc_ids` whose entry says LoC's ALTO has words. `None` once
/// `deadline` has passed: nobody waits for the answer any more, so the pages
/// that are left aren't looked up.
fn with_words(
    doc_ids: Vec<String>,
    deadline: Instant,
    mut kind_of: impl FnMut(&str) -> Result<Option<u8>, PackError>,
) -> Result<Option<HashSet<String>>, PackError> {
    let mut found = HashSet::new();
    for id in doc_ids {
        if Instant::now() >= deadline {
            return Ok(None);
        }
        if kind_of(&id)? == Some(KIND_LOC_ALTO) {
            found.insert(id);
        }
    }
    Ok(Some(found))
}

/// Which of `doc_ids` (bare LoC ids) the index has ALTO with words for: one
/// small read each, all in one turn on the blocking pool. A page the packs
/// say has no words is left out, since its layout has nothing to show. An
/// entry is found by the id's hash, and only reading its document tells
/// whether it is that page's, so an answer can, very rarely, name a page the
/// packs don't hold. An index that can't be read, or not in time, is a
/// warning in the log and no pages.
/// `left` is what remains of the caller's time: at most half of it is used,
/// so a slow lookup never costs the caller its finished search.
pub(crate) async fn held(
    index: &Arc<PackIndex>,
    doc_ids: Vec<String>,
    left: Duration,
) -> HashSet<String> {
    let wait = HELD_TIMEOUT.min(left / 2);
    if doc_ids.is_empty() {
        return HashSet::new();
    }
    let index = index.clone();
    let deadline = Instant::now() + wait;
    let found = async {
        // Never closed, so always a permit in the end.
        let permit = HELD_PERMITS.acquire().await.ok();
        tokio::task::spawn_blocking(move || {
            // Dropped when the reads end, not when the caller gives up.
            let _permit = permit;
            with_words(doc_ids, deadline, |id| Ok(index.find(id)?.map(|e| e.kind)))
        })
        .await
    };
    let error = match tokio::time::timeout(wait, found).await {
        Ok(Ok(Ok(Some(found)))) => return found,
        Ok(Ok(Err(e))) => e.to_string(),
        Ok(Err(e)) => e.to_string(),
        Ok(Ok(Ok(None))) | Err(_) => format!("no answer in {wait:?}"),
    };
    tracing::warn!(
        error,
        "LoC ALTO packs: hits are served without links to LoC's layouts"
    );
    HashSet::new()
}

/// One page's place in the packs.
pub(crate) struct LocPage {
    index: Arc<PackIndex>,
    /// The bare LoC id.
    doc_id: String,
    entry: Entry,
}

impl LocPage {
    /// The page `doc_id`'s entry, if the index has one.
    pub(crate) async fn find(
        index: &Arc<PackIndex>,
        doc_id: &str,
    ) -> Result<Option<Self>, ApiError> {
        let (index, doc_id) = (index.clone(), doc_id.to_owned());
        tokio::task::spawn_blocking(move || {
            let entry = index.find(&doc_id).map_err(problem)?;
            Ok(entry.map(|entry| Self {
                index,
                doc_id,
                entry,
            }))
        })
        .await
        .map_err(|e| ApiError::Backend(e.to_string()))?
    }

    /// What names these bytes for a cache: the pack (without `.pack`) and
    /// the offset in it. Packs are written once, so the two never name
    /// other bytes.
    pub(crate) fn place(&self) -> String {
        let name = self
            .index
            .packs()
            .get(usize::from(self.entry.pack))
            .map_or("", String::as_str);
        format!(
            "{}.{}",
            name.strip_suffix(".pack").unwrap_or(name),
            self.entry.offset
        )
    }

    /// The pack's file name.
    pub(crate) fn pack(&self) -> Option<String> {
        self.index
            .packs()
            .get(usize::from(self.entry.pack))
            .cloned()
    }

    /// The page's ALTO, at most `max` bytes: `None` if the entry is another
    /// page's with the same hash, which is to say the packs don't hold this
    /// one.
    pub(crate) async fn read(self, max: usize) -> Result<Option<Vec<u8>>, ApiError> {
        tokio::task::spawn_blocking(move || {
            self.index
                .read(&self.doc_id, &self.entry, max)
                .map_err(problem)
        })
        .await
        .map_err(|e| ApiError::Backend(e.to_string()))?
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_packs_are_keyed_as_the_release_keys_our_pages() {
        // One hash of a doc id across the release's files and the packs.
        for id in ["sn99000001_1896-05-04_ed-1_seq-1", "", "2012218613"] {
            assert_eq!(
                usnm_store::pack::key_hash(id),
                usnm_state::ocr_local::doc_hash(id)
            );
        }
    }

    /// A pack of one page under `dir`, and the label `label` over it with
    /// the manifest `manifest` makes of the index's size.
    fn label(dir: &Path, label: &str, manifest: impl Fn(u64) -> serde_json::Value) {
        use usnm_store::pack::{self, PackWriter, KIND_LOC_ALTO};
        let (packs, index) = (dir.join("packs"), dir.join("index"));
        std::fs::create_dir_all(&packs).unwrap();
        std::fs::create_dir_all(&index).unwrap();
        let names = vec!["batch_fixture_ver01.pack".to_owned()];
        let mut w = PackWriter::new(std::fs::File::create(packs.join(&names[0])).unwrap()).unwrap();
        assert!(w
            .add("sn1_1900-01-01_ed-1_seq-1", KIND_LOC_ALTO, b"<alto/>", 3)
            .unwrap());
        w.finish(b"{}").unwrap();
        let (entries, _) = pack::merge(&packs, &names).unwrap();
        let idx = index.join(format!("{label}.idx"));
        pack::write_index(std::fs::File::create(&idx).unwrap(), &names, &entries).unwrap();
        let size = std::fs::metadata(&idx).unwrap().len();
        std::fs::write(idx.with_extension("json"), manifest(size).to_string()).unwrap();
    }

    fn whole(label: &str) -> impl Fn(u64) -> serde_json::Value + '_ {
        move |size| serde_json::json!({"label": label, "complete": true, "index_bytes": size})
    }

    #[test]
    fn a_release_is_served_with_the_label_of_its_name_and_no_other() {
        let dir = tempfile::tempdir().unwrap();
        label(dir.path(), "2026-12-01-01", whole("2026-12-01-01"));
        let index = open_for(dir.path(), "2026-12-01-01").unwrap().unwrap();
        assert_eq!(index.len(), 1);
        // Another release has no label here, whatever else is on disk.
        assert!(open_for(dir.path(), "2026-12-02-01").unwrap().is_none());
        // A version is a file name and nothing more.
        for release in ["", "..", "../index/2026-12-01-01", "a/b"] {
            assert!(open_for(dir.path(), release).is_err(), "{release:?}");
        }
    }

    #[test]
    fn a_lookup_out_of_time_starts_no_further_read() {
        let ids = || vec!["a".to_owned(), "b".to_owned(), "c".to_owned()];
        // The first read outlives the caller's wait: the others never start.
        let deadline = Instant::now() + Duration::from_millis(200);
        let mut reads = 0;
        let found = with_words(ids(), deadline, |_| {
            reads += 1;
            while Instant::now() < deadline {
                std::thread::sleep(Duration::from_millis(5));
            }
            Ok(Some(KIND_LOC_ALTO))
        });
        assert!(found.unwrap().is_none());
        assert!(reads <= 1, "{reads}");
        // In time, every page is looked up.
        let deadline = Instant::now() + Duration::from_secs(600);
        let found = with_words(ids(), deadline, |id| {
            Ok((id != "b").then_some(KIND_LOC_ALTO))
        });
        assert_eq!(
            found.unwrap(),
            Some(HashSet::from(["a".to_owned(), "c".to_owned()]))
        );
    }

    #[tokio::test]
    async fn held_names_the_pages_the_index_has_and_none_when_it_cant_be_read() {
        const LEFT: Duration = Duration::from_secs(60);
        let dir = tempfile::tempdir().unwrap();
        label(dir.path(), "v1", whole("v1"));
        let index = Arc::new(open_for(dir.path(), "v1").unwrap().unwrap());
        let ids = || {
            vec![
                "sn1_1900-01-01_ed-1_seq-1".to_owned(),
                "sn1_1900-01-01_ed-1_seq-2".to_owned(),
            ]
        };
        assert_eq!(
            held(&index, ids(), LEFT).await,
            HashSet::from(["sn1_1900-01-01_ed-1_seq-1".to_owned()])
        );
        assert!(held(&index, Vec::new(), LEFT).await.is_empty());
        // Every permit is held by a read that hangs: no pages, after the
        // timeout, and no further read is started.
        let hung = HELD_PERMITS.acquire_many(HELD_AT_ONCE as u32).await;
        assert!(held(&index, ids(), LEFT).await.is_empty());
        // With little time left, it gives up well before that time is over.
        let left = Duration::from_millis(400);
        let found = tokio::time::timeout(left, held(&index, ids(), left)).await;
        assert!(found.expect("in time").is_empty());
        drop(hung);
        assert_eq!(held(&index, ids(), LEFT).await.len(), 1);
        // The file is cut short under the open index: no pages, and no error.
        std::fs::OpenOptions::new()
            .write(true)
            .open(dir.path().join("index/v1.idx"))
            .unwrap()
            .set_len(0)
            .unwrap();
        assert!(held(&index, ids(), LEFT).await.is_empty());
    }

    #[test]
    fn a_label_that_isnt_the_whole_finished_index_of_its_name_is_refused() {
        let dir = tempfile::tempdir().unwrap();
        // A copy of another label under this name.
        label(dir.path(), "v1", whole("v0"));
        let e = open_for(dir.path(), "v1").unwrap_err();
        assert!(e.contains("is of the label `v0`"), "{e}");
        // Written with `--allow-partial`.
        label(
            dir.path(),
            "v2",
            |size| serde_json::json!({"label": "v2", "complete": false, "index_bytes": size}),
        );
        let e = open_for(dir.path(), "v2").unwrap_err();
        assert!(e.contains("`complete` is false"), "{e}");
        // An index that isn't the one the manifest was written for.
        label(
            dir.path(),
            "v3",
            |size| serde_json::json!({"label": "v3", "complete": true, "index_bytes": size + 1}),
        );
        let e = open_for(dir.path(), "v3").unwrap_err();
        assert!(e.contains("its manifest says"), "{e}");
        // A manifest without its index, and one that isn't a manifest.
        std::fs::remove_file(dir.path().join("index/v3.idx")).unwrap();
        assert!(open_for(dir.path(), "v3").is_err());
        std::fs::write(dir.path().join("index/v4.json"), "{}").unwrap();
        assert!(open_for(dir.path(), "v4").is_err());
    }

    #[test]
    fn a_snapshot_keeps_its_first_index_and_a_refused_label_isnt_tried_again() {
        let dir = tempfile::tempdir().unwrap();
        // No label yet: looked for again at the next call.
        let pinned = Pinned::default();
        pin(Some(dir.path()), "v1", &pinned);
        assert!(pinned.get().is_none());
        label(dir.path(), "v1", whole("v1"));
        pin(Some(dir.path()), "v1", &pinned);
        let first = pinned.get().unwrap();
        // Set once: a later index doesn't replace it.
        pinned.set(Arc::new(open_for(dir.path(), "v1").unwrap().unwrap()));
        assert!(Arc::ptr_eq(&first, &pinned.get().unwrap()));

        // Refused, then put right on disk: this snapshot stays without it.
        let refused = Pinned::default();
        label(dir.path(), "v2", whole("v1"));
        pin(Some(dir.path()), "v2", &refused);
        label(dir.path(), "v2", whole("v2"));
        pin(Some(dir.path()), "v2", &refused);
        assert!(refused.get().is_none());

        // Without a directory there is nothing to serve.
        let none = Pinned::default();
        pin(None, "v1", &none);
        assert!(none.get().is_none());
    }

    #[test]
    fn an_index_outside_an_index_directory_is_refused() {
        for path in [
            "x.idx",
            "out/x.idx",
            "out/other/x.idx",
            "out/index/x.json",
            "out/index",
        ] {
            let e = open(Path::new(path)).unwrap_err();
            assert!(e.contains("<out>/index/<label>.idx"), "{path}: {e}");
        }
    }

    #[test]
    fn an_index_in_an_index_directory_is_looked_for() {
        // The path has the form, so the failure is the missing file.
        let e = open(Path::new("no-such-out/index/x.idx")).unwrap_err();
        assert!(e.starts_with("LoC ALTO index "), "{e}");
    }
}
