//! Independent OCR spot checks: replay a sampled job on a second trusted host and compare.
use super::{canonical_host, Config};
use crate::{atomic, gold, load, read, trust::Trust, Lock};
use anyhow::{ensure, Context};
use serde::{Deserialize, Serialize};
use std::{collections::BTreeSet, path::Path};
use tokio::process::Command;
use usnm_ocr_contract::boinc::{self, ResultManifest};

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Spot {
    job: String,
    image: String,
    source_host: u64,
    target_host: u64,
    workunit: String,
    stage: String,
}

pub(super) fn sample(id: &str, every: u64) -> anyhow::Result<bool> {
    ensure!(boinc::is_sha256(id) && every > 0, "invalid sampling inputs");
    Ok(u64::from_str_radix(&id[..16], 16)? % every == 0)
}

#[cfg(test)]
fn plan(id: &str, image: &str, host: u64, trust: &Trust) -> anyhow::Result<Spot> {
    ensure!(boinc::is_sha256(id), "invalid job id");
    ensure!(
        trust.refuse(image, Some(host)).is_none(),
        "source host is not trusted"
    );
    let target = trust
        .hosts
        .get(image)
        .into_iter()
        .flatten()
        .copied()
        .find(|h| *h != host && *h > 0)
        .context("a second trusted host for this exact image is required")?;
    Ok(Spot {
        job: id.into(),
        image: image.into(),
        source_host: host,
        target_host: target,
        workunit: format!("usnm_spot_{id}_{host}_{target}"),
        stage: "planned".into(),
    })
}

fn plan_job(id: &str, job: &boinc::Job, host: u64, trust: &Trust) -> anyhow::Result<Spot> {
    ensure!(boinc::is_sha256(id), "invalid job id");
    ensure!(
        trust.refuse_job(job, Some(host)).is_none(),
        "source job is outside calibrated host trust"
    );
    let target = trust
        .trusted_hosts_for_job(job)
        .into_iter()
        .find(|h| *h != host && *h > 0)
        .context("a second trusted host for this exact image is required")?;
    Ok(Spot {
        job: id.into(),
        image: job.engine.image.clone(),
        source_host: host,
        target_host: target,
        workunit: format!("usnm_spot_{id}_{host}_{target}"),
        stage: "planned".into(),
    })
}

fn spot_args(s: &Spot) -> Vec<String> {
    replay_args(&s.workunit, s.target_host)
}

/// `create_work`'s arguments for a one-result `usnm_ocr` unit named `workunit`, assigned to
/// `target_host`: the unit of a container spot check, replayed from the original's inputs.
pub(super) fn replay_args(workunit: &str, target_host: u64) -> Vec<String> {
    [
        "--appname".into(),
        "usnm_ocr".into(),
        "--wu_name".into(),
        workunit.to_owned(),
        "--wu_template".into(),
        "templates/usnm_ocr_in".into(),
        "--result_template".into(),
        "templates/usnm_ocr_out".into(),
        "--min_quorum".into(),
        "1".into(),
        "--target_nresults".into(),
        "1".into(),
        "--max_error_results".into(),
        "1".into(),
        "--max_total_results".into(),
        "1".into(),
        "--max_success_results".into(),
        "1".into(),
        "--target_host".into(),
        target_host.to_string(),
        "--rsc_fpops_est".into(),
        "1e12".into(),
        "--rsc_fpops_bound".into(),
        "1e14".into(),
        "--rsc_memory_bound".into(),
        "1610612736".into(),
        "--rsc_disk_bound".into(),
        "1073741824".into(),
        "--delay_bound".into(),
        "259200".into(),
        format!("{workunit}_page"),
        format!("{workunit}_request_json"),
    ]
    .into()
}

/// Sample existing OCR jobs, replay their unchanged inputs on a different trusted host.
/// The independent workunit name cannot replace the original canonical result.
pub async fn spot_submit(c: &Config, jobs: &Path, execute: bool) -> anyhow::Result<Vec<String>> {
    c.validate()?;
    let ids: Vec<String> = serde_json::from_slice(&read(jobs, 1 << 20)?)?;
    ensure!(ids.len() <= 10000, "too many candidate jobs");
    let ids: BTreeSet<_> = ids.into_iter().collect();
    let trust = Trust::load(&c.trust)?;
    let _lock = if execute {
        Some(Lock::take(&c.root)?)
    } else {
        None
    };
    let mut made = Vec::new();
    for id in ids {
        if !sample(&id, c.sample_every)? {
            continue;
        }
        let record = load(&c.jobs_root, &id)?;
        ensure!(
            record.job.engine.image == c.engine.image,
            "candidate worker image differs"
        );
        let host = canonical_host(c, &record.job.workunit()).await?;
        ensure!(
            trust.refuse_job(&record.job, Some(host)).is_none(),
            "source job is outside calibrated host trust"
        );
        let mut spot = plan_job(&id, &record.job, host, &trust)?;
        let path = c.root.join("spots").join(&id).join("submission.json");
        if path.exists() {
            let old: Spot = serde_json::from_slice(&read(&path, 4096)?)?;
            spot.stage.clone_from(&old.stage);
            ensure!(old == spot, "spot-check identity or host changed");
            ensure!(
                old.stage == "submitted",
                "spot submission uncertain; reconcile server before any retry"
            );
            continue;
        }
        if execute {
            // Gold uses the same exact active-XML assignment opt-in check.
            ensure!(
                gold::submit::assignment_enabled(&std::fs::read_to_string(
                    c.project.join("config.xml")
                )?)?,
                "spot-check assignment must be explicitly enabled by the operator"
            );
            stage_inputs(c, &record.job, &spot.workunit).await?;
            spot.stage = "submitting".into();
            atomic(&path, &serde_json::to_vec_pretty(&spot)?)?;
            let status = Command::new(c.project.join("bin/create_work"))
                .current_dir(&c.project)
                .args(spot_args(&spot))
                .status()
                .await?;
            ensure!(
                status.success(),
                "spot submission uncertain; inspect deterministic workunit name"
            );
            spot.stage = "submitted".into();
            atomic(&path, &serde_json::to_vec_pretty(&spot)?)?;
        }
        made.push(spot.workunit);
        if made.len() == c.max_spots {
            break;
        }
    }
    Ok(made)
}

async fn stage_inputs(c: &Config, job: &boinc::Job, workunit: &str) -> anyhow::Result<()> {
    let (scan, request) = job_inputs(&c.jobs_root, job)?;
    stage(&c.project, workunit, scan, request).await
}

/// The scan and the request.json bytes `jobs_root` holds for `job`, checked against it.
pub(super) fn job_inputs(jobs_root: &Path, job: &boinc::Job) -> anyhow::Result<(Vec<u8>, Vec<u8>)> {
    let input = crate::dir(jobs_root, &job.id)?;
    let request = read(&input.join("request.json"), boinc::MAX_REQUEST)?;
    ensure!(
        serde_json::from_slice::<boinc::Job>(&request)? == *job,
        "staged job changed"
    );
    // The job's page, or once that is freed the kept copy of the same scan (#2508).
    let scan = crate::kept::job_page(&input, job)?;
    ensure!(
        scan.len() as u64 == job.scan.bytes && boinc::sha256(&scan) == job.scan.sha256,
        "staged scan changed"
    );
    Ok((scan, request))
}

/// Puts a spot unit's two inputs in the project's download tree under `<workunit>_page` and
/// `<workunit>_request_json`.
pub(super) async fn stage(
    project: &Path,
    workunit: &str,
    scan: Vec<u8>,
    request: Vec<u8>,
) -> anyhow::Result<()> {
    for (name, bytes) in [("page", scan), ("request_json", request)] {
        let physical = format!("{workunit}_{name}");
        let output = Command::new(project.join("bin/dir_hier_path"))
            .arg(&physical)
            .current_dir(project)
            .output()
            .await?;
        ensure!(output.status.success(), "dir_hier_path failed");
        let path = String::from_utf8(output.stdout)?;
        let path = Path::new(path.trim());
        ensure!(!path.as_os_str().is_empty(), "empty staging path");
        let path = if path.is_absolute() {
            path.to_owned()
        } else {
            project.join(path)
        };
        crate::atomic_download(&path, &bytes)?;
    }
    Ok(())
}

/// A spot-check member's result: its build (the `engine.image` its manifest names), its text as
/// `import` stores it, the sha256 of the text bytes it returned, and the sha256 of its ALTO
/// with the confidence attributes removed (see [`alto_without_confidence`]).
#[derive(Debug, Clone, PartialEq, Default)]
pub(super) struct Returned {
    pub image: String,
    pub text: String,
    pub text_sha256: String,
    pub alto_exact_sha256: String,
    /// The ALTO's text lines, for weighing a difference by the confidence of the line it is in.
    pub lines: Vec<Line>,
}

/// One ALTO `TextLine`: its words, and the mean of their `WC` on a 0 to 100 scale (None when no
/// word of the line has one).
#[derive(Debug, Clone, PartialEq, Default)]
pub(super) struct Line {
    pub confidence: Option<f64>,
    pub words: Vec<String>,
}

/// The ALTO's lines. `alto` has passed `check_alto`: UTF-8 and well-formed. Tesseract's `WC` is
/// 0 to 1; a line's confidence is the mean over its words that have one, times 100.
pub(super) fn alto_lines(alto: &[u8]) -> anyhow::Result<Vec<Line>> {
    use quick_xml::events::{BytesStart, Event};
    use quick_xml::name::{Namespace, ResolveResult};
    let text = std::str::from_utf8(alto)?;
    let mut reader = quick_xml::NsReader::from_str(text);
    let mut lines = Vec::new();
    let mut open: Option<(Vec<String>, Vec<f64>)> = None;
    let word = |e: &BytesStart| -> anyhow::Result<Option<(String, Option<f64>)>> {
        let (mut content, mut wc) = (None, None);
        for attribute in e.attributes() {
            let attribute = attribute?;
            // Only the unqualified names: a prefixed `x:CONTENT` is some other namespace's.
            match attribute.key.into_inner() {
                "CONTENT" => {
                    content = Some(
                        attribute
                            .normalized_value(quick_xml::XmlVersion::Implicit1_0)?
                            .into_owned(),
                    )
                }
                "WC" => {
                    wc = attribute
                        .normalized_value(quick_xml::XmlVersion::Implicit1_0)?
                        .trim()
                        .parse::<f64>()
                        .ok()
                }
                _ => {}
            }
        }
        Ok(content.map(|c| (c, wc)))
    };
    loop {
        let (namespace, event) = reader.read_resolved_event()?;
        // Only elements in an ALTO namespace count: a foreign element with the same name is not
        // a word or a line.
        let alto_element = matches!(
            namespace,
            ResolveResult::Bound(Namespace(uri))
                if usnm_alto::NAMESPACES.iter().any(|(n, _)| *n == uri)
        );
        match event {
            Event::Eof => break,
            Event::Start(e) if alto_element && e.local_name().into_inner() == "TextLine" => {
                open = Some((Vec::new(), Vec::new()));
            }
            Event::Start(e) | Event::Empty(e)
                if alto_element && e.local_name().into_inner() == "String" =>
            {
                if let (Some((words, scores)), Some((content, wc))) = (open.as_mut(), word(&e)?) {
                    words.push(content);
                    scores.extend(wc);
                }
            }
            Event::End(e) if alto_element && e.local_name().into_inner() == "TextLine" => {
                if let Some((words, scores)) = open.take() {
                    let confidence = (!scores.is_empty())
                        .then(|| scores.iter().sum::<f64>() / scores.len() as f64 * 100.0);
                    lines.push(Line { confidence, words });
                }
            }
            _ => {}
        }
    }
    Ok(lines)
}

/// Words that differ between two readings, by the confidence of the line each is in.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub(super) struct WordDiff {
    /// In lines whose mean word confidence is under 50.
    pub low: usize,
    /// In lines at 50 or over.
    pub high: usize,
    /// In lines with no word confidence at all.
    pub unscored: usize,
}

/// The words of `a` and `b` that have no partner in the other (as bags of words), each counted
/// under its own line's confidence.
pub(super) fn differing_words(a: &[Line], b: &[Line]) -> WordDiff {
    use std::collections::BTreeMap;
    fn bag(lines: &[Line]) -> BTreeMap<&str, Vec<Option<f64>>> {
        let mut bag: BTreeMap<&str, Vec<Option<f64>>> = BTreeMap::new();
        for line in lines {
            for word in &line.words {
                bag.entry(word).or_default().push(line.confidence);
            }
        }
        bag
    }
    let (mut a, mut b) = (bag(a), bag(b));
    let mut diff = WordDiff::default();
    let words: Vec<&str> = a.keys().chain(b.keys()).copied().collect();
    for word in words {
        let (x, y) = (
            a.remove(word).unwrap_or_default(),
            b.remove(word).unwrap_or_default(),
        );
        let paired = x.len().min(y.len());
        for confidence in x.iter().skip(paired).chain(y.iter().skip(paired)) {
            match confidence {
                None => diff.unscored += 1,
                Some(c) if *c < 50.0 => diff.low += 1,
                Some(_) => diff.high += 1,
            }
        }
    }
    diff
}

pub(super) fn result(job: &boinc::Job, spool: &Path, workunit: &str) -> anyhow::Result<Returned> {
    ensure!(
        !spool.join(format!("{workunit}_error")).exists()
            && !spool.join(format!("{workunit}_no_output_files")).exists(),
        "spot-check member failed"
    );
    judge(job, fetch(spool, workunit)?)
}

/// A result's three returned files, as read.
pub(super) struct Files {
    result: Vec<u8>,
    text: Vec<u8>,
    alto: Vec<u8>,
}

/// Reads a result's files. An error here is the filesystem's (missing, unreadable), not the
/// host's: the bytes themselves are judged by [`judge`].
pub(super) fn fetch(spool: &Path, workunit: &str) -> std::io::Result<Files> {
    // At most a byte past each limit is read, so [`judge`] can refuse an oversized file without
    // it being held in memory whole.
    let file = |name: &str, limit: usize| -> std::io::Result<Vec<u8>> {
        use std::io::Read as _;
        let path = spool.join(format!("{workunit}__file_{name}"));
        if std::fs::symlink_metadata(&path)?.file_type().is_symlink() {
            return Err(std::io::Error::new(
                std::io::ErrorKind::InvalidInput,
                format!("{} is a symlink", path.display()),
            ));
        }
        let mut bytes = Vec::new();
        std::fs::File::open(path)?
            .take(limit as u64 + 1)
            .read_to_end(&mut bytes)?;
        Ok(bytes)
    };
    Ok(Files {
        result: file("result.json", boinc::MAX_JSON)?,
        text: file("text.txt", boinc::MAX_TEXT)?,
        alto: file("layout.xml", boinc::MAX_ALTO)?,
    })
}

/// Whether `files` are a valid result of `job`, and what it returned.
pub(super) fn judge(job: &boinc::Job, files: Files) -> anyhow::Result<Returned> {
    let Files { result, text, alto } = files;
    ensure!(
        result.len() <= boinc::MAX_JSON
            && text.len() <= boinc::MAX_TEXT
            && alto.len() <= boinc::MAX_ALTO,
        "result over size limit"
    );
    let manifest: ResultManifest = serde_json::from_slice(&result)?;
    manifest.matches(job, &text, &alto)?;
    usnm_ocr_local::checks::check_alto(&alto).map_err(|r| anyhow::anyhow!("{}", r.code()))?;
    Ok(Returned {
        image: manifest.engine.image,
        text: crate::normalized_text(job, &text)?,
        text_sha256: boinc::sha256(&text),
        alto_exact_sha256: boinc::sha256(&alto_without_confidence(&alto)?),
        lines: alto_lines(&alto)?,
    })
}

/// The confidence attributes of ALTO: word (`WC`), glyph (`CC`) and block or page (`PC`).
const CONFIDENCE: [&[u8]; 3] = [b"WC", b"CC", b"PC"];

/// `alto` with the confidence attributes of its ALTO elements cut out, byte for byte: the rest
/// of every tag (quoting, spacing, attribute order) and everything between tags are kept as
/// they were, and so are attributes with these names on elements outside the ALTO namespaces.
/// The same Tesseract build on two CPUs can differ in one word's `WC` in the last digit (#1835),
/// so a native spot check leaves confidences out and compares the rest exactly. `alto` has
/// passed `check_alto`: UTF-8 and well-formed.
pub(super) fn alto_without_confidence(alto: &[u8]) -> anyhow::Result<Vec<u8>> {
    use quick_xml::events::Event;
    use quick_xml::name::{Namespace, ResolveResult};
    let text = std::str::from_utf8(alto)?;
    let mut reader = quick_xml::NsReader::from_str(text);
    let mut out = Vec::with_capacity(alto.len());
    let mut copied = 0;
    loop {
        let (namespace, event) = reader.read_resolved_event()?;
        let alto_element = matches!(
            namespace,
            ResolveResult::Bound(Namespace(uri))
                if usnm_alto::NAMESPACES.iter().any(|(n, _)| *n == uri)
        );
        let kind = match event {
            Event::Eof => break,
            Event::Start(_) | Event::Empty(_) => true,
            _ => false,
        };
        let end = reader.buffer_position() as usize;
        if kind && alto_element {
            let start = text[..end].rfind('<').context("a tag has no start")?;
            for (from, to) in confidence_spans(&alto[start..end]) {
                out.extend_from_slice(&alto[copied..start + from]);
                copied = start + to;
            }
        }
    }
    out.extend_from_slice(&alto[copied..]);
    Ok(out)
}

/// The byte ranges in one start tag (`<name a="1" WC="2"/>`) of its confidence attributes, each
/// with the whitespace before it.
fn confidence_spans(tag: &[u8]) -> Vec<(usize, usize)> {
    let blank = |b: u8| b.is_ascii_whitespace();
    let mut spans = Vec::new();
    let mut i = 1;
    while i < tag.len() && !blank(tag[i]) && tag[i] != b'/' && tag[i] != b'>' {
        i += 1;
    }
    loop {
        let before = i;
        while i < tag.len() && blank(tag[i]) {
            i += 1;
        }
        if i >= tag.len() || tag[i] == b'/' || tag[i] == b'>' {
            return spans;
        }
        let key = i;
        while i < tag.len() && tag[i] != b'=' && !blank(tag[i]) {
            i += 1;
        }
        let name = &tag[key..i];
        while i < tag.len() && (blank(tag[i]) || tag[i] == b'=') {
            i += 1;
        }
        let Some(&quote) = tag.get(i) else {
            return spans;
        };
        i += 1;
        while i < tag.len() && tag[i] != quote {
            i += 1;
        }
        i += 1;
        if CONFIDENCE.contains(&name) {
            spans.push((before, i));
        }
    }
}

/// Whether two results agree. They are compared only between results of one build, or of two
/// builds `builds` lists as equivalent (#1418): output from builds not shown to be identical is
/// never compared byte for byte, so this fails. A container spot check compares the text as
/// `import` stores it; a native one (`exact`, #1863) the returned text bytes and
/// the ALTO bytes without their confidence attributes.
pub(super) fn agree(
    builds: &crate::trust::BuildTrust,
    a: &Returned,
    b: &Returned,
    exact: bool,
) -> anyhow::Result<bool> {
    ensure!(
        builds.comparable(&a.image, &b.image),
        "results from builds {} and {} are not comparable byte for byte",
        a.image,
        b.image
    );
    Ok(if exact {
        a.text_sha256 == b.text_sha256 && a.alto_exact_sha256 == b.alto_exact_sha256
    } else {
        a.text == b.text
    })
}

/// A conservative two-host quorum: both canonical hosts must still be trusted and produce
/// valid results for the identical job with exactly equal normalized text. Never publish.
pub async fn spot_compare(
    c: &Config,
    id: &str,
    original_spool: &Path,
    spot_spool: &Path,
) -> anyhow::Result<bool> {
    ensure!(boinc::is_sha256(id), "invalid job id");
    ensure!(c.root.is_absolute(), "controller root must be absolute");
    let _lock = Lock::take(&c.root)?;
    let path = c.root.join("spots").join(id);
    atomic(
        &path.join("comparison.json"),
        br#"{"status":"unverified","agrees":false}"#,
    )?;
    c.validate()?;
    let spot: Spot = serde_json::from_slice(&read(&path.join("submission.json"), 4096)?)?;
    let record = load(&c.jobs_root, id)?;
    ensure!(
        spot.job == id
            && spot.image == record.job.engine.image
            && spot.image == c.engine.image
            && spot.stage == "submitted",
        "invalid spot journal"
    );
    let trust = Trust::load(&c.trust)?;
    let source = canonical_host(c, &record.job.workunit()).await?;
    let target = canonical_host(c, &spot.workunit).await?;
    ensure!(
        source == spot.source_host && target == spot.target_host && source != target,
        "canonical hosts do not match independent assignment"
    );
    ensure!(
        trust.refuse_job(&record.job, Some(source)).is_none()
            && trust.refuse_job(&record.job, Some(target)).is_none(),
        "spot-check job scope or host trust revoked"
    );
    let a = result(&record.job, original_spool, &record.job.workunit())?;
    let b = result(&record.job, spot_spool, &spot.workunit)?;
    let agrees = agree(crate::trust::BuildTrust::embedded()?, &a, &b, false)?;
    atomic(
        &path.join("comparison.json"),
        &serde_json::to_vec_pretty(&serde_json::json!({
            "job": id, "image": spot.image, "hosts": [source, target], "quorum": 2,
            "agrees": agrees, "comparison": "exact-normalized-text",
            "status": "verified",
            "at": chrono::Utc::now().to_rfc3339(),
            "reason": if agrees { "independent-host-agreement" } else { "text-disagreement" },
        }))?,
    )?;
    Ok(agrees)
}

#[cfg(test)]
pub(super) mod tests {
    use super::*;
    use std::path::PathBuf;

    fn trust() -> Trust {
        Trust {
            hosts: [(format!("sha256:{}", "a".repeat(64)), [1, 2].into())].into(),
            manifest_sha256: Some("b".repeat(64)),
            scope: Some(crate::trust::Scope {
                language: "eng".into(),
                profile: "eng".into(),
                psm: 3,
                dpi: 300,
            }),
            max_cer: 0.1,
            policies: Vec::new(),
            holds: Default::default(),
            v: crate::trust::TRUST_VERSION,
        }
    }

    #[test]
    fn results_compare_only_within_a_digest_or_a_listed_pair() {
        let builds = crate::trust::BuildTrust::embedded().unwrap();
        let linux = "sha256:4d6e2a3be41b3b9c9cf50e6404c6f056177cef547e9d9675298ee1fec94cc5d1";
        let worker = "sha256:dac9c123a52d7b10281d3204a815233da1fe9819afdadd4341a034a95441eb34";
        let macos = "sha256:78065a0a43d8f8bf67c00c014ae2b0540d51d0038e4050dbbd509e14b63fa836";
        let windows = format!("sha256:{}", "7".repeat(64));
        let r = |image: &str, text: &str| Returned {
            image: image.to_owned(),
            text: text.to_owned(),
            text_sha256: boinc::sha256(text.as_bytes()),
            alto_exact_sha256: "a".repeat(64),
            ..Default::default()
        };
        assert!(agree(builds, &r(macos, "a"), &r(macos, "a"), false).unwrap());
        assert!(!agree(builds, &r(macos, "a"), &r(macos, "b"), false).unwrap());
        // Linux and the worker image it was shown identical to, as today.
        assert!(agree(builds, &r(linux, "a"), &r(worker, "a"), false).unwrap());
        assert!(!agree(builds, &r(worker, "a"), &r(linux, "b"), false).unwrap());
        // No pair across platforms is listed, whatever the text.
        for (a, b) in [(macos, linux), (macos, worker), (windows.as_str(), linux)] {
            assert!(
                agree(builds, &r(a, "a"), &r(b, "a"), true).is_err(),
                "{a} {b}"
            );
        }
        // Exact: the same normalized text with other bytes, or other ALTO, differs.
        let mut other = r(macos, "a");
        other.text_sha256 = "b".repeat(64);
        assert!(agree(builds, &r(macos, "a"), &other, false).unwrap());
        assert!(!agree(builds, &r(macos, "a"), &other, true).unwrap());
        let mut alto = r(macos, "a");
        alto.alto_exact_sha256 = "c".repeat(64);
        assert!(!agree(builds, &r(macos, "a"), &alto, true).unwrap());
    }

    /// A few lines of a real Tesseract 5.5.0 page (a Chronicling America Fraktur scan, #1835):
    /// the same word read on two CPUs with `WC` 0.11 and 0.10.
    fn alto_line(wc: &str, content: &str, hpos: u32) -> String {
        format!(
            "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<alto xmlns=\"http://www.loc.gov/standards/alto/ns-v3#\">\n\
\t<Layout>\n\t\t<Page WIDTH=\"2200\" HEIGHT=\"3104\" PHYSICAL_IMG_NR=\"0\" ID=\"page_0\">\n\
\t\t\t<PrintSpace HPOS=\"0\" VPOS=\"0\" WIDTH=\"2200\" HEIGHT=\"3104\">\n\
\t\t\t\t<TextBlock ID=\"block_1\" HPOS=\"302\" VPOS=\"368\" WIDTH=\"1251\" HEIGHT=\"193\">\n\
\t\t\t\t\t<TextLine ID=\"line_4\" HPOS=\"320\" VPOS=\"421\" WIDTH=\"1197\" HEIGHT=\"66\">\n\
\t\t\t\t\t\t<String ID=\"string_20\" HPOS=\"373\" VPOS=\"422\" WIDTH=\"92\" HEIGHT=\"37\" WC=\"0.0\" CONTENT=\"be\u{17f}iehen\"/><SP WIDTH=\"635\" VPOS=\"422\" HPOS=\"465\"/>\n\
\t\t\t\t\t\t<String ID=\"string_21\" HPOS=\"{hpos}\" VPOS=\"432\" WIDTH=\"42\" HEIGHT=\"55\" WC=\"{wc}\" CONTENT=\"{content}\"/>\n\
\t\t\t\t\t</TextLine>\n\t\t\t\t</TextBlock>\n\t\t\t</PrintSpace>\n\t\t</Page>\n\t</Layout>\n</alto>\n"
        )
    }

    #[test]
    fn differing_words_are_weighed_by_the_confidence_of_their_line() {
        let alto = |a: &str, b: &str, c: &str| {
            format!(
                r#"<alto xmlns="http://www.loc.gov/standards/alto/ns-v3#"><Layout><Page><PrintSpace><TextBlock>
<TextLine><String xmlns:x="urn:other" x:CONTENT="evil" x:WC="0.0" CONTENT="clean" WC="0.90"/><String CONTENT="{a}" WC="0.80"/></TextLine>
<TextLine><String CONTENT="noise" WC="0.10"/><String CONTENT="{b}" WC="0.30"/></TextLine>
<TextLine><String CONTENT="{c}"/><x:String xmlns:x="urn:other" CONTENT="foreign"/></TextLine>
<x:TextLine xmlns:x="urn:other"><String CONTENT="inside foreign"/></x:TextLine>
</TextBlock></PrintSpace></Page></Layout></alto>"#
            )
        };
        let lines = |a: &str, b: &str, c: &str| alto_lines(alto(a, b, c).as_bytes()).unwrap();
        let base = lines("fine", "x1", "bare");
        // The foreign element is neither a word nor a line.
        assert_eq!(base.len(), 3);
        assert_eq!(base[2].words, vec!["bare".to_owned()]);
        assert_eq!(base[0].confidence.map(|c| c.round()), Some(85.0));
        assert_eq!(base[1].confidence.map(|c| c.round()), Some(20.0));
        assert_eq!(base[2].confidence, None);
        assert_eq!(differing_words(&base, &base), WordDiff::default());
        // One word in a low line (counted for both readings), one in a high line, one unscored.
        let other = lines("fyne", "xl", "bore");
        assert_eq!(
            differing_words(&base, &other),
            WordDiff {
                low: 2,
                high: 2,
                unscored: 2
            }
        );
    }

    fn returned_alto(alto: &str) -> Returned {
        Returned {
            image: "sha256:4d6e2a3be41b3b9c9cf50e6404c6f056177cef547e9d9675298ee1fec94cc5d1".into(),
            text: "text".into(),
            text_sha256: boinc::sha256(b"text"),
            alto_exact_sha256: boinc::sha256(&alto_without_confidence(alto.as_bytes()).unwrap()),
            ..Default::default()
        }
    }

    #[test]
    fn exact_comparison_leaves_confidence_out_and_nothing_else() {
        let builds = crate::trust::BuildTrust::embedded().unwrap();
        let same =
            |a: &str, b: &str| agree(builds, &returned_alto(a), &returned_alto(b), true).unwrap();
        let base = alto_line("0.11", "o1", 1100);
        // One word's WC at 0.11 on one host and 0.10 on the other: still equal.
        assert!(same(&base, &alto_line("0.10", "o1", 1100)));
        // A one-character text difference mismatches.
        assert!(!same(&base, &alto_line("0.11", "o2", 1100)));
        assert!(!same(&base, &alto_line("0.10", "o2", 1100)));
        // So does a box coordinate.
        assert!(!same(&base, &alto_line("0.11", "o1", 1101)));
        assert!(!same(&base, &alto_line("0.10", "o1", 1101)));
        // The confidence is the only thing removed.
        let stripped =
            String::from_utf8(alto_without_confidence(base.as_bytes()).unwrap()).unwrap();
        assert!(!stripped.contains("WC="), "{stripped}");
        assert!(stripped.contains(r#"HPOS="1100""#) && stripped.contains(r#"CONTENT="o1""#));
        // Glyph and block confidences go too; other attributes and elements do not.
        let alto = |inner: &str| {
            format!(
                r#"<alto xmlns="http://www.loc.gov/standards/alto/ns-v3#"><Page>{inner}</Page></alto>"#
            )
        };
        let a = alto(r#"<String CC="01" PC="0.5" WC="0.3" CONTENT="x"/>"#);
        let b = alto(r#"<String CONTENT="x"/>"#);
        assert!(same(&a, &b));
        assert!(!same(&b, &alto(r#"<String CONTENT="x" ID="1"/>"#)));
        assert!(!same(&b, &alto(r#"<Word CONTENT="x"/>"#)));
        // Spacing and quoting of the kept attributes are part of the comparison.
        assert!(!same(&b, &alto(r#"<String  CONTENT="x"/>"#)));
        assert!(!same(&b, &alto(r#"<String CONTENT='x'/>"#)));
        assert!(!same(&b, &alto(r#"<String CONTENT="x" />"#)));
        // A confidence attribute is removed alone: the others around it stay as written.
        assert!(same(
            &alto(r#"<String ID="1" WC="0.1" CONTENT="x"/>"#),
            &alto(r#"<String ID="1" CONTENT="x"/>"#)
        ));
        // The same names on elements outside the ALTO namespaces are not confidences.
        let foreign = |wc: &str| {
            alto(&format!(
                r#"<Tags><XmlData><x:m xmlns:x="urn:example:x" WC="{wc}"/></XmlData></Tags>"#
            ))
        };
        assert!(!same(&foreign("a"), &foreign("b")));
        assert!(same(&foreign("a"), &foreign("a")));
    }

    #[test]
    fn spot_requires_distinct_trusted_hosts_and_preserves_original_input_identity() {
        let t = trust();
        let image = format!("sha256:{}", "a".repeat(64));
        let id = "b".repeat(64);
        let s = plan(&id, &image, 1, &t).unwrap();
        assert_eq!(s.target_host, 2);
        assert_ne!(s.workunit, format!("usnm_{id}"));
        let args = spot_args(&s);
        assert!(args.windows(2).any(|a| a == ["--target_host", "2"]));
        assert_eq!(
            &args[args.len() - 2..],
            [
                format!("{}_page", s.workunit),
                format!("{}_request_json", s.workunit)
            ]
        );
        assert!(plan(&id, &image, 3, &t).is_err());
        assert!(plan(&id, &format!("sha256:{}", "c".repeat(64)), 1, &t).is_err());
        let mut t = t;
        t.hosts.get_mut(&image).unwrap().remove(&2);
        assert!(plan(&id, &image, 1, &t).is_err());

        // Scoped coexistence: spot-check planning for deu/frak2021 selects only a host trusted in
        // that scope, never a host trusted only for eng/eng.
        let eng = trust();
        let deu = Trust {
            hosts: [(image.clone(), [2, 5].into())].into(),
            manifest_sha256: Some("c".repeat(64)),
            scope: Some(crate::trust::Scope {
                language: "deu".into(),
                profile: "frak2021".into(),
                psm: 3,
                dpi: 300,
            }),
            max_cer: 0.08,
            policies: Vec::new(),
            holds: Default::default(),
            v: crate::trust::TRUST_VERSION,
        };
        let coexisting = eng.merge(&deu).unwrap();
        let deu_job = boinc::Job {
            retry_of: None,
            lines: None,
            attempt: 0,
            v: 1,
            id: id.clone(),
            message: usnm_ocr_contract::message::OcrMessage {
                v: 1,
                page: "sn83030214/1900-01-01/ed-1/seq-1".into(),
                batch: "batch_test_ver01".into(),
                language: "deu".into(),
                reason: usnm_ocr_contract::message::Reason::Bulk,
                score: Some(0.5),
                queued_at: "2026-10-18T00:00:00Z".into(),
            },
            batch_version: 1,
            scan: boinc::Scan {
                url: "https://tile.loc.gov/image-services/iiif/service:ndnp:test/full/full/0/default.jpg".into(),
                iiif_base: "https://tile.loc.gov/image-services/iiif/service:ndnp:test".into(),
                bytes: 100,
                sha256: "d".repeat(64),
                md5: None,
            },
            engine: boinc::Engine {
                kind: usnm_ocr_contract::routing::EngineKind::Tesseract,
                image: image.clone(),
                version: "tesseract 5.5.0".into(),
                profile: "frak2021".into(),
                models: "sha256:001122334455".into(),
                psm: 3,
                dpi: 300,
                timeout_secs: 600,
                column_cut: false,
            },
        };
        assert!(plan_job(&id, &deu_job, 1, &coexisting).is_err());
        let deu_spot = plan_job(&id, &deu_job, 2, &coexisting).unwrap();
        assert_eq!(deu_spot.target_host, 5);
    }

    /// A job as the bridge makes it for a page in `language` read with `profile`.
    pub(in crate::host_trust) fn job(language: &str, profile: &str) -> boinc::Job {
        let mut job = boinc::Job {
            retry_of: None,
            lines: None,
            attempt: 0,
            v: 1,
            id: String::new(),
            message: usnm_ocr_contract::message::OcrMessage {
                v: 1,
                page: "sn83030214/1900-01-01/ed-1/seq-1".into(),
                batch: "nbu_gage".into(),
                language: language.into(),
                reason: usnm_ocr_contract::message::Reason::Bulk,
                score: Some(0.5),
                queued_at: "2026-10-18T00:00:00Z".into(),
            },
            batch_version: 1,
            scan: boinc::Scan {
                url: "https://tile.loc.gov/image-services/iiif/service:ndnp:test/full/full/0/default.jpg".into(),
                iiif_base: "https://tile.loc.gov/image-services/iiif/service:ndnp:test".into(),
                bytes: 100,
                sha256: "d".repeat(64),
                md5: None,
            },
            engine: boinc::Engine {
                kind: usnm_ocr_contract::routing::EngineKind::Tesseract,
                image: format!("sha256:{}", "a".repeat(64)),
                version: "5.5.0".into(),
                profile: profile.into(),
                models: "sha256:001122334455".into(),
                psm: 3,
                dpi: 300,
                timeout_secs: 600,
                column_cut: false,
            },
        };
        job.id = job.identity().unwrap();
        job
    }

    /// Writes a spot-check member's returned files for `job` into `spool`.
    pub(in crate::host_trust) fn returned(
        job: &boinc::Job,
        spool: &Path,
        workunit: &str,
        text: &str,
    ) {
        returned_alto_file(job, spool, workunit, text, ALTO);
    }

    const ALTO: &str = r#"<alto xmlns="http://www.loc.gov/standards/alto/ns-v3#"><Description><sourceImageInformation><fileName>page</fileName></sourceImageInformation></Description><Layout><Page WIDTH="1000" HEIGHT="1000"><PrintSpace><TextBlock><TextLine><String CONTENT="HELLO"/></TextLine></TextBlock></PrintSpace></Page></Layout></alto>"#;

    /// As [`returned`], with the given ALTO.
    pub(in crate::host_trust) fn returned_alto_file(
        job: &boinc::Job,
        spool: &Path,
        workunit: &str,
        text: &str,
        alto: &str,
    ) {
        let manifest = ResultManifest {
            v: 1,
            job_id: job.id.clone(),
            scan_sha256: job.scan.sha256.clone(),
            engine: job.engine.clone(),
            text_sha256: boinc::sha256(text.as_bytes()),
            alto_sha256: boinc::sha256(alto.as_bytes()),
            elapsed_ms: 100,
            completed_at: "2026-10-18T00:00:00Z".into(),
        };
        let file = |name: &str| spool.join(format!("{workunit}__file_{name}"));
        std::fs::write(file("result.json"), serde_json::to_vec(&manifest).unwrap()).unwrap();
        std::fs::write(file("text.txt"), text).unwrap();
        std::fs::write(file("layout.xml"), alto).unwrap();
    }

    /// A job whose scan is `scan`, its hand-off directory with the request staged, and an
    /// empty kept-scans store.
    fn staged(root: &Path, scan: &[u8]) -> (boinc::Job, PathBuf, PathBuf) {
        let mut job = job("eng", "default");
        job.scan.bytes = scan.len() as u64;
        job.scan.sha256 = boinc::sha256(scan);
        let jobs = root.join("jobs");
        let input = crate::dir(&jobs, &job.id).unwrap();
        std::fs::create_dir_all(&input).unwrap();
        std::fs::write(
            input.join("request.json"),
            serde_json::to_vec(&job).unwrap(),
        )
        .unwrap();
        let kept = root.join("kept");
        std::fs::create_dir_all(kept.join("keep")).unwrap();
        std::fs::create_dir_all(kept.join("buffer")).unwrap();
        (job, jobs, kept)
    }

    /// Where the kept store holds the fixture job's page (`nbu_gage`, ed-1, seq-1).
    fn kept_path(kept: &Path, set: &str) -> PathBuf {
        let dir = kept.join(set).join("nbu_gage/sn83030214/1900-01-01/1");
        std::fs::create_dir_all(&dir).unwrap();
        dir.join("1.jp2")
    }

    /// With `page` there nothing changes (#2508): it is read, the kept store is not, and a
    /// page that is not the job's scan is refused as before even when the kept copy is good.
    #[test]
    fn a_present_page_is_read_and_the_kept_store_is_not() {
        let tmp = tempfile::tempdir().unwrap();
        let (job, jobs, kept) = staged(tmp.path(), b"the scan");
        let page = crate::dir(&jobs, &job.id).unwrap().join("page");
        std::fs::write(&page, b"the scan").unwrap();
        let dir = page.parent().unwrap();
        // No kept store at all, and one that holds other bytes: neither is looked at.
        assert_eq!(
            crate::kept::job_page_from(dir, &job, &[]).unwrap(),
            b"the scan"
        );
        std::fs::write(kept_path(&kept, "keep"), b"not that").unwrap();
        let roots = [kept.clone()];
        assert_eq!(
            crate::kept::job_page_from(dir, &job, &roots).unwrap(),
            b"the scan"
        );
        std::fs::write(&page, b"another!").unwrap();
        std::fs::write(kept_path(&kept, "keep"), b"the scan").unwrap();
        assert_eq!(
            crate::kept::job_page_from(dir, &job, &roots).unwrap(),
            b"another!"
        );
    }

    /// A pruned page is read from the kept store, in `keep` or `buffer`, through the link the
    /// cold mover leaves, and only when its sha256 is the request's (#2508).
    #[test]
    fn a_pruned_page_is_read_from_the_kept_store() {
        let tmp = tempfile::tempdir().unwrap();
        let (job, jobs, kept) = staged(tmp.path(), b"the scan");
        let dir = crate::dir(&jobs, &job.id).unwrap();
        let roots = [tmp.path().join("other"), kept.clone()];
        std::fs::create_dir_all(roots[0].join("keep")).unwrap();
        std::fs::write(kept_path(&kept, "keep"), b"the scan").unwrap();
        assert_eq!(
            crate::kept::job_page_from(&dir, &job, &roots).unwrap(),
            b"the scan"
        );
        std::fs::remove_file(kept_path(&kept, "keep")).unwrap();
        // Moved to cold storage: the buffer holds a link to it.
        let cold = tmp.path().join("cold.jp2");
        std::fs::write(&cold, b"the scan").unwrap();
        #[cfg(unix)]
        std::os::unix::fs::symlink(&cold, kept_path(&kept, "buffer")).unwrap();
        #[cfg(not(unix))]
        std::fs::copy(&cold, kept_path(&kept, "buffer")).unwrap();
        assert_eq!(
            crate::kept::job_page_from(&dir, &job, &roots).unwrap(),
            b"the scan"
        );
        // A wrong copy in `keep` does not hide the right one in `buffer`.
        std::fs::write(kept_path(&kept, "keep"), b"not that").unwrap();
        assert_eq!(
            crate::kept::job_page_from(&dir, &job, &roots).unwrap(),
            b"the scan"
        );
    }

    /// A kept copy with another sha256, or another size, is refused: the error names the pruned
    /// page and the copy, and nothing is fetched (#2508).
    #[test]
    fn a_kept_copy_that_differs_is_refused() {
        let tmp = tempfile::tempdir().unwrap();
        let (job, jobs, kept) = staged(tmp.path(), b"the scan");
        let dir = crate::dir(&jobs, &job.id).unwrap();
        for wrong in [&b"THE SCAN"[..], b"longer than the scan"] {
            std::fs::write(kept_path(&kept, "keep"), wrong).unwrap();
            let refused =
                crate::kept::job_page_from(&dir, &job, std::slice::from_ref(&kept)).unwrap_err();
            let refused = format!("{refused:#}");
            assert!(
                refused.contains(&dir.join("page").display().to_string()),
                "{refused}"
            );
            assert!(refused.contains("is not the job's scan"), "{refused}");
            assert!(job_inputs(&jobs, &job).is_err());
        }
        // A named pipe is refused without waiting for a writer, and does not hide a good copy.
        // (Made with mknodat, which the library has on Linux.)
        #[cfg(target_os = "linux")]
        {
            std::fs::remove_file(kept_path(&kept, "keep")).unwrap();
            rustix::fs::mknodat(
                rustix::fs::CWD,
                kept_path(&kept, "keep"),
                rustix::fs::FileType::Fifo,
                rustix::fs::Mode::from_raw_mode(0o600),
                0,
            )
            .unwrap();
            let refused = crate::kept::job_page_from(&dir, &job, std::slice::from_ref(&kept));
            assert!(format!("{:#}", refused.unwrap_err()).contains("is not the job's scan"));
            std::fs::write(kept_path(&kept, "buffer"), b"the scan").unwrap();
            let read = crate::kept::job_page_from(&dir, &job, std::slice::from_ref(&kept));
            assert_eq!(read.unwrap(), b"the scan");
            std::fs::remove_file(kept_path(&kept, "buffer")).unwrap();
        }
        // A page name that is not lccn/date/ed-N/seq-N names no kept path.
        let mut odd = job.clone();
        odd.message.page = "../1900-01-01/ed-1/seq-1".into();
        let refused = crate::kept::job_page_from(&dir, &odd, &[kept]).unwrap_err();
        assert!(format!("{refused:#}").contains("is not lccn/date/ed-N/seq-N"));
    }

    /// With no kept store configured, one that is not mounted, or one without the page, the
    /// read is refused and the error names the pruned page (#2508).
    #[test]
    fn a_pruned_page_without_a_kept_copy_is_refused() {
        let tmp = tempfile::tempdir().unwrap();
        let (job, jobs, kept) = staged(tmp.path(), b"the scan");
        let dir = crate::dir(&jobs, &job.id).unwrap();
        let page = dir.join("page").display().to_string();
        let refused = |roots: &[PathBuf]| {
            let refused = format!(
                "{:#}",
                crate::kept::job_page_from(&dir, &job, roots).unwrap_err()
            );
            assert!(refused.contains(&page), "{refused}");
            assert!(refused.contains("prune-job-pages"), "{refused}");
            refused
        };
        assert!(refused(&[]).contains("USNM_KEPT_SCANS is not set"));
        assert!(refused(&[tmp.path().join("unmounted")]).contains("is it mounted?"));
        assert!(refused(&[kept]).contains("holds no copy of sn83030214/1900-01-01/ed-1/seq-1"));
    }

    /// The two-host quorum compares `result`s for equality, and `import`
    /// stores the same text (`crate::normalized_text`), so for a German job
    /// two hosts that end a line differently still agree (#1065).
    #[test]
    fn a_spot_result_is_normalized_as_import_stores_it() {
        let tmp = tempfile::tempdir().unwrap();
        let spool = tmp.path();
        let read = |job: &boinc::Job, text: &str| {
            returned(job, spool, "wu", text);
            let got = result(job, spool, "wu").unwrap();
            assert_eq!(got.image, job.engine.image);
            assert_eq!(got.text_sha256, boinc::sha256(text.as_bytes()));
            assert_eq!(
                got.text,
                crate::normalized_text(job, text.as_bytes()).unwrap()
            );
            got.text
        };
        // One host's engine printed an em dash at the line end, another's a
        // `⸗`, a third's a hyphen: the same word.
        let german = job("deu", "frak2021");
        let dash = read(&german, "durch den engen Haus\u{2014}\ngang schritt");
        let double = read(&german, "durch den engen Haus\u{2E17}\ngang schritt");
        let hyphen = read(&german, "durch den engen Haus-\ngang schritt");
        assert_eq!(dash, "durch den engen Hausgang schritt");
        assert_eq!((&double, &hyphen), (&dash, &dash));
        // An English job keeps a dash at a line end, so those hosts disagree.
        let english = job("eng", "eng");
        let dash = read(&english, "durch den engen Haus\u{2014}\ngang schritt");
        let hyphen = read(&english, "durch den engen Haus-\ngang schritt");
        assert_eq!(dash, "durch den engen Haus\u{2014}\ngang schritt");
        assert_ne!(dash, hyphen);
        assert_eq!(
            read(&english, "durch den engen Haus\u{2E17}\ngang schritt"),
            hyphen
        );
    }
}
