//! Reads back what the validator kept: one row per result, with the page,
//! host, device, model, outcome, times and crops read, plus every compared
//! pair's Dice per crop and agreement per unit.
//!
//! The validator logs a line per compare call, so a unit with a third or
//! fourth result has its earlier pairs logged again, in both orders (#1857).
//! Rows of the log are therefore not pairs: this report lists each unordered
//! pair of a unit once and counts agreement per unit.
use super::{units, JOB_FILE, RESULT_FILE};
use crate::read;
use std::{
    collections::{BTreeMap, BTreeSet},
    fmt::Write as _,
    path::Path,
};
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
        out.push_str(&log.units_table(&languages));
    }
    Ok(out)
}

/// What one unit's lines of the pair log say.
#[derive(Default)]
struct Unit {
    results: BTreeSet<String>,
    rows: usize,
    pairs: usize,
    first_agrees: bool,
    any_agrees: bool,
}

/// The pair log with each unordered pair of a unit kept once, as first
/// logged, and every line counted towards its unit.
#[derive(Default)]
struct PairLog {
    pairs: Vec<serde_json::Value>,
    units: BTreeMap<String, Unit>,
}

impl PairLog {
    fn read(text: &str) -> Self {
        let mut log = Self::default();
        let mut seen: BTreeSet<(String, String, String)> = BTreeSet::new();
        for line in text.lines() {
            let Ok(v) = serde_json::from_str::<serde_json::Value>(line) else {
                continue;
            };
            let name = |side: &str| v[side]["result"].as_str().unwrap_or("").to_owned();
            let job = v["job_id"].as_str().unwrap_or("").to_owned();
            let (a, b) = (name("a"), name("b"));
            let agree = v["agree"].as_bool().unwrap_or(false);
            let unit = log.units.entry(job.clone()).or_default();
            if unit.rows == 0 {
                unit.first_agrees = agree;
            }
            unit.rows += 1;
            unit.any_agrees |= agree;
            unit.results.extend([a.clone(), b.clone()]);
            let (low, high) = if a <= b { (a, b) } else { (b, a) };
            if seen.insert((job, low, high)) {
                unit.pairs += 1;
                log.pairs.push(v);
            }
        }
        log
    }

    /// Agreement per unit, by the job's language and its number of results.
    /// A unit whose job is not under this campaign's root has no language.
    fn units_table(&self, languages: &BTreeMap<String, String>) -> String {
        // Units, logged rows, distinct pairs, first pair agrees, any pair agrees.
        let mut groups: BTreeMap<(&str, usize), [usize; 5]> = BTreeMap::new();
        for (job, u) in &self.units {
            let language = languages.get(job).map_or("", String::as_str);
            let g = groups.entry((language, u.results.len())).or_default();
            g[0] += 1;
            g[1] += u.rows;
            g[2] += u.pairs;
            g[3] += usize::from(u.first_agrees);
            g[4] += usize::from(u.any_agrees);
        }
        let mut out = String::from(
            "\n| Language | Results in the unit | Units | Logged rows | Distinct pairs | Units whose first pair agrees | Units with any agreeing pair |\n|---|---|---|---|---|---|---|\n",
        );
        for ((language, results), g) in groups {
            let _ = writeln!(
                out,
                "| {language} | {results} | {} | {} | {} | {} | {} |",
                g[0], g[1], g[2], g[3], g[4]
            );
        }
        out
    }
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
    fn a_pair_logged_again_on_a_later_pass_is_listed_once() {
        // Unit j1: the first pair disagrees, a third result arrives and the
        // validator logs the old pair again in both orders with the new ones.
        // Unit j2: one pair that agrees.
        let rows = [
            line("j1", "r0", "r1", false),
            line("j2", "s0", "s1", true),
            line("j1", "r1", "r0", false),
            line("j1", "r2", "r0", false),
            line("j1", "r2", "r1", true),
            line("j1", "r0", "r1", false),
            "not json".to_owned(),
        ];
        let log = PairLog::read(&rows.join("\n"));
        let listed: Vec<_> = log
            .pairs
            .iter()
            .map(|v| {
                (
                    v["a"]["result"].as_str().unwrap(),
                    v["b"]["result"].as_str().unwrap(),
                )
            })
            .collect();
        assert_eq!(
            listed,
            [("r0", "r1"), ("s0", "s1"), ("r2", "r0"), ("r2", "r1")]
        );
        let j1 = &log.units["j1"];
        assert_eq!((j1.results.len(), j1.rows, j1.pairs), (3, 5, 3));
        assert!(!j1.first_agrees && j1.any_agrees);
        let languages = BTreeMap::from([("j1".to_owned(), "de".to_owned())]);
        let table = log.units_table(&languages);
        assert!(table.contains("| de | 3 | 1 | 5 | 3 | 0 | 1 |"), "{table}");
        assert!(table.contains("|  | 2 | 1 | 1 | 1 | 1 | 1 |"), "{table}");
    }

    #[test]
    fn the_report_lists_a_repeated_pair_once_and_ends_with_the_units() {
        let tmp = tempfile::tempdir().unwrap();
        let pairs = tmp.path().join("pairs.jsonl");
        let rows = [line("j1", "r0", "r1", false), line("j1", "r1", "r0", false)];
        std::fs::write(&pairs, rows.join("\n")).unwrap();
        let report = run(tmp.path(), &tmp.path().join("seen"), &pairs).unwrap();
        assert_eq!(report.matches("| j1… |").count(), 1, "{report}");
        assert!(report.contains("|  | 2 | 1 | 2 | 1 | 0 | 0 |"), "{report}");
    }
}
