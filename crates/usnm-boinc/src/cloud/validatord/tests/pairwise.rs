//! Differential tests of the pairwise apps: the service against the stock library init and compare
//! functions, driven the way `check_set` and `check_pair` drive them (candidate first, stop at the
//! first candidate with `min_quorum / 2` matches; a late result against the canonical one). The
//! server's own decision from a `matches` reply is modelled by `decide`, from D39 in cloud-boinc
//! `cloud/docs/compatibility.md`. Mock HTTP only.
use super::*;
use std::collections::BTreeSet;
use usnm_ocr_contract::quality::ResultManifest;

type Files = Vec<(String, Vec<u8>)>;

#[derive(Clone, Copy)]
enum App {
    Ndlocr,
    Quality,
    Ocr,
}

impl App {
    fn name(self) -> &'static str {
        match self {
            App::Ndlocr => "usnm_ndlocr",
            App::Quality => "usnm_quality",
            App::Ocr => "usnm_ocr",
        }
    }
    /// The workunit's name: `cloud submit` names an OCR job `usnm_<job id>`, and the fixture's job
    /// id is `j`.
    fn workunit(self) -> &'static str {
        match self {
            App::Ocr => "usnm_j",
            _ => "wu",
        }
    }
    /// What the stock init script runs (with `--keep` for quality).
    fn init(self, f: &[PathBuf], keep: &Path) -> bool {
        match self {
            App::Ndlocr => crate::ndlocr::load(f).is_ok(),
            App::Quality => crate::quality::validate::check(f, Some(keep)).is_ok(),
            App::Ocr => unreachable!("usnm_ocr has no stock init script"),
        }
    }
    /// What the stock compare script runs (with `--log` for quality).
    fn compare(self, a: &[PathBuf], b: &[PathBuf], log: &Path) -> bool {
        match self {
            App::Ndlocr => crate::ndlocr::compare(a, b).is_ok(),
            App::Quality => crate::quality::validate::compare(a, b, Some(log)).is_ok(),
            App::Ocr => unreachable!("usnm_ocr has no stock compare script"),
        }
    }
}

// ---- fixtures -------------------------------------------------------------------------------

fn named(app: App, tag: &str, bytes: [Vec<u8>; 3]) -> Files {
    bytes
        .into_iter()
        .enumerate()
        .map(|(i, b)| (format!("{}_x_{tag}_{i}", app.name()), b))
        .collect()
}

/// The three outputs of a synthetic quality unit, as the stock validator's own tests make them.
async fn quality_base() -> [Vec<u8>; 3] {
    let dir = tempfile::tempdir().unwrap();
    crate::quality::work::tests::unit(dir.path());
    crate::quality::work::run(dir.path()).await.unwrap();
    let mut it = crate::quality::outputs()
        .into_iter()
        .map(|n| std::fs::read(dir.path().join(n)).unwrap());
    [it.next().unwrap(), it.next().unwrap(), it.next().unwrap()]
}

fn edited(base: &[Vec<u8>; 3], f: impl FnOnce(&mut ResultManifest)) -> [Vec<u8>; 3] {
    let mut r: ResultManifest = serde_json::from_slice(&base[0]).unwrap();
    f(&mut r);
    [
        serde_json::to_vec(&r).unwrap(),
        base[1].clone(),
        base[2].clone(),
    ]
}

/// Agrees with the base: another host and another time.
fn other_host(base: &[Vec<u8>; 3]) -> [Vec<u8>; 3] {
    edited(base, |r| {
        r.host.ncpus = Some(4.0);
        r.timings.total_ms += 1000;
    })
}

/// A different record: does not agree.
fn other_record(base: &[Vec<u8>; 3]) -> [Vec<u8>; 3] {
    edited(base, |r| r.readers[0].words += 1)
}

fn tampered(base: &[Vec<u8>; 3]) -> [Vec<u8>; 3] {
    [base[0].clone(), b"tampered".to_vec(), base[2].clone()]
}

fn nd_job() -> crate::ndlocr::Job {
    use usnm_ocr_contract::boinc::{sha256, Scan};
    let mut job = crate::ndlocr::Job {
        v: 1,
        id: String::new(),
        page: "sn83025517/1945-01-01/ed-1/seq-4".into(),
        batch: "dlc_ballston".into(),
        batch_version: 1,
        loc_text: "mixed".into(),
        route: usnm_ocr_worker::engine::candidates("jpn").remove(0),
        engine: crate::ndlocr::engine(format!("sha256:{}", "a".repeat(64)), 600),
        scan: Scan {
            url: "https://tile.loc.gov/image/full/full/0/default.jpg".into(),
            iiif_base: "https://tile.loc.gov/image".into(),
            sha256: sha256(b"scan"),
            bytes: 4,
            md5: None,
        },
    };
    job.id = job.identity().unwrap();
    job
}

/// text, ALTO and result.json of one Japanese result, in template order.
fn nd_outputs(text: &str) -> [Vec<u8>; 3] {
    use usnm_ocr_adapter::ndlocr::{ndlocr_to_alto, normalize, Geometry, COMMIT};
    use usnm_ocr_contract::boinc::sha256;
    let job = nd_job();
    let lines: String = text
        .lines()
        .map(|l| format!("<LINE X=\"10\" Y=\"10\" WIDTH=\"900\" HEIGHT=\"100\" STRING=\"{l}\" CONF=\"0.95\"/>"))
        .collect();
    let xml = format!(
        "<OCRDATASET><PAGE WIDTH=\"1000\" HEIGHT=\"2000\"><TEXTBLOCK>{lines}</TEXTBLOCK></PAGE></OCRDATASET>"
    );
    let alto = ndlocr_to_alto(
        xml.as_bytes(),
        Geometry::default(),
        &job.scan.url,
        COMMIT,
        1,
        "2026-10-16T00:00:00+00:00",
    )
    .unwrap();
    let text = normalize(text);
    let r = crate::ndlocr::ResultManifest {
        job,
        text_sha256: sha256(text.as_bytes()),
        alto_sha256: sha256(&alto),
        elapsed_ms: 500,
        completed_at: "2026-10-16T00:00:00+00:00".into(),
    };
    [text.into_bytes(), alto, serde_json::to_vec(&r).unwrap()]
}

fn nd_text() -> String {
    vec!["日本語新聞記事を読みます。"; 80].join("\n")
}

/// Registers a result's files on the mock (unless `register` is false: the output is then not
/// there and its fetch fails) and returns the request's file entries.
fn entries(fx: &Fx, files: &Files, register: bool) -> Vec<Value> {
    files
        .iter()
        .enumerate()
        .map(|(i, (name, bytes))| {
            if register {
                fx.mock
                    .outputs
                    .lock()
                    .unwrap()
                    .insert(name.clone(), bytes.clone());
            }
            // The same entry either way: a call id belongs to its first request.
            json!({"name": name, "open_name": null, "index": i,
                   "md5": md5_hex(bytes), "nbytes": bytes.len()})
        })
        .collect()
}

// ---- the stock side -------------------------------------------------------------------------

struct Stock {
    /// valid / invalid / undecided per result (the canonical result is left out of `check_pair`).
    states: BTreeMap<i64, &'static str>,
    pairs: BTreeSet<(i64, i64)>,
    /// Stock's own files: `seen/` and `pairs.jsonl`.
    dir: tempfile::TempDir,
}

fn pair(a: i64, b: i64) -> (i64, i64) {
    (a.min(b), a.max(b))
}

/// `check_set` or `check_pair` as `sched/validate_util2.cpp` runs them over the library's init
/// and compare. `cases` are in the workunit's result order.
fn stock(
    app: App,
    cases: &[(i64, &Files)],
    mode: &str,
    quorum: i64,
    canonical: Option<i64>,
) -> Stock {
    let dir = tempfile::tempdir().unwrap();
    let (keep, log) = (dir.path().join("seen"), dir.path().join("pairs.jsonl"));
    let mut paths = Vec::new();
    for (id, files) in cases {
        let d = dir.path().join("in").join(id.to_string());
        std::fs::create_dir_all(&d).unwrap();
        let ps: Vec<PathBuf> = files
            .iter()
            .map(|(n, b)| {
                std::fs::write(d.join(n), b).unwrap();
                d.join(n)
            })
            .collect();
        paths.push(ps);
    }
    let ok: Vec<bool> = paths.iter().map(|p| app.init(p, &keep)).collect();
    let mut states: BTreeMap<i64, &'static str> = BTreeMap::new();
    let mut pairs = BTreeSet::new();
    for (i, (id, _)) in cases.iter().enumerate() {
        states.insert(*id, if ok[i] { "undecided" } else { "invalid" });
    }
    let usable: Vec<usize> = (0..cases.len()).filter(|i| ok[*i]).collect();
    if mode == "check_pair" {
        let c = cases
            .iter()
            .position(|(id, _)| Some(*id) == canonical)
            .unwrap();
        states.remove(&cases[c].0);
        if ok[c] {
            for &l in usable.iter().filter(|l| **l != c) {
                let m = app.compare(&paths[l], &paths[c], &log);
                if m {
                    pairs.insert(pair(cases[l].0, cases[c].0));
                }
                states.insert(cases[l].0, if m { "valid" } else { "invalid" });
            }
        }
    } else if usable.len() as i64 >= quorum {
        for &i in &usable {
            let mut matched = Vec::new();
            for &j in usable.iter().filter(|j| **j != i) {
                if app.compare(&paths[i], &paths[j], &log) {
                    matched.push(j);
                    pairs.insert(pair(cases[i].0, cases[j].0));
                }
            }
            if matched.len() as i64 >= quorum / 2 {
                for &j in &usable {
                    states.insert(
                        cases[j].0,
                        if j == i || matched.contains(&j) {
                            "valid"
                        } else {
                            "invalid"
                        },
                    );
                }
                break;
            }
        }
    }
    Stock { states, pairs, dir }
}

// ---- the server side ------------------------------------------------------------------------

/// What the cloud server does with a reply (D39, D41): returns the same kind of map as `stock`.
fn decide(
    reply: &Value,
    mode: &str,
    quorum: i64,
    canonical: Option<i64>,
) -> BTreeMap<i64, &'static str> {
    let listed: BTreeSet<(i64, i64)> = reply["matches"]
        .as_array()
        .unwrap()
        .iter()
        .map(|p| pair(p[0].as_i64().unwrap(), p[1].as_i64().unwrap()))
        .collect();
    let mut states = BTreeMap::new();
    let mut usable = Vec::new();
    let mut retry = false;
    for r in reply["results"].as_array().unwrap() {
        let id = r["id"].as_i64().unwrap();
        assert!(
            r.get("fingerprint").is_none(),
            "pairwise form has no fingerprints"
        );
        if r["invalid"] == true {
            states.insert(id, "invalid");
        } else if r["retry"] == true {
            retry = true;
            states.insert(id, "undecided");
        } else {
            states.insert(id, "undecided");
            usable.push(id);
        }
    }
    if mode == "check_pair" {
        let c = canonical.unwrap();
        states.remove(&c);
        if !retry || usable.contains(&c) {
            for l in usable.iter().filter(|l| **l != c) {
                states.insert(
                    *l,
                    if listed.contains(&pair(*l, c)) {
                        "valid"
                    } else {
                        "invalid"
                    },
                );
            }
        }
        return states;
    }
    if retry || (usable.len() as i64) < quorum {
        return states;
    }
    for &i in &usable {
        let n = usable
            .iter()
            .filter(|j| **j != i && listed.contains(&pair(i, **j)))
            .count() as i64;
        if n + 1 > quorum / 2 {
            for &j in &usable {
                states.insert(
                    j,
                    if j == i || listed.contains(&pair(i, j)) {
                        "valid"
                    } else {
                        "invalid"
                    },
                );
            }
            break;
        }
    }
    states
}

fn matches_of(reply: &Value) -> BTreeSet<(i64, i64)> {
    reply["matches"]
        .as_array()
        .unwrap()
        .iter()
        .map(|p| pair(p[0].as_i64().unwrap(), p[1].as_i64().unwrap()))
        .collect()
}

fn pbody(
    call_id: &str,
    app: App,
    mode: &str,
    quorum: i64,
    canonical: Option<i64>,
    results: Vec<Value>,
) -> Value {
    json!({"call_id": call_id, "mode": mode,
           "workunit": {"id": 1, "name": app.workunit(), "app": app.name(), "batch": 0, "min_quorum": quorum},
           "canonical_result_id": canonical, "results": results})
}

/// A pair log with the times taken out, and the files of a directory tree, to compare.
fn log_lines(path: &Path) -> Vec<Value> {
    match std::fs::read_to_string(path) {
        Ok(s) => s
            .lines()
            .map(|l| {
                let mut v: Value = serde_json::from_str(l).unwrap();
                v.as_object_mut().unwrap().remove("at");
                v
            })
            .collect(),
        Err(_) => Vec::new(),
    }
}

/// The service's pair lines (one object each under `quality/pairs/`), in the order they were
/// first computed, with the times taken out.
fn service_lines(quality: &Path) -> Vec<Value> {
    let mut lines: Vec<(String, Value)> = tree(&quality.join("pairs"))
        .into_values()
        .map(|b| {
            let mut v: Value = serde_json::from_slice(&b).unwrap();
            let at = v["at"].as_str().unwrap().to_owned();
            v.as_object_mut().unwrap().remove("at");
            (at, v)
        })
        .collect();
    lines.sort_by(|a, b| a.0.cmp(&b.0));
    lines.into_iter().map(|(_, v)| v).collect()
}

fn tree(root: &Path) -> BTreeMap<String, Vec<u8>> {
    fn walk(root: &Path, dir: &Path, out: &mut BTreeMap<String, Vec<u8>>) {
        let Ok(rd) = std::fs::read_dir(dir) else {
            return;
        };
        for e in rd {
            let p = e.unwrap().path();
            if p.is_dir() {
                walk(root, &p, out);
            } else {
                out.insert(
                    p.strip_prefix(root).unwrap().to_string_lossy().into_owned(),
                    std::fs::read(&p).unwrap(),
                );
            }
        }
    }
    let mut out = BTreeMap::new();
    walk(root, root, &mut out);
    out
}

struct Run<'a> {
    fx: &'a Fx,
    base: String,
    app: App,
}

impl Run<'_> {
    async fn new(fx: &Fx, app: App) -> Run<'_> {
        Run {
            fx,
            base: fx.serve().await,
            app,
        }
    }

    async fn post(
        &self,
        call_id: &str,
        mode: &str,
        quorum: i64,
        canonical: Option<i64>,
        cases: &[(i64, &Files)],
        register: bool,
    ) -> (u16, Value) {
        let results = cases
            .iter()
            .map(|(id, f)| res(*id, entries(self.fx, f, register)))
            .collect();
        post(
            &self.base,
            self.app.name(),
            Some("hook"),
            &pbody(call_id, self.app, mode, quorum, canonical, results),
        )
        .await
    }

    /// Posts, then checks the verdicts, the pairs and the side effects against the stock run.
    async fn agree(
        &self,
        call_id: &str,
        mode: &str,
        quorum: i64,
        canonical: Option<i64>,
        cases: &[(i64, &Files)],
    ) -> Value {
        let (status, reply) = self
            .post(call_id, mode, quorum, canonical, cases, true)
            .await;
        assert_eq!(status, 200, "{reply}");
        let want = stock(self.app, cases, mode, quorum, canonical);
        assert_eq!(
            decide(&reply, mode, quorum, canonical),
            want.states,
            "{reply}"
        );
        assert_eq!(matches_of(&reply), want.pairs, "{reply}");
        reply
    }

    fn quality_dir(&self) -> PathBuf {
        self.fx.state.path().join("quality")
    }

    /// The service's side-effect files equal stock's, in the same order.
    fn same_files_as(&self, stock_dir: &Path) {
        let q = self.quality_dir();
        assert_eq!(service_lines(&q), log_lines(&stock_dir.join("pairs.jsonl")));
        assert_eq!(tree(&q.join("seen")), tree(&stock_dir.join("seen")));
    }
}

// ---- tests ----------------------------------------------------------------------------------

#[tokio::test]
async fn quality_matches_the_stock_check_set_on_agreeing_and_differing_results() {
    let fx = Fx::new().await;
    let base = quality_base().await;
    let a = named(App::Quality, "a", base.clone());
    let b = named(App::Quality, "b", other_host(&base));
    let c = named(App::Quality, "c", other_record(&base));
    let bad = named(App::Quality, "bad", tampered(&base));
    let run = Run::new(&fx, App::Quality).await;
    // Agree: a is canonical at once, with b.
    let r = run
        .agree(
            "wu1-rev1-check_set",
            "check_set",
            2,
            None,
            &[(1, &a), (2, &b)],
        )
        .await;
    assert_eq!(matches_of(&r), BTreeSet::from([(1, 2)]));
    // Differ: no candidate has a match, so both are compared (a first, then b) and nothing is
    // decided. Stock's log holds both orders.
    let r = run
        .agree(
            "wu2-rev1-check_set",
            "check_set",
            2,
            None,
            &[(3, &a), (4, &c)],
        )
        .await;
    assert!(matches_of(&r).is_empty());
    // An unreadable output is invalid and out of the comparison; the others still agree.
    let r = run
        .agree(
            "wu3-rev1-check_set",
            "check_set",
            2,
            None,
            &[(5, &bad), (6, &a), (7, &b)],
        )
        .await;
    assert_eq!(r["results"][0]["invalid"], true);
    // Three results, the first one odd: the first candidate has no match, the second has two.
    run.agree(
        "wu4-rev1-check_set",
        "check_set",
        2,
        None,
        &[(8, &c), (9, &a), (10, &b)],
    )
    .await;
    // Quorum 1: the first result is canonical with nothing to compare it with.
    run.agree("wu5-rev1-check_set", "check_set", 1, None, &[(11, &a)])
        .await;
    // Quorum 1 with two results: stock's inner loop still compares the first against the second
    // before it looks at the count (validate_util2.cpp, check_set), so one log line.
    run.agree(
        "wu6-rev1-check_set",
        "check_set",
        1,
        None,
        &[(12, &a), (13, &b)],
    )
    .await;
    // The side effects over all of the above, in order.
    let cases: Vec<(i64, Vec<(i64, &Files)>)> = vec![
        (2, vec![(1, &a), (2, &b)]),
        (2, vec![(3, &a), (4, &c)]),
        (2, vec![(5, &bad), (6, &a), (7, &b)]),
        (2, vec![(8, &c), (9, &a), (10, &b)]),
        (1, vec![(11, &a)]),
        (1, vec![(12, &a), (13, &b)]),
    ];
    let dir = tempfile::tempdir().unwrap();
    // One stock run over all five, appending to one log, as the daemon would.
    let (keep, log) = (dir.path().join("seen"), dir.path().join("pairs.jsonl"));
    for (q, cs) in &cases {
        let one = stock(App::Quality, cs, "check_set", *q, None);
        for l in log_lines(&one.dir.path().join("pairs.jsonl")) {
            let mut f = std::fs::OpenOptions::new()
                .create(true)
                .append(true)
                .open(&log)
                .unwrap();
            use std::io::Write as _;
            writeln!(f, "{l}").unwrap();
        }
        for (k, v) in tree(&one.dir.path().join("seen")) {
            let p = keep.join(k);
            std::fs::create_dir_all(p.parent().unwrap()).unwrap();
            std::fs::write(p, v).unwrap();
        }
    }
    run.same_files_as(dir.path());
    assert!(log_lines(&log).iter().any(|l| l["agree"] == false));
}

#[tokio::test]
async fn quality_check_pair_compares_only_late_against_canonical_and_a_third_result_arrives_late() {
    let fx = Fx::new().await;
    let base = quality_base().await;
    let a = named(App::Quality, "a", base.clone());
    let b = named(App::Quality, "b", other_host(&base));
    let late_ok = named(
        App::Quality,
        "d",
        edited(&base, |r| r.timings.total_ms += 7),
    );
    let late_bad = named(App::Quality, "c", other_record(&base));
    let run = Run::new(&fx, App::Quality).await;
    run.agree(
        "wu1-rev1-check_set",
        "check_set",
        2,
        None,
        &[(1, &a), (2, &b)],
    )
    .await;
    // Result 1 is canonical. Two late results: one agrees, one does not. The two late results
    // are never compared with each other.
    let r = run
        .agree(
            "wu1-rev2-check_pair",
            "check_pair",
            2,
            Some(1),
            &[(3, &late_bad), (4, &late_ok), (1, &a)],
        )
        .await;
    assert_eq!(matches_of(&r), BTreeSet::from([(1, 4)]));
    // Stock's log, in order: set (a,b) then pair (c,a) (d,a).
    let log = service_lines(&run.quality_dir());
    assert_eq!(log.len(), 3);
    assert_eq!(log[0]["a"]["result"], "usnm_quality_x_a_0");
    assert_eq!(log[1]["a"]["result"], "usnm_quality_x_c_0");
    assert_eq!(log[1]["b"]["result"], "usnm_quality_x_a_0");
    assert_eq!(log[1]["agree"], false);
    assert_eq!(log[2]["a"]["result"], "usnm_quality_x_d_0");
    assert_eq!(log[2]["agree"], true);
}

#[tokio::test]
async fn a_replayed_call_id_adds_nothing_and_a_new_call_appends_like_stock_does() {
    let fx = Fx::new().await;
    let base = quality_base().await;
    let a = named(App::Quality, "a", base.clone());
    let b = named(App::Quality, "b", other_host(&base));
    let run = Run::new(&fx, App::Quality).await;
    let cases: &[(i64, &Files)] = &[(1, &a), (2, &b)];
    let first = run
        .agree("wu1-rev1-check_set", "check_set", 2, None, cases)
        .await;
    let (log, seen) = (
        tree(&run.quality_dir().join("pairs")),
        tree(&run.quality_dir().join("seen")),
    );
    let fetched = fx.mock.fetches.load(Ordering::SeqCst);
    let again = run
        .post("wu1-rev1-check_set", "check_set", 2, None, cases, true)
        .await;
    assert_eq!(again, (200, first.clone()));
    // After a restart too.
    let run2 = Run::new(&fx, App::Quality).await;
    let once_more = run2
        .post("wu1-rev1-check_set", "check_set", 2, None, cases, true)
        .await;
    assert_eq!(once_more, (200, first));
    assert_eq!(fx.mock.fetches.load(Ordering::SeqCst), fetched);
    assert_eq!(tree(&run.quality_dir().join("pairs")), log);
    assert_eq!(tree(&run.quality_dir().join("seen")), seen);
    // The same results under a new call id (the server re-validates after a revision) are a new
    // compare and a new line, as stock would log it again.
    run.agree("wu1-rev2-check_set", "check_set", 2, None, cases)
        .await;
    assert_eq!(service_lines(&run.quality_dir()).len(), 2);
}

#[tokio::test]
async fn a_transient_fetch_failure_is_a_retry_with_no_side_effect_and_the_retry_appends_once() {
    let fx = Fx::new().await;
    let base = quality_base().await;
    let a = named(App::Quality, "a", base.clone());
    let b = named(App::Quality, "b", other_host(&base));
    let run = Run::new(&fx, App::Quality).await;
    // Result 2's output is not there yet: its fetch fails.
    let (status, reply) = run
        .post(
            "wu1-rev1-check_set",
            "check_set",
            2,
            None,
            &[(1, &a), (2, &b)],
            false,
        )
        .await;
    assert_eq!(status, 200);
    assert_eq!(reply["results"][0], json!({"id": 1, "retry": true}));
    assert_eq!(reply["matches"], json!([]));
    // Nothing recorded, not even for result 1 whose own fetch also failed here, and no work left.
    assert!(
        !run.quality_dir().exists(),
        "{:?}",
        tree(&run.quality_dir())
    );
    // The outputs are there now, but only one of the two: the retry is for 2 alone, and the
    // other result is read but nothing derived from a comparison is recorded.
    fx.output(&a[0].0, &a[0].1);
    fx.output(&a[1].0, &a[1].1);
    fx.output(&a[2].0, &a[2].1);
    let (_, reply) = run
        .post(
            "wu1-rev1-check_set",
            "check_set",
            2,
            None,
            &[(1, &a), (2, &b)],
            false,
        )
        .await;
    assert_eq!(reply["results"][1], json!({"id": 2, "retry": true}));
    assert_eq!(reply["results"][0], json!({"id": 1}));
    assert!(!run.quality_dir().exists());
    assert_eq!(
        std::fs::read_dir(fx.state.path().join("work"))
            .unwrap()
            .count(),
        0
    );
    // Then both are there: the same call id is judged, and its line is added once.
    let (_, reply) = run
        .post(
            "wu1-rev1-check_set",
            "check_set",
            2,
            None,
            &[(1, &a), (2, &b)],
            true,
        )
        .await;
    assert_eq!(matches_of(&reply), BTreeSet::from([(1, 2)]));
    assert_eq!(service_lines(&run.quality_dir()).len(), 1);
    let (_, again) = run
        .post(
            "wu1-rev1-check_set",
            "check_set",
            2,
            None,
            &[(1, &a), (2, &b)],
            true,
        )
        .await;
    assert_eq!(again, reply);
    assert_eq!(service_lines(&run.quality_dir()).len(), 1);
}

#[tokio::test]
async fn a_late_result_that_cannot_be_fetched_does_not_hold_back_the_others_or_double_their_lines()
{
    let fx = Fx::new().await;
    let base = quality_base().await;
    let a = named(App::Quality, "a", base.clone());
    let ok = named(App::Quality, "d", other_host(&base));
    let slow = named(
        App::Quality,
        "e",
        edited(&base, |r| r.timings.total_ms += 9),
    );
    let run = Run::new(&fx, App::Quality).await;
    entries(&fx, &a, true);
    entries(&fx, &ok, true);
    // check_pair judges each late result on its own (D41): `ok` is compared, `slow` is retry.
    let post_it = |register_slow: bool| {
        let results = vec![
            res(3, entries(&fx, &ok, true)),
            res(4, entries(&fx, &slow, register_slow)),
            res(1, entries(&fx, &a, true)),
        ];
        let b = pbody(
            "wu1-rev2-check_pair",
            App::Quality,
            "check_pair",
            2,
            Some(1),
            results,
        );
        let base = run.base.clone();
        async move { post(&base, "usnm_quality", Some("hook"), &b).await }
    };
    let (_, first) = post_it(false).await;
    assert_eq!(first["results"][1], json!({"id": 4, "retry": true}));
    assert_eq!(matches_of(&first), BTreeSet::from([(1, 3)]));
    assert_eq!(service_lines(&run.quality_dir()).len(), 1);
    // The same call again, now complete: result 3 is not logged a second time.
    let (_, second) = post_it(true).await;
    assert_eq!(matches_of(&second), BTreeSet::from([(1, 3), (1, 4)]));
    assert_eq!(service_lines(&run.quality_dir()).len(), 2);
}

#[tokio::test]
async fn ndlocr_matches_the_stock_check_and_compare() {
    let fx = Fx::new().await;
    let text = nd_text();
    let a = named(App::Ndlocr, "a", nd_outputs(&text));
    let b = named(App::Ndlocr, "b", nd_outputs(&text.replacen('新', "親", 1)));
    let c = named(App::Ndlocr, "c", nd_outputs("別の記事を読んだ結果"));
    let mut bad = nd_outputs(&text);
    bad[0] = b"tampered".to_vec();
    let bad = named(App::Ndlocr, "bad", bad);
    let run = Run::new(&fx, App::Ndlocr).await;
    // Similar texts agree; a different text does not.
    let r = run
        .agree(
            "wu1-rev1-check_set",
            "check_set",
            2,
            None,
            &[(1, &a), (2, &b), (3, &c)],
        )
        .await;
    assert_eq!(matches_of(&r), BTreeSet::from([(1, 2)]));
    let r = run
        .agree(
            "wu2-rev1-check_set",
            "check_set",
            2,
            None,
            &[(4, &a), (5, &c)],
        )
        .await;
    assert!(matches_of(&r).is_empty());
    // An unreadable result is invalid.
    let r = run
        .agree(
            "wu3-rev1-check_set",
            "check_set",
            2,
            None,
            &[(6, &bad), (7, &a), (8, &b)],
        )
        .await;
    assert_eq!(r["results"][0], json!({"id": 6, "invalid": true}));
    // A late result against the canonical one.
    let r = run
        .agree(
            "wu1-rev2-check_pair",
            "check_pair",
            2,
            Some(1),
            &[(9, &c), (10, &b), (1, &a)],
        )
        .await;
    assert_eq!(matches_of(&r), BTreeSet::from([(1, 10)]));
    // The stock ndlocr scripts leave no file; neither does this.
    assert!(!run.quality_dir().exists());
    let d = named(App::Ndlocr, "d", nd_outputs(&text.replacen('日', "曰", 1)));
    let e = named(App::Ndlocr, "e", nd_outputs(&text.replacen('語', "悟", 1)));
    // A fetch failure is a retry, with a verdict that is not stored: the same id runs again.
    let (_, r) = run
        .post(
            "wu4-rev1-check_set",
            "check_set",
            2,
            None,
            &[(11, &d), (12, &e)],
            false,
        )
        .await;
    assert_eq!(r["results"][0]["retry"], true);
    let fetched = fx.mock.fetches.load(Ordering::SeqCst);
    let r = run
        .agree(
            "wu4-rev1-check_set",
            "check_set",
            2,
            None,
            &[(11, &d), (12, &e)],
        )
        .await;
    assert!(fx.mock.fetches.load(Ordering::SeqCst) > fetched);
    let again = run
        .post(
            "wu4-rev1-check_set",
            "check_set",
            2,
            None,
            &[(11, &d), (12, &e)],
            true,
        )
        .await;
    assert_eq!(again, (200, r));
}

#[tokio::test]
async fn the_file_rules_of_the_init_scripts_hold_for_both_apps() {
    let fx = Fx::new().await;
    let base = quality_base().await;
    let q = named(App::Quality, "a", base);
    let n = named(App::Ndlocr, "a", nd_outputs(&nd_text()));
    for (app, files) in [(App::Quality, &q), (App::Ndlocr, &n)] {
        let run = Run::new(&fx, app).await;
        let good = entries(&fx, files, true);
        let mut big = good.clone();
        // Over the first position's read limit: invalid, with no fetch.
        big[0]["nbytes"] = json!(64 * 1024 * 1024);
        let before = fx.mock.fetches.load(Ordering::SeqCst);
        let results = vec![
            res(1, good[..2].to_vec()),
            res(2, vec![]),
            res(3, big),
            res(4, [good.clone(), good.clone()].concat()),
        ];
        let (s, reply) = post(
            &run.base,
            app.name(),
            Some("hook"),
            &pbody(
                &format!("c-{}", app.name()),
                app,
                "check_set",
                1,
                None,
                results,
            ),
        )
        .await;
        assert_eq!(s, 200, "{reply}");
        for i in 0..4 {
            assert_eq!(reply["results"][i]["invalid"], true, "{reply}");
        }
        assert_eq!(fx.mock.fetches.load(Ordering::SeqCst), before);
        assert_eq!(reply["matches"], json!([]));
    }
}

#[tokio::test]
async fn pairwise_requests_need_a_mode_a_quorum_and_a_canonical_result() {
    let fx = Fx::new().await;
    let run = Run::new(&fx, App::Ndlocr).await;
    let one = || vec![res(1, vec![])];
    let mut b = pbody("c1", App::Ndlocr, "check_set", 2, None, one());
    assert_eq!(
        post(&run.base, "usnm_ndlocr", Some("hook"), &b).await.0,
        200
    );
    b["mode"] = json!("check_both");
    assert_eq!(
        post(&run.base, "usnm_ndlocr", Some("hook"), &b).await.0,
        400
    );
    let b = pbody("c2", App::Ndlocr, "check_set", 0, None, one());
    assert_eq!(
        post(&run.base, "usnm_ndlocr", Some("hook"), &b).await.0,
        400
    );
    let b = pbody("c3", App::Ndlocr, "check_pair", 2, None, one());
    assert_eq!(
        post(&run.base, "usnm_ndlocr", Some("hook"), &b).await.0,
        400
    );
    let b = pbody("c4", App::Ndlocr, "check_pair", 2, Some(9), one());
    assert_eq!(
        post(&run.base, "usnm_ndlocr", Some("hook"), &b).await.0,
        400
    );
    // Wrong app in the path, and the token, as for the gold apps.
    let b = pbody("c5", App::Ndlocr, "check_set", 2, None, one());
    assert_eq!(
        post(&run.base, "usnm_quality", Some("hook"), &b).await.0,
        400
    );
    assert_eq!(post(&run.base, "usnm_ndlocr", None, &b).await.0, 401);
}

#[tokio::test]
async fn two_instances_on_one_store_record_each_line_once() {
    // Two services over the same state store, as two container instances would be: the same
    // call reaches both at once. Both may do the work; the stored lines and copies are the same
    // as one service's.
    let fx = Fx::new().await;
    let base = quality_base().await;
    let a = named(App::Quality, "a", base.clone());
    let b = named(App::Quality, "b", other_host(&base));
    let one = Run::new(&fx, App::Quality).await;
    let two = Run::new(&fx, App::Quality).await;
    let cases: &[(i64, &Files)] = &[(1, &a), (2, &b)];
    let (r1, r2) = tokio::join!(
        one.post("wu9-check_set", "check_set", 2, None, cases, true),
        two.post("wu9-check_set", "check_set", 2, None, cases, false),
    );
    assert_eq!(r1.0, 200, "{}", r1.1);
    assert_eq!(r2.0, 200, "{}", r2.1);
    assert_eq!(matches_of(&r1.1), matches_of(&r2.1));
    let want = stock(App::Quality, cases, "check_set", 2, None);
    one.same_files_as(want.dir.path());
}

#[test]
fn seen_segment_keeps_store_segments_and_hashes_the_rest() {
    use crate::cloud::validatord::pairwise::seen_segment;
    let hashed = |s: &str| {
        let hex: String = Sha256::digest(s.as_bytes())
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect();
        (format!("x-{hex}"), true)
    };
    for ok in [
        "usnm_quality_x_a_0",
        "a",
        "a-b_c.d",
        &"a".repeat(128),
        "X-upper",
    ] {
        assert_eq!(seen_segment(ok), (ok.to_owned(), false), "{ok}");
    }
    for bad in [
        "_leading_underscore",
        "-leading-dash",
        "x-already-looks-hashed",
        "x-",
        &"a".repeat(129),
        &"a".repeat(200),
    ] {
        assert_eq!(seen_segment(bad), hashed(bad), "{bad}");
    }
    // A hashed key is a store segment itself, and not hashed again.
    let (key, _) = seen_segment("_x");
    assert!(usnm_store::is_safe_segment(&key));
    assert_ne!(seen_segment(&key), (key.clone(), false));
    assert_eq!(key.len(), 66);
}

#[tokio::test]
async fn a_quality_result_name_that_is_not_a_store_segment_is_stored_under_its_hash() {
    let fx = Fx::new().await;
    let base = quality_base().await;
    // 150 characters: accepted by the quality check (up to 200), too long for a store segment.
    let long = |tag: &str| {
        format!(
            "usnm_quality_{}_{tag}",
            "l".repeat(150 - 13 - 1 - 2 - tag.len())
        )
    };
    let files = |tag: &str, bytes: [Vec<u8>; 3]| -> Files {
        bytes
            .into_iter()
            .enumerate()
            .map(|(i, b)| (format!("{}_{i}", long(tag)), b))
            .collect()
    };
    let (a, b) = (files("a", base.clone()), files("b", other_host(&base)));
    assert_eq!(a[0].0.len(), 150);
    let run = Run::new(&fx, App::Quality).await;
    let reply = run
        .agree(
            "wu20-rev1-check_set",
            "check_set",
            2,
            None,
            &[(1, &a), (2, &b)],
        )
        .await;
    let seen = tree(&run.quality_dir().join("seen"));
    for (name, _) in [&a[0], &b[0]] {
        let hex: String = Sha256::digest(name.as_bytes())
            .iter()
            .map(|x| format!("{x:02x}"))
            .collect();
        let dir = format!("x-{hex}");
        assert_eq!(
            seen[&format!("{dir}/result-name.txt")],
            name.as_bytes(),
            "{reply}"
        );
        assert!(
            seen.keys()
                .any(|k| k.starts_with(&format!("{dir}/")) && !k.ends_with("result-name.txt")),
            "the result's files are kept under {dir}: {:?}",
            seen.keys().collect::<Vec<_>>()
        );
    }
    assert!(
        seen.keys().all(|k| k.starts_with("x-")),
        "nothing under the long name: {:?}",
        seen.keys().collect::<Vec<_>>()
    );
}

/// A minimal valid ALTO, as the `usnm-ocr-local` checks' own test builds one.
const OCR_ALTO: &str = r#"<?xml version="1.0" encoding="UTF-8"?>
<alto xmlns="http://www.loc.gov/standards/alto/ns-v4#"><Description><MeasurementUnit>pixel</MeasurementUnit><sourceImageInformation><fileName>https://tile.loc.gov/x</fileName></sourceImageInformation><Processing ID="PROC_X"><processingCategory>contentGeneration</processingCategory></Processing></Description><Layout><Page ID="P1" WIDTH="100" HEIGHT="100" PHYSICAL_IMG_NR="1"><PrintSpace><TextBlock ID="b.1" PROCESSINGREFS="PROC_X"><TextLine><String CONTENT="a"/></TextLine></TextBlock></PrintSpace></Page></Layout></alto>"#;

/// text.txt, layout.xml and result.json of one `usnm_ocr` result, in template order, with the
/// digests of the other two files in the third.
fn ocr_outputs(text: &str) -> [Vec<u8>; 3] {
    ocr_outputs_for(text.as_bytes(), OCR_ALTO.as_bytes())
}

fn ocr_outputs_for(text: &[u8], alto: &[u8]) -> [Vec<u8>; 3] {
    ocr_outputs_with(text, alto, "p")
}

/// [`ocr_outputs`] for an engine `profile` (a model name, as `frak2021`).
fn ocr_outputs_profile(text: &str, profile: &str) -> [Vec<u8>; 3] {
    ocr_outputs_with(text.as_bytes(), OCR_ALTO.as_bytes(), profile)
}

fn ocr_outputs_with(text: &[u8], alto: &[u8], profile: &str) -> [Vec<u8>; 3] {
    use usnm_ocr_contract::boinc::sha256;
    let manifest = json!({
        "v": 1, "job_id": "j", "scan_sha256": format!("sha256:{}", "a".repeat(64)),
        "engine": {"image": "img", "version": "1", "profile": profile, "models": "m",
                   "psm": 1, "dpi": 300, "timeout_secs": 600},
        "text_sha256": sha256(text), "alto_sha256": sha256(alto), "elapsed_ms": 5,
        "completed_at": "2026-10-18T00:00:00Z"
    });
    [
        text.to_vec(),
        alto.to_vec(),
        serde_json::to_vec(&manifest).unwrap(),
    ]
}

fn ocr_text() -> String {
    (0..60)
        .map(|i| format!("Line {i}: the quick brown fox jumps over the lazy dog near the mill."))
        .collect::<Vec<_>>()
        .join("\n")
}

#[tokio::test]
async fn ocr_matches_identical_and_noisy_texts_and_not_different_ones() {
    let fx = Fx::new().await;
    let text = ocr_text();
    let a = named(App::Ocr, "a", ocr_outputs(&text));
    let same = named(App::Ocr, "b", ocr_outputs(&text));
    // One line with a few OCR slips (well under 1% of the page).
    let noisy = named(
        App::Ocr,
        "c",
        ocr_outputs(&text.replacen("quick brown", "qu1ck brovvn", 1)),
    );
    let other = named(
        App::Ocr,
        "d",
        ocr_outputs(&"Completely different words entirely, nothing alike here.\n".repeat(60)),
    );
    let run = Run::new(&fx, App::Ocr).await;
    let (s, r) = run
        .post(
            "w1-check_set",
            "check_set",
            2,
            None,
            &[(1, &a), (2, &same)],
            true,
        )
        .await;
    assert_eq!(s, 200, "{r}");
    assert_eq!(matches_of(&r), BTreeSet::from([(1, 2)]));
    let (_, r) = run
        .post(
            "w2-check_set",
            "check_set",
            2,
            None,
            &[(3, &a), (4, &noisy)],
            true,
        )
        .await;
    assert_eq!(matches_of(&r), BTreeSet::from([(3, 4)]));
    let (_, r) = run
        .post(
            "w3-check_set",
            "check_set",
            2,
            None,
            &[(5, &a), (6, &other)],
            true,
        )
        .await;
    assert!(matches_of(&r).is_empty(), "{r}");
    assert_eq!(r["results"][0], json!({"id": 5}));
    // Nothing is stored: no seen copies, no pair lines.
    assert!(!run.quality_dir().exists());
}

#[tokio::test]
async fn ocr_init_rejects_a_malformed_result_json_and_a_non_utf8_text() {
    let fx = Fx::new().await;
    let text = ocr_text();
    let a = named(App::Ocr, "a", ocr_outputs(&text));
    let mut bad = ocr_outputs(&text);
    bad[2] = b"{\"v\": 1".to_vec();
    let bad = named(App::Ocr, "bad", bad);
    let mut latin = ocr_outputs(&text);
    latin[0] = vec![0xff, 0xfe, b'x'];
    let latin = named(App::Ocr, "latin", latin);
    let run = Run::new(&fx, App::Ocr).await;
    let (s, r) = run
        .post(
            "w1-check_set",
            "check_set",
            2,
            None,
            &[(1, &bad), (2, &latin), (3, &a)],
            true,
        )
        .await;
    assert_eq!(s, 200, "{r}");
    assert_eq!(r["results"][0], json!({"id": 1, "invalid": true}));
    assert_eq!(r["results"][1], json!({"id": 2, "invalid": true}));
    assert_eq!(r["results"][2], json!({"id": 3}));
}

/// `n` copies of "word", space separated.
fn words(n: usize) -> String {
    vec!["word"; n].join(" ")
}

/// Posts `a` and `b` as one `check_set` call and as one `check_pair` call, in both orders, and
/// returns the pairs each of the four calls matched.
async fn ocr_both_ways(fx: &Fx, tag: &str, a: &str, b: &str) -> Vec<BTreeSet<(i64, i64)>> {
    let (fa, fb) = (
        named(App::Ocr, "a", ocr_outputs(a)),
        named(App::Ocr, "b", ocr_outputs(b)),
    );
    let run = Run::new(fx, App::Ocr).await;
    let mut out = Vec::new();
    for (n, (first, second)) in [(&fa, &fb), (&fb, &fa)].into_iter().enumerate() {
        let (s, r) = run
            .post(
                &format!("{tag}s{n}-check_set"),
                "check_set",
                2,
                None,
                &[(1, first), (2, second)],
                true,
            )
            .await;
        assert_eq!(s, 200, "{r}");
        out.push(matches_of(&r));
        let (s, r) = run
            .post(
                &format!("{tag}p{n}-check_pair"),
                "check_pair",
                2,
                Some(1),
                &[(1, first), (2, second)],
                true,
            )
            .await;
        assert_eq!(s, 200, "{r}");
        out.push(matches_of(&r));
    }
    out
}

#[tokio::test]
async fn ocr_length_tolerance_is_symmetric() {
    let fx = Fx::new().await;
    // 1085 characters against 1199: 0.905 one way, 1.105 the other. Judged with the shorter as
    // the original, only 1.10 binds, so the pair is out in every order and mode.
    for m in ocr_both_ways(&fx, "edge", &words(200), &words(181)).await {
        assert!(m.is_empty(), "{m:?}");
    }
    // Raw lengths alike, normalised lengths not: 181 words padded with spaces that normalising
    // drops are judged as 181 words, so the pair is out in every order and mode too.
    let padded = format!(
        "{}{}",
        words(181),
        " ".repeat(1199 - words(181).chars().count())
    );
    for m in ocr_both_ways(&fx, "pad", &words(200), &padded).await {
        assert!(m.is_empty(), "{m:?}");
    }
    // Whitespace alone is no difference.
    let spaced = words(200).replace(' ', "  ");
    for m in ocr_both_ways(&fx, "space", &words(200), &spaced).await {
        assert_eq!(m, BTreeSet::from([(1, 2)]));
    }
    // A pair with a few slips matches in every order and mode.
    let text = ocr_text();
    let noisy = text.replacen("quick brown", "qu1ck brovvn", 1);
    for m in ocr_both_ways(&fx, "noisy", &text, &noisy).await {
        assert_eq!(m, BTreeSet::from([(1, 2)]));
    }
}

#[tokio::test]
async fn ocr_long_s_and_ligature_spellings_are_no_difference() {
    let fx = Fx::new().await;
    // Every `s` a long s and every `fi`, `ff` and `fl` a ligature: far over the CER limit as raw
    // text, the same page in its stored form.
    let text = (0..60)
        .map(|i| {
            format!("Line {i}: the first office staff sees fifty sheep in the fields of the mill.")
        })
        .collect::<Vec<_>>()
        .join("\n");
    let spelt = text
        .replace("ffi", "\u{fb03}")
        .replace("fi", "\u{fb01}")
        .replace("ff", "\u{fb00}")
        .replace("fl", "\u{fb02}")
        .replace('s', "\u{17f}");
    let raw = usnm_ocr_quality::align::pair(&text, &spelt);
    assert!(raw.cer_sym > 0.10, "raw CER {}", raw.cer_sym);
    for m in ocr_both_ways(&fx, "longs", &text, &spelt).await {
        assert_eq!(m, BTreeSet::from([(1, 2)]));
    }
    // Folding is no licence for other differences: long s on top of a different page is still
    // no match.
    let other = "Completely different words entirely, nothing alike here.\n"
        .repeat(60)
        .replace('s', "\u{17f}");
    for m in ocr_both_ways(&fx, "longs-other", &text, &other).await {
        assert!(m.is_empty(), "{m:?}");
    }
}

#[tokio::test]
async fn ocr_fraktur_profile_joins_em_dash_breaks_as_the_import_does() {
    let fx = Fx::new().await;
    // frak2021 marks a line-end break with an em dash (#1065). The import joins it for a
    // Fraktur profile (any `frak*` model, as on import), so a host that broke every line's last word matches one that didn't.
    let joined = (0..60)
        .map(|i| format!("Zeile {i}: die Zeitung bringt heute Nachrichten aus der Stadt."))
        .collect::<Vec<_>>()
        .join("\n");
    let broken = joined
        .replace("Zeitung", "Zei\u{2014}\ntung")
        .replace("Nachrichten", "Nach\u{2014}\nrichten")
        .replace("Stadt.", "Sta\u{2014}\ndt.");
    // As raw text the breaks alone are outside the limits.
    assert!(crate::host_trust::container_spot::outside(
        &crate::host_trust::container_spot::CROSS,
        &joined,
        &broken
    )
    .is_some());
    let (fa, fb) = (
        named(App::Ocr, "a", ocr_outputs_profile(&joined, "fraktur_all_2")),
        named(App::Ocr, "b", ocr_outputs_profile(&broken, "fraktur_all_2")),
    );
    let run = Run::new(&fx, App::Ocr).await;
    let (s, r) = run
        .post(
            "fk-check_set",
            "check_set",
            2,
            None,
            &[(1, &fa), (2, &fb)],
            true,
        )
        .await;
    assert_eq!(s, 200, "{r}");
    assert_eq!(matches_of(&r), BTreeSet::from([(1, 2)]));
}

#[tokio::test]
async fn ocr_equal_texts_match_without_the_measure() {
    let fx = Fx::new().await;
    // Equal and longer than the compare cap: only the equality fast path can match them.
    let big = words(50_000);
    assert!(big.chars().count() > super::super::pairwise::OCR_COMPARE_MAX_CHARS);
    for m in ocr_both_ways(&fx, "eq", &big, &big).await {
        assert_eq!(m, BTreeSet::from([(1, 2)]));
    }
}

#[tokio::test]
async fn ocr_text_over_the_compare_cap_is_no_match() {
    let fx = Fx::new().await;
    // Within the ratio limits and within the read limit, but too long to measure.
    let a = words(50_000);
    let b = format!("{a}.");
    assert!(a.len() <= usnm_ocr_contract::boinc::MAX_TEXT);
    for m in ocr_both_ways(&fx, "cap", &a, &b).await {
        assert!(m.is_empty(), "{m:?}");
    }
}

#[tokio::test]
async fn ocr_stored_form_over_the_compare_cap_is_no_match() {
    let fx = Fx::new().await;
    // Under the cap as raw text, three times it once the ligatures expand: no match, and no
    // alignment of two 510,000-character texts.
    let n = super::super::pairwise::OCR_COMPARE_MAX_CHARS - 30_000;
    let (a, b) = ("\u{fb03}".repeat(n), "\u{fb04}".repeat(n));
    for m in ocr_both_ways(&fx, "lig-cap", &a, &b).await {
        assert!(m.is_empty(), "{m:?}");
    }
}

#[tokio::test]
async fn ocr_init_checks_hashes_alto_completion_time_and_job() {
    let fx = Fx::new().await;
    let text = ocr_text();
    let good = named(App::Ocr, "a", ocr_outputs(&text));
    let mut wrong_text = ocr_outputs(&text);
    wrong_text[0].push(b'!');
    let mut wrong_alto = ocr_outputs(&text);
    wrong_alto[1].push(b'\n');
    let bad_alto = named(
        App::Ocr,
        "c",
        ocr_outputs_for(text.as_bytes(), b"<alto><not-closed>"),
    );
    let mut late = ocr_outputs(&text);
    let mut m: Value = serde_json::from_slice(&late[2]).unwrap();
    m["completed_at"] = json!("yesterday");
    late[2] = serde_json::to_vec(&m).unwrap();
    let mut other = ocr_outputs(&text);
    let mut m: Value = serde_json::from_slice(&other[2]).unwrap();
    m["job_id"] = json!("k");
    other[2] = serde_json::to_vec(&m).unwrap();
    let cases = [
        named(App::Ocr, "d", wrong_text),
        named(App::Ocr, "e", wrong_alto),
        bad_alto,
        named(App::Ocr, "f", late),
        named(App::Ocr, "g", other),
    ];
    let run = Run::new(&fx, App::Ocr).await;
    let mut posted: Vec<(i64, &Files)> = cases.iter().zip(1..).map(|(f, i)| (i, f)).collect();
    posted.push((9, &good));
    let (s, r) = run
        .post("w1-check_set", "check_set", 2, None, &posted, true)
        .await;
    assert_eq!(s, 200, "{r}");
    for i in 0..cases.len() {
        assert_eq!(
            r["results"][i],
            json!({"id": i + 1, "invalid": true}),
            "case {i}"
        );
    }
    assert_eq!(r["results"][cases.len()], json!({"id": 9}));
}

/// A store whose `put_new` takes a while, counts how many run at once, and fails for one path.
#[derive(Debug)]
struct Slow {
    inner: usnm_store::LocalStore,
    running: std::sync::atomic::AtomicUsize,
    peak: std::sync::atomic::AtomicUsize,
    fail: Mutex<Option<String>>,
}

#[async_trait::async_trait]
impl ObjectStore for Slow {
    async fn get(&self, path: &str) -> Result<Option<Vec<u8>>, usnm_store::StoreError> {
        self.inner.get(path).await
    }
    async fn put_new(
        &self,
        path: &str,
        body: Vec<u8>,
        ct: &str,
    ) -> Result<bool, usnm_store::StoreError> {
        use std::sync::atomic::Ordering::SeqCst;
        let n = self.running.fetch_add(1, SeqCst) + 1;
        self.peak.fetch_max(n, SeqCst);
        tokio::time::sleep(Duration::from_millis(20)).await;
        self.running.fetch_sub(1, SeqCst);
        if self.fail.lock().unwrap().as_deref() == Some(path) {
            return Err(usnm_store::StoreError::Io("the store is down".into()));
        }
        self.inner.put_new(path, body, ct).await
    }
    async fn put(&self, path: &str, body: Vec<u8>, ct: &str) -> Result<(), usnm_store::StoreError> {
        self.inner.put(path, body, ct).await
    }
    async fn list(&self, prefix: &str) -> Result<Vec<String>, usnm_store::StoreError> {
        self.inner.list(prefix).await
    }
}

#[tokio::test]
async fn pair_lines_are_written_several_at_a_time_and_create_only() {
    use super::super::pairwise::{store_lines, LINE_WRITES};
    use std::sync::atomic::Ordering::SeqCst;
    let dir = tempfile::tempdir().unwrap();
    let store = Slow {
        inner: usnm_store::LocalStore::new(dir.path()),
        running: Default::default(),
        peak: Default::default(),
        fail: Mutex::new(None),
    };
    let lines: Vec<(String, Vec<u8>)> = (0..40)
        .map(|i| (format!("k{i:02}"), format!("{{\"n\":{i}}}").into_bytes()))
        .collect();
    let read = |key: &str| std::fs::read(dir.path().join(format!("quality/pairs/{key}.json")));

    // A line that is already there is kept as it is.
    store
        .inner
        .put_new(
            "quality/pairs/k07.json",
            b"first".to_vec(),
            "application/json",
        )
        .await
        .unwrap();
    // One write fails: that is the call's error, naming the line.
    *store.fail.lock().unwrap() = Some("quality/pairs/k20.json".into());
    let err = store_lines(&store, &lines).await.unwrap_err();
    assert!(
        format!("{err:#}").contains("storing pair line k20"),
        "{err:#}"
    );
    assert!(read("k20").is_err());

    // The server's next call writes what is missing and leaves the rest.
    *store.fail.lock().unwrap() = None;
    // The failed call dropped the writes that were still running, before they counted down.
    store.running.store(0, SeqCst);
    store.peak.store(0, SeqCst);
    store_lines(&store, &lines).await.unwrap();
    let peak = store.peak.load(SeqCst);
    assert!(peak > 1 && peak <= LINE_WRITES, "{peak} writes at once");
    for (key, line) in &lines {
        let want: &[u8] = if key == "k07" { b"first" } else { line };
        assert_eq!(read(key).unwrap(), want, "{key}");
    }
    // No lines is no work.
    store_lines(&store, &[]).await.unwrap();
}
