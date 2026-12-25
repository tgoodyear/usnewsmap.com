//! Check what a `usnm_ocr` worker left in a job's directory, as collection does, and print each
//! page's text as a JSON list. `scripts/ci/released-workers.py` runs it on the released workers'
//! outputs (#2600).
use anyhow::{bail, ensure, Context};
use std::path::Path;
use usnm_ocr_contract::boinc::{
    bundle::{
        Bundle, PageOutput, Results, JOB_FILE, LAYOUTS_FILE, MAX_JSON as MAX_BUNDLE_JSON,
        MAX_LAYOUTS, MAX_TEXTS, RESULTS_FILE, TEXTS_FILE,
    },
    Job, ResultManifest, MAX_ALTO, MAX_JSON, MAX_TEXT,
};

fn read(dir: &Path, name: &str, max: usize) -> anyhow::Result<Vec<u8>> {
    let bytes = std::fs::read(dir.join(name)).with_context(|| name.to_owned())?;
    ensure!(bytes.len() <= max, "{name} is over its size limit");
    Ok(bytes)
}

/// One page's text, if collection would take its outputs.
fn page(job: &Job, result: &[u8], text: Vec<u8>, alto: &[u8]) -> anyhow::Result<String> {
    ensure!(
        result.len() <= MAX_JSON,
        "result.json is over its size limit"
    );
    serde_json::from_slice::<ResultManifest>(result)
        .context("result.json")?
        .matches(job, &text, alto)?;
    let limits = usnm_alto::Limits {
        max_bytes: MAX_ALTO,
        ..usnm_alto::Limits::default()
    };
    usnm_alto::check(alto, &limits).context("ALTO")?;
    Ok(String::from_utf8(text)?)
}

fn texts(dir: &Path) -> anyhow::Result<Vec<String>> {
    if !dir.join(JOB_FILE).exists() {
        let job = serde_json::from_slice(&read(dir, "request.json", MAX_JSON)?)?;
        return Ok(vec![page(
            &job,
            &read(dir, "result.json", MAX_JSON)?,
            read(dir, "text.txt", MAX_TEXT)?,
            &read(dir, "layout.xml", MAX_ALTO)?,
        )?]);
    }
    let bundle: Bundle = serde_json::from_slice(&read(dir, JOB_FILE, MAX_BUNDLE_JSON)?)?;
    let results: Results =
        serde_json::from_slice(&read(dir, RESULTS_FILE, MAX_BUNDLE_JSON)?).context(RESULTS_FILE)?;
    let (texts, layouts) = (
        read(dir, TEXTS_FILE, MAX_TEXTS)?,
        read(dir, LAYOUTS_FILE, MAX_LAYOUTS)?,
    );
    let mut read = Vec::new();
    for (i, sent) in bundle.pages.iter().enumerate() {
        let text = match results.page(&bundle, &sent.job, &texts, &layouts)? {
            PageOutput::Ok { result, text, alto } => page(&sent.job, &result, text, &alto),
            // Collection would send the page again; here a page that fails is a failure.
            PageOutput::Failed(why) => Err(anyhow::anyhow!(why)),
        };
        read.push(text.with_context(|| format!("page {}", i + 1))?);
    }
    Ok(read)
}

fn main() -> anyhow::Result<()> {
    let args: Vec<_> = std::env::args_os().skip(1).collect();
    let [flag, dir] = args.as_slice() else {
        bail!("usage: check_job_outputs --job DIR");
    };
    ensure!(flag == "--job", "usage: check_job_outputs --job DIR");
    println!("{}", serde_json::to_string(&texts(Path::new(dir))?)?);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{json, Value};
    use sha2::{Digest, Sha256};

    const TEXT: &str = "HELLO WORLD\n";
    const ALTO: &str = include_str!("../../usnm-alto/tests/golden/boxes-block.xml");

    fn sha256(bytes: &str) -> String {
        let digest = Sha256::digest(bytes);
        digest.iter().map(|byte| format!("{byte:02x}")).collect()
    }

    fn job(page: u8) -> Job {
        let mut job: Job =
            serde_json::from_str(include_str!("../src/fixtures/boinc-tesseract.json")).unwrap();
        job.message.page = format!("sn12345678/1900-01-01/ed-1/seq-{page}");
        job.scan.sha256 = sha256(&page.to_string());
        job.id = job.identity().unwrap();
        job
    }

    fn manifest(job: &Job, alto: &str) -> Value {
        json!({"v": job.v, "job_id": job.id, "scan_sha256": job.scan.sha256, "engine": job.engine,
            "text_sha256": sha256(TEXT), "alto_sha256": sha256(alto), "elapsed_ms": 1,
            "completed_at": "2026-12-25T00:00:00Z"})
    }

    /// The outputs of one page, after `edit` has changed its result.
    fn single(alto: &str, edit: impl FnOnce(&mut Value)) -> anyhow::Result<Vec<String>> {
        let dir = tempfile::tempdir().unwrap();
        let write = |name: &str, text: &str| std::fs::write(dir.path().join(name), text).unwrap();
        let job = job(1);
        let mut result = manifest(&job, alto);
        edit(&mut result);
        write("request.json", &serde_json::to_string(&job).unwrap());
        write("result.json", &result.to_string());
        write("text.txt", TEXT);
        write("layout.xml", alto);
        texts(dir.path())
    }

    /// The outputs of a bundle of two pages, after `edit` has changed its results.
    fn bundle(alto: &str, edit: impl FnOnce(&mut Value)) -> anyhow::Result<Vec<String>> {
        let dir = tempfile::tempdir().unwrap();
        let write = |name: &str, text: &str| std::fs::write(dir.path().join(name), text).unwrap();
        let bundle = Bundle::new(vec![job(1), job(2)]).unwrap();
        let pages = bundle.pages.iter().enumerate().map(|(i, page)| {
            json!({"job_id": page.job.id, "outcome": "ok", "result": manifest(&page.job, alto),
                "text": {"offset": i * TEXT.len(), "bytes": TEXT.len()},
                "alto": {"offset": i * alto.len(), "bytes": alto.len()}})
        });
        let mut results =
            json!({"v": bundle.v, "bundle_id": bundle.id, "pages": pages.collect::<Vec<_>>()});
        edit(&mut results);
        write(JOB_FILE, &serde_json::to_string(&bundle).unwrap());
        write(RESULTS_FILE, &results.to_string());
        write(TEXTS_FILE, &TEXT.repeat(2));
        write(LAYOUTS_FILE, &alto.repeat(2));
        texts(dir.path())
    }

    #[test]
    fn finished_outputs_give_their_texts() {
        assert_eq!(single(ALTO, |_| ()).unwrap(), [TEXT]);
        assert_eq!(bundle(ALTO, |_| ()).unwrap(), [TEXT, TEXT]);
    }

    #[test]
    fn outputs_collection_would_not_take_are_errors() {
        let cut = &ALTO[..ALTO.len() / 2];
        for (outputs, why) in [
            (single(cut, |_| ()), "ALTO"),
            (
                single(ALTO, |r| r["elapsed_ms"] = json!("1")),
                "result.json",
            ),
            (single(ALTO, |r| r["job_id"] = json!("f")), "mismatch"),
            (single(ALTO, |r| r["text_sha256"] = json!("f")), "checksum"),
            (bundle(cut, |_| ()), "page 1: ALTO"),
            (
                bundle(ALTO, |r| r["bundle_id"] = json!("f")),
                "another bundle",
            ),
            (
                bundle(ALTO, |r| drop(r["pages"].as_array_mut().unwrap().pop())),
                "page 2: no entry",
            ),
            (
                bundle(ALTO, |r| {
                    let page = &mut r["pages"][1];
                    *page =
                        json!({"job_id": page["job_id"], "outcome": "error", "error": "refused"});
                }),
                "page 2: refused",
            ),
        ] {
            let error = format!("{:#}", outputs.unwrap_err());
            assert!(error.contains(why), "{error:?} does not say {why:?}");
        }
    }
}
