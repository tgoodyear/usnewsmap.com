//! Reads back what the validator kept: one row per result, with the page,
//! host, device, model, outcome, times and crops read, plus every compared
//! pair's Dice per crop and agreement per unit.
//!
//! A log written before #1857 holds a line per compare call, so a unit with a
//! third or fourth result has its earlier pairs logged again, in both orders.
//! Rows of the log are therefore not pairs: this report lists each unordered
//! pair of a unit once and counts agreement per unit, however the log was
//! written (`crate::pairlog`).
use super::{units, JOB_FILE, RESULT_FILE};
use crate::read;
use crate::pairlog::PairLog;
use std::{collections::BTreeMap, fmt::Write as _, path::Path};
use usnm_ocr_contract::qwen::{Job, ResultManifest, MAX_JOB_JSON, MAX_RESULT_JSON};

/// A Markdown report of the kept results and the logged pairs.
pub fn run(root: &Path, seen: &Path, pairs: &Path) -> anyhow::Result<String> {
    let mut pages: BTreeMap<String, (String, String)> = BTreeMap::new();
    let mut languages: BTreeMap<String, String> = BTreeMap::new();
    if let Ok(dir) = std::fs::read_dir(units(root)) {
        for e in dir.filter_map(|e| e.ok()) {
            if let Ok(b) = read(&e.path().join(JOB_FILE), MAX_JOB_JSON) {
                if let Ok(j) = serde_json::from_slice::<Job>(&b) {
                    languages.insert(j.id.clone(), j.language);
                    pages.insert(j.id.clone(), (j.doc_id, j.group));
                }
            }
        }
    }
    let mut out = String::from(
        "| Result | Page | Group | Client | Plan class | Runtime | GPU | Outcome | Device | Model | Load s | Read s | Crops read | Unit error |\n|---|---|---|---|---|---|---|---|---|---|---|---|---|---|\n",
    );
    let mut names: Vec<_> = std::fs::read_dir(seen)
        .map(|d| d.filter_map(|e| e.ok()).map(|e| e.path()).collect())
        .unwrap_or_default();
    names.sort();
    for dir in names {
        let Ok(b) = read(&dir.join(RESULT_FILE), MAX_RESULT_JSON) else {
            continue;
        };
        let Ok(r) = serde_json::from_slice::<ResultManifest>(&b) else {
            continue;
        };
        let name = dir
            .file_name()
            .unwrap_or_default()
            .to_string_lossy()
            .into_owned();
        let (doc, group) = pages.get(&r.job_id).cloned().unwrap_or_default();
        let h = &r.host;
        let o = |s: &Option<String>| s.clone().unwrap_or_default();
        let _ = writeln!(
            out,
            "| {name} | {doc} | {group} | {} | {} | {} | {} | {:?} | {} | {} | {:.1} | {:.1} | {}/{} | {} |",
            o(&h.boinc_client),
            o(&h.plan_class),
            o(&h.runtime),
            o(&h.gpu),
            r.outcome,
            r.device,
            o(&r.model),
            r.load_ms as f64 / 1000.0,
            r.engine_ms as f64 / 1000.0,
            r.read,
            r.crops,
            o(&r.unit_error)
        );
    }
    out.push_str("\n| Job | Page | A | B | Agree | Crop | Dice |\n|---|---|---|---|---|---|---|\n");
    if let Ok(text) = std::fs::read_to_string(pairs) {
        let log = PairLog::read(&text);
        for v in &log.pairs {
            let job = v["job_id"].as_str().unwrap_or("");
            let doc = pages.get(job).map(|p| p.0.as_str()).unwrap_or("");
            let crops = v["crops"].as_array().cloned().unwrap_or_default();
            if crops.is_empty() {
                let _ = writeln!(
                    out,
                    "| {}… | {doc} | {} | {} | {} | {} | n/a |",
                    job.get(..12).unwrap_or(job),
                    v["a"]["device"],
                    v["b"]["device"],
                    v["agree"],
                    v["reason"].as_str().unwrap_or("none compared"),
                );
            }
            for c in &crops {
                let _ = writeln!(
                    out,
                    "| {}… | {doc} | {} | {} | {} | {} | {} |",
                    job.get(..12).unwrap_or(job),
                    v["a"]["device"],
                    v["b"]["device"],
                    v["agree"],
                    c["id"].as_str().unwrap_or(""),
                    c["dice"]
                        .as_f64()
                        .map_or("n/a".into(), |d| format!("{d:.4}")),
                );
            }
        }
        out.push_str(&log.units_table("Language", &languages));
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn line(job: &str, a: &str, b: &str, agree: bool) -> String {
        serde_json::json!({
            "a": {"result": a, "device": "gpu"}, "b": {"result": b, "device": "cpu"},
            "agree": agree, "job_id": job, "crops": [{"id": "c01", "dice": 0.5}],
        })
        .to_string()
    }

    #[test]
    fn the_report_lists_a_repeated_pair_once_and_ends_with_the_units() {
        let tmp = tempfile::tempdir().unwrap();
        let pairs = tmp.path().join("pairs.jsonl");
        let rows = [line("j1", "r0", "r1", false), line("j1", "r1", "r0", false)];
        std::fs::write(&pairs, rows.join("\n")).unwrap();
        let report = run(tmp.path(), &tmp.path().join("seen"), &pairs).unwrap();
        assert_eq!(report.matches("| j1… |").count(), 1, "{report}");
        assert!(report.contains("|  | 2 | 1 | 1 | 0 | 0 |"), "{report}");
    }

    #[test]
    fn the_report_is_the_same_for_old_and_new_rows() {
        let tmp = tempfile::tempdir().unwrap();
        let pairs = tmp.path().join("pairs.jsonl");
        let old = [
            line("j1", "r0", "r1", false),
            line("j1", "r1", "r0", false),
            line("j1", "r2", "r0", false),
            line("j1", "r2", "r1", true),
            line("j1", "r0", "r1", false),
        ];
        let new = [
            line("j1", "r0", "r1", false),
            line("j1", "r2", "r0", false),
            line("j1", "r2", "r1", true),
        ];
        std::fs::write(&pairs, old.join("\n")).unwrap();
        let from_old = run(tmp.path(), &tmp.path().join("seen"), &pairs).unwrap();
        std::fs::write(&pairs, new.join("\n")).unwrap();
        let from_new = run(tmp.path(), &tmp.path().join("seen"), &pairs).unwrap();
        assert_eq!(from_old, from_new);
        assert!(from_new.contains("|  | 3 | 1 | 3 | 0 | 1 |"), "{from_new}");
    }
}
