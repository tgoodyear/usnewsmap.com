//! Server side, at `spool-out`: a bundled page's share of its bundle's assimilated result.
//!
//! Stock `batch_collect_assimilator` writes the bundle's files as
//! `usnm_ocrb_<bundle>__file_{results.json,texts,layouts}` (or `_error`, `_no_output_files`).
//! For one page, [`split`] gives either the page's standard `result.json`, `text.txt` and
//! `layout.xml`, checked against its job, or why it has none. [`requeue`] then puts a page
//! that has none back to `reserved`, out of the bundle, so the next tick submits it again:
//! alone if it failed by itself, or in one more bundle if the whole bundle failed.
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

/// What a bundled page's share of its bundle's result is.
#[derive(Debug)]
pub enum Share {
    /// The page's own entry in a readable result for its bundle: its outputs, or why it alone
    /// failed. A page that failed this way is the suspect, and goes alone from then on.
    Page(PageOutput),
    /// Why the bundle failed as a whole: its workunit failed or returned nothing on BOINC, or
    /// its result was unreadable or rejected. Every page fails with it, and none is a suspect.
    Bundle(String),
}

/// How a bundled page failed, for [`requeue`].
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Failure {
    /// The page failed by itself in a bundle whose result was otherwise good.
    Page,
    /// The whole bundle failed.
    Bundle,
}

/// Page `id`'s share of its bundle's result in `spool`: its outputs, why it alone has none,
/// or why the whole bundle failed. Fails only when the page isn't bundled or the bundle
/// hasn't been assimilated.
pub fn split(root: &Path, spool: &Path, id: &str) -> anyhow::Result<Share> {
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
        return Ok(Share::Bundle(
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
                return Ok(Share::Bundle(format!(
                    "the bundle's result is unreadable: {e:#}"
                )))
            }
        };
    // A result that lists none of the bundle's pages says nothing about any one of them.
    let listed = |id: &str| results.pages.iter().any(|p| p.job_id == id);
    if !bundle.pages.iter().any(|p| listed(&p.job.id)) {
        return Ok(Share::Bundle(
            "the bundle's result lists none of its pages".into(),
        ));
    }
    // Every page's outputs are in these two files, so a bad file is no page's own failure.
    for (path, max) in [(&texts, MAX_TEXTS), (&layouts, MAX_LAYOUTS)] {
        if let Err(e) = open_shared(path, max) {
            return Ok(Share::Bundle(format!(
                "the bundle's outputs are unreadable: {e:#}"
            )));
        }
    }
    // Only this page's ranges are read: each page's spool-out runs on its own.
    let output = results.page_by(
        &bundle,
        &record.job,
        |s| read_range(&texts, MAX_TEXTS, s),
        |s| read_range(&layouts, MAX_LAYOUTS, s),
    );
    // A result for another bundle, another version or too many pages fails every page (and
    // so requeues it), as an unreadable one does: the bundle won't get better.
    Ok(match output {
        Ok(output) => Share::Page(output),
        Err(e) => Share::Bundle(format!("the bundle's result is rejected: {e:#}")),
    })
}

/// The regular file at `path` (at most `max` bytes) and its length.
fn open_shared(path: &Path, max: usize) -> anyhow::Result<(std::fs::File, u64)> {
    ensure!(
        std::fs::symlink_metadata(path)?.file_type().is_file(),
        "not a regular file"
    );
    let f = std::fs::File::open(path)?;
    let len = f.metadata()?.len();
    ensure!(len <= max as u64, "file over size limit");
    Ok((f, len))
}

/// `slice` of the file at `path` (at most `max` bytes in all), without reading the rest.
fn read_range(path: &Path, max: usize, slice: Slice) -> anyhow::Result<Vec<u8>> {
    use std::io::{Read, Seek, SeekFrom};
    let (mut f, len) = open_shared(path, max)?;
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

/// What [`requeue`] did with a page.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Requeued {
    /// The bundle it left.
    pub bundle: String,
    /// Whether it goes alone from now on, rather than in one more bundle.
    pub alone: bool,
}

/// Where a requeued page goes next, for messages.
pub fn next_step(alone: bool) -> &'static str {
    if alone {
        "alone"
    } else {
        "for one more bundle"
    }
}

/// How long [`requeue`] waits for a state directory that another process is changing. A job that
/// still can't be requeued is returned with a later batch. Short, because a batch of 100 jobs, each
/// waiting twice (once beside others, once alone), has to end well within its step's time limit.
const REQUEUE_WAIT: std::time::Duration = std::time::Duration::from_secs(5);

/// Puts bundled page `id` back to `reserved`, out of its bundle. A page that failed by itself
/// (`Failure::Page`) is marked `unbundled`, so it is only ever submitted alone. A page whose
/// whole bundle failed (`Failure::Bundle`) is not a suspect: it is marked `left_bundle` and may
/// join one more bundle; if it had left one that way before, it is marked `unbundled` too, so
/// one bad page can't keep breaking bundles. Jobs are returned side by side, and new ones are
/// submitted meanwhile, so it waits up to [`REQUEUE_WAIT`] for the state directory's lock.
pub fn requeue(root: &Path, id: &str, why: &str, failure: Failure) -> anyhow::Result<Requeued> {
    let _lock = Lock::take_within(root, REQUEUE_WAIT)?;
    let mut record = load(root, id)?;
    let bundle = record.bundle.clone().context("job is not in a bundle")?;
    ensure!(
        record.stage == Stage::Submitted,
        "only a submitted bundled page can be requeued"
    );
    record.stage = Stage::Reserved;
    record.bundle = None;
    let alone = failure == Failure::Page || record.left_bundle.is_some();
    if alone {
        record.unbundled = Some(bundle.clone());
    } else {
        record.left_bundle = Some(bundle.clone());
    }
    record.error = Some(format!(
        "failed in bundle {bundle}: {why}; requeued {}",
        next_step(alone)
    ));
    save(root, &record)?;
    Ok(Requeued { bundle, alone })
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

/// The text of the `_no_output_files` marker the server writes for an exact-only job (#2600),
/// for audit. As for [`SETTLED_NOTE`], only the marker's name counts.
pub const EXACT_ONLY_NOTE: &str =
    "written by usnm-boinc on the server: the job id hashes the exact score, which workers built before #2574 read another way, so no worker can run it; settled as failed for an exact-identity retry (#2600)\n";

/// Settles reserved exact-only job `id` (#2600) without a workunit, for a caller that holds
/// the root's lock: writes `usnm_<id>_no_output_files` in the project's `results/0` spool
/// directory (made if missing; the scheduler and `spool-out` take only a spool under
/// `results/`), the marker BOINC leaves for a unit that returned no files. The inventory then
/// reports that directory as the job's failed spool, and `spool-out` and the hand-off `collect` mark the
/// job `failed`, as for a single-page unit that failed for good; `--dead-letter-failed` then
/// dead-letters it and `controller-retry --reason exact-identity` can retry it under an id
/// workers accept. The record stays `reserved`, so a later submit finds the marker and does
/// nothing. Returns whether it wrote the marker.
pub(crate) fn settle_exact_only(project: &Path, record: &crate::Record) -> anyhow::Result<bool> {
    let id = &record.job.id;
    ensure!(
        record.settles_exact_only()?,
        "job {id} is not an exact-only job off the work queues; it is not settled"
    );
    settle_unsent(project, record, EXACT_ONLY_NOTE)
}

/// [`settle_exact_only`] for a job off the work queues that the server's checks refuse for a
/// lasting `reason` and the controller gave up (`gate::give_up`). The marker an earlier reservation
/// under the same id left is replaced: collect refuses it, so the job would never settle.
pub(crate) fn settle_refused(
    project: &Path,
    record: &crate::Record,
    reason: &str,
) -> anyhow::Result<bool> {
    ensure!(
        record.settles_unsent(),
        "job {} is a retry or came off no work queue; it is not settled",
        record.job.id
    );
    ensure!(
        !record.was_bundled(),
        "job {} had a workunit in a bundle; it is not settled",
        record.job.id
    );
    let stamp = &record.stamp;
    let note = format!("{REFUSED_NOTE}{reason}{REFUSED_STAMP}{stamp}{REFUSED_END}");
    if settle_unsent(project, record, &note)? {
        return Ok(true);
    }
    let marker = unsent_marker(project, &record.job.id);
    let old = refused_before(&std::fs::read(&marker)?, record);
    if old {
        crate::atomic(&marker, note.as_bytes())?;
    }
    Ok(old)
}

/// The text of the `_no_output_files` marker of a job that was given up ([`settle_refused`]),
/// around the reason of the last refusal. The journal's error comes from it
/// ([`refusal_reason`]), and `archive_history.py` knows the marker by its start.
const REFUSED_NOTE: &str =
    "written by usnm-boinc on the server: its job checks refused the job every time, last because ";
const REFUSED_STAMP: &str = "; reservation ";
const REFUSED_END: &str = "; settled as failed without a workunit\n";

/// Why the server's checks refused a job, from the text of its `_no_output_files` marker. None
/// for the marker of a job that had a workunit, or of an exact-only one.
pub(crate) fn refusal_reason(marker: &[u8]) -> Option<String> {
    Some(refusal(marker)?.0.replace(char::is_control, " "))
}

/// The reason in the marker of a job that was given up, and the stamp of the reservation that was
/// refused.
fn refusal(marker: &[u8]) -> Option<(&str, Option<&str>)> {
    let text = std::str::from_utf8(marker)
        .ok()?
        .strip_prefix(REFUSED_NOTE)?;
    let text = text.strip_suffix(REFUSED_END).unwrap_or(text);
    Some(match text.rsplit_once(REFUSED_STAMP) {
        Some((reason, stamp)) => (reason, Some(stamp)),
        None => (text, None),
    })
}

/// Whether the marker is of a job that was given up under another reservation than `record`'s. A
/// page reserved again can get the same job id, while the server still has the old marker.
pub(crate) fn refused_before(marker: &[u8], record: &crate::Record) -> bool {
    refusal(marker).is_some_and(|(_, stamp)| stamp.is_some_and(|s| s != record.stamp))
}

fn unsent_marker(project: &Path, id: &str) -> std::path::PathBuf {
    project.join(format!("results/0/usnm_{id}_no_output_files"))
}

fn settle_unsent(project: &Path, record: &crate::Record, note: &str) -> anyhow::Result<bool> {
    let id = &record.job.id;
    ensure!(
        record.stage == Stage::Reserved && record.bundle.is_none(),
        "job {id} is not a reserved page out of any bundle"
    );
    let results = project.join("results");
    ensure!(
        results.is_dir(),
        "no results directory in {}",
        project.display()
    );
    std::fs::create_dir_all(results.join("0"))?;
    let marker = unsent_marker(project, id);
    if marker.try_exists()? {
        return Ok(false);
    }
    crate::atomic(&marker, note.as_bytes())?;
    Ok(true)
}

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
        let Share::Page(PageOutput::Ok { result, text, .. }) =
            split(&s.root, &spool, &ids[0]).unwrap()
        else {
            panic!("page 1 should be ok")
        };
        let manifest: ResultManifest = serde_json::from_slice(&result).unwrap();
        assert_eq!(manifest.job_id, ids[0]);
        assert_eq!(text, b"page1");
        let Share::Page(PageOutput::Failed(why)) = split(&s.root, &spool, &ids[1]).unwrap() else {
            panic!("page 2 failed")
        };
        assert_eq!(
            requeue(&s.root, &ids[1], &why, Failure::Page).unwrap(),
            Requeued {
                bundle: bundle_id.clone(),
                alone: true
            }
        );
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
            Share::Page(PageOutput::Ok { .. })
        ));
        let Share::Page(PageOutput::Failed(why)) = split(&s.root, &spool, &ids[1]).unwrap() else {
            panic!("page 2 ran past the limit")
        };
        assert_eq!(
            requeue(&s.root, &ids[1], &why, Failure::Page).unwrap(),
            Requeued {
                bundle: bundle_id.clone(),
                alone: true
            }
        );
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
    async fn a_requeue_waits_for_the_process_that_holds_the_state_directory() {
        let (s, ids) = Server::new(&[1, 2]);
        submit(&s.root, &s.project, &ids, Some(106)).await.unwrap();
        let owner = Lock::take(&s.root).unwrap();
        let (root, id) = (s.root.clone(), ids[0].clone());
        let waiting =
            std::thread::spawn(move || requeue(&root, &id, "failed", Failure::Page).unwrap());
        std::thread::sleep(std::time::Duration::from_millis(300));
        assert!(!waiting.is_finished());
        assert!(load(&s.root, &ids[0]).unwrap().bundle.is_some());
        drop(owner);
        waiting.join().unwrap();
        let record = load(&s.root, &ids[0]).unwrap();
        assert_eq!(record.stage, Stage::Reserved);
        assert!(record.unbundled.is_some());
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
            matches!(split(&s.root, &spool, &ids[0]).unwrap(), Share::Page(PageOutput::Failed(w)) if w.contains("rejected"))
        );
        assert!(matches!(
            split(&s.root, &spool, &ids[1]).unwrap(),
            Share::Page(PageOutput::Ok { .. })
        ));
        // A result for another bundle fails every page, rather than holding them.
        let [r, ..] = spool_names(&bundle_id);
        let good = std::fs::read(spool.join(&r)).unwrap();
        let mut results: Results = serde_json::from_slice(&good).unwrap();
        results.bundle_id = "0".repeat(64);
        std::fs::write(spool.join(&r), serde_json::to_vec(&results).unwrap()).unwrap();
        for id in &ids {
            assert!(
                matches!(split(&s.root, &spool, id).unwrap(), Share::Bundle(w) if w.contains("rejected"))
            );
        }
        std::fs::write(spool.join(&r), good).unwrap();
        // So does a shared output file that can't be used: here, one over its size limit.
        let [_, t, l, ..] = spool_names(&bundle_id);
        for (name, max) in [(t, MAX_TEXTS), (l, MAX_LAYOUTS)] {
            let good = std::fs::read(spool.join(&name)).unwrap();
            let file = std::fs::File::create(spool.join(&name)).unwrap();
            file.set_len(max as u64 + 1).unwrap();
            for id in &ids {
                assert!(
                    matches!(split(&s.root, &spool, id).unwrap(), Share::Bundle(w) if w.contains("size limit"))
                );
            }
            std::fs::write(spool.join(&name), good).unwrap();
        }
        // A terminal BOINC failure fails every page.
        std::fs::write(spool.join(e), b"").unwrap();
        for id in &ids {
            assert!(matches!(
                split(&s.root, &spool, id).unwrap(),
                Share::Bundle(_)
            ));
        }
    }

    #[tokio::test]
    async fn a_page_whose_whole_bundle_failed_joins_one_more_bundle_then_goes_alone() {
        use crate::handoff::{put_spool, Spooled};
        let (s, ids) = Server::new(&[1, 2, 3]);
        let container = usnm_store::open(s.project.join("container").to_str().unwrap()).unwrap();
        let store = container.as_ref();
        let spool = s.project.join("results/0");
        std::fs::create_dir_all(&spool).unwrap();
        // The bundle's workunit failed on BOINC (cancelled, or a client error): no page is a
        // suspect, so each may join one more bundle.
        let first = submit(&s.root, &s.project, &ids[..2], Some(106))
            .await
            .unwrap()
            .bundles
            .remove(0);
        std::fs::write(spool.join(&spool_names(&first)[3]), b"").unwrap();
        for id in &ids[..2] {
            assert!(matches!(
                put_spool(store, Some(&s.root), &spool, id, None, None)
                    .await
                    .unwrap(),
                Spooled::Requeued { alone: false, .. }
            ));
            let r = load(&s.root, id).unwrap();
            assert_eq!(
                (r.stage, r.bundle, r.unbundled, r.left_bundle.as_deref()),
                (Stage::Reserved, None, None, Some(first.as_str()))
            );
        }
        let out = submit(
            &s.root,
            &s.project,
            &[ids[0].clone(), ids[2].clone()],
            Some(106),
        )
        .await
        .unwrap();
        assert_eq!((out.alone.len(), out.bundles.len()), (0, 1));
        let second = out.bundles[0].clone();
        assert_eq!(load(&s.root, &ids[0]).unwrap().bundle, Some(second.clone()));
        // Its second bundle fails as a whole too (here, a result that names another bundle):
        // the page goes alone from then on, while a page in its first bundle may still join one.
        assert_eq!(returned(&s, &second, vec![]).await, spool);
        let [r, ..] = spool_names(&second);
        let mut results: Results =
            serde_json::from_slice(&std::fs::read(spool.join(&r)).unwrap()).unwrap();
        results.bundle_id = "0".repeat(64);
        std::fs::write(spool.join(&r), serde_json::to_vec(&results).unwrap()).unwrap();
        for id in [&ids[0], &ids[2]] {
            assert!(matches!(
                split(&s.root, &spool, id).unwrap(),
                Share::Bundle(w) if w.contains("rejected")
            ));
        }
        assert!(matches!(
            put_spool(store, Some(&s.root), &spool, &ids[0], None, None)
                .await
                .unwrap(),
            Spooled::Requeued { alone: true, .. }
        ));
        let r = load(&s.root, &ids[0]).unwrap();
        assert_eq!(
            (r.stage, r.unbundled.as_deref(), r.left_bundle.as_deref()),
            (Stage::Reserved, Some(second.as_str()), Some(first.as_str()))
        );
        assert!(r.error.unwrap().ends_with("requeued alone"));
        let again = submit(&s.root, &s.project, &ids[..1], Some(106))
            .await
            .unwrap();
        assert_eq!((again.alone, again.bundles), (vec![ids[0].clone()], vec![]));
    }

    #[tokio::test]
    async fn the_same_pages_never_make_the_bundle_they_left_again() {
        let (s, ids) = Server::new(&[1, 2, 3]);
        let first = submit(&s.root, &s.project, &ids, Some(106))
            .await
            .unwrap()
            .bundles
            .remove(0);
        for id in &ids {
            requeue(&s.root, id, "cancelled", Failure::Bundle).unwrap();
        }
        // The next tick claims the same three pages in the same order: the last goes alone,
        // so the other two make a bundle with an id of its own.
        let again = submit(&s.root, &s.project, &ids, Some(106)).await.unwrap();
        assert_eq!(again.alone, vec![ids[2].clone()]);
        assert_eq!(again.bundles.len(), 1);
        assert_ne!(again.bundles[0], first);
        for id in &ids[..2] {
            let r = load(&s.root, id).unwrap();
            assert_eq!(r.bundle.as_ref(), Some(&again.bundles[0]));
        }
        // Two pages that left a bundle of two have no other bundle to make: both go alone.
        let (s, ids) = Server::new(&[1, 2]);
        submit(&s.root, &s.project, &ids, Some(106)).await.unwrap();
        for id in &ids {
            requeue(&s.root, id, "cancelled", Failure::Bundle).unwrap();
        }
        let mut again = submit(&s.root, &s.project, &ids, Some(106)).await.unwrap();
        again.alone.sort();
        let mut both = ids.to_vec();
        both.sort();
        assert_eq!((again.alone, again.bundles), (both, vec![]));
    }

    #[tokio::test]
    async fn a_page_that_failed_by_itself_stays_alone_even_after_leaving_a_failed_bundle() {
        let (s, ids) = Server::new(&[1, 2, 3]);
        let mut r = load(&s.root, &ids[1]).unwrap();
        r.left_bundle = Some("b".repeat(64));
        save(&s.root, &r).unwrap();
        let bundle_id = submit(&s.root, &s.project, &ids, Some(106))
            .await
            .unwrap()
            .bundles
            .remove(0);
        let spool = returned(&s, &bundle_id, vec![2]).await;
        let Share::Page(PageOutput::Failed(why)) = split(&s.root, &spool, &ids[1]).unwrap() else {
            panic!("page 2 failed by itself")
        };
        requeue(&s.root, &ids[1], &why, Failure::Page).unwrap();
        let r = load(&s.root, &ids[1]).unwrap();
        assert_eq!(
            (r.unbundled.as_deref(), r.left_bundle),
            (Some(bundle_id.as_str()), Some("b".repeat(64)))
        );
        assert!(r.error.unwrap().ends_with("requeued alone"));
    }

    #[tokio::test]
    async fn a_result_that_lists_none_of_its_pages_fails_the_bundle_and_a_missing_entry_its_page() {
        let (s, ids) = Server::new(&[1, 2]);
        let bundle_id = submit(&s.root, &s.project, &ids, Some(106))
            .await
            .unwrap()
            .bundles
            .remove(0);
        let spool = returned(&s, &bundle_id, vec![]).await;
        let path = spool.join(&spool_names(&bundle_id)[0]);
        let mut results: Results = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
        results.pages.retain(|p| p.job_id == ids[0]);
        std::fs::write(&path, serde_json::to_vec(&results).unwrap()).unwrap();
        assert!(matches!(
            split(&s.root, &spool, &ids[0]).unwrap(),
            Share::Page(PageOutput::Ok { .. })
        ));
        assert!(matches!(
            split(&s.root, &spool, &ids[1]).unwrap(),
            Share::Page(PageOutput::Failed(w)) if w.contains("no entry")
        ));
        // Only a page of some other bundle, then no page at all.
        results.pages[0].job_id = "f".repeat(64);
        for _ in 0..2 {
            std::fs::write(&path, serde_json::to_vec(&results).unwrap()).unwrap();
            for id in &ids {
                assert!(matches!(
                    split(&s.root, &spool, id).unwrap(),
                    Share::Bundle(w) if w.contains("lists none of its pages")
                ));
            }
            results.pages.clear();
        }
    }

    #[test]
    fn a_record_without_left_bundle_still_loads_and_none_is_not_written() {
        // Records written before `left_bundle` existed have no such key.
        let (s, ids) = Server::new(&[1]);
        let path = crate::dir(&s.root, &ids[0]).unwrap().join("record.json");
        let mut json: serde_json::Value =
            serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
        assert!(json.get("left_bundle").is_none());
        json["unbundled"] = serde_json::Value::String("b".repeat(64));
        std::fs::write(&path, serde_json::to_vec(&json).unwrap()).unwrap();
        let r = load(&s.root, &ids[0]).unwrap();
        assert_eq!(
            (r.unbundled.as_deref(), r.left_bundle),
            (Some("b".repeat(64).as_str()), None)
        );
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
            Spooled::Requeued { alone: true, .. }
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
        let Share::Page(PageOutput::Failed(why)) = split(&s.root, &spool, &ids[1]).unwrap() else {
            panic!("page 2 failed")
        };
        requeue(&s.root, &ids[1], &why, Failure::Page).unwrap();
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

    /// The hand-off collect of job `id` from spool `spool`: the job is failed for good, with
    /// no output files, as for a single-page unit BOINC assimilated without them.
    async fn collected_as_no_output(s: &Server, spool: &Path, id: &str) {
        let curated = usnm_store::open(s.project.join("curated").to_str().unwrap()).unwrap();
        let out = usnm_store::open(s.project.join("out").to_str().unwrap()).unwrap();
        let error = crate::collect(&s.root, spool, id, curated.as_ref(), out.as_ref())
            .await
            .unwrap_err();
        assert!(error.is::<crate::TerminalRecorded>(), "{error:#}");
        let r = load(&s.root, id).unwrap();
        assert_eq!(r.stage, Stage::Failed);
        assert_eq!(r.terminal, Some(crate::TerminalFailure::from_marker(None)));
    }

    #[tokio::test]
    async fn an_exact_only_page_that_fails_in_its_bundle_is_settled_not_requeued() {
        // #2600: bundled before the server knew, its page fails on every worker built before
        // #2574. Requeued, it would fail alone too; it is settled as failed instead.
        use crate::handoff::{get_spool, put_spool, Spool, Spooled};
        let (s, ids) = Server::new(&[1]);
        let exact = s.exact(2);
        let bundle_id = {
            let _lock = Lock::take(&s.root).unwrap();
            let pages = [ids[0].clone(), exact.clone()];
            crate::bundle::submit::submit_bundle_locked(&s.root, &s.project, &pages, 106, false)
                .await
                .unwrap()
        };
        let spool = returned(&s, &bundle_id, vec![2]).await;
        let container = usnm_store::open(s.project.join("container").to_str().unwrap()).unwrap();
        let store = container.as_ref();
        assert_eq!(
            put_spool(store, Some(&s.root), &spool, &exact, None, None)
                .await
                .unwrap(),
            Spooled::Files(1)
        );
        // The server journal is not requeued: no single-page unit follows.
        let r = load(&s.root, &exact).unwrap();
        assert_eq!(
            (r.stage, r.bundle.as_deref(), r.unbundled),
            (Stage::Submitted, Some(bundle_id.as_str()), None)
        );
        assert!(!store
            .exists(&format!("spool/{exact}/{}", crate::handoff::REQUEUED))
            .await
            .unwrap());
        let down = s.project.join("down");
        assert_eq!(
            get_spool(store, &exact, &down).await.unwrap(),
            Spool::Files(None)
        );
        let marker =
            std::fs::read_to_string(down.join(format!("usnm_{exact}_no_output_files"))).unwrap();
        assert!(marker.starts_with(EXACT_ONLY_NOTE), "{marker}");
        collected_as_no_output(&s, &down, &exact).await;
        // The bundle's other page publishes as before.
        assert_eq!(
            put_spool(store, Some(&s.root), &spool, &ids[0], None, None)
                .await
                .unwrap(),
            Spooled::Files(3)
        );
    }

    #[tokio::test]
    async fn a_reserved_exact_only_page_is_settled_without_a_workunit() {
        // #2600: reserved, alone or requeued out of a bundle before this change, it is never
        // given to BOINC. The marker in `results/0` is what the inventory reports as its spool.
        let (s, ids) = Server::new(&[1]);
        let (alone, requeued) = (s.exact(2), s.exact(3));
        let mut r = load(&s.root, &requeued).unwrap();
        r.unbundled = Some("b".repeat(64));
        save(&s.root, &r).unwrap();
        // No results directory: nothing is written and the step fails, submitting nothing.
        assert!(
            submit(&s.root, &s.project, std::slice::from_ref(&alone), Some(106))
                .await
                .is_err()
        );
        assert!(s.calls().is_empty());
        let results = s.project.join("results");
        std::fs::create_dir_all(&results).unwrap();
        let spool = results.join("0");
        for id in [&alone, &requeued] {
            let out = submit(&s.root, &s.project, std::slice::from_ref(id), Some(106))
                .await
                .unwrap();
            assert_eq!(out.alone, vec![id.clone()]);
            let marker = spool.join(format!("usnm_{id}_no_output_files"));
            assert_eq!(std::fs::read(&marker).unwrap(), EXACT_ONLY_NOTE.as_bytes());
            assert_eq!(load(&s.root, id).unwrap().stage, Stage::Reserved);
            // Again: the marker is there and nothing changes.
            crate::submit::submit(&s.root, &s.project, id)
                .await
                .unwrap();
            assert_eq!(std::fs::read(&marker).unwrap(), EXACT_ONLY_NOTE.as_bytes());
        }
        assert!(s.calls().is_empty());
        // Beside other pages, it goes alone and the rest still make a bundle.
        let (more, other) = (s.exact(4), s.plain(5));
        let out = submit(
            &s.root,
            &s.project,
            &[ids[0].clone(), more.clone(), other],
            Some(106),
        )
        .await
        .unwrap();
        assert_eq!((out.alone, out.bundles.len()), (vec![more.clone()], 1));
        let calls = s.calls();
        assert_eq!(calls.len(), 1);
        assert!(!calls[0].contains(&more));
        // The hand-off collect then fails it for good, as a unit with no output files.
        for id in [&alone, &requeued, &more] {
            collected_as_no_output(&s, &spool, id).await;
        }
    }

    #[tokio::test]
    async fn a_refused_page_that_is_given_up_goes_as_a_unit_without_output() {
        use crate::gate::{give_up, refuse, Mode, Settings};
        let (s, ids) = Server::new(&[1, 2, 3]);
        std::fs::create_dir_all(s.project.join("results")).unwrap();
        let spool = s.project.join("results/0");
        let marker = |id: &str| spool.join(format!("usnm_{id}_no_output_files"));
        let on = Settings {
            untested: Mode::On,
            ..Settings::OFF
        };
        // Jobs off a work queue, as the refill worker's are.
        for id in [&ids[0], &ids[2]] {
            let mut r = load(&s.root, id).unwrap();
            r.ledger = Some(crate::LedgerRow::from_queued(&r.queued().unwrap()));
            save(&s.root, &r).unwrap();
        }
        // A job no check refused is left alone.
        give_up(&s.root, &s.project, &ids[0]).unwrap();
        assert!(!spool.exists());
        let record = load(&s.root, &ids[0]).unwrap();
        assert!(refuse(&s.root, &record, Some(999), false, on).unwrap());
        // Twice, as after a run that stopped before its caller wrote it down.
        for _ in 0..2 {
            give_up(&s.root, &s.project, &ids[0]).unwrap();
            let note = std::fs::read_to_string(marker(&ids[0])).unwrap();
            assert!(note.contains("worker 999"), "{note}");
            assert_eq!(load(&s.root, &ids[0]).unwrap().stage, Stage::Reserved);
        }
        // No submit takes it any more, even one the checks would let through.
        assert!(refuse(&s.root, &record, Some(106), false, Settings::OFF).unwrap());
        // Its journal, and so its dead letter, has the reason, and no engine is said to have failed.
        for _ in 0..2 {
            collected_as_no_output(&s, &spool, &ids[0]).await;
            let error = load(&s.root, &ids[0]).unwrap().error.unwrap();
            assert!(
                error.starts_with("refused by the server's job checks")
                    && error.contains("worker 999"),
                "{error}"
            );
            assert!(error.chars().count() <= usnm_ocr_contract::message::MAX_ERROR_CHARS);
        }
        // A later reservation under the same id does not get that marker as its own result.
        let failed = load(&s.root, &ids[0]).unwrap();
        let mut again = failed.clone();
        (again.stage, again.error, again.terminal) = (Stage::Reserved, None, None);
        again.stamp = "a later reservation".to_owned();
        save(&s.root, &again).unwrap();
        let note = std::fs::read(marker(&ids[0])).unwrap();
        assert!(super::refused_before(&note, &again) && !super::refused_before(&note, &failed));
        let store = usnm_store::open(s.project.join("curated").to_str().unwrap()).unwrap();
        let error = crate::collect(&s.root, &spool, &ids[0], store.as_ref(), store.as_ref());
        let error = error.await.unwrap_err().to_string();
        assert!(error.contains("an earlier reservation"), "{error}");
        assert_eq!(load(&s.root, &ids[0]).unwrap().stage, Stage::Reserved);
        // Given up too, it gets a marker of its own, and is collected. A unit's marker is left.
        assert!(super::settle_refused(&s.project, &again, "another reason").unwrap());
        assert!(!super::settle_refused(&s.project, &again, "a third reason").unwrap());
        let own = std::fs::read(marker(&ids[0])).unwrap();
        assert!(!super::refused_before(&own, &again));
        assert_eq!(
            super::refusal_reason(&own).as_deref(),
            Some("another reason")
        );
        collected_as_no_output(&s, &spool, &ids[0]).await;
        std::fs::write(marker(&ids[0]), "no output files for the unit").unwrap();
        assert!(!super::settle_refused(&s.project, &again, "no reason").unwrap());
        std::fs::write(marker(&ids[0]), &note).unwrap();
        save(&s.root, &failed).unwrap();
        let out = usnm_store::open(s.project.join("out").to_str().unwrap()).unwrap();
        let no_row = s.project.join("no-row");
        let put = crate::failed_result::put(out.as_ref(), &spool, &ids[0], &no_row).await;
        assert!(!put.unwrap());
        // One its plan could not dead-letter stays reserved, and so does one that went out.
        let mut cohort = load(&s.root, &ids[1]).unwrap();
        cohort.ledger = None;
        let mut sent = load(&s.root, &ids[2]).unwrap();
        for record in [&cohort, &sent] {
            save(&s.root, record).unwrap();
            assert!(refuse(&s.root, record, Some(999), false, on).unwrap());
        }
        sent.stage = Stage::Submitted;
        save(&s.root, &sent).unwrap();
        for id in &ids[1..] {
            give_up(&s.root, &s.project, id).unwrap();
            assert!(!marker(id).exists());
        }
        // Nor one that was taken out of a bundle, as the bundle's workunit was made.
        sent.stage = Stage::Reserved;
        for left_for_good in [true, false] {
            let bundle = Some("b".repeat(64));
            (sent.unbundled, sent.left_bundle) = match left_for_good {
                true => (bundle, None),
                false => (None, bundle),
            };
            save(&s.root, &sent).unwrap();
            assert!(refuse(&s.root, &sent, Some(999), false, on).unwrap());
            give_up(&s.root, &s.project, &ids[2]).unwrap();
            assert!(!crate::gate::given_up(&s.root, &sent).unwrap());
            assert!(super::settle_refused(&s.project, &sent, "no reason").is_err());
            assert!(!marker(&ids[2]).exists());
        }
    }

    /// The archive leaves the refusal where it is, and the job id says nothing of when the page
    /// was reserved.
    #[tokio::test]
    async fn a_page_reserved_again_is_not_refused_by_its_old_refusal() {
        use crate::gate::{give_up, given_up, is_refused, refuse, refused, Mode, Settings};
        let (s, ids) = Server::new(&[1]);
        let id = &ids[0];
        std::fs::create_dir_all(s.project.join("results")).unwrap();
        let marker = s
            .project
            .join(format!("results/0/usnm_{id}_no_output_files"));
        let on = Settings {
            untested: Mode::On,
            ..Settings::OFF
        };
        let mut record = load(&s.root, id).unwrap();
        record.ledger = Some(crate::LedgerRow::from_queued(&record.queued().unwrap()));
        save(&s.root, &record).unwrap();
        assert!(refuse(&s.root, &record, Some(999), false, on).unwrap());
        give_up(&s.root, &s.project, id).unwrap();
        assert!(given_up(&s.root, &record).unwrap() && is_refused(&s.root, &record).unwrap());
        assert_eq!(refused(&s.root).unwrap().len(), 1);
        // The archive took its record and its marker, and the page came again.
        std::fs::remove_file(&marker).unwrap();
        record.stamp = "20991231T000000000000Z".into();
        save(&s.root, &record).unwrap();
        assert!(!given_up(&s.root, &record).unwrap() && !is_refused(&s.root, &record).unwrap());
        assert!(refused(&s.root).unwrap().is_empty());
        give_up(&s.root, &s.project, id).unwrap();
        assert!(!marker.exists());
        // A refusal of its own counts, and it is not given up yet.
        assert!(refuse(&s.root, &record, Some(999), false, on).unwrap());
        assert!(is_refused(&s.root, &record).unwrap() && !given_up(&s.root, &record).unwrap());
        // It goes out once the checks let it.
        crate::submit::submit(&s.root, &s.project, id)
            .await
            .unwrap();
        assert_eq!(s.calls().len(), 1);
        assert_eq!(load(&s.root, id).unwrap().stage, Stage::Submitted);
    }

    #[tokio::test]
    async fn an_exact_only_page_of_an_explicit_cohort_is_refused_not_settled() {
        // #2600: no work queue, so its plan could not dead-letter it; a failed record would stop
        // the plan's tick. Its submit fails instead and it is neither settled nor submitted.
        let (s, _) = Server::new(&[1]);
        let id = s.exact(2);
        let mut r = load(&s.root, &id).unwrap();
        r.ledger = None;
        save(&s.root, &r).unwrap();
        let results = s.project.join("results");
        std::fs::create_dir_all(&results).unwrap();
        let error = crate::submit::submit(&s.root, &s.project, &id)
            .await
            .unwrap_err();
        assert!(
            format!("{error:#}").contains("came off no work queue"),
            "{error:#}"
        );
        assert!(!results.join("0").exists());
        assert!(s.calls().is_empty());
        assert_eq!(load(&s.root, &id).unwrap().stage, Stage::Reserved);
        assert!(
            crate::bundle::spool::settle_exact_only(&s.project.canonicalize().unwrap(), &r)
                .is_err()
        );
        // A retry has a ledger row even in a cohort's plan (#2626 review): it is refused too.
        let mut r = load(&s.root, &id).unwrap();
        let row = crate::LedgerRow::from_queued(&r.queued().unwrap());
        r.ledger = Some(row.clone());
        r.retry = Some(crate::retry::Retry {
            previous_job: "d".repeat(64),
            previous_attempt: 0,
            previous_workunit: format!("usnm_{}", "d".repeat(64)),
            previous_ledger: row,
            terminal: crate::TerminalFailure::from_marker(None),
            previous_error: "no output files".into(),
            app_version_num: 106,
            reviewed_reason: "test".into(),
            native: None,
            provenance: None,
        });
        // Submit and the bundle failure path ask the same question.
        assert!(!r.settles_exact_only().unwrap());
        assert!(
            crate::bundle::spool::settle_exact_only(&s.project.canonicalize().unwrap(), &r)
                .is_err()
        );
        assert!(!results.join("0").exists());
    }
}
