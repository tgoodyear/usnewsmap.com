//! Reads back what the validator kept: one row per result, with the page,
//! host, outcome, time and each reader's estimate, plus every compared
//! pair's verdict.
use super::{units, JOB_FILE, RESULT_FILE};
use crate::{pairlog::PairLog, read};
use std::{collections::BTreeMap, fmt::Write as _, path::Path};
use usnm_ocr_contract::quality::{Job, ResultManifest, MAX_JOB_JSON, MAX_RESULT_JSON};

fn opt(x: Option<f64>) -> String {
    x.map_or(String::new(), |v| format!("{v:.4}"))
}

/// A Markdown report of the kept results and the logged pairs.
pub fn run(root: &Path, seen: &Path, pairs: &Path) -> anyhow::Result<String> {
    let mut pages: BTreeMap<String, (String, String)> = BTreeMap::new();
    if let Ok(dir) = std::fs::read_dir(units(root)) {
        for e in dir.filter_map(|e| e.ok()) {
            if let Ok(b) = read(&e.path().join(JOB_FILE), MAX_JOB_JSON) {
                if let Ok(j) = serde_json::from_slice::<Job>(&b) {
                    pages.insert(j.id.clone(), (j.doc_id, j.group));
                }
            }
        }
    }
    let mut out = String::from(
        "| Result | Page | Group | Client | Plan class | Outcome | Seconds | Reader | Est. CER | Completeness | Findable content | Findable places | Unit error |\n|---|---|---|---|---|---|---|---|---|---|---|---|---|\n",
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
        let o = |s: &Option<String>| s.clone().unwrap_or_default();
        if r.pages.is_empty() {
            let head = format!(
                "| {name} | {doc} | {group} | {} | {} | {:?} | {:.1} |",
                o(&r.host.boinc_client),
                o(&r.host.plan_class),
                r.outcome,
                r.timings.total_ms as f64 / 1000.0
            );
            if r.readers.is_empty() {
                let _ = writeln!(out, "{head} | | | | | {} |", o(&r.unit_error));
            }
            for x in &r.readers {
                let _ = writeln!(
                    out,
                    "{head} {} | {} | {} | {} | {} | |",
                    x.name,
                    opt(x.est_cer),
                    opt(x.completeness),
                    opt(x.findable_content),
                    opt(x.findable_places),
                );
            }
        } else {
            for pr in &r.pages {
                let head = format!(
                    "| {name} | {} | {group} | {} | {} | {:?} | {:.1} |",
                    pr.doc_id,
                    o(&r.host.boinc_client),
                    o(&r.host.plan_class),
                    pr.outcome,
                    pr.timings.total_ms as f64 / 1000.0
                );
                if pr.readers.is_empty() {
                    let _ = writeln!(out, "{head} | | | | | {} |", o(&pr.unit_error));
                }
                for x in &pr.readers {
                    let _ = writeln!(
                        out,
                        "{head} {} | {} | {} | {} | {} | |",
                        x.name,
                        opt(x.est_cer),
                        opt(x.completeness),
                        opt(x.findable_content),
                        opt(x.findable_places),
                    );
                }
            }
        }
    }
    out.push_str("\n| Job | Page | A | B | Agree | Reason |\n|---|---|---|---|---|---|\n");
    if let Ok(text) = std::fs::read_to_string(pairs) {
        // Each unordered pair of a unit once, as first logged (#1857).
        let log = PairLog::read(&text);
        for v in &log.pairs {
            let job = v["job_id"].as_str().unwrap_or("");
            let doc = pages.get(job).map(|p| p.0.as_str()).unwrap_or("");
            let _ = writeln!(
                out,
                "| {}… | {doc} | {} | {} | {} | {} |",
                job.get(..12).unwrap_or(job),
                v["a"]["result"].as_str().unwrap_or(""),
                v["b"]["result"].as_str().unwrap_or(""),
                v["agree"],
                v["reason"].as_str().unwrap_or(""),
            );
        }
        let groups = pages
            .iter()
            .map(|(j, p)| (j.clone(), p.1.clone()))
            .collect();
        out.push_str(&log.units_table("Group", &groups));
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn line(job: &str, a: &str, b: &str, agree: bool) -> String {
        serde_json::json!({
            "a": {"result": a}, "b": {"result": b}, "agree": agree, "job_id": job,
            "modes": [{"mode": "page", "dice": 0.9}],
        })
        .to_string()
    }

    #[test]
    fn the_report_counts_pairs_not_rows_and_is_the_same_for_old_and_new_rows() {
        let tmp = tempfile::tempdir().unwrap();
        let pairs = tmp.path().join("pairs.jsonl");
        let old = [
            line("j1", "r0", "r1", false),
            line("j1", "r1", "r0", false),
            line("j1", "r2", "r0", true),
            line("j1", "r0", "r1", false),
        ];
        let new = [line("j1", "r0", "r1", false), line("j1", "r2", "r0", true)];
        let report = |rows: &[String]| {
            std::fs::write(&pairs, rows.join("\n")).unwrap();
            run(tmp.path(), &tmp.path().join("seen"), &pairs).unwrap()
        };
        let from_new = report(&new);
        assert_eq!(report(&old), from_new);
        assert_eq!(from_new.matches("| j1… |").count(), 2, "{from_new}");
        assert!(from_new.contains("|  | 3 | 1 | 2 | 0 | 1 |"), "{from_new}");
    }
}
