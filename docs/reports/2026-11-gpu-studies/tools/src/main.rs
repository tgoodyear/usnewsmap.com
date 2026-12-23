//! Scoring and checks for the GPU studies. Everything an engine returned is read as data.
//!
//! cut     crops from `usnm-boinc qwen local-unit` directories, as PNGs
//! score   pooled CER and WER by group, with page-clustered bootstrap limits and paired differences
//! ops     insertions, substitutions and deletions per crop, one row per reader and crop
//! agree   pairwise symmetric edit rate and word-bag Dice between readers; never accuracy
//! invent  the invented-text check of protocol.md
//! columns geometric column order from ALTO
//! order   rank correlation of a reader's word order against a geometric column order
//! yid-*   the Yiddish test set and newspaper agreement (see `yiddish.rs`)
mod yiddish;

use anyhow::{bail, Context, Result};
use clap::{Parser, Subcommand};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};
use usnm_ocr_survey::score::{cer_wer, read_jsonl, Counts};
use usnm_core::ja;
use usnm_ocr_survey::{distance, text};

#[derive(Parser)]
struct Cli {
    #[command(subcommand)]
    cmd: Cmd,
}

#[derive(Subcommand)]
enum Cmd {
    /// PNG pages (from opj_decompress) to JPEG at quality 95
    Jpeg {
        #[arg(long)]
        input: PathBuf,
        #[arg(long)]
        out: PathBuf,
    },
    Cut {
        #[arg(long)]
        units: PathBuf,
        #[arg(long)]
        out: PathBuf,
    },
    Score {
        #[arg(long)]
        refs: PathBuf,
        /// NAME=FILE; repeatable
        #[arg(long = "hyp")]
        hyps: Vec<String>,
        /// Reader the others are paired against
        #[arg(long)]
        baseline: Option<String>,
        #[arg(long)]
        out: PathBuf,
        #[arg(long, default_value_t = 2000)]
        resamples: usize,
        #[arg(long, default_value_t = 202611)]
        seed: u64,
        /// Post-hoc secondary score: fold long s, the double hyphen and superscript e on both sides
        #[arg(long)]
        fold: bool,
    },
    /// Insertions, substitutions and deletions of one Levenshtein alignment per crop and reader, normalized as `score` does
    Ops {
        #[arg(long)]
        refs: PathBuf,
        /// NAME=FILE; repeatable
        #[arg(long = "hyp")]
        hyps: Vec<String>,
        #[arg(long)]
        out: PathBuf,
        /// The same folding as `score --fold`
        #[arg(long)]
        fold: bool,
    },
    Agree {
        /// JSONL rows {"id","page","group"}
        #[arg(long)]
        items: PathBuf,
        #[arg(long = "hyp")]
        hyps: Vec<String>,
        #[arg(long)]
        out: PathBuf,
        #[arg(long, default_value_t = 2000)]
        resamples: usize,
        #[arg(long, default_value_t = 202611)]
        seed: u64,
    },
    Invent {
        #[arg(long)]
        refs: PathBuf,
        #[arg(long = "hyp")]
        hyps: Vec<String>,
        #[arg(long)]
        out: PathBuf,
    },
    /// Japanese crops by the protocol's box rule: JSONL {id,page,group,image_path} in, PNGs and crops.jsonl out
    JaCut {
        #[arg(long)]
        pages: PathBuf,
        #[arg(long)]
        out: PathBuf,
    },
    /// Japanese character bigram F1 between readers and against machine references; failure counts
    JaScore {
        /// JSONL rows {"id","page","group","ref"?}
        #[arg(long)]
        items: PathBuf,
        #[arg(long = "hyp")]
        hyps: Vec<String>,
        #[arg(long)]
        out: PathBuf,
    },
    /// Freeze the GT4HistOCR dta19 sample of the Study 5 amendment
    SelectDta {
        #[arg(long)]
        dta: PathBuf,
        #[arg(long)]
        out: PathBuf,
    },
    /// The `stop` guard applied to finished readings: keep the text before the repeated run plus one period
    GuardCut {
        #[arg(long)]
        input: PathBuf,
        #[arg(long)]
        out: PathBuf,
    },
    /// Column structure of ALTO pages: the geometric reading order and word count per page
    Columns {
        /// ALTO files, as <id>.xml
        #[arg(long)]
        alto_dir: PathBuf,
        #[arg(long)]
        out: PathBuf,
    },
    Order {
        /// JSONL rows {"id","words":[...]} in geometric column order
        #[arg(long)]
        reference: PathBuf,
        #[arg(long = "hyp")]
        hyps: Vec<String>,
        #[arg(long)]
        out: PathBuf,
    },
    /// `usnm_qwen` bundle units of ALTO line crops from the Jochre corpus's test pages
    YidUnits {
        /// Directory of <id>.png and <id>_alto4.xml
        #[arg(long)]
        pages: PathBuf,
        /// Page ids, one per line
        #[arg(long)]
        list: PathBuf,
        /// Engine JSON (image, llama, models, weights) of the native app being run
        #[arg(long)]
        engine: PathBuf,
        #[arg(long)]
        prompt_version: u32,
        #[arg(long, default_value = "jochre-test")]
        group: String,
        /// Crops per unit; small enough that every crop's generation record fits in diag.txt
        #[arg(long, default_value_t = 56)]
        max_crops: usize,
        #[arg(long, default_value_t = 14_400)]
        timeout_secs: u32,
        #[arg(long)]
        out: PathBuf,
    },
    /// Newspaper silver-set units: one selected production crop per page, rebundled for a request version
    YidSilver {
        /// JSONL rows {"doc","crop","title"}
        #[arg(long)]
        selection: PathBuf,
        /// Directory of <doc>/qwen.json and <doc>/page.jpg from the production units
        #[arg(long)]
        src: PathBuf,
        #[arg(long)]
        engine: PathBuf,
        #[arg(long)]
        prompt_version: u32,
        #[arg(long, default_value_t = 25)]
        pages_per_unit: usize,
        #[arg(long, default_value_t = 14_400)]
        timeout_secs: u32,
        #[arg(long)]
        out: PathBuf,
        /// Also write each crop as <doc>_<crop>.png here
        #[arg(long)]
        crops: Option<PathBuf>,
    },
    /// The units' line crops as PNG files, for engines that read crops outside the app
    YidCut {
        #[arg(long)]
        pages: PathBuf,
        #[arg(long)]
        refs: PathBuf,
        #[arg(long)]
        out: PathBuf,
    },
    /// Readings, generation records and timings out of finished units
    YidCollect {
        #[arg(long)]
        units: PathBuf,
        #[arg(long)]
        out: PathBuf,
        #[arg(long)]
        summary: PathBuf,
    },
    /// Check the YIVO simplification against the corpus's own _simplified.txt files
    YidYivo {
        #[arg(long)]
        pages: PathBuf,
        #[arg(long)]
        list: PathBuf,
        #[arg(long)]
        out: PathBuf,
    },
    /// Page and line CER against the gold, the paper's way and ours, with page-clustered limits
    YidScore {
        #[arg(long)]
        pages: PathBuf,
        #[arg(long)]
        list: PathBuf,
        /// refs.jsonl from yid-units
        #[arg(long)]
        refs: PathBuf,
        /// NAME=FILE, rows {"page","text"}; repeatable
        #[arg(long = "page-hyp")]
        page_hyps: Vec<String>,
        /// NAME=FILE, rows from yid-collect; repeatable
        #[arg(long = "line-hyp")]
        line_hyps: Vec<String>,
        /// page<TAB>group, for a breakdown
        #[arg(long)]
        groups: Option<PathBuf>,
        #[arg(long)]
        out: PathBuf,
        #[arg(long, default_value_t = 2000)]
        resamples: usize,
        #[arg(long, default_value_t = 202611)]
        seed: u64,
    },
    /// Agreement between readers on untranscribed crops, and distance from one reader taken as reference
    YidAgree {
        /// JSONL rows {"id","page"}
        #[arg(long)]
        items: PathBuf,
        #[arg(long = "hyp")]
        hyps: Vec<String>,
        #[arg(long)]
        reference: String,
        #[arg(long)]
        out: PathBuf,
        #[arg(long, default_value_t = 2000)]
        resamples: usize,
        #[arg(long, default_value_t = 202611)]
        seed: u64,
    },
}

fn hyp_file(path: &Path) -> Result<HashMap<String, String>> {
    let mut m = HashMap::new();
    for r in read_jsonl(path)? {
        let id = r["id"].as_str().context("output row without id")?.to_string();
        // Non-string text is treated as a missing output, not an error of the scorer.
        if let Some(t) = r["text"].as_str() {
            m.insert(id, t.to_string());
        }
    }
    Ok(m)
}

fn specs(list: &[String]) -> Result<Vec<(String, HashMap<String, String>)>> {
    list.iter()
        .map(|s| {
            let (n, f) = s.split_once('=').context("--hyp NAME=FILE")?;
            Ok((n.to_string(), hyp_file(Path::new(f))?))
        })
        .collect()
}

struct Rng(u64);
impl Rng {
    fn next(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9E37_79B9_7F4A_7C15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        z ^ (z >> 31)
    }
}

fn pct(v: &mut [f64], p: f64) -> f64 {
    v.sort_by(|a, b| a.total_cmp(b));
    v[((v.len() - 1) as f64 * p).round() as usize]
}

/// Percentile limits of a ratio statistic, resampling whole pages.
fn boot(pages: &[Vec<(f64, f64)>], n: usize, rng: &mut Rng) -> (f64, f64) {
    let mut stats = Vec::with_capacity(n);
    for _ in 0..n {
        let (mut a, mut b) = (0.0, 0.0);
        for _ in 0..pages.len() {
            for (x, y) in &pages[(rng.next() % pages.len() as u64) as usize] {
                a += x;
                b += y;
            }
        }
        stats.push(if b > 0.0 { a / b } else { 0.0 });
    }
    (pct(&mut stats, 0.025), pct(&mut stats, 0.975))
}

fn paged<T: Clone>(rows: &[(String, T)]) -> Vec<Vec<T>> {
    let mut m: BTreeMap<&str, Vec<T>> = BTreeMap::new();
    for (p, v) in rows {
        m.entry(p).or_default().push(v.clone());
    }
    m.into_values().collect()
}

fn folded(s: &str) -> String {
    s.replace('ſ', "s").replace('⸗', "-").replace('\u{2E17}', "-").replace('\u{0364}', "\u{0308}").replace('ʒ', "z").replace('¬', "-")
}

fn score(refs: &Path, hyps: &[String], baseline: Option<String>, out: &Path, n: usize, seed: u64, fold: bool) -> Result<()> {
    let refs = read_jsonl(refs)?;
    let hyps = specs(hyps)?;
    let mut rng = Rng(seed);
    let mut groups: BTreeMap<String, Vec<&Value>> = BTreeMap::new();
    for r in &refs {
        groups.entry("all".into()).or_default().push(r);
        for k in ["source", "lang"] {
            if let Some(g) = r[k].as_str() {
                groups.entry(format!("{k}:{g}")).or_default().push(r);
            }
        }
    }
    let counts = |name: usize, r: &Value| -> (Counts, bool) {
        let id = r["id"].as_str().unwrap_or("");
        let truth = r["ref"].as_str().unwrap_or("");
        let f = |x: &str| if fold { folded(x) } else { x.to_string() };
        match hyps[name].1.get(id) {
            Some(t) => (cer_wer(&f(truth), &f(t)), true),
            None => (cer_wer(&f(truth), ""), false),
        }
    };
    let mut rows = vec![];
    for (g, members) in &groups {
        let page_count = members.iter().map(|r| r["page"].as_str().unwrap_or("")).collect::<HashSet<_>>().len();
        let base = baseline.as_ref().and_then(|b| hyps.iter().position(|h| &h.0 == b));
        for (i, (name, _)) in hyps.iter().enumerate() {
            let mut c = Counts { ref_chars: 0, char_edits: 0, ref_words: 0, word_edits: 0 };
            let (mut missing, mut cr, mut wr, mut diff, mut crop) = (0, vec![], vec![], vec![], vec![]);
            for r in members {
                let page = r["page"].as_str().unwrap_or("").to_string();
                let (x, present) = counts(i, r);
                missing += usize::from(!present);
                crop.push(x.char_edits as f64 / x.ref_chars.max(1) as f64);
                c.ref_chars += x.ref_chars;
                c.char_edits += x.char_edits;
                c.ref_words += x.ref_words;
                c.word_edits += x.word_edits;
                cr.push((page.clone(), (x.char_edits as f64, x.ref_chars as f64)));
                wr.push((page.clone(), (x.word_edits as f64, x.ref_words as f64)));
                if let Some(b) = base {
                    let (y, _) = counts(b, r);
                    diff.push((page, (x.char_edits as f64 - y.char_edits as f64, x.ref_chars as f64)));
                }
            }
            let (cl, ch) = boot(&paged(&cr), n, &mut rng);
            let (wl, wh) = boot(&paged(&wr), n, &mut rng);
            let mut row = json!({
                "group": g, "reader": name, "folded": fold, "median_crop_cer": pct(&mut crop, 0.5), "items": members.len(), "pages": page_count, "missing": missing,
                "ref_chars": c.ref_chars, "char_edits": c.char_edits, "ref_words": c.ref_words, "word_edits": c.word_edits,
                "cer": c.char_edits as f64 / c.ref_chars.max(1) as f64, "cer_lo": cl, "cer_hi": ch,
                "wer": c.word_edits as f64 / c.ref_words.max(1) as f64, "wer_lo": wl, "wer_hi": wh,
            });
            if base.is_some() && base != Some(i) {
                let (dl, dh) = boot(&paged(&diff), n, &mut rng);
                let d: f64 = diff.iter().map(|x| x.1 .0).sum::<f64>() / c.ref_chars.max(1) as f64;
                row["cer_diff"] = json!(d);
                row["cer_diff_lo"] = json!(dl);
                row["cer_diff_hi"] = json!(dh);
            }
            rows.push(row);
        }
    }
    write_rows(out, &rows)
}

/// Insertions, substitutions and deletions that turn `truth` into `hyp` along one shortest alignment. Among equally short ones
/// the traceback from the end takes a match or substitution first, then a deletion.
fn edit_ops(truth: &[char], hyp: &[char]) -> (usize, usize, usize) {
    let w = hyp.len() + 1;
    let mut d = vec![0u32; (truth.len() + 1) * w];
    for (j, x) in d[..w].iter_mut().enumerate() {
        *x = j as u32;
    }
    for i in 1..=truth.len() {
        d[i * w] = i as u32;
        for j in 1..w {
            let same = u32::from(truth[i - 1] != hyp[j - 1]);
            d[i * w + j] = (d[(i - 1) * w + j - 1] + same).min(d[(i - 1) * w + j] + 1).min(d[i * w + j - 1] + 1);
        }
    }
    let (mut i, mut j, mut ins, mut sub, mut del) = (truth.len(), hyp.len(), 0, 0, 0);
    while i > 0 || j > 0 {
        let here = d[i * w + j];
        if i > 0 && j > 0 && here == d[(i - 1) * w + j - 1] + u32::from(truth[i - 1] != hyp[j - 1]) {
            sub += usize::from(truth[i - 1] != hyp[j - 1]);
            i -= 1;
            j -= 1;
        } else if i > 0 && here == d[(i - 1) * w + j] + 1 {
            del += 1;
            i -= 1;
        } else {
            ins += 1;
            j -= 1;
        }
    }
    (ins, sub, del)
}

fn ops(refs: &Path, hyps: &[String], out: &Path, fold: bool) -> Result<()> {
    let refs = read_jsonl(refs)?;
    let f = |x: &str| if fold { folded(x) } else { x.to_string() };
    let mut rows = vec![];
    for (reader, texts) in specs(hyps)? {
        for r in &refs {
            let id = r["id"].as_str().context("reference without id")?;
            let (truth, hyp) = (f(r["ref"].as_str().unwrap_or("")), texts.get(id).map(|t| f(t)));
            let c = cer_wer(&truth, hyp.as_deref().unwrap_or(""));
            let chars = |s: &str, truth| text::normalize(s, truth).chars().collect::<Vec<_>>();
            let (ins, sub, del) = edit_ops(&chars(&truth, true), &chars(hyp.as_deref().unwrap_or(""), false));
            if ins + sub + del != c.char_edits {
                bail!("{reader} {id}: {ins}+{sub}+{del} operations, {} edits", c.char_edits);
            }
            rows.push(json!({
                "id": id, "reader": reader, "source": r["source"], "missing": hyp.is_none(), "folded": fold,
                "ref_chars": c.ref_chars, "char_edits": c.char_edits, "ins": ins, "sub": sub, "del": del,
            }));
        }
    }
    write_rows(out, &rows)
}

fn write_rows(out: &Path, rows: &[Value]) -> Result<()> {
    let s: String = rows.iter().map(|r| format!("{r}\n")).collect();
    fs::write(out, s).with_context(|| format!("writing {}", out.display()))
}

fn tokens(s: &str) -> Vec<String> {
    let n = text::normalize(s, false);
    text::py_split(&n)
        .iter()
        .map(|w| w.trim_matches(|c: char| !c.is_alphanumeric()).to_lowercase())
        .filter(|w| !w.is_empty())
        .collect()
}

fn dice(a: &[String], b: &[String]) -> f64 {
    let mut m: HashMap<&str, i64> = HashMap::new();
    for w in a {
        *m.entry(w).or_default() += 1;
    }
    let mut hit = 0;
    for w in b {
        let e = m.entry(w).or_default();
        if *e > 0 {
            *e -= 1;
            hit += 1;
        }
    }
    if a.len() + b.len() == 0 {
        return 0.0;
    }
    2.0 * hit as f64 / (a.len() + b.len()) as f64
}

fn agree(items: &Path, hyps: &[String], out: &Path, n: usize, seed: u64) -> Result<()> {
    let items = read_jsonl(items)?;
    let hyps = specs(hyps)?;
    let mut rng = Rng(seed);
    let mut rows = vec![];
    for i in 0..hyps.len() {
        for j in i + 1..hyps.len() {
            let (mut e, mut l, mut d, mut both, mut sym) = (0usize, 0usize, 0f64, 0usize, vec![]);
            for it in &items {
                let id = it["id"].as_str().unwrap_or("");
                let (Some(a), Some(b)) = (hyps[i].1.get(id), hyps[j].1.get(id)) else { continue };
                let (na, nb) = (text::normalize(a, false), text::normalize(b, false));
                let x = distance::chars(&na, &nb);
                let y = na.chars().count().max(nb.chars().count());
                e += x;
                l += y;
                d += dice(&tokens(a), &tokens(b));
                both += 1;
                sym.push((it["page"].as_str().unwrap_or("").to_string(), (x as f64, y as f64)));
            }
            if both == 0 {
                continue;
            }
            let (lo, hi) = boot(&paged(&sym), n, &mut rng);
            rows.push(json!({"a": hyps[i].0, "b": hyps[j].0, "items": both, "pages": paged(&sym).len(),
                "symmetric_edit_rate": e as f64 / l.max(1) as f64, "lo": lo, "hi": hi, "mean_dice": d / both as f64,
                "kind": "agreement, not accuracy"}));
        }
    }
    write_rows(out, &rows)
}

const FUZZY: f64 = 0.34;
const RUN: usize = 5;

fn fuzzy(a: &str, b: &str) -> bool {
    let (x, y): (Vec<char>, Vec<char>) = (a.chars().collect(), b.chars().collect());
    if x == y {
        return true;
    }
    let m = x.len().max(y.len());
    (x.len().abs_diff(y.len()) as f64) <= FUZZY * m as f64 && (distance::levenshtein(&x, &y) as f64) <= FUZZY * m as f64
}

/// Longest common subsequence under fuzzy equality; marks which tokens of each side are supported.
fn support(r: &[String], h: &[String]) -> (Vec<bool>, Vec<bool>) {
    let (n, m) = (r.len(), h.len());
    let mut t = vec![vec![0u32; m + 1]; n + 1];
    for i in (0..n).rev() {
        for j in (0..m).rev() {
            t[i][j] = if fuzzy(&r[i], &h[j]) { t[i + 1][j + 1] + 1 } else { t[i + 1][j].max(t[i][j + 1]) };
        }
    }
    let (mut rs, mut hs, mut i, mut j) = (vec![false; n], vec![false; m], 0, 0);
    while i < n && j < m {
        if fuzzy(&r[i], &h[j]) {
            rs[i] = true;
            hs[j] = true;
            i += 1;
            j += 1;
        } else if t[i + 1][j] >= t[i][j + 1] {
            i += 1;
        } else {
            j += 1;
        }
    }
    (rs, hs)
}

fn invent(refs: &Path, hyps: &[String], out: &Path) -> Result<()> {
    let refs = read_jsonl(refs)?;
    let hyps = specs(hyps)?;
    let mut rows = vec![];
    for (name, map) in &hyps {
        let mut groups: BTreeMap<String, [usize; 7]> = BTreeMap::new();
        let mut detail = vec![];
        for r in &refs {
            let id = r["id"].as_str().unwrap_or("");
            let Some(hyp) = map.get(id) else { continue };
            let reference = r["ref"].as_str().unwrap_or("");
            let (rt, ht) = (tokens(&text::normalize(reference, true)), tokens(hyp));
            if rt.is_empty() {
                continue;
            }
            let (rs, hs) = support(&rt, &ht);
            let (mut longest, mut cur) = (0, 0);
            for s in &hs {
                cur = if *s { 0 } else { cur + 1 };
                longest = longest.max(cur);
            }
            let chars = |s: &str| text::normalize(s, false).chars().count() as f64;
            let ratio = chars(hyp) / chars(reference).max(1.0);
            let overlap = rs.iter().filter(|x| **x).count() as f64 / rt.len() as f64;
            let run = longest >= RUN;
            let long = ratio > 1.0 / 0.8;
            let short = ratio < 0.8;
            let low = overlap < 0.6;
            let major = run || (long && low);
            for g in ["all".to_string(), format!("source:{}", r["source"].as_str().unwrap_or("?"))] {
                let e = groups.entry(g).or_default();
                e[0] += 1;
                e[1] += usize::from(major);
                e[2] += usize::from(run);
                e[3] += usize::from(long);
                e[4] += usize::from(short);
                e[5] += usize::from(low);
                e[6] += longest;
            }
            if major {
                detail.push(json!({"reader": name, "id": id, "longest_run": longest, "chars_ratio": ratio, "word_overlap": overlap}));
            }
        }
        for (g, e) in groups {
            rows.push(json!({"reader": name, "group": g, "crops": e[0], "major": e[1], "invented_run": e[2],
                "over_length_guard": e[3], "under_length_guard": e[4], "under_word_overlap_guard": e[5]}));
        }
        rows.extend(detail);
    }
    write_rows(out, &rows)
}

/// Kendall's tau over words that occur exactly once on both sides.
fn tau(r: &[String], h: &[String]) -> Option<(f64, usize)> {
    let once = |v: &[String]| {
        let mut m: HashMap<String, (usize, usize)> = HashMap::new();
        for (i, w) in v.iter().enumerate() {
            let e = m.entry(w.clone()).or_insert((0, i));
            e.0 += 1;
        }
        m.into_iter().filter(|(k, v)| v.0 == 1 && k.chars().count() >= 4).map(|(k, v)| (k, v.1)).collect::<HashMap<_, _>>()
    };
    let (a, b) = (once(r), once(h));
    let mut pairs: Vec<(usize, usize)> = a.iter().filter_map(|(k, i)| b.get(k).map(|j| (*i, *j))).collect();
    if pairs.len() < 20 {
        return None;
    }
    pairs.sort_unstable();
    let (mut c, mut d) = (0f64, 0f64);
    for i in 0..pairs.len() {
        for j in i + 1..pairs.len() {
            if pairs[i].1 < pairs[j].1 {
                c += 1.0
            } else {
                d += 1.0
            }
        }
    }
    Some(((c - d) / (c + d), pairs.len()))
}

fn order(reference: &Path, hyps: &[String], out: &Path) -> Result<()> {
    let refs = read_jsonl(reference)?;
    let hyps = specs(hyps)?;
    let mut rows = vec![];
    for r in &refs {
        let id = r["id"].as_str().unwrap_or("");
        let words: Vec<String> = r["words"].as_array().context("words")?.iter().filter_map(|w| w.as_str()).map(|w| w.to_lowercase()).collect();
        for (name, map) in &hyps {
            if let Some(t) = map.get(id) {
                let (v, n) = tau(&words, &tokens(t)).map_or((None, 0), |(v, n)| (Some(v), n));
                rows.push(json!({"id": id, "reader": name, "tau": v, "matched": n}));
            }
        }
    }
    write_rows(out, &rows)
}

fn cut(units: &Path, out: &Path) -> Result<()> {
    fs::create_dir_all(out)?;
    let mut rows = vec![];
    let mut dirs: Vec<_> = fs::read_dir(units)?.filter_map(|e| e.ok()).map(|e| e.path()).collect();
    dirs.sort();
    for dir in dirs {
        let Ok(raw) = fs::read(dir.join("qwen.json")) else { continue };
        let job: Value = serde_json::from_slice(&raw)?;
        let page = image::ImageReader::open(dir.join("page.jpg"))?.with_guessed_format()?.decode()?;
        // local units all carry doc_id "local"; the directory names the page.
        let doc = dir.file_name().context("unit name")?.to_string_lossy().into_owned();
        let Some(crops) = job["crops"].as_array() else { bail!("no crops in {}", dir.display()) };
        for c in crops {
            let b: Vec<u32> = c["box"].as_array().context("box")?.iter().filter_map(|x| x.as_u64()).map(|x| x as u32).collect();
            let name = format!("{doc}.{}", c["id"].as_str().context("id")?);
            let file = format!("{name}.png");
            page.crop_imm(b[0], b[1], b[2] - b[0], b[3] - b[1]).save(out.join(&file))?;
            rows.push(json!({"id": name, "page": doc, "file": file, "loc_text": c["loc_text"], "stratum": c["stratum"], "box": c["box"]}));
        }
    }
    write_rows(&out.join("crops.jsonl"), &rows)
}

fn guard_cut(input: &Path, out: &Path) -> Result<()> {
    let mut rows = vec![];
    let mut cut = 0;
    for mut r in read_jsonl(input)? {
        let Some(t) = r["text"].as_str().map(str::to_string) else { continue };
        let trimmed = t.trim_end();
        if let Some((p, span)) = usnm_ocr_contract::qwen::tail_repetition(trimmed) {
            let c: Vec<char> = trimmed.chars().collect();
            r["text"] = json!(c[..c.len() - span + p].iter().collect::<String>());
            r["looped"] = json!(true);
            cut += 1;
        }
        rows.push(r);
    }
    eprintln!("{cut} of {} readings cut", rows.len());
    write_rows(out, &rows)
}

fn sha(s: &str) -> String {
    Sha256::digest(s.as_bytes()).iter().map(|b| format!("{b:02x}")).collect()
}

fn select_dta(dta: &Path, out: &Path) -> Result<()> {
    let images = out.join("images/dta");
    fs::create_dir_all(&images)?;
    let mut docs: Vec<(String, String)> = fs::read_dir(dta)?
        .filter_map(|e| e.ok())
        .filter(|e| e.path().is_dir())
        .map(|e| e.file_name().to_string_lossy().into_owned())
        .map(|d| (sha(&format!("gpu-studies-202611:dta19:{d}")), d))
        .collect();
    docs.sort();
    let mut rows = vec![];
    for (_, d) in docs.iter().take(30) {
        let mut lines: Vec<(String, String)> = fs::read_dir(dta.join(d))?
            .filter_map(|e| e.ok())
            .filter_map(|e| e.file_name().to_string_lossy().strip_suffix(".gt.txt").map(str::to_string))
            .map(|b| (sha(&format!("gpu-studies-202611:dta19:{d}/{b}")), b))
            .collect();
        lines.sort();
        let mut n = 0;
        for (_, b) in lines {
            if n == 10 {
                break;
            }
            let (nrm, bin) = (dta.join(d).join(format!("{b}.nrm.png")), dta.join(d).join(format!("{b}.bin.png")));
            let img = if nrm.exists() { nrm } else if bin.exists() { bin } else { continue };
            let id = format!("dta19-{}", &sha(&format!("{d}/{b}"))[..16]);
            fs::copy(img, images.join(format!("{id}.png")))?;
            let t = fs::read_to_string(dta.join(d).join(format!("{b}.gt.txt")))?;
            rows.push(json!({"id": id, "ref": t, "page": d, "source": "dta19", "lang": "deu", "file": format!("images/dta/{id}.png")}));
            n += 1;
        }
    }
    write_rows(&out.join("dta.jsonl"), &rows)
}

fn fnv(s: &str) -> u64 {
    s.bytes().fold(0xcbf2_9ce4_8422_2325, |h, b| (h ^ u64::from(b)).wrapping_mul(0x100_0000_01b3))
}

fn ja_cut(pages: &Path, out: &Path) -> Result<()> {
    fs::create_dir_all(out)?;
    let mut rows = vec![];
    for p in read_jsonl(pages)? {
        let id = p["id"].as_str().context("id")?;
        let img = image::ImageReader::open(p["image_path"].as_str().context("path")?)?.with_guessed_format()?.decode()?;
        let (w, h) = (img.width() / 4, img.height() / 5);
        let mut rng = Rng(fnv(id));
        let x = (rng.next() % u64::from(img.width() - w)) as u32;
        let y = (rng.next() % u64::from(img.height() - h)) as u32;
        let file = format!("{id}.png");
        img.crop_imm(x, y, w, h).save(out.join(&file))?;
        rows.push(json!({"id": id, "page": p["page"], "group": p["group"], "file": file, "box": [x, y, w, h]}));
    }
    write_rows(&out.join("crops.jsonl"), &rows)
}

fn ja_chars(s: &str) -> Vec<char> {
    s.chars().filter(|c| ja::is_ja(*c)).map(ja::fold_char).collect()
}

fn bigrams(c: &[char]) -> HashMap<(char, char), i64> {
    let mut m = HashMap::new();
    for w in c.windows(2) {
        *m.entry((w[0], w[1])).or_default() += 1;
    }
    m
}

fn f1(a: &[char], b: &[char]) -> Option<f64> {
    let (x, y) = (bigrams(a), bigrams(b));
    let (nx, ny): (i64, i64) = (x.values().sum(), y.values().sum());
    if nx == 0 || ny == 0 {
        return None;
    }
    let hit: i64 = x.iter().map(|(k, v)| (*v).min(*y.get(k).unwrap_or(&0))).sum();
    Some(2.0 * hit as f64 / (nx + ny) as f64)
}

fn ja_score(items: &Path, hyps: &[String], out: &Path) -> Result<()> {
    let items = read_jsonl(items)?;
    let hyps = specs(hyps)?;
    let chars: Vec<HashMap<&str, Vec<char>>> = hyps.iter().map(|(_, m)| m.iter().map(|(k, v)| (k.as_str(), ja_chars(v))).collect()).collect();
    let mut rows = vec![];
    let mut detail = vec![];
    for group in ["all", "typeset", "camp"] {
        let set: Vec<&Value> = items.iter().filter(|i| group == "all" || i["group"].as_str() == Some(group)).collect();
        for (i, (name, map)) in hyps.iter().enumerate() {
            let (mut n, mut fail, mut lp, mut inv, mut vert, mut empty) = (0, 0, 0, 0, 0, 0);
            let (mut ref_f1, mut ref_n) = (vec![], 0);
            for it in &set {
                let id = it["id"].as_str().unwrap_or("");
                let Some(t) = map.get(id) else { continue };
                n += 1;
                let mine = &chars[i][id];
                let visible = t.chars().filter(|c| !c.is_whitespace()).count();
                let bad = visible == 0 || (mine.len() as f64) < 0.35 * visible as f64;
                let others: Vec<&Vec<char>> = (0..hyps.len()).filter(|j| *j != i).filter_map(|j| chars[j].get(id)).collect();
                let long = others.iter().filter(|o| o.len() >= 20).count();
                empty += usize::from(visible == 0);
                fail += usize::from(bad);
                vert += usize::from(bad && long >= 2);
                let b = bigrams(mine);
                let total: i64 = b.values().sum();
                let looped = total >= 20 && (b.len() as f64) < 0.5 * total as f64;
                lp += usize::from(looped);
                let reference = it["ref"].as_str().map(ja_chars);
                let mut seen: HashMap<(char, char), i64> = HashMap::new();
                for o in others.iter().copied().chain(reference.iter()) {
                    for k in bigrams(o).into_keys() {
                        seen.insert(k, 1);
                    }
                }
                let unsup: i64 = b.iter().filter(|(k, _)| !seen.contains_key(*k)).map(|(_, v)| *v).sum();
                let invented = mine.len() >= 20 && unsup * 2 > total;
                inv += usize::from(invented);
                if let Some(r) = &reference {
                    ref_n += 1;
                    ref_f1.push(f1(r, mine).unwrap_or(0.0));
                }
                if group == "all" && (invented || looped || bad) {
                    detail.push(json!({"reader": name, "id": id, "group": it["group"], "fail": bad, "loop": looped, "invented": invented}));
                }
            }
            let median = if ref_f1.is_empty() { None } else { Some(pct(&mut ref_f1, 0.5)) };
            rows.push(json!({"kind": "reader", "group": group, "reader": name, "crops": n, "empty": empty, "not_japanese": fail, "loop": lp,
                "invented": inv, "vertical_failure": vert, "machine_ref_crops": ref_n, "machine_ref_median_f1": median}));
        }
        for i in 0..hyps.len() {
            for j in i + 1..hyps.len() {
                let mut v = vec![];
                for it in &set {
                    let id = it["id"].as_str().unwrap_or("");
                    if let (Some(a), Some(b)) = (chars[i].get(id), chars[j].get(id)) {
                        v.push(f1(a, b).unwrap_or(0.0));
                    }
                }
                if !v.is_empty() {
                    let n = v.len();
                    rows.push(json!({"kind": "pair", "group": group, "a": hyps[i].0, "b": hyps[j].0, "crops": n, "median_f1": pct(&mut v, 0.5), "note": "agreement, not accuracy"}));
                }
            }
        }
    }
    rows.extend(detail);
    write_rows(out, &rows)
}

fn attr(tag: &str, name: &str) -> Option<String> {
    let key = format!(" {name}=\"");
    let i = tag.find(&key)? + key.len();
    let j = tag[i..].find('"')?;
    Some(tag[i..i + j].to_string())
}

/// Text blocks in file order: (hpos, vpos, width, words). A plain scan, enough for LoC's generated ALTO.
fn alto_blocks(xml: &str) -> Vec<(f64, f64, f64, Vec<String>)> {
    let mut blocks = vec![];
    for part in xml.split("<TextBlock").skip(1) {
        let head = &part[..part.find('>').unwrap_or(0)];
        let num = |n: &str| attr(head, n).and_then(|v| v.parse::<f64>().ok()).unwrap_or(0.0);
        let body = &part[..part.find("</TextBlock").unwrap_or(part.len())];
        let words = body
            .split("<String")
            .skip(1)
            .filter_map(|w| attr(&w[..w.find('>').unwrap_or(0)], "CONTENT"))
            .map(|w| w.trim_matches(|c: char| !c.is_alphanumeric()).to_lowercase())
            .filter(|w| !w.is_empty())
            .collect();
        blocks.push((num("HPOS"), num("VPOS"), num("WIDTH"), words));
    }
    blocks
}

/// Blocks clustered by x-centre with a gap of half the median block width, as the quality features count
/// columns; left to right, top to bottom within a column. A heuristic order, not a truth.
fn columns(dir: &Path, out: &Path) -> Result<()> {
    let mut rows = vec![];
    let mut files: Vec<_> = fs::read_dir(dir)?.filter_map(|e| e.ok()).map(|e| e.path()).filter(|p| p.extension().is_some_and(|x| x == "xml")).collect();
    files.sort();
    for f in files {
        let mut blocks = alto_blocks(&String::from_utf8_lossy(&fs::read(&f)?));
        blocks.retain(|b| b.3.len() >= 5);
        if blocks.is_empty() {
            continue;
        }
        let mut widths: Vec<f64> = blocks.iter().map(|b| b.2).collect();
        let median = pct(&mut widths, 0.5);
        blocks.sort_by(|a, b| (a.0 + a.2 / 2.0).total_cmp(&(b.0 + b.2 / 2.0)));
        let mut groups: Vec<Vec<usize>> = vec![vec![0]];
        for i in 1..blocks.len() {
            let (p, c) = (blocks[i - 1].0 + blocks[i - 1].2 / 2.0, blocks[i].0 + blocks[i].2 / 2.0);
            if c - p > median / 2.0 {
                groups.push(vec![]);
            }
            groups.last_mut().unwrap().push(i);
        }
        let mut words = vec![];
        for g in &mut groups {
            g.sort_by(|a, b| blocks[*a].1.total_cmp(&blocks[*b].1));
            for &i in g.iter() {
                words.extend(blocks[i].3.iter().cloned());
            }
        }
        let id = f.file_stem().context("name")?.to_string_lossy().into_owned();
        // LoC's own order: the file's block order.
        let loc: Vec<String> = alto_blocks(&String::from_utf8_lossy(&fs::read(&f)?)).into_iter().flat_map(|b| b.3).collect();
        rows.push(json!({"id": id, "columns": groups.len(), "words": words, "loc_text": loc.join(" ")}));
    }
    write_rows(out, &rows)
}

fn jpeg(input: &Path, out: &Path) -> Result<()> {
    let page = image::ImageReader::open(input)?.with_guessed_format()?.decode()?.into_luma8();
    let file = std::io::BufWriter::new(fs::File::create(out)?);
    let mut enc = image::codecs::jpeg::JpegEncoder::new_with_quality(file, 95);
    enc.encode_image(&page)?;
    Ok(())
}

fn main() -> Result<()> {
    match Cli::parse().cmd {
        Cmd::Jpeg { input, out } => jpeg(&input, &out),
        Cmd::Columns { alto_dir, out } => columns(&alto_dir, &out),
        Cmd::GuardCut { input, out } => guard_cut(&input, &out),
        Cmd::SelectDta { dta, out } => select_dta(&dta, &out),
        Cmd::JaCut { pages, out } => ja_cut(&pages, &out),
        Cmd::JaScore { items, hyps, out } => ja_score(&items, &hyps, &out),
        Cmd::Cut { units, out } => cut(&units, &out),
        Cmd::Score { refs, hyps, baseline, out, resamples, seed, fold } => score(&refs, &hyps, baseline, &out, resamples, seed, fold),
        Cmd::Ops { refs, hyps, out, fold } => ops(&refs, &hyps, &out, fold),
        Cmd::Agree { items, hyps, out, resamples, seed } => agree(&items, &hyps, &out, resamples, seed),
        Cmd::Invent { refs, hyps, out } => invent(&refs, &hyps, &out),
        Cmd::Order { reference, hyps, out } => order(&reference, &hyps, &out),
        Cmd::YidUnits { pages, list, engine, prompt_version, group, max_crops, timeout_secs, out } => {
            yiddish::units(&pages, &list, &engine, prompt_version, &group, max_crops, timeout_secs, &out)
        }
        Cmd::YidSilver { selection, src, engine, prompt_version, pages_per_unit, timeout_secs, out, crops } => {
            yiddish::silver_units(&selection, &src, &engine, prompt_version, pages_per_unit, timeout_secs, &out, crops.as_deref())
        }
        Cmd::YidCut { pages, refs, out } => yiddish::cut_lines(&pages, &refs, &out),
        Cmd::YidCollect { units, out, summary } => yiddish::collect(&units, &out, &summary),
        Cmd::YidYivo { pages, list, out } => yiddish::yivo_check(&pages, &list, &out),
        Cmd::YidScore { pages, list, refs, page_hyps, line_hyps, groups, out, resamples, seed } => {
            yiddish::score(&pages, &list, &refs, &page_hyps, &line_hyps, groups.as_deref(), &out, resamples, seed)
        }
        Cmd::YidAgree { items, hyps, reference, out, resamples, seed } => yiddish::agree(&items, &hyps, &reference, &out, resamples, seed),
    }
}
