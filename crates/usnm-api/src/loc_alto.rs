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

use std::path::Path;
use std::sync::Arc;

use usnm_store::pack::{Entry, PackError, PackIndex};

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

fn problem(e: PackError) -> ApiError {
    match e {
        PackError::TooLarge(max) => {
            ApiError::PageTooLarge(format!("this page's ALTO is over {max} bytes"))
        }
        e => ApiError::Backend(format!("LoC ALTO packs: {e}")),
    }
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
