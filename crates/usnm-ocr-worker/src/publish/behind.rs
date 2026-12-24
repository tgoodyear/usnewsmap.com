//! `usnm-ocr-worker check-scans-db` (#2351): how far the scan inventory is
//! behind the scan server's index.
//!
//! On 7 December 2026 the fetched list was read from the inventory while
//! nothing recorded new scans there. The list stopped growing and nothing
//! failed. This compares the two sources `publish-fetched` can read: it counts
//! the index's scans that are still on disk and that the inventory can't list.
//! It reads the inventory last, so a scan written during the check counts only
//! if the inventory still lacks it after the index was read.
//!
//! Pages are matched by id alone. The inventory holds a page once, so a page
//! indexed under a second batch is held, not behind; those are counted apart.
//! A total can't stand in for this: rows for scans that are gone would hide
//! scans that were never recorded.

use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};

use anyhow::bail;
use serde::Serialize;
use usnm_ocr_contract::fetched::Fetched;

use super::{keep_on_disk, read_held, read_index};

/// How many of the pages behind the report names.
const EXAMPLES: usize = 5;

/// What one check found.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Behind {
    /// Pages the index lists whose scan is on disk.
    pub on_disk: usize,
    /// Pages the inventory can list.
    pub held: usize,
    /// Pages on disk that the inventory can't list.
    pub behind: usize,
    /// Pages on disk that the inventory lists under another batch only.
    pub other_batch: usize,
    /// The first few pages behind, by id.
    pub examples: Vec<String>,
}

/// Compares the pages on disk with the inventory's.
fn compare(on_disk: &HashSet<Fetched>, held: &HashSet<Fetched>) -> Behind {
    let batches: HashMap<&str, &str> = held
        .iter()
        .map(|p| (p.doc_id.as_str(), p.batch.as_str()))
        .collect();
    let disk: HashSet<&str> = on_disk.iter().map(|p| p.doc_id.as_str()).collect();
    let same: HashSet<&str> = on_disk
        .iter()
        .filter(|p| batches.get(p.doc_id.as_str()) == Some(&p.batch.as_str()))
        .map(|p| p.doc_id.as_str())
        .collect();
    let mut behind: Vec<&str> = disk
        .iter()
        .copied()
        .filter(|d| !batches.contains_key(d))
        .collect();
    behind.sort_unstable();
    Behind {
        on_disk: disk.len(),
        held: batches.len(),
        behind: behind.len(),
        other_batch: disk.len() - behind.len() - same.len(),
        examples: behind
            .iter()
            .take(EXAMPLES)
            .map(|d| (*d).to_owned())
            .collect(),
    }
}

/// The index's scans on disk under `root`. None is an error: an empty index or
/// a wrong directory would otherwise read as an inventory that has everything.
async fn on_disk(scan_server: &str, root: &Path) -> anyhow::Result<HashSet<Fetched>> {
    let (pages, lines, _) = read_index(scan_server).await?;
    let root: PathBuf = root.to_owned();
    let (pages, missing) =
        tokio::task::spawn_blocking(move || keep_on_disk(&root, pages)).await??;
    if pages.is_empty() {
        bail!("none of the index's scans is on disk ({lines} lines read, {missing} files gone)");
    }
    Ok(pages)
}

/// Compares the index at `scan_server`, less the scans no longer under `root`,
/// with the inventory at `location`. An inventory that holds nothing is behind
/// by every page. Only reads.
pub async fn check(scan_server: &str, root: &Path, location: &str) -> anyhow::Result<Behind> {
    let on_disk = on_disk(scan_server, root).await?;
    let (held, ..) = read_held(location).await?;
    Ok(compare(&on_disk, &held))
}

#[cfg(test)]
mod tests {
    use super::super::tests::{line, server, touch};
    use super::*;

    fn pages(list: &[(&str, &str)]) -> HashSet<Fetched> {
        list.iter()
            .map(|(batch, doc)| Fetched {
                batch: (*batch).into(),
                doc_id: (*doc).into(),
            })
            .collect()
    }

    #[test]
    fn counts_the_pages_the_inventory_lacks_not_the_totals() {
        // As many held as on disk, but two of them are for scans that are gone.
        let disk = pages(&[
            ("a", "p1"),
            ("a", "p2"),
            ("a", "p3"),
            ("b", "p3"),
            ("b", "p4"),
        ]);
        let held = pages(&[("a", "p1"), ("a", "p3"), ("a", "p4"), ("a", "gone")]);
        assert_eq!(
            compare(&disk, &held),
            Behind {
                on_disk: 4,
                held: 4,
                behind: 1,
                // p4 is held under `a` only; p3 is also there under its own.
                other_batch: 1,
                examples: vec!["p2".into()],
            }
        );
        let none = compare(&disk, &pages(&[]));
        assert_eq!((none.behind, none.other_batch), (4, 0));
    }

    #[test]
    fn names_only_the_first_few() {
        let docs: Vec<String> = (0..9).rev().map(|n| format!("p{n}")).collect();
        let disk = docs
            .iter()
            .map(|d| Fetched {
                batch: "a".into(),
                doc_id: d.clone(),
            })
            .collect();
        let b = compare(&disk, &HashSet::new());
        assert_eq!(b.behind, 9);
        assert_eq!(b.examples, ["p0", "p1", "p2", "p3", "p4"]);
    }

    #[tokio::test]
    async fn only_scans_on_disk_count_and_none_is_an_error() {
        let doc = |seq: u16| format!("sn1_1890-05-03_ed-1_seq-{seq}");
        let url = server([line(&doc(1), "b", "full"), line(&doc(2), "b", "full")].concat()).await;
        let root = tempfile::tempdir().unwrap();
        std::fs::create_dir_all(root.path().join("keep")).unwrap();
        let err = on_disk(&url, root.path()).await.unwrap_err();
        assert!(err.to_string().contains("on disk"), "{err:#}");
        touch(root.path(), "keep/b/sn1/1890-05-03/1/1.jp2");
        touch(root.path(), "keep/b/sn1/1890-05-03/1/1.jp2.json");
        let found = on_disk(&url, root.path()).await.unwrap();
        assert_eq!(found, pages(&[("b", &doc(1))]));
    }

    /// The live test, as `pg_fetch_publisher_lists_the_held_scans`.
    #[tokio::test]
    async fn pg_fetch_publisher_finds_scans_the_inventory_lacks() {
        let (Ok(publisher), Ok(service)) = (
            std::env::var("USNM_TEST_FETCH_PUBLISHER"),
            std::env::var("USNM_TEST_FETCH_DB"),
        ) else {
            assert!(
                std::env::var_os("USNM_TEST_FETCH_DB_REQUIRED").is_none(),
                "USNM_TEST_FETCH_PUBLISHER and USNM_TEST_FETCH_DB are required"
            );
            eprintln!("skipping: USNM_TEST_FETCH_PUBLISHER and USNM_TEST_FETCH_DB not set");
            return;
        };
        let (config, tls, _) = usnm_store::pgmq::connection_options(&service).unwrap();
        let (client, connection) = config.connect(tls).await.unwrap();
        tokio::spawn(connection);
        // Pages no other test or run has recorded, with an LCCN of 16 characters.
        let stamp = chrono::Utc::now().timestamp_millis() as u64;
        let lccn = format!(
            "pb{:014}",
            (stamp * 1000 + u64::from(std::process::id() % 1000)) % 100_000_000_000_000
        );
        let root = tempfile::tempdir().unwrap();
        let docs: Vec<String> = (1..=2)
            .map(|seq| format!("{lccn}_1890-05-03_ed-1_seq-{seq}"))
            .collect();
        for seq in 1..=2 {
            let scan = format!("keep/b/{lccn}/1890-05-03/1/{seq}.jp2");
            touch(root.path(), &scan);
            touch(root.path(), &format!("{scan}.json"));
        }
        let url = server(docs.iter().map(|d| line(d, "b", "full")).collect()).await;
        for (i, doc) in docs.iter().enumerate() {
            client
                .execute(
                    "SELECT usnm_fetch.record_scan($1, 'b', 'ocr-scans', $2, 10, $3, 'jp2', NULL, NULL, 'check test')",
                    &[
                        doc,
                        &format!("keep/b/{lccn}/1890-05-03/1/{}.jp2", i + 1),
                        &format!("{:064x}", i + 1),
                    ],
                )
                .await
                .unwrap();
            let b = check(&url, root.path(), &publisher).await.unwrap();
            assert_eq!((b.on_disk, b.behind, b.other_batch), (2, 1 - i, 0));
            assert_eq!(b.examples, docs[i + 1..]);
        }
    }
}
