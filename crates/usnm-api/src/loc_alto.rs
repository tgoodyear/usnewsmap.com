//! LoC's ALTO for a page, read from the packs `usnm-ocr-worker
//! loc-alto-pack` writes (#1907, `docs/ocr/loc-alto-packs.md`).
//!
//! A table in PostgreSQL says which pack holds a page and where
//! ([`usnm_store::page_text`]). The packs are files on a local or mounted
//! filesystem: a page is one positional read of a pack, which the object
//! store's interface (whole blobs and streams) doesn't give. The read
//! blocks, so it runs on the blocking pool.
//!
//! LoC's ALTO is the fallback for pages we hold no text of our own for. It
//! is served as LoC's and labelled so; nothing here compares it with ours.
//!
//! One table serves every release, so a page LoC delivers again changes for
//! all of them once its new pack is loaded. While the table can't be asked, a
//! request that needs LoC's text is a 503 and hits go out without links to
//! LoC's layouts; nothing else waits for it.

use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

use usnm_store::pack::{self, key_hash, PackError, KIND_LOC_ALTO};
use usnm_store::page_text::{PageTable, Place};

use crate::error::ApiError;

/// The packs and the table of the pages in them.
#[derive(Debug)]
pub struct LocAlto {
    /// The directory of the packs.
    packs: PathBuf,
    table: Arc<dyn PageTable>,
}

/// The longest a page of hits waits for [`held`]: a search never waits long
/// for a link.
const HELD_TIMEOUT: Duration = Duration::from_secs(1);
/// The longest one page's request waits for the table.
const FIND_TIMEOUT: Duration = Duration::from_secs(3);

impl LocAlto {
    /// `packs` is the packs' directory (`packs` in the pack builder's
    /// `--out`).
    pub fn new(packs: PathBuf, table: Arc<dyn PageTable>) -> Self {
        Self { packs, table }
    }

    /// Asks the table for one page and says in the log whether it answered,
    /// so that a wrong setting shows at the start and not at the first
    /// reader's request.
    pub async fn probe(&self) {
        match self.table.places(&[0], Duration::from_secs(10)).await {
            Ok(_) => tracing::info!(packs = %self.packs.display(), "LoC ALTO packs enabled"),
            Err(error) => tracing::error!(
                error = format!("{error:#}"),
                "LoC ALTO packs: the page table doesn't answer; LoC's text is a 503 until it does"
            ),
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

/// Which of `doc_ids` (bare LoC ids) the packs have ALTO with words for, in
/// one lookup. A page the table says has no words is left out, since its
/// layout has nothing to show. A row is found by the id's hash, and only
/// reading its document tells whether it is that page's, so an answer can,
/// very rarely, name a page the packs don't hold. `None`, with a warning in
/// the log, when the table doesn't answer in time.
/// `left` is what remains of the caller's time: at most half of it is used,
/// so a slow lookup never costs the caller its finished search.
pub(crate) async fn held(
    loc: &LocAlto,
    doc_ids: Vec<String>,
    left: Duration,
) -> Option<HashSet<String>> {
    if doc_ids.is_empty() {
        return Some(HashSet::new());
    }
    let hashes: Vec<u64> = doc_ids.iter().map(|id| key_hash(id)).collect();
    match loc.table.places(&hashes, HELD_TIMEOUT.min(left / 2)).await {
        Ok(places) => {
            // The first row of a page is the one that is served.
            let mut kinds = HashMap::new();
            for place in places {
                kinds.entry(place.hash).or_insert(place.kind);
            }
            Some(
                doc_ids
                    .into_iter()
                    .filter(|id| kinds.get(&key_hash(id)) == Some(&KIND_LOC_ALTO))
                    .collect(),
            )
        }
        Err(error) => {
            tracing::warn!(
                error = format!("{error:#}"),
                "LoC ALTO packs: hits are served without links to LoC's layouts"
            );
            None
        }
    }
}

/// One page's place in the packs.
pub(crate) struct LocPage {
    /// The pack's path.
    path: PathBuf,
    /// The bare LoC id.
    doc_id: String,
    place: Place,
}

impl LocPage {
    /// The page `doc_id`'s place, if the table has one. A 503 when the
    /// table doesn't answer.
    pub(crate) async fn find(loc: &LocAlto, doc_id: &str) -> Result<Option<Self>, ApiError> {
        let places = loc
            .table
            .places(&[key_hash(doc_id)], FIND_TIMEOUT)
            .await
            .map_err(|error| {
                tracing::warn!(
                    error = format!("{error:#}"),
                    "LoC ALTO packs: a page couldn't be looked up"
                );
                ApiError::Unavailable(
                    "LoC's text can't be looked up right now; try again later".into(),
                )
            })?;
        let mut pages = Vec::with_capacity(places.len());
        for place in places {
            // The name is a file in the packs' directory and never a path
            // out of it.
            if !usnm_store::is_safe_segment(&place.pack) {
                return Err(ApiError::Backend(format!(
                    "LoC ALTO packs: `{}` can't name a pack",
                    place.pack
                )));
            }
            pages.push(Self {
                path: loc.packs.join(&place.pack),
                doc_id: doc_id.to_owned(),
                place,
            });
        }
        if pages.len() < 2 {
            // Whether the bytes are this page's is for `read` to say.
            return Ok(pages.pop());
        }
        // In several packs, or two ids with one hash: the first that is
        // this page's.
        tokio::task::spawn_blocking(move || {
            for page in pages {
                let Place { offset, length, .. } = page.place;
                if pack::frame_is(&page.path, &page.doc_id, offset, length).map_err(problem)? {
                    return Ok(Some(page));
                }
            }
            Ok(None)
        })
        .await
        .map_err(|e| ApiError::Backend(e.to_string()))?
    }

    /// What names these bytes for a cache: the pack (without `.pack`) and
    /// the offset in it. Packs are written once, so the two never name
    /// other bytes.
    pub(crate) fn place(&self) -> String {
        let name = self.pack();
        format!(
            "{}.{}",
            name.strip_suffix(".pack").unwrap_or(name),
            self.place.offset
        )
    }

    /// The pack's file name.
    pub(crate) fn pack(&self) -> &str {
        &self.place.pack
    }

    /// The page's ALTO, at most `max` bytes: `None` if the place is another
    /// page's with the same hash, which is to say the packs don't hold this
    /// one.
    pub(crate) async fn read(self, max: usize) -> Result<Option<Vec<u8>>, ApiError> {
        tokio::task::spawn_blocking(move || {
            let Place { offset, length, .. } = self.place;
            pack::read_frame(&self.path, &self.doc_id, offset, length, max).map_err(problem)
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
            assert_eq!(key_hash(id), usnm_state::ocr_local::doc_hash(id));
        }
    }

    /// Answers with its rows once `within` is at least `needs`.
    #[derive(Debug)]
    struct Slow {
        needs: Duration,
        rows: Vec<Place>,
    }

    #[async_trait::async_trait]
    impl PageTable for Slow {
        async fn places(&self, hashes: &[u64], within: Duration) -> anyhow::Result<Vec<Place>> {
            anyhow::ensure!(within >= self.needs, "no answer in {within:?}");
            let asked = |p: &&Place| hashes.contains(&p.hash);
            Ok(self.rows.iter().filter(asked).cloned().collect())
        }
    }

    fn row(id: &str, pack: &str, kind: u8) -> Place {
        Place {
            hash: key_hash(id),
            pack: pack.into(),
            offset: 8,
            length: 9,
            kind,
        }
    }

    #[tokio::test]
    async fn held_names_the_pages_whose_served_place_has_words() {
        use usnm_store::pack::KIND_LOC_ALTO_NO_WORDS;
        let loc = |needs| {
            let rows = vec![
                row("later-is-empty", "b.pack", KIND_LOC_ALTO_NO_WORDS),
                row("later-is-empty", "a.pack", KIND_LOC_ALTO),
                row("words", "a.pack", KIND_LOC_ALTO),
                row("empty", "a.pack", KIND_LOC_ALTO_NO_WORDS),
            ];
            LocAlto::new("packs".into(), Arc::new(Slow { needs, rows }))
        };
        let ids = || ["words", "empty", "later-is-empty", "none"].map(str::to_owned);
        let left = Duration::from_secs(60);
        let found = held(&loc(HELD_TIMEOUT), ids().into(), left).await;
        assert_eq!(found, Some(HashSet::from(["words".to_owned()])));
        // Never more than its own limit, nor than half of what is left.
        let slow = loc(HELD_TIMEOUT + Duration::from_millis(1));
        assert_eq!(held(&slow, ids().into(), left).await, None);
        let left = Duration::from_millis(400);
        assert_eq!(held(&loc(left), ids().into(), left).await, None);
        assert!(held(&loc(left / 2), ids().into(), left).await.is_some());
        // Nothing to ask, so nothing that can fail.
        assert_eq!(held(&slow, Vec::new(), left).await, Some(HashSet::new()));
    }

    #[tokio::test]
    async fn a_pack_name_that_is_a_path_is_refused() {
        let rows = vec![row("a", "../a.pack", KIND_LOC_ALTO)];
        let needs = Duration::ZERO;
        let loc = LocAlto::new("packs".into(), Arc::new(Slow { needs, rows }));
        assert!(LocPage::find(&loc, "a").await.is_err());
        assert!(matches!(LocPage::find(&loc, "b").await, Ok(None)));
    }
}
