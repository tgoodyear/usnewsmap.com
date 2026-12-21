//! Server side, at `spool-out`: a bundled page's share of its bundle's assimilated result.
//!
//! Stock `batch_collect_assimilator` writes the bundle's files as
//! `usnm_ocrb_<bundle>__file_{results.json,texts,layouts}` (or `_error`, `_no_output_files`).
//! For one page, [`split`] gives either the page's standard `result.json`, `text.txt` and
//! `layout.xml`, checked against its job, or why it has none. [`requeue`] then puts a page
//! that has none back to `reserved`, out of the bundle, so the next tick submits it alone.
use super::submit::bundle_dir;
use crate::{load, read, save, Lock, Stage};
use anyhow::{ensure, Context};
use std::path::Path;
use usnm_ocr_contract::boinc::bundle::{
    workunit, Bundle, PageOutput, Results, Slice, JOB_FILE, LAYOUTS_FILE, MAX_JSON, MAX_LAYOUTS,
    MAX_TEXTS, RESULTS_FILE, TEXTS_FILE,
};

/// The spool names of bundle `id`'s assimilated result.
pub fn spool_names(id: &str) -> [String; 5] {
    let wu = workunit(id);
    [
        format!("{wu}__file_{RESULTS_FILE}"),
        format!("{wu}__file_{TEXTS_FILE}"),
        format!("{wu}__file_{LAYOUTS_FILE}"),
        format!("{wu}_error"),
        format!("{wu}_no_output_files"),
    ]
}

/// Page `id`'s outputs from its bundle's spool in `spool`, or why it has none. Fails only
/// when the page isn't bundled or the bundle hasn't been assimilated.
pub fn split(root: &Path, spool: &Path, id: &str) -> anyhow::Result<PageOutput> {
    let record = load(root, id)?;
    let bundle_id = record.bundle.clone().context("job is not in a bundle")?;
    let bundle: Bundle = serde_json::from_slice(&read(
        &bundle_dir(root, &bundle_id)?.join(JOB_FILE),
        MAX_JSON,
    )?)?;
    bundle.validate()?;
    ensure!(
        bundle.id == bundle_id,
        "the server's bundle file is another bundle"
    );
    let [results, texts, layouts, error, no_output] =
        spool_names(&bundle_id).map(|n| spool.join(n));
    if error.exists() || no_output.exists() {
        return Ok(PageOutput::Failed(
            "the bundle's workunit failed on BOINC".into(),
        ));
    }
    ensure!(
        results.exists() && texts.exists() && layouts.exists(),
        "no assimilated result for bundle {bundle_id} under {} (not assimilated yet?)",
        spool.display()
    );
    let results: Results =
        match read(&results, MAX_JSON).and_then(|b| Ok(serde_json::from_slice(&b)?)) {
            Ok(r) => r,
            Err(e) => {
                return Ok(PageOutput::Failed(format!(
                    "the bundle's result is unreadable: {e:#}"
                )))
            }
        };
    // Only this page's ranges are read: each page's spool-out runs on its own.
    let output = results.page_by(
        &bundle,
        &record.job,
        |s| read_range(&texts, MAX_TEXTS, s),
        |s| read_range(&layouts, MAX_LAYOUTS, s),
    );
    // A result for another bundle, another version or too many pages fails every page
    // alone (and so requeues it), as an unreadable one does: the bundle won't get better.
    Ok(output
        .unwrap_or_else(|e| PageOutput::Failed(format!("the bundle's result is rejected: {e:#}"))))
}

/// `slice` of the regular file at `path` (at most `max` bytes in all), without reading the rest.
fn read_range(path: &Path, max: usize, slice: Slice) -> anyhow::Result<Vec<u8>> {
    use std::io::{Read, Seek, SeekFrom};
    ensure!(
        std::fs::symlink_metadata(path)?.file_type().is_file(),
        "not a regular file"
    );
    let mut f = std::fs::File::open(path)?;
    let len = f.metadata()?.len();
    ensure!(len <= max as u64, "file over size limit");
    let end = slice
        .offset
        .checked_add(slice.bytes)
        .context("slice range overflow")?;
    ensure!(end <= len, "slice out of bounds");
    f.seek(SeekFrom::Start(slice.offset))?;
    let mut out = vec![0; usize::try_from(slice.bytes)?];
    f.read_exact(&mut out)?;
    Ok(out)
}

/// Puts bundled page `id` back to `reserved`, out of its bundle and marked so it is only ever
/// submitted alone. Returns the bundle it left.
pub fn requeue(root: &Path, id: &str, why: &str) -> anyhow::Result<String> {
    let _lock = Lock::take(root)?;
    let mut record = load(root, id)?;
    let bundle = record.bundle.clone().context("job is not in a bundle")?;
    ensure!(
        record.stage == Stage::Submitted,
        "only a submitted bundled page can be requeued"
    );
    record.stage = Stage::Reserved;
    record.bundle = None;
    record.unbundled = Some(bundle.clone());
    record.error = Some(format!("failed in bundle {bundle}: {why}; requeued alone"));
    save(root, &record)?;
    Ok(bundle)
}

/// What [`settle_missing_output`] did.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Settled {
    /// It wrote this `_no_output_files` marker.
    Marked(std::path::PathBuf),
    /// The marker was there already: nothing changed.
    Already(std::path::PathBuf),
}

/// The text of a marker [`settle_missing_output`] writes. Only the marker's name counts as
/// terminal proof (`TerminalFailure::from_marker`). The text says who wrote it, for audit.
pub const SETTLED_NOTE: &str =
    "written by usnm-boinc handoff settle-missing-output: the workunit was assimilated without result.json or text.txt (#2518)\n";

/// Settles submitted single-page job `id`, whose own workunit BOINC assimilated without all of
/// its outputs (#2518), as a terminal failure: writes `usnm_<id>_no_output_files` in its
/// assimilator spool `spool`, the marker BOINC leaves for a unit that returned no files. The
/// inventory then reports the spool as failed, and `spool-out` and the hand-off `collect` mark
/// the job `failed` exactly as for a single-page unit that failed for good. Refuses a bundled
/// page, a job that isn't `submitted`, a spool with a terminal `_error` marker, a spool with none
/// of the unit's files (wrong directory) and one with every output (nothing is missing). Writes
/// nothing else and deletes nothing. Run again, it finds its marker and changes nothing.
pub fn settle_missing_output(root: &Path, spool: &Path, id: &str) -> anyhow::Result<Settled> {
    ensure!(usnm_ocr_contract::boinc::is_sha256(id), "invalid job id");
    let _lock = Lock::take(root)?;
    let record = load(root, id)?;
    ensure!(
        record.bundle.is_none(),
        "job {id} is in an OCR bundle: its page is requeued from the bundle's spool, not settled"
    );
    let wu = record.workunit();
    ensure!(
        wu == format!("usnm_{id}"),
        "job {id} runs in {wu}, not its own unit"
    );
    let [result, text, layout, error, none] = crate::handoff::spool_names(&wu).map(|(n, _)| n);
    let marker = spool.join(&none);
    if marker.try_exists()? {
        return Ok(Settled::Already(marker));
    }
    ensure!(
        record.stage == Stage::Submitted,
        "job {id} is {:?}, not submitted",
        record.stage
    );
    ensure!(
        !spool.join(&error).try_exists()?,
        "{error} is in {}: BOINC already recorded a terminal failure, so collect it as it is",
        spool.display()
    );
    let mut present = Vec::new();
    for name in [&result, &text, &layout] {
        if spool.join(name).try_exists()? {
            present.push(name.as_str());
        }
    }
    ensure!(
        !present.is_empty(),
        "none of {wu}'s files are in {}: not its assimilator spool, or not assimilated",
        spool.display()
    );
    ensure!(
        !(present.contains(&result.as_str()) && present.contains(&text.as_str())),
        "{wu}'s result.json and text.txt are both in {}: no required output is missing",
        spool.display()
    );
    crate::atomic(&marker, SETTLED_NOTE.as_bytes())?;
    Ok(Settled::Marked(marker))
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use crate::bundle::{
        submit::{submit, tests::Server},
        work::tests::{outputs, Fake},
    };
    use usnm_ocr_contract::boinc::{Job, ResultManifest};

    /// Runs the bundle the server submitted, as a host would, and spools its result the way
    /// the assimilator does. Returns the spool directory.
    async fn returned(s: &Server, bundle_id: &str, fail: Vec<u8>) -> std::path::PathBuf {
        returned_from(
            s,
            bundle_id,
            Fake {
                fail,
                ..Default::default()
            },
        )
        .await
    }

    /// As [`returned`], with the engine the host ran.
    async fn returned_from(s: &Server, bundle_id: &str, engine: Fake) -> std::path::PathBuf {
        let work = tempfile::tempdir().unwrap();
        let held = bundle_dir(&s.root, bundle_id).unwrap();
        std::fs::copy(held.join("pages"), work.path().join("pages")).unwrap();
        std::fs::copy(held.join(JOB_FILE), work.path().join(JOB_FILE)).unwrap();
        let bundle = crate::bundle::work::load(work.path()).unwrap();
        let ok = |_: &Job| Ok(());
        crate::bundle::work::run_with(work.path(), &bundle, &engine, &ok)
            .await
            .unwrap();
        let (results, texts, layouts) = outputs(work.path());
        let spool = s.project.join("results/0");
        std::fs::create_dir_all(&spool).unwrap();
        let [r, t, l, _, _] = spool_names(bundle_id);
        std::fs::write(spool.join(r), serde_json::to_vec(&results).unwrap()).unwrap();
        std::fs::write(spool.join(t), texts).unwrap();
        std::fs::write(spool.join(l), layouts).unwrap();
        spool
    }

    #[tokio::test]
    async fn each_page_gets_its_own_checked_outputs_and_a_failed_one_goes_back_alone() {
        let (s, ids) = Server::new(&[1, 2, 3]);
        let bundle_id = submit(&s.root, &s.project, &ids, Some(106))
            .await
            .unwrap()
            .bundles
            .remove(0);
        let spool = returned(&s, &bundle_id, vec![2]).await;
        let PageOutput::Ok { result, text, .. } = split(&s.root, &spool, &ids[0]).unwrap() else {
            panic!("page 1 should be ok")
        };
        let manifest: ResultManifest = serde_json::from_slice(&result).unwrap();
        assert_eq!(manifest.job_id, ids[0]);
        assert_eq!(text, b"page1");
        let PageOutput::Failed(why) = split(&s.root, &spool, &ids[1]).unwrap() else {
            panic!("page 2 failed")
        };
        assert_eq!(requeue(&s.root, &ids[1], &why).unwrap(), bundle_id);
        let r = load(&s.root, &ids[1]).unwrap();
        assert_eq!(
            (r.stage, r.bundle, r.unbundled.as_deref()),
            (Stage::Reserved, None, Some(bundle_id.as_str()))
        );
        // It goes alone next time, and the other pages are untouched.
        let again = submit(&s.root, &s.project, &ids[1..2], Some(106))
            .await
            .unwrap();
        assert_eq!(again.alone, vec![ids[1].clone()]);
        assert_eq!(load(&s.root, &ids[2]).unwrap().stage, Stage::Submitted);
        // A page that isn't bundled any more has no share of the bundle.
        assert!(split(&s.root, &spool, &ids[1]).is_err());
    }

    #[tokio::test]
    async fn a_page_past_the_time_limit_in_a_bundle_still_goes_back_alone() {
        // #2518: one attempt is the rule for a page's own unit. A time limit in a bundle is
        // not that attempt: the page is split out and submitted alone, as any failed page is.
        let (s, ids) = Server::new(&[1, 2]);
        let bundle_id = submit(&s.root, &s.project, &ids, Some(106))
            .await
            .unwrap()
            .bundles
            .remove(0);
        let engine = Fake {
            slow: vec![2],
            ..Default::default()
        };
        let spool = returned_from(&s, &bundle_id, engine).await;
        assert!(matches!(
            split(&s.root, &spool, &ids[0]).unwrap(),
            PageOutput::Ok { .. }
        ));
        let PageOutput::Failed(why) = split(&s.root, &spool, &ids[1]).unwrap() else {
            panic!("page 2 ran past the limit")
        };
        assert_eq!(requeue(&s.root, &ids[1], &why).unwrap(), bundle_id);
        let r = load(&s.root, &ids[1]).unwrap();
        assert_eq!(
            (r.stage, r.unbundled.as_deref()),
            (Stage::Reserved, Some(bundle_id.as_str()))
        );
        let again = submit(&s.root, &s.project, &ids[1..2], Some(106))
            .await
            .unwrap();
        assert_eq!(again.alone, vec![ids[1].clone()]);
    }

    #[tokio::test]
    async fn a_failed_or_tampered_bundle_requeues_its_pages() {
        let (s, ids) = Server::new(&[1, 2]);
        let bundle_id = submit(&s.root, &s.project, &ids, Some(106))
            .await
            .unwrap()
            .bundles
            .remove(0);
        let spool = s.project.join("results/1");
        std::fs::create_dir_all(&spool).unwrap();
        // Not assimilated yet: an error, nothing changes.
        assert!(split(&s.root, &spool, &ids[0]).is_err());
        let spool = returned(&s, &bundle_id, vec![]).await;
        // Changed text bytes: that page is rejected, and only that one.
        let [_, t, _, e, _] = spool_names(&bundle_id);
        let mut texts = std::fs::read(spool.join(&t)).unwrap();
        texts[0] = b'P';
        std::fs::write(spool.join(&t), &texts).unwrap();
        assert!(
            matches!(split(&s.root, &spool, &ids[0]).unwrap(), PageOutput::Failed(w) if w.contains("rejected"))
        );
        assert!(matches!(
            split(&s.root, &spool, &ids[1]).unwrap(),
            PageOutput::Ok { .. }
        ));
        // A result for another bundle fails every page, rather than holding them.
        let [r, ..] = spool_names(&bundle_id);
        let good = std::fs::read(spool.join(&r)).unwrap();
        let mut results: Results = serde_json::from_slice(&good).unwrap();
        results.bundle_id = "0".repeat(64);
        std::fs::write(spool.join(&r), serde_json::to_vec(&results).unwrap()).unwrap();
        for id in &ids {
            assert!(
                matches!(split(&s.root, &spool, id).unwrap(), PageOutput::Failed(w) if w.contains("rejected"))
            );
        }
        std::fs::write(spool.join(&r), good).unwrap();
        // A terminal BOINC failure fails every page.
        std::fs::write(spool.join(e), b"").unwrap();
        for id in &ids {
            assert!(matches!(
                split(&s.root, &spool, id).unwrap(),
                PageOutput::Failed(_)
            ));
        }
    }

    #[tokio::test]
    async fn spool_out_writes_a_single_page_spool_or_the_requeued_marker() {
        use crate::handoff::{get_spool, put_spool, Spool, Spooled};
        let (s, ids) = Server::new(&[1, 2]);
        let bundle_id = submit(&s.root, &s.project, &ids, Some(106))
            .await
            .unwrap()
            .bundles
            .remove(0);
        let spool = returned(&s, &bundle_id, vec![2]).await;
        let container = usnm_store::open(s.project.join("container").to_str().unwrap()).unwrap();
        let store = container.as_ref();
        assert_eq!(
            put_spool(store, Some(&s.root), &spool, &ids[0], Some(7), None)
                .await
                .unwrap(),
            Spooled::Files(3)
        );
        assert!(matches!(
            put_spool(store, Some(&s.root), &spool, &ids[1], Some(7), None)
                .await
                .unwrap(),
            Spooled::Requeued(_)
        ));
        // The hand-off side sees page 1 as an ordinary single-page spool, from the bundle's host.
        let down = s.project.join("down");
        assert_eq!(
            get_spool(store, &ids[0], &down).await.unwrap(),
            Spool::Files(Some(7))
        );
        let manifest: ResultManifest = serde_json::from_slice(
            &std::fs::read(down.join(format!("usnm_{}__file_result.json", ids[0]))).unwrap(),
        )
        .unwrap();
        let text = std::fs::read(down.join(format!("usnm_{}__file_text.txt", ids[0]))).unwrap();
        let alto = std::fs::read(down.join(format!("usnm_{}__file_layout.xml", ids[0]))).unwrap();
        manifest
            .matches(&load(&s.root, &ids[0]).unwrap().job, &text, &alto)
            .unwrap();
        // Page 2 has only the marker, until its own unit's result arrives.
        assert_eq!(
            get_spool(store, &ids[1], &s.project.join("down2"))
                .await
                .unwrap(),
            Spool::Requeued
        );
        // Without the server root (the old step), a bundled page has no spool of its own.
        assert!(put_spool(store, None, &spool, &ids[0], None, None)
            .await
            .is_err());
    }

    #[tokio::test]
    async fn a_single_page_retry_assimilated_without_its_outputs_settles_as_a_terminal_failure() {
        // #2518: the page failed in its bundle, went alone, and BOINC assimilated its own unit
        // with only layout.xml.
        let (s, ids) = Server::new(&[1, 2]);
        let bundle_id = submit(&s.root, &s.project, &ids, Some(106))
            .await
            .unwrap()
            .bundles
            .remove(0);
        let spool = returned(&s, &bundle_id, vec![2]).await;
        let PageOutput::Failed(why) = split(&s.root, &spool, &ids[1]).unwrap() else {
            panic!("page 2 failed")
        };
        requeue(&s.root, &ids[1], &why).unwrap();
        // Still reserved: nothing to settle yet.
        let own = s.project.join("results/2");
        std::fs::create_dir_all(&own).unwrap();
        let wu = format!("usnm_{}", ids[1]);
        let [result, text, layout, error, none] = crate::handoff::spool_names(&wu).map(|(n, _)| n);
        std::fs::write(own.join(&layout), b"<alto/>").unwrap();
        assert!(settle_missing_output(&s.root, &own, &ids[1]).is_err());
        submit(&s.root, &s.project, &ids[1..2], Some(106))
            .await
            .unwrap();
        // A bundled page is never settled here.
        assert!(settle_missing_output(&s.root, &spool, &ids[0]).is_err());
        // An empty directory is not the unit's spool.
        let empty = s.project.join("results/3");
        std::fs::create_dir_all(&empty).unwrap();
        assert!(settle_missing_output(&s.root, &empty, &ids[1]).is_err());
        assert!(!empty.join(&none).exists());
        // Every output there: nothing is missing.
        for name in [&result, &text] {
            std::fs::write(own.join(name), b"x").unwrap();
        }
        assert!(settle_missing_output(&s.root, &own, &ids[1]).is_err());
        std::fs::remove_file(own.join(&result)).unwrap();
        std::fs::remove_file(own.join(&text)).unwrap();
        // BOINC's own terminal marker: collect that as it is.
        std::fs::write(own.join(&error), b"0x2\n").unwrap();
        assert!(settle_missing_output(&s.root, &own, &ids[1]).is_err());
        std::fs::remove_file(own.join(&error)).unwrap();
        // Only layout.xml: the marker is written, and nothing else changes.
        let before =
            std::fs::read(crate::dir(&s.root, &ids[1]).unwrap().join("record.json")).unwrap();
        let marker = own.join(&none);
        assert_eq!(
            settle_missing_output(&s.root, &own, &ids[1]).unwrap(),
            Settled::Marked(marker.clone())
        );
        assert_eq!(std::fs::read(&marker).unwrap(), SETTLED_NOTE.as_bytes());
        assert_eq!(std::fs::read(own.join(&layout)).unwrap(), b"<alto/>");
        assert_eq!(
            std::fs::read(crate::dir(&s.root, &ids[1]).unwrap().join("record.json")).unwrap(),
            before
        );
        // Again: nothing changes.
        assert_eq!(
            settle_missing_output(&s.root, &own, &ids[1]).unwrap(),
            Settled::Already(marker)
        );
        // The hand-off collect then takes it as a unit that returned no files.
        let terminal = crate::TerminalFailure::from_marker(None);
        assert!(terminal.no_output_files);
    }
}
