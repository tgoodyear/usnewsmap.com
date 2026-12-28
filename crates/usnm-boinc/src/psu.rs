//! Job inputs for Penn State's pages (#1592), from the scans already in the scan store.
//!
//! [`stage`] writes what one export of up to 100 pages, from one batch, needs on the BOINC host:
//! each scan with a sidecar in the scan fetcher's layout (`keep/`) and a prefetch manifest of the
//! pages (`manifests/<name>/`). Each scan is checked against the batch's catalog first, and
//! nothing is fetched. `onprem-step.sh --target scans --step receive` takes the tree as a tar.
use crate::lines::stage::{check_manifest_name, Staged, STAGE_MANIFEST_DIR, STAGE_MAX_SCAN};
use anyhow::{ensure, Context};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};
use std::path::Path;
use usnm_core::ids::PageKey;
use usnm_ocr_contract::boinc;
use usnm_ocr_contract::prefetch::ManifestRow;
use usnm_ocr_worker::{
    loc::{ImageSize, ScanFormat},
    prefetch,
};

/// The scan's sidecar `user_agent`: the scan fetcher didn't take these copies.
pub const PSU_COPY: &str = "usnm-boinc psu-stage (the stored copy of Penn State's JP2)";

/// The fields of a line of a batch's scan catalog that staging reads; `usnm-ingest` writes it
/// (`PsuScanRecord`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct CatalogPage {
    pub doc_id: String,
    /// The batch without its version (`psu_pst_bonadea`).
    pub batch: String,
    pub batch_version: u16,
    /// The scan's path under the scan store.
    pub image_path: String,
    pub source_url: String,
    pub bytes: u64,
    pub md5: String,
    pub sha256: String,
    pub fetched_at: DateTime<Utc>,
}

/// Reads a batch's scan catalog.
pub fn read_catalog(path: &Path) -> anyhow::Result<Vec<CatalogPage>> {
    let text = String::from_utf8(crate::read(path, 256 << 20)?)?;
    text.lines()
        .filter(|l| !l.trim().is_empty())
        .map(|l| serde_json::from_str(l).with_context(|| format!("a line of {}", path.display())))
        .collect()
}

/// The catalog's row for `doc`: the one of the highest batch version. The catalog can list a page
/// twice; two different scans of one version are refused.
fn page<'a>(pages: &'a [CatalogPage], doc: &str) -> anyhow::Result<&'a CatalogPage> {
    let rows: Vec<_> = pages.iter().filter(|p| p.doc_id == doc).collect();
    let newest = *rows
        .iter()
        .max_by_key(|p| p.batch_version)
        .with_context(|| format!("{doc} is not in the scan catalog"))?;
    ensure!(
        rows.iter()
            .all(|p| p.batch_version != newest.batch_version || p.sha256 == newest.sha256),
        "the scan catalog lists two different scans of {doc}"
    );
    Ok(newest)
}

/// Writes the staging tree for `select` (`doc_id`s, 1 to 100, of one batch) into `out`, which
/// must not exist yet: each page's scan from `scans` with its sidecar, and a prefetch manifest
/// named `manifest_name` that gives the pages' `language`.
pub fn stage(
    pages: &[CatalogPage],
    select: &BTreeSet<String>,
    scans: &Path,
    language: &str,
    manifest_name: &str,
    out: &Path,
) -> anyhow::Result<Staged> {
    ensure!(
        !select.is_empty() && select.len() <= 100,
        "stage 1 to 100 pages at a time (one export)"
    );
    ensure!(
        usnm_core::lang::marc_to_iso3(language).is_some(),
        "unknown language {language:?}"
    );
    check_manifest_name(manifest_name)?;
    ensure!(
        !out.exists(),
        "{} exists; stage into a new directory",
        out.display()
    );
    let mut entries = BTreeMap::new();
    for doc in select {
        entries.insert(PageKey::from_doc_id(doc)?, page(pages, doc)?);
    }
    let batches: BTreeSet<&str> = entries.values().map(|e| e.batch.as_str()).collect();
    ensure!(
        batches.len() == 1,
        "one export takes one batch; these pages are in {batches:?}"
    );
    let batch = *batches.first().context("no batch")?;
    ensure!(
        crate::is_psu_batch(batch) && usnm_ocr_contract::message::is_base_batch_name(batch),
        "{batch} is not a Penn State batch"
    );
    let tmp = out.with_extension("partial");
    ensure!(!tmp.exists(), "{} exists; remove it first", tmp.display());
    std::fs::create_dir_all(&tmp)?;
    let mut rows = Vec::new();
    let mut staged = Staged {
        batch: batch.to_owned(),
        manifest: format!("{manifest_name}/manifest.parquet"),
        pages: Vec::new(),
        scans: Vec::new(),
    };
    for (key, e) in &entries {
        let doc = &e.doc_id;
        ensure!(
            !e.image_path
                .split('/')
                .any(|c| c.is_empty() || c == "." || c == ".."),
            "{doc}'s image path {} leaves the scan store",
            e.image_path
        );
        ensure!(
            e.bytes <= STAGE_MAX_SCAN,
            "{doc}'s scan is {} bytes; the BOINC host takes at most {STAGE_MAX_SCAN}",
            e.bytes
        );
        ensure!(
            boinc::is_psu_scan(&e.source_url),
            "{doc}'s source URL is not a JP2 on Penn State's site"
        );
        let src = scans.join(&e.image_path);
        let bytes = crate::read(&src, boinc::MAX_SCAN)?;
        let side = prefetch::Sidecar {
            doc_id: doc.clone(),
            batch: batch.to_owned(),
            batch_version: e.batch_version,
            loc_url: e.source_url.clone(),
            iiif_base: e.source_url.clone(),
            resolution: "full".into(),
            fetched_at: e.fetched_at,
            bytes: e.bytes,
            sha256: e.sha256.clone(),
            download_ms: 0,
            user_agent: PSU_COPY.into(),
            format: ScanFormat::Jp2.name().into(),
            md5: Some(e.md5.clone()),
        };
        ensure!(
            prefetch::matches_sidecar(&bytes, &side),
            "{} is not the scan the catalog recorded for {doc}",
            src.display()
        );
        let keep = prefetch::page_path(
            &tmp.join("keep"),
            batch,
            &key.lccn,
            key.date,
            key.edition,
            key.seq,
            ImageSize::Full,
            ScanFormat::Jp2,
        );
        crate::atomic(&keep, &bytes)?;
        crate::atomic(
            &prefetch::sidecar_path(&keep),
            &serde_json::to_vec_pretty(&side)?,
        )?;
        rows.push(ManifestRow::new(
            key,
            batch,
            e.batch_version,
            Some(language.to_owned()),
            "mixed",
            0.0,
        ));
        staged.pages.push(key.to_string());
        staged.scans.push(
            keep.strip_prefix(&tmp)?
                .to_str()
                .context("non-UTF-8 path")?
                .to_owned(),
        );
    }
    crate::atomic(
        &tmp.join(STAGE_MANIFEST_DIR).join(&staged.manifest),
        &usnm_ocr_contract::prefetch::encode(&rows)?,
    )?;
    std::fs::rename(&tmp, out)?;
    Ok(staged)
}

#[cfg(test)]
mod tests {
    use super::*;
    use md5::{Digest, Md5};

    const DOC: &str = "sn00000001_1900-01-01_ed-1_seq-1";

    fn entry(version: u16, scan: &[u8]) -> CatalogPage {
        CatalogPage {
            doc_id: DOC.into(),
            batch: "psu_pst_test".into(),
            batch_version: version,
            image_path: format!("keep/psu_pst_test_ver{version:02}/1.jp2"),
            source_url: format!(
                "{}batch_pst_test_ver{version:02}/data/sn00000001/1900010101/0001.jp2",
                boinc::PSU_SCAN_ROOT
            ),
            bytes: scan.len() as u64,
            md5: Md5::digest(scan)
                .iter()
                .map(|b| format!("{b:02x}"))
                .collect(),
            sha256: boinc::sha256(scan),
            fetched_at: Utc::now(),
        }
    }

    #[test]
    fn stages_the_newest_version_of_a_page_and_refuses_a_changed_scan() {
        let tmp = tempfile::tempdir().unwrap();
        let (old, new) = (entry(1, b"old"), entry(2, b"new"));
        for (e, scan) in [(&old, b"old"), (&new, b"new")] {
            let path = tmp.path().join(&e.image_path);
            std::fs::create_dir_all(path.parent().unwrap()).unwrap();
            std::fs::write(path, scan).unwrap();
        }
        let select = BTreeSet::from([DOC.to_owned()]);
        let run = |pages: &[CatalogPage], name: &str| {
            let out = tmp.path().join(name);
            stage(pages, &select, tmp.path(), "eng", "psu-test", &out)
        };
        // The catalog lists the newest scan twice.
        let staged = run(&[new.clone(), old.clone(), new.clone()], "stage").unwrap();
        assert_eq!(staged.batch, "psu_pst_test");
        assert_eq!(staged.pages, ["sn00000001/1900-01-01/ed-1/seq-1"]);
        assert_eq!(
            staged.scans,
            ["keep/psu_pst_test/sn00000001/1900-01-01/1/1.jp2"]
        );
        let out = tmp.path().join("stage");
        let scan = out.join(&staged.scans[0]);
        assert_eq!(std::fs::read(&scan).unwrap(), b"new");
        let side: prefetch::Sidecar =
            serde_json::from_slice(&std::fs::read(prefetch::sidecar_path(&scan)).unwrap()).unwrap();
        assert_eq!(
            (side.batch_version, side.iiif_base),
            (2, new.source_url.clone())
        );
        let rows = usnm_ocr_contract::prefetch::decode(bytes::Bytes::from(
            std::fs::read(out.join("manifests/psu-test/manifest.parquet")).unwrap(),
        ))
        .unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].lang.as_deref(), Some("eng"));

        let refused = |e: CatalogPage, name: &str, why: &str| {
            let err = run(&[e], name).unwrap_err().to_string();
            assert!(err.contains(why), "{err}");
        };
        let mut other = new.clone();
        other.sha256 = old.sha256.clone();
        let err = run(&[new.clone(), other.clone()], "two").unwrap_err();
        assert!(err.to_string().contains("two different scans"), "{err}");
        refused(other, "changed", "not the scan");
        let mut e = new.clone();
        e.image_path = "../1.jp2".into();
        refused(e, "path", "leaves the scan store");
        let mut e = new.clone();
        e.source_url = "https://tile.loc.gov/1.jp2".into();
        refused(e, "url", "not a JP2 on Penn State's site");
        let mut e = new.clone();
        e.batch = "pst_test".into();
        refused(e, "batch", "not a Penn State batch");
        refused(
            CatalogPage {
                doc_id: "x".into(),
                ..new
            },
            "missing",
            "not in the scan catalog",
        );
    }
}
