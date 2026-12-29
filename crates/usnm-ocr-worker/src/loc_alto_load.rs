//! `usnm-ocr-worker loc-alto-load` (#1907): records in the page-text database where each page's
//! ALTO is in the packs [`crate::loc_alto_pack`] wrote, so the API can find a page with one query.
//!
//! The tables are `scripts/onprem/page-text/setup.sql`'s. A pack is added with all its pages in
//! one transaction and is never changed or removed, so an interrupted run loses at most the pack
//! it was adding, and a rerun adds only the packs that aren't there. Every run reads each pack's
//! own list of pages, and never the pages.

use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};
use std::time::Duration;

use anyhow::{ensure, Context};
use serde::Serialize;
use tokio_postgres::binary_copy::BinaryCopyInWriter;
use tokio_postgres::types::Type;
use tokio_postgres::Client;
use usnm_store::pack::{self, Entry};

use crate::loc_alto_pack::sync_dir;

/// One loader at a time: the key of the session's advisory lock.
const LOCK: i64 = 1907;

/// How long one pack may take. The server gives up on a statement after half of it, so a longer
/// silence is a dead connection.
const PACK_LIMIT: Duration = Duration::from_secs(600);

#[derive(Debug, Clone)]
pub struct Options {
    /// `loc-alto-pack`'s `--out`: the packs are in `<out>/packs`.
    pub out: PathBuf,
    /// The page-text database, a `postgres://` location for the `page_text_loader` role.
    pub db: String,
    /// At most this many packs this run.
    pub limit: Option<usize>,
}

#[derive(Debug, Default, PartialEq, Eq, Serialize)]
pub struct Summary {
    /// Packs in the directory.
    pub packs: usize,
    /// Packs added this run.
    pub loaded: usize,
    /// Packs the database already had.
    pub already: usize,
    /// Packs that can't be read, whose size or number of pages isn't the one the database has,
    /// or whose name or pages it refuses.
    pub failed: usize,
    /// Packs the database has and the directory doesn't.
    pub missing: usize,
    /// Pages added this run.
    pub pages: u64,
}

/// The names of the finished packs in `dir`.
fn pack_files(dir: &Path) -> anyhow::Result<BTreeSet<String>> {
    let mut packs = BTreeSet::new();
    for entry in std::fs::read_dir(dir).with_context(|| dir.display().to_string())? {
        let entry = entry.with_context(|| format!("reading an entry of {}", dir.display()))?;
        let name = entry
            .file_name()
            .into_string()
            .map_err(|n| anyhow::anyhow!("{}: the name {n:?} isn't UTF-8", dir.display()))?;
        if name.ends_with(".pack") && !name.starts_with('.') {
            packs.insert(name);
        }
    }
    // The builder gives a pack its name before it syncs the directory: no row is committed for a
    // name that a crash of the host could still take back.
    sync_dir(dir)?;
    Ok(packs)
}

/// Whether the database refused the values themselves (SQLSTATE classes 22 and 23): a fault of
/// the one pack, and not of the database.
fn refused(error: &anyhow::Error) -> bool {
    error
        .downcast_ref::<tokio_postgres::Error>()
        .and_then(|e| e.code())
        .is_some_and(|c| c.code().starts_with("22") || c.code().starts_with("23"))
}

/// Adds one pack and its pages, all or nothing.
async fn add(client: &mut Client, name: &str, bytes: u64, entries: &[Entry]) -> anyhow::Result<()> {
    let tx = client.transaction().await?;
    let id: i32 = tx
        .query_one(
            "INSERT INTO loc_alto.packs (name, bytes, pages) VALUES ($1, $2, $3) RETURNING id",
            &[
                &name,
                &i64::try_from(bytes)?,
                &i32::try_from(entries.len())?,
            ],
        )
        .await?
        .get(0);
    let sink = tx
        .copy_in(
            "COPY loc_alto.pages (doc_hash, frame_offset, pack_id, frame_bytes, kind) \
             FROM STDIN (FORMAT binary)",
        )
        .await?;
    let types = [Type::INT8, Type::INT8, Type::INT4, Type::INT4, Type::INT2];
    let mut rows = std::pin::pin!(BinaryCopyInWriter::new(sink, &types));
    for e in entries {
        rows.as_mut()
            .write(&[
                // The same 64 bits: the database has no unsigned type.
                &e.hash.cast_signed(),
                &i64::try_from(e.offset)?,
                &id,
                &i32::try_from(e.length)?,
                &i16::from(e.kind),
            ])
            .await?;
    }
    let added = rows.finish().await?;
    ensure!(
        added == entries.len() as u64,
        "the database took {added} of {} pages",
        entries.len()
    );
    tx.commit().await?;
    Ok(())
}

/// Adds every pack the database lacks. A pack that can't be read or that the database refuses
/// doesn't stop the others; any other error of the database does.
pub async fn run(opts: &Options) -> anyhow::Result<Summary> {
    let dir = opts.out.join("packs");
    let files = {
        let dir = dir.clone();
        tokio::task::spawn_blocking(move || pack_files(&dir)).await??
    };
    let (mut config, tls, what) = usnm_store::pgmq::connection_options(&opts.db)?;
    config
        .application_name("usnm-loc-alto-load")
        .options("-c statement_timeout=300000 -c lock_timeout=15000 -c synchronous_commit=on");
    let (mut client, connection) = config
        .connect(tls)
        .await
        .with_context(|| format!("connecting to the page-text database ({what})"))?;
    let connection = tokio::spawn(connection);
    let locked: bool = client
        .query_one("SELECT pg_try_advisory_lock($1)", &[&LOCK])
        .await?
        .get(0);
    ensure!(locked, "another loc-alto-load is running");
    let have: BTreeMap<String, (i64, i32)> = client
        .query("SELECT name, bytes, pages FROM loc_alto.packs", &[])
        .await?
        .into_iter()
        .map(|r| (r.get(0), (r.get(1), r.get(2))))
        .collect();

    let mut s = Summary {
        packs: files.len(),
        missing: have.keys().filter(|n| !files.contains(*n)).count(),
        ..Summary::default()
    };
    for name in &files {
        let known = have.get(name);
        if known.is_none() && opts.limit.is_some_and(|n| s.loaded >= n) {
            continue;
        }
        let path = dir.join(name);
        let tail = match tokio::task::spawn_blocking(move || pack::read_tail(&path)).await? {
            Ok(tail) => tail,
            Err(error) => {
                tracing::error!(pack = %name, %error, "can't read the pack");
                s.failed += 1;
                continue;
            }
        };
        if let Some(&(bytes, pages)) = known {
            if (u64::try_from(bytes), usize::try_from(pages))
                == (Ok(tail.bytes), Ok(tail.entries.len()))
            {
                s.already += 1;
            } else {
                tracing::error!(
                    pack = %name, bytes = tail.bytes, pages = tail.entries.len(),
                    loaded_bytes = bytes, loaded_pages = pages, "the pack isn't the one loaded"
                );
                s.failed += 1;
            }
            continue;
        }
        let added = tokio::time::timeout(
            PACK_LIMIT,
            add(&mut client, name, tail.bytes, &tail.entries),
        )
        .await
        .map_err(|_| anyhow::anyhow!("no answer from the database in {PACK_LIMIT:?}"))
        .flatten();
        match added {
            Err(error) if refused(&error) => {
                tracing::error!(pack = %name, error = format!("{error:#}"), "the database refused the pack");
                s.failed += 1;
                continue;
            }
            added => added.with_context(|| format!("adding {name}"))?,
        }
        s.loaded += 1;
        s.pages += tail.entries.len() as u64;
    }
    drop(client);
    connection.await?.ok();
    Ok(s)
}

#[cfg(test)]
mod tests {
    use super::*;
    use usnm_store::pack::{key_hash, PackWriter, KIND_LOC_ALTO, KIND_LOC_ALTO_NO_WORDS};

    fn write_pack(packs: &Path, name: &str, pages: &[(&str, u8)]) {
        let mut w = PackWriter::new(Vec::new()).unwrap();
        for (id, kind) in pages {
            assert!(w.add(id, *kind, b"<alto/>", 3).unwrap());
        }
        std::fs::write(packs.join(name), w.finish(b"{}").unwrap()).unwrap();
    }

    #[test]
    fn lists_finished_packs_only() {
        let dir = tempfile::tempdir().unwrap();
        write_pack(dir.path(), "b_ver01.pack", &[("p", KIND_LOC_ALTO)]);
        std::fs::write(dir.path().join(".c_ver01.pack.part"), b"x").unwrap();
        std::fs::write(dir.path().join(".d_ver01.pack"), b"x").unwrap();
        std::fs::write(dir.path().join("notes.txt"), b"x").unwrap();
        let got = pack_files(dir.path()).unwrap();
        assert_eq!(got, BTreeSet::from(["b_ver01.pack".to_owned()]));
    }

    /// The live test (`USNM_TEST_PAGE_TEXT_DB`, a location for `page_text_loader`). Skips
    /// without it unless `USNM_TEST_PAGE_TEXT_DB_REQUIRED` is set.
    #[tokio::test]
    async fn pg_page_text_loads_each_pack_once() {
        let Ok(db) = std::env::var("USNM_TEST_PAGE_TEXT_DB") else {
            assert!(
                std::env::var_os("USNM_TEST_PAGE_TEXT_DB_REQUIRED").is_none(),
                "USNM_TEST_PAGE_TEXT_DB is required"
            );
            eprintln!("skipping: USNM_TEST_PAGE_TEXT_DB not set");
            return;
        };
        let out = tempfile::tempdir().unwrap();
        let packs = out.path().join("packs");
        std::fs::create_dir(&packs).unwrap();
        // Names and pages no other run has loaded.
        let run = format!(
            "t{}_{}",
            chrono::Utc::now().timestamp_millis(),
            std::process::id()
        );
        let [first, second, broken] = ["a", "b", "c"].map(|n| format!("{run}_{n}_ver01.pack"));
        let [page, blank] = ["1", "2"].map(|n| format!("{run}_seq-{n}"));
        write_pack(
            &packs,
            &first,
            &[(&page, KIND_LOC_ALTO), (&blank, KIND_LOC_ALTO_NO_WORDS)],
        );
        write_pack(&packs, &second, &[(&page, KIND_LOC_ALTO)]);
        std::fs::write(packs.join(&broken), b"not a pack").unwrap();
        let opts = |limit| Options {
            out: out.path().to_owned(),
            db: db.clone(),
            limit,
        };

        let one = run_ok(&opts(Some(1))).await;
        assert_eq!((one.packs, one.loaded, one.pages), (3, 1, 2));
        let two = run_ok(&opts(None)).await;
        assert_eq!((two.loaded, two.already, two.failed), (1, 1, 1));
        assert_eq!(two.pages, 1);
        let three = run_ok(&opts(None)).await;
        assert_eq!((three.loaded, three.already, three.failed), (0, 2, 1));

        let (config, tls, _) = usnm_store::pgmq::connection_options(&db).unwrap();
        let (mut client, connection) = config.connect(tls).await.unwrap();
        tokio::spawn(connection);
        // Both copies of the page are there, found by the function's key and by ours.
        let rows = client
            .query(
                "SELECT k.name, p.doc_hash, p.frame_offset, p.frame_bytes, p.kind \
                 FROM loc_alto.pages p JOIN loc_alto.packs k ON k.id = p.pack_id \
                 WHERE p.doc_hash = loc_alto.doc_hash($1) ORDER BY k.name DESC",
                &[&page],
            )
            .await
            .unwrap();
        let names: Vec<String> = rows.iter().map(|r| r.get(0)).collect();
        assert_eq!(names, [second.clone(), first.clone()]);
        let want = pack::read_tail(&packs.join(&second)).unwrap().entries[0];
        let r = &rows[0];
        assert_eq!(r.get::<_, i64>(1).cast_unsigned(), key_hash(&page));
        assert_eq!(r.get::<_, i64>(2), want.offset as i64);
        assert_eq!(r.get::<_, i32>(3), want.length as i32);
        assert_eq!(r.get::<_, i16>(4), i16::from(KIND_LOC_ALTO));
        let kind: i16 = client
            .query_one(
                "SELECT kind FROM loc_alto.pages WHERE doc_hash = loc_alto.doc_hash($1)",
                &[&blank],
            )
            .await
            .unwrap()
            .get(0);
        assert_eq!(kind, i16::from(KIND_LOC_ALTO_NO_WORDS));

        // A pack whose pages the database refuses leaves nothing behind.
        let bad = format!("{run}_d_ver01.pack");
        let twice = [want, want];
        add(&mut client, &bad, 100, &twice).await.unwrap_err();
        let left: i64 = client
            .query_one(
                "SELECT count(*) FROM loc_alto.packs WHERE name = $1",
                &[&bad],
            )
            .await
            .unwrap()
            .get(0);
        assert_eq!(left, 0);

        // A second loader is refused while one runs.
        client
            .execute("SELECT pg_advisory_lock($1)", &[&LOCK])
            .await
            .unwrap();
        let e = super::run(&opts(None)).await.unwrap_err();
        assert!(e.to_string().contains("another loc-alto-load"), "{e:#}");
        client
            .execute("SELECT pg_advisory_unlock($1)", &[&LOCK])
            .await
            .unwrap();

        // A name the table doesn't take, sorted before the others, stops none of them.
        write_pack(
            &packs,
            &format!("{run}+_ver01.pack"),
            &[(&page, KIND_LOC_ALTO)],
        );
        write_pack(
            &packs,
            &format!("{run}_e_ver01.pack"),
            &[(&page, KIND_LOC_ALTO)],
        );
        let named = run_ok(&opts(None)).await;
        assert_eq!((named.loaded, named.already, named.failed), (1, 2, 2));

        // A loaded pack that is reached through a link is the same pack, and one that keeps its
        // size but can't be read is no longer counted as there.
        let elsewhere = out.path().join("moved");
        std::fs::rename(packs.join(&first), &elsewhere).unwrap();
        std::os::unix::fs::symlink(&elsewhere, packs.join(&first)).unwrap();
        assert_eq!(run_ok(&opts(None)).await.already, 3);
        let whole = std::fs::read(&elsewhere).unwrap();
        std::fs::write(&elsewhere, vec![0; whole.len()]).unwrap();
        let spoilt = run_ok(&opts(None)).await;
        assert_eq!((spoilt.already, spoilt.failed), (2, 3));
        std::fs::write(&elsewhere, whole).unwrap();

        // A pack that went, and one whose size changed.
        std::fs::remove_file(packs.join(&first)).unwrap();
        let mut longer = std::fs::read(packs.join(&second)).unwrap();
        longer.push(0);
        std::fs::write(packs.join(&second), longer).unwrap();
        let four = run_ok(&opts(None)).await;
        assert_eq!((four.already, four.failed), (1, 3));
        assert!(four.missing >= 1);
    }

    async fn run_ok(opts: &Options) -> Summary {
        super::run(opts).await.unwrap()
    }
}
