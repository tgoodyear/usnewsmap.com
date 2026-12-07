//! The validators' pair logs (`<project>/{qwen,quality,surya}/pairs.jsonl`) and how every reader
//! counts them (#1857).
//!
//! The stock validator may compare a unit's results again whenever one more arrives, in either
//! order, and each `compare` call appends a row. So a log holds a pair several times, and a unit
//! with four results holds far more rows than pairs. Counting rows weights a unit by how often
//! the validator came back to it.
//!
//! [`PairLog::read_bytes`], used by every `summary`, counts pairs and units instead. A pair is
//! the unordered pair of result names within a job. The first row of a pair in file order is the
//! pair's row and later rows of it are dropped. Each line is parsed on its own, so a row whose
//! write stopped part-way hides nothing but itself. Fields a row may carry beyond those read
//! here are ignored.
use std::{
    collections::{BTreeMap, BTreeSet},
    fmt::Write as _,
};

/// What one unit's rows of a pair log say, with each unordered pair counted once.
#[derive(Default)]
pub struct Unit {
    pub results: BTreeSet<String>,
    pub pairs: usize,
    /// The unit's first logged pair agrees.
    pub first_agrees: bool,
    /// Some pair of the unit agrees.
    pub any_agrees: bool,
}

/// A pair log with each unordered pair of a job kept once, as first logged.
#[derive(Default)]
pub struct PairLog {
    /// The kept rows, in file order.
    pub pairs: Vec<serde_json::Value>,
    pub units: BTreeMap<String, Unit>,
}

impl PairLog {
    /// Reads JSON Lines text; a line that is not JSON is skipped. Rows are identified by
    /// `job_id` and the two `result` names alone, so a pair logged again, or in the other
    /// order, is one pair.
    pub fn read(text: &str) -> Self {
        Self::read_bytes(text.as_bytes())
    }

    /// [`PairLog::read`] from the file's bytes. Each line is parsed on its own, so a line that
    /// is not JSON, or not UTF-8 (a write that stopped inside a character), is passed over and
    /// the rows around it are still read.
    pub fn read_bytes(bytes: &[u8]) -> Self {
        let mut log = Self::default();
        let mut seen: BTreeSet<(String, String, String)> = BTreeSet::new();
        for line in bytes.split(|b| *b == b'\n') {
            let Ok(v) = serde_json::from_slice::<serde_json::Value>(line) else {
                continue;
            };
            let name = |side: &str| v[side]["result"].as_str().unwrap_or("").to_owned();
            let job = v["job_id"].as_str().unwrap_or("").to_owned();
            let (a, b) = (name("a"), name("b"));
            let (low, high) = if a <= b { (a, b) } else { (b, a) };
            if !seen.insert((job.clone(), low.clone(), high.clone())) {
                continue;
            }
            let agree = v["agree"].as_bool().unwrap_or(false);
            let unit = log.units.entry(job).or_default();
            if unit.pairs == 0 {
                unit.first_agrees = agree;
            }
            unit.pairs += 1;
            unit.any_agrees |= agree;
            unit.results.extend([low, high]);
            log.pairs.push(v);
        }
        log
    }

    /// Agreement per unit, by a label of the job (its language or group) and its number of
    /// results. A unit with no label gets an empty one.
    pub fn units_table(&self, label: &str, labels: &BTreeMap<String, String>) -> String {
        // Units, distinct pairs, first pair agrees, any pair agrees.
        let mut groups: BTreeMap<(&str, usize), [usize; 4]> = BTreeMap::new();
        for (job, u) in &self.units {
            let l = labels.get(job).map_or("", String::as_str);
            let g = groups.entry((l, u.results.len())).or_default();
            g[0] += 1;
            g[1] += u.pairs;
            g[2] += usize::from(u.first_agrees);
            g[3] += usize::from(u.any_agrees);
        }
        let mut out = format!(
            "\n| {label} | Results in the unit | Units | Pairs | Units whose first pair agrees | Units with any agreeing pair |\n|---|---|---|---|---|---|\n"
        );
        for ((l, results), g) in groups {
            let _ = writeln!(
                out,
                "| {l} | {results} | {} | {} | {} | {} |",
                g[0], g[1], g[2], g[3]
            );
        }
        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A field later writers may add: the two result names sorted and joined. The reader does
    /// not use it; rows with and without it must give one answer.
    fn pair_key(a: &str, b: &str) -> String {
        let (low, high) = if a <= b { (a, b) } else { (b, a) };
        format!("{low}+{high}")
    }

    fn row(job: &str, a: &str, b: &str, agree: bool, marked: bool) -> String {
        let mut v = serde_json::json!({
            "a": {"result": a, "device": "gpu"}, "b": {"result": b, "device": "cpu"},
            "agree": agree, "job_id": job,
        });
        if marked {
            v["pair_key"] = pair_key(a, b).into();
        }
        v.to_string()
    }

    /// Unit j1 gets a third and a fourth result: the validator logs the old pairs again,
    /// in both orders. Unit j2 has one pair that agrees.
    fn old_rows() -> Vec<String> {
        vec![
            row("j1", "r0", "r1", false, false),
            row("j2", "s0", "s1", true, false),
            row("j1", "r1", "r0", false, false),
            row("j1", "r2", "r0", false, false),
            row("j1", "r2", "r1", true, false),
            row("j1", "r0", "r1", false, false),
            row("j1", "r3", "r0", false, false),
            row("j1", "r3", "r1", false, false),
            row("j1", "r3", "r2", false, false),
            "not json".to_owned(),
        ]
    }

    /// The same history as the old rows, as a writer that skips a pair it holds writes it.
    fn new_rows() -> Vec<String> {
        vec![
            row("j1", "r0", "r1", false, true),
            row("j2", "s0", "s1", true, true),
            row("j1", "r2", "r0", false, true),
            row("j1", "r2", "r1", true, true),
            row("j1", "r3", "r0", false, true),
            row("j1", "r3", "r1", false, true),
            row("j1", "r3", "r2", false, true),
        ]
    }

    fn answer(rows: &[String]) -> (Vec<String>, String) {
        let log = PairLog::read(&rows.join("\n"));
        let listed = log
            .pairs
            .iter()
            .map(|v| {
                pair_key(
                    v["a"]["result"].as_str().unwrap(),
                    v["b"]["result"].as_str().unwrap(),
                )
            })
            .collect();
        let labels = BTreeMap::from([("j1".to_owned(), "de".to_owned())]);
        (listed, log.units_table("Language", &labels))
    }

    #[test]
    fn old_new_and_mixed_files_give_one_answer() {
        let (old, new) = (old_rows(), new_rows());
        let want = answer(&new);
        assert_eq!(
            want.0,
            ["r0+r1", "s0+s1", "r0+r2", "r1+r2", "r0+r3", "r1+r3", "r2+r3"]
        );
        assert!(want.1.contains("| de | 4 | 1 | 6 | 0 | 1 |"), "{}", want.1);
        assert!(want.1.contains("|  | 2 | 1 | 1 | 1 | 1 |"), "{}", want.1);
        assert_eq!(answer(&old), want, "old rows only");
        // The writer was deployed part way: old rows, then marked ones, and a pair the old
        // rows hold written again because the index did not know it.
        let mixed: Vec<String> = old[..5]
            .iter()
            .cloned()
            .chain([row("j1", "r1", "r0", false, true)])
            .chain(new[4..].iter().cloned())
            .collect();
        assert_eq!(answer(&mixed), want, "old then new rows");
        let reversed: Vec<String> = new[..4]
            .iter()
            .cloned()
            .chain(old[5..].iter().cloned())
            .collect();
        assert_eq!(answer(&reversed), want, "new then old rows");
    }

    #[test]
    fn a_fragment_that_stops_inside_a_character_hides_no_other_row() {
        // "é" is two bytes; the write stopped after the first.
        let mut bytes = row("j1", "r0", "r1", true, true).into_bytes();
        bytes.push(b'\n');
        bytes.extend_from_slice(b"{\"job_id\":\"caf\xc3");
        bytes.push(b'\n');
        bytes.extend_from_slice(row("j2", "s0", "s1", true, true).as_bytes());
        bytes.push(b'\n');
        assert!(std::str::from_utf8(&bytes).is_err());
        let log = PairLog::read_bytes(&bytes);
        assert_eq!(log.pairs.len(), 2);
        assert_eq!(log.units.len(), 2);
    }

    #[test]
    fn a_later_row_of_a_pair_never_changes_the_count_of_agreeing_units() {
        // The pair's first row decides for the per-unit counts; a later row of the pair (a repeat
        // in an old file, or the pair judged again under another rule) does not change them.
        let rows = [
            row("j1", "r0", "r1", false, false),
            row("j1", "r1", "r0", true, false),
        ];
        let log = PairLog::read(&rows.join("\n"));
        assert!(!log.units["j1"].any_agrees && !log.units["j1"].first_agrees);
        assert_eq!(log.units["j1"].pairs, 1);
    }
}
