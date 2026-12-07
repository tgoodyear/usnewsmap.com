//! Reads back what the validator kept: one row per result and mode, with
//! the page, host, device, time and memory, plus every compared pair's Dice.
use super::{unit_dirs, JOB_FILE, RESULT_FILE};
use crate::{pairlog::PairLog, read};
use std::{collections::BTreeMap, fmt::Write as _, path::Path};
use usnm_ocr_contract::surya::{Job, ResultManifest, MAX_JSON};

/// A Markdown report of the kept results and the logged pairs.
pub fn run(root: &Path, seen: &Path, pairs: &Path) -> anyhow::Result<String> {
    let mut pages: BTreeMap<String, (String, String)> = BTreeMap::new();
    for unit in unit_dirs(root).unwrap_or_default() {
        if let Ok(b) = read(&unit.join(JOB_FILE), MAX_JSON) {
            if let Ok(j) = serde_json::from_slice::<Job>(&b) {
                pages.insert(j.id.clone(), (j.doc_id, j.group));
            }
        }
    }
    let mut out = String::from(
        "| Result | Page | Group | Client | Plan class | Runtime | GPU | Mode | Outcome | Device | GPU layers | Seconds | CPU s | Peak RSS MiB | GPU MiB | Tiles | Unit error |\n|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|\n",
    );
    let mut names: Vec<_> = std::fs::read_dir(seen)
        .map(|d| d.filter_map(|e| e.ok()).map(|e| e.path()).collect())
        .unwrap_or_default();
    names.sort();
    for dir in names {
        let Ok(b) = read(&dir.join(RESULT_FILE), MAX_JSON) else {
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
        let head = format!(
            "| {name} | {doc} | {group} | {} | {} | {} | {} |",
            o(&h.boinc_client),
            o(&h.plan_class),
            o(&h.runtime),
            o(&h.gpu)
        );
        if r.runs.is_empty() {
            let _ = writeln!(out, "{head} | | | | | | | | | | {} |", o(&r.unit_error));
        }
        for x in &r.runs {
            let _ = writeln!(
                out,
                "{head} {} | {:?} | {} | {} | {:.0} | {:.0} | {} | {} | {} | |",
                x.mode.name(),
                x.outcome,
                x.device,
                o(&x.gpu_layers),
                x.engine_ms as f64 / 1000.0,
                x.cpu_secs.unwrap_or(0.0),
                x.peak_rss_kib
                    .map_or(String::new(), |k| (k / 1024).to_string()),
                x.gpu_mem_peak_mib.map_or(String::new(), |m| m.to_string()),
                x.tiles.map_or(String::new(), |t| t.to_string()),
            );
        }
    }
    out.push_str("\n| Job | Page | A | B | Agree | Mode | Dice |\n|---|---|---|---|---|---|---|\n");
    if let Ok(text) = std::fs::read_to_string(pairs) {
        // Each unordered pair of a unit once, as first logged (#1857).
        let log = PairLog::read(&text);
        for v in &log.pairs {
            let job = v["job_id"].as_str().unwrap_or("");
            let doc = pages.get(job).map(|p| p.0.as_str()).unwrap_or("");
            let modes = v["modes"].as_array().cloned().unwrap_or_default();
            if modes.is_empty() {
                // Two unit errors, no mode in common, or different jobs.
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
            for m in &modes {
                let _ = writeln!(
                    out,
                    "| {}… | {doc} | {} | {} | {} | {} | {} |",
                    job.get(..12).unwrap_or(job),
                    v["a"]["device"],
                    v["b"]["device"],
                    v["agree"],
                    m["mode"].as_str().unwrap_or(""),
                    m["dice"]
                        .as_f64()
                        .map_or("n/a".into(), |d| format!("{d:.4}")),
                );
            }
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
