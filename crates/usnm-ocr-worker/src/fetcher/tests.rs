//! The fetcher against a stand-in server: what `bulk-ocr` did before it moved
//! here has to hold exactly for LoC, and the mirror has to be the same path.

use std::path::{Path, PathBuf};
use std::sync::atomic::Ordering;
use std::sync::Arc;
use std::time::Duration;

use axum::http::{header, HeaderMap, StatusCode};
use axum::response::IntoResponse;
use sha2::{Digest, Sha256};
use tokio::sync::watch;
use tokio::time::Instant;

use super::engine::{instant_of, ByteCap, Probes};
use super::*;
use crate::bulk::{self, Mirror, Options};
use crate::loc::global::{GlobalPacer, NotStarted, NORMAL_GAP, SLOW_FOR, SLOW_GAP};
use crate::standin::{Scripted, StandIn};

fn sha(b: &[u8]) -> String {
    usnm_core::digest::hex(&Sha256::digest(b))
}

fn test_policy(name: &str, host: &str, extra: &str) -> Policy {
    let rate = if extra.contains("requests_per_minute = 3") {
        ""
    } else {
        "requests_per_minute = 60000"
    };
    let text = format!(
        r#"
hosts = ["{host}"]
label = "{name}"
{rate}
{extra}
[push_back]
default_hold_secs = 1
html = true
max_hold_secs = 3600
statuses = [403, 429]
"#
    );
    let mut p = Policy::parse(name, &text).unwrap();
    p.allow_plain_http = true;
    p
}

/// LoC's rules on the stand-in's host, at test speed.
fn loc_policy() -> Policy {
    test_policy(LOC, "127.0.0.1", "slow_requests_per_minute = 6000\n")
}

/// A mirror on the same server under another name, so it has a policy of its own.
fn mirror_policy(extra: &str) -> Policy {
    test_policy("mirror", "localhost", extra)
}

struct Rig {
    dir: tempfile::TempDir,
    s: StandIn,
    root: String,
    mirror_root: String,
    rows: Vec<serde_json::Value>,
}

impl Rig {
    async fn new() -> Self {
        let s = StandIn::start().await;
        let root = s.iiif_root().trim_end_matches("/iiif/").to_owned();
        let mirror_root = root.replace("127.0.0.1", "localhost");
        Self {
            dir: tempfile::tempdir().unwrap(),
            s,
            root,
            mirror_root,
            rows: Vec::new(),
        }
    }

    fn out(&self) -> PathBuf {
        self.dir.path().join("out")
    }

    fn state(&self) -> PathBuf {
        self.dir.path().join("state")
    }

    fn pacer(&self) -> PathBuf {
        self.dir.path().join("pacer.json")
    }

    /// An archive in LoC's table, served at `/loc/<name>`.
    fn archive(&mut self, name: &str, body: &[u8]) {
        self.listed(name, body, &sha(body));
    }

    fn listed(&mut self, name: &str, body: &[u8], sha256: &str) {
        let name = format!("{name}.tar.bz2");
        self.s.put(&format!("/loc/{name}"), body.to_vec());
        self.rows.push(serde_json::json!({
            "archive_name": name, "batch": name,
            "url": format!("{}/loc/{name}", self.root),
            "size": body.len(), "sha256": sha256,
        }));
    }

    fn write_list(&self) {
        std::fs::create_dir_all(self.out()).unwrap();
        std::fs::write(
            self.out().join("datasets.json"),
            serde_json::to_vec(&serde_json::json!({ "datasets": self.rows })).unwrap(),
        )
        .unwrap();
    }

    fn opts(&self) -> Options {
        Options {
            out: self.out(),
            list_url: format!("{}/list", self.root),
            gap: Duration::ZERO,
            max_hours: 1.0,
            min_free_bytes: 0,
            limit: None,
            global_pacer: self.pacer(),
            policies: Policies::new(vec![loc_policy()]).unwrap(),
            mirror: None,
            state: None,
            workers: 1,
            rate_bytes_per_sec: None,
        }
    }

    /// With a mirror holding `manifest`, served from `/hf/`.
    fn mirrored(&self, manifest: serde_json::Value, policy: Policy, only: bool) -> Options {
        let path = self.dir.path().join("manifest.json");
        std::fs::write(&path, manifest.to_string()).unwrap();
        Options {
            policies: Policies::new(vec![loc_policy(), policy]).unwrap(),
            mirror: Some(Mirror {
                base_url: format!("{}/hf/", self.mirror_root),
                manifest: path,
                only,
            }),
            state: Some(self.state()),
            ..self.opts()
        }
    }

    fn pacer_state(&self) -> crate::loc::global::State {
        GlobalPacer::new(self.pacer()).state().unwrap()
    }

    fn has(&self, name: &str) -> bool {
        self.out().join(format!("{name}.tar.bz2")).exists()
    }
}

fn no_stop() -> (watch::Sender<bool>, watch::Receiver<bool>) {
    watch::channel(false)
}

async fn go(o: Options) -> anyhow::Result<Status> {
    let (_tx, rx) = no_stop();
    bulk::run(o, rx).await
}

fn status_of(r: &Rig) -> Status {
    serde_json::from_slice(&std::fs::read(r.out().join("bulk-status.json")).unwrap()).unwrap()
}

/// Waits until the stand-in has seen `n` requests ending in `suffix`. A fixed sleep would
/// depend on how busy the machine is; this waits for the request itself.
async fn wait_for_hits(s: &StandIn, suffix: &str, n: usize) {
    let deadline = std::time::Instant::now() + Duration::from_secs(60);
    while s.hits(suffix) < n {
        assert!(
            std::time::Instant::now() < deadline,
            "never saw {n} request(s) for {suffix}"
        );
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
}

/// Waits until the run's status file says `n` archives have been fetched. The run and the test
/// share one thread, and the run goes on to wait for the next request's turn without waiting
/// on anything else first, so a signal sent now lands in that wait. (Whether the slot comes
/// from the global budget or from the policy's own gap, the wait is stop-aware either way.)
async fn wait_for_fetched(r: &Rig, n: usize) {
    let deadline = std::time::Instant::now() + Duration::from_secs(60);
    loop {
        let status = std::fs::read(r.out().join("bulk-status.json"))
            .ok()
            .and_then(|b| serde_json::from_slice::<Status>(&b).ok());
        if status.is_some_and(|s| s.fetched_this_run >= n) {
            return;
        }
        assert!(
            std::time::Instant::now() < deadline,
            "the run never fetched {n} archive(s)"
        );
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
}

fn only_parts(dir: &Path) -> Vec<String> {
    std::fs::read_dir(dir).map_or(Vec::new(), |d| {
        d.filter_map(|e| {
            let n = e.unwrap().file_name().to_string_lossy().into_owned();
            n.ends_with(".part").then_some(n)
        })
        .collect()
    })
}

// ---- policies ----

#[test]
fn locs_policy_keeps_its_limits() {
    let all = Policies::builtin();
    let loc = all.iter().find(|p| p.name == LOC).unwrap();
    assert_eq!(loc.requests_per_minute, 20);
    assert_eq!(loc.slow_requests_per_minute, Some(12));
    assert_eq!(loc.normal_gap(), NORMAL_GAP);
    assert_eq!(loc.slow_gap(), SLOW_GAP);
    // The scan fetcher's handle (GlobalPacer::new) and the fetcher's agree.
    assert_eq!(loc.slow_for(), Some(SLOW_FOR));
    assert_eq!(loc.concurrency, 1);
    assert_eq!(loc.min_gap_secs, 60);
    assert_eq!(loc.push_back.statuses, [403, 429]);
    assert!(loc.push_back.html);
    assert!(!loc.resume, "a LoC download restarts, as it always has");
    assert_eq!(loc.attempts, 1, "the next run tries again");
}

#[test]
fn only_https_on_a_policys_hosts() {
    let all = Policies::builtin();
    let name = |u: &str| {
        all.for_url(&reqwest::Url::parse(u).unwrap())
            .map(|p| p.name.clone())
    };
    assert_eq!(
        name("https://chroniclingamerica.loc.gov/data/ocr/x.tar.bz2").unwrap(),
        LOC
    );
    assert_eq!(
        name("https://tile.loc.gov/storage-services/x").unwrap(),
        LOC
    );
    assert_eq!(name("https://loc.gov/x").unwrap(), LOC);
    assert_eq!(
        name("https://us.aws.cdn.hf.co/xet-bridge-us/x").unwrap(),
        "huggingface"
    );
    assert!(name("http://tile.loc.gov/x").is_err());
    assert!(name("https://loc.gov.example.com/x").is_err());
    assert!(name("https://notloc.gov/x").is_err());
    assert!(name("https://example.com/loc.gov").is_err());
    let e = name("https://example.com/x?ticket=hidden").unwrap_err();
    assert!(e.contains("no policy") && !e.contains("hidden"), "{e}");
}

#[test]
fn policies_are_checked_when_loaded() {
    let dir = tempfile::tempdir().unwrap();
    let write = |name: &str, hosts: &str| {
        std::fs::write(
            dir.path().join(name),
            format!(
                "hosts = {hosts}\nlabel = \"x\"\nrequests_per_minute = 1\n[push_back]\n\
                 default_hold_secs = 1\nhtml = true\nmax_hold_secs = 1\nstatuses = []\n"
            ),
        )
        .unwrap();
    };
    write("a.toml", r#"["a.example"]"#);
    write("b.toml", r#"["*.b.example"]"#);
    std::fs::write(dir.path().join("notes.txt"), "not a policy").unwrap();
    let all = Policies::load_dir(dir.path()).unwrap();
    assert_eq!(all.iter().count(), 2);
    // Two policies can't share a host: which budget would it use?
    write("c.toml", r#"["x.b.example"]"#);
    assert!(Policies::load_dir(dir.path()).is_err());
    write("c.toml", r#"["*.example"]"#);
    assert!(Policies::load_dir(dir.path()).is_err());
    std::fs::remove_file(dir.path().join("c.toml")).unwrap();

    assert!(Policy::parse("x", "hosts = [\"a\"]\nunknown = 1").is_err());
    let bad = |hosts: &str, rate: u32| {
        let t = format!(
            "hosts = {hosts}\nlabel = \"x\"\nrequests_per_minute = {rate}\n[push_back]\n\
             default_hold_secs = 1\nhtml = true\nmax_hold_secs = 1\nstatuses = []\n"
        );
        Policy::parse("x", &t).is_err()
    };
    assert!(bad("[]", 1));
    assert!(bad(r#"["a.example"]"#, 0));
    assert!(bad(r#"["A.example"]"#, 1));
    assert!(bad(r#"["a.*.example"]"#, 1));
    assert!(!bad(r#"["a.example"]"#, 1));
    // A slow rate's time limit needs a slow rate, and some time.
    let slow = |extra: &str| {
        let t = format!(
            "hosts = [\"a.example\"]\nlabel = \"x\"\nrequests_per_minute = 2\n{extra}\n\
             [push_back]\ndefault_hold_secs = 1\nhtml = true\nmax_hold_secs = 1\nstatuses = []\n"
        );
        Policy::parse("x", &t)
    };
    assert!(slow("slow_for_secs = 60").is_err());
    assert!(slow("slow_requests_per_minute = 1\nslow_for_secs = 0").is_err());
    let p = slow("slow_requests_per_minute = 1\nslow_for_secs = 60").unwrap();
    assert_eq!(p.slow_for(), Some(std::time::Duration::from_secs(60)));
    assert_eq!(
        slow("slow_requests_per_minute = 1").unwrap().slow_for(),
        None
    );
    // The slow rate can't be faster than the normal one.
    assert!(slow("slow_requests_per_minute = 2").is_ok());
    assert!(slow("slow_requests_per_minute = 3").is_err());
}

#[test]
fn push_back_rules_are_checked() {
    let parse = |push_back: &str| {
        let t = format!(
            "hosts = [\"a.example\"]\nlabel = \"x\"\nrequests_per_minute = 2\n\
             [push_back]\nhtml = true\n{push_back}\n"
        );
        Policy::parse("x", &t)
    };
    let holds = |default: u64, max: u64| {
        parse(&format!(
            "default_hold_secs = {default}\nmax_hold_secs = {max}\nstatuses = [429]"
        ))
    };
    assert!(holds(60, 60).is_ok());
    assert!(holds(0, 60).is_err(), "a push-back that holds nothing");
    assert!(holds(61, 60).is_err(), "a default hold past the cap");
    let statuses = |s: &str| {
        parse(&format!(
            "default_hold_secs = 1\nmax_hold_secs = 1\nstatuses = {s}"
        ))
    };
    assert!(statuses("[400, 403, 429, 599]").is_ok());
    assert!(statuses("[200]").is_err());
    assert!(statuses("[304]").is_err());
    assert!(statuses("[600]").is_err());
}

#[test]
fn path_rules_read_as_robots_txt_does() {
    use super::policy::path_matches;
    assert!(path_matches("/data/", "/data/batches/x"));
    assert!(!path_matches("/data/", "/lccn/data/"));
    assert!(path_matches(
        "/*.pdf$",
        "/lccn/sn1/1900-01-01/ed-1/seq-1.pdf"
    ));
    assert!(!path_matches("/*.pdf$", "/x.pdf?download=1"));
    assert!(path_matches("/*.xml", "/seq-1/ocr.xml?x"));
    assert!(path_matches(
        "/lccn/*.json$",
        "/lccn/sn1/1900-01-01/ed-1.json"
    ));
    assert!(!path_matches("/lccn/*.json$", "/lccn/sn1.json/x"));
    assert!(path_matches("/a*b*c$", "/a_b_b_c"));
    assert!(!path_matches("/a*b*c$", "/a_c"));

    let parse = |rules: &str| {
        let t = format!(
            "hosts = [\"a.example\"]\nlabel = \"x\"\nrequests_per_minute = 2\n{rules}\n\
             [push_back]\ndefault_hold_secs = 1\nhtml = true\nmax_hold_secs = 1\nstatuses = []\n"
        );
        Policy::parse("x", &t)
    };
    assert!(parse(r#"disallow_paths = ["/data/", "/*.pdf$"]"#).is_ok());
    assert!(parse(r#"disallow_paths = ["data/"]"#).is_err());
    assert!(parse(r#"allow_paths = ["/a$b"]"#).is_err());
}

/// GHN's policy: slow, one at a time, and only the IIIF documents and full-size images,
/// never anything its robots.txt disallows.
#[test]
fn ghns_policy_keeps_to_robots_txt_and_its_iiif_paths() {
    let all = Policies::builtin();
    let ghn = all.iter().find(|p| p.name == GHN).unwrap();
    assert_eq!(ghn.concurrency, 1);
    assert!(ghn.requests_per_minute <= 6 && ghn.min_gap_secs >= 10);
    assert!(ghn.slow_requests_per_minute.is_some() && ghn.push_back.html);
    for r in ["/data/", "/*.pdf$", "/*.txt$", "/*.xml$"] {
        assert!(ghn.disallow_paths.iter().any(|d| d == r), "{r}");
    }
    let ok = |u: &str| all.for_url(&reqwest::Url::parse(u).unwrap()).is_ok();
    let site = "https://gahistoricnewspapers.galileo.usg.edu";
    let images = "https://iiif-ha.galib.uga.edu/iiif/2/newspapers";
    assert!(ok(&format!("{site}/newspapers.json")));
    assert!(ok(&format!("{site}/lccn/sn89053815.json")));
    assert!(ok(&format!("{site}/lccn/sn89053815/1876-10-15/ed-1.json")));
    assert!(ok(&format!(
        "{images}/b%2F0001.jp2/full/full/0/default.jpg"
    )));
    for refused in [
        format!("{site}/data/batches/"),
        format!("{site}/lccn/sn89053815/1876-10-15/ed-1/seq-1.pdf"),
        format!("{site}/lccn/sn89053815/1876-10-15/ed-1/seq-1/ocr.xml"),
        format!("{site}/lccn/sn89053815/1876-10-15/ed-1/seq-1/ocr.txt"),
        format!("{site}/lccn/sn89053815/1876-10-15/ed-1/seq-1/"),
        format!("{site}/lccn/sn89053815/1876-10-15/ed-1/seq-1.jp2"),
        format!("{site}/search/pages/results/?andtext=x&format=json"),
        format!("{images}/b%2F0001.jp2/full/240,/0/default.jpg"),
        format!("{images}/b%2F0001.jp2/info.json"),
        // A query can't make a disallowed path look like an allowed one.
        format!("{site}/lccn/sn89053815/1876-10-15/ed-1/seq-1/ocr.txt?filename=manifest.json"),
        format!("{site}/lccn/sn89053815/1876-10-15/ed-1/seq-1.pdf?x.json"),
        format!("{site}/lccn/sn89053815.json?x=1"),
        format!("{images}/b%2F0001.jp2/full/full/0/default.jpg?size=1"),
    ] {
        assert!(!ok(&refused), "{refused}");
    }
}

// ---- LoC's behaviour ----

/// The file as a deployed pacer has it, slowed, must read as it is, and a run
/// mustn't start, ask anything, or lift the slow rate.
#[tokio::test]
async fn a_deployed_slowed_pacer_file_is_read_and_stays_slowed() {
    let mut r = Rig::new().await;
    r.archive("a", b"body");
    r.write_list();
    let text = r#"{"next_ms":1793494423019,"slowed":{"at":"2026-10-25T20:25:37Z","why":"HTTP 503 (challenge page)"},"sent":15096,"hold_until_ms":1793342672038,"generation":16}"#;
    std::fs::write(r.pacer(), text).unwrap();
    let e = go(r.opts()).await.unwrap_err().to_string();
    assert!(e.contains("HTTP 503 (challenge page)"), "{e}");
    assert_eq!(r.s.hits(".tar.bz2"), 0);
    let st = r.pacer_state();
    assert_eq!(st.sent, 15096);
    assert_eq!(st.generation, 16);
    assert_eq!(st.next_ms, 1_793_494_423_019);
    assert_eq!(st.slowed.unwrap().at, "2026-10-25T20:25:37Z");
}

#[tokio::test]
async fn archives_are_checked_and_named_and_skipped_next_time() {
    let mut r = Rig::new().await;
    r.archive("a", b"first archive");
    r.archive("b", b"second");
    r.write_list();
    let s = go(r.opts()).await.unwrap();
    assert_eq!(s.state, "done");
    assert_eq!((s.done, s.fetched_this_run), (2, 2));
    assert_eq!(s.bytes_this_run, 19);
    assert!(r.has("a") && r.has("b"));
    assert!(only_parts(&r.out()).is_empty());
    assert_eq!(r.pacer_state().sent, 2, "every request is in the budget");
    let s = go(r.opts()).await.unwrap();
    assert_eq!((s.done, s.fetched_this_run), (2, 0));
    assert_eq!(r.s.hits(".tar.bz2"), 2);
}

#[tokio::test]
async fn the_status_file_keeps_its_shape() {
    let mut r = Rig::new().await;
    r.archive("a", b"x");
    r.write_list();
    go(r.opts()).await.unwrap();
    let v: serde_json::Value =
        serde_json::from_slice(&std::fs::read(r.out().join("bulk-status.json")).unwrap()).unwrap();
    let mut keys: Vec<_> = v.as_object().unwrap().keys().cloned().collect();
    keys.sort();
    assert_eq!(
        keys,
        [
            "archives",
            "bytes_done",
            "bytes_per_sec",
            "bytes_this_run",
            "bytes_total",
            "done",
            "elapsed_secs",
            "failed",
            "fetched_this_run",
            "state",
            "updated_at"
        ]
    );
}

#[tokio::test]
async fn the_list_is_fetched_once_within_the_budget() {
    let mut r = Rig::new().await;
    r.archive("a", b"x");
    r.s.put(
        "/list",
        serde_json::to_vec(&serde_json::json!({ "datasets": r.rows })).unwrap(),
    );
    go(r.opts()).await.unwrap();
    go(r.opts()).await.unwrap();
    assert_eq!(r.s.hits("/list"), 1);
    assert_eq!(r.pacer_state().sent, 2);
}

#[tokio::test]
async fn bad_bytes_never_get_the_final_name() {
    let mut r = Rig::new().await;
    r.listed("a", b"tampered", &"0".repeat(64));
    r.archive("b", b"good");
    r.write_list();
    let s = go(r.opts()).await.unwrap();
    assert_eq!(s.state, "incomplete");
    assert!(!r.has("a") && r.has("b"), "a failure goes on to the next");
    assert!(s.failed[0].contains("sha256"), "{:?}", s.failed);
    assert!(only_parts(&r.out()).is_empty());
}

#[tokio::test]
async fn a_wrong_size_is_refused_before_any_write() {
    let mut r = Rig::new().await;
    r.archive("a", b"body");
    r.rows[0]["size"] = 3.into();
    r.write_list();
    let s = go(r.opts()).await.unwrap();
    assert!(s.failed[0].contains("offers 4 bytes"), "{:?}", s.failed);
    assert!(!r.has("a"));
    assert!(only_parts(&r.out()).is_empty());
}

async fn pushed_back(script: Scripted) -> (Rig, anyhow::Error) {
    let mut r = Rig::new().await;
    r.archive("a", b"body");
    r.archive("b", b"body");
    r.s.script("/loc/a.tar.bz2", script);
    r.write_list();
    let e = go(r.opts()).await.unwrap_err();
    (r, e)
}

#[tokio::test]
async fn a_429_slows_the_budget_holds_and_ends_the_run() {
    let before = crate::loc::global::epoch_ms_in(Duration::from_secs(100));
    let (r, e) = pushed_back(Scripted::RetryAfter(429, 120)).await;
    assert!(e.to_string().contains("HTTP 429"), "{e}");
    assert!(
        e.to_string()
            .contains("the global pacer is at the slow rate"),
        "{e}"
    );
    let st = r.pacer_state();
    assert_eq!(st.slowed.unwrap().why, "bulk OCR: HTTP 429");
    assert!(st.hold_until_ms >= before, "Retry-After is shared");
    assert_eq!(r.s.hits("/loc/b.tar.bz2"), 0, "no next archive");
    assert_eq!(status_of(&r).state, "blocked");
    assert!(!r.has("a"));
}

#[tokio::test]
async fn a_retry_after_hold_is_capped_at_an_hour() {
    let (r, _) = pushed_back(Scripted::RetryAfter(429, 86_400)).await;
    let cap = crate::loc::global::epoch_ms_in(Duration::from_secs(3601));
    assert!(r.pacer_state().hold_until_ms <= cap);
}

#[tokio::test]
async fn a_403_and_a_challenge_page_are_push_back_too() {
    let (r, _) = pushed_back(Scripted::Status(403)).await;
    assert_eq!(r.pacer_state().slowed.unwrap().why, "bulk OCR: HTTP 403");
    let (r, _) = pushed_back(Scripted::Challenge(503)).await;
    assert!(r.pacer_state().slowed.unwrap().why.contains("HTML"));
}

#[tokio::test]
async fn an_html_page_with_a_200_is_push_back() {
    let mut r = Rig::new().await;
    r.archive("a", b"<html>verify you are human</html>");
    r.s.header("/loc/a.tar.bz2", "content-type", "text/html; charset=utf-8");
    r.write_list();
    let e = go(r.opts()).await.unwrap_err().to_string();
    assert!(e.contains("HTTP 200 with an HTML page"), "{e}");
    assert!(r.pacer_state().slowed.is_some());
    assert!(!r.has("a"));
}

#[tokio::test]
async fn a_slow_rate_isnt_lifted_by_any_run_only_by_a_reset() {
    let (r, _) = pushed_back(Scripted::Status(429)).await;
    for _ in 0..2 {
        assert!(go(r.opts()).await.is_err());
        assert!(r.pacer_state().slowed.is_some());
    }
    GlobalPacer::new(r.pacer()).reset().unwrap();
    assert!(go(r.opts()).await.is_ok());
}

#[tokio::test]
async fn a_503_holds_this_process_only() {
    let mut r = Rig::new().await;
    r.archive("a", b"body");
    r.s.script("/loc/a.tar.bz2", Scripted::Status(503));
    r.write_list();
    let s = go(r.opts()).await.unwrap();
    assert_eq!(s.state, "incomplete");
    let st = r.pacer_state();
    assert!(st.slowed.is_none());
    assert_eq!(st.hold_until_ms, 0);
}

#[tokio::test]
async fn a_push_back_to_another_process_stops_the_next_archive() {
    let mut r = Rig::new().await;
    r.archive("a", b"body");
    r.archive("b", b"body");
    r.write_list();
    let mut o = r.opts();
    o.limit = Some(1);
    go(o).await.unwrap();
    GlobalPacer::new(r.pacer()).slow_down("HTTP 429 to the scan fetcher");
    let e = go(r.opts()).await.unwrap_err().to_string();
    assert!(e.contains("the scan fetcher"), "{e}");
    assert_eq!(r.s.hits("/loc/b.tar.bz2"), 0);
}

/// While the global pacer is slowed a run doesn't start: it asks LoC nothing and ends
/// as `NotStarted` (which `main` logs as one line and exits 0 on). Once the slow-down's
/// time is up, the next run lifts it and goes as usual.
#[tokio::test]
async fn a_slowed_pacer_means_not_starting_until_it_lifts() {
    let mut r = Rig::new().await;
    r.archive("a", b"body");
    r.write_list();
    GlobalPacer::new(r.pacer()).slow_down("HTTP 503 (challenge page)");
    let e = go(r.opts()).await.unwrap_err();
    let ns = &e.downcast_ref::<NotStarted>().expect("a NotStarted").0;
    let until = ns.until().expect("an end time");
    assert_eq!(
        e.to_string(),
        format!(
            "{} pacer slowed until {until} (HTTP 503 (challenge page)); not starting",
            ns.label
        )
    );
    assert_eq!(r.s.hits_under("/"), 0);
    assert!(!r.out().join("bulk-status.json").exists());
    // The slow-down ends on its own; nothing here shortens it.
    let mut st = r.pacer_state();
    st.slowed.as_mut().unwrap().until_ms = Some(1);
    std::fs::write(r.pacer(), serde_json::to_vec(&st).unwrap()).unwrap();
    go(r.opts()).await.unwrap();
    assert!(r.has("a"));
    assert!(r.pacer_state().slowed.is_none());
}

/// A push-back to another process while a request waits for its turn: it never goes.
#[tokio::test]
async fn a_slow_down_during_the_wait_stops_the_waiting_request() {
    let mut r = Rig::new().await;
    r.archive("a", b"body");
    r.archive("b", b"body");
    r.write_list();
    let mut o = r.opts();
    // The push-back has to land inside this gap, so it is wide: the test sets it as soon as the
    // first request has been seen, and the second request would go if that took longer.
    o.gap = Duration::from_secs(5);
    let run = tokio::spawn(go(o));
    wait_for_hits(&r.s, "/loc/a.tar.bz2", 1).await;
    wait_for_fetched(&r, 1).await;
    assert_eq!(r.s.hits("/loc/a.tar.bz2"), 1);
    GlobalPacer::new(r.pacer()).slow_down("HTTP 429 to the scan fetcher");
    let e = run.await.unwrap().unwrap_err().to_string();
    assert!(e.contains("the scan fetcher"), "{e}");
    assert_eq!(r.s.hits("/loc/b.tar.bz2"), 0);
    assert_eq!(status_of(&r).state, "slowed");
}

/// A mirror can't send the fetcher to another policy's host: that request
/// would be outside the budget it was admitted under.
#[tokio::test]
async fn a_redirect_cant_cross_into_another_policy() {
    let mut r = Rig::new().await;
    r.archive("a", b"body");
    r.s.redirect("/hf/a.tar.bz2", &format!("{}/loc/a.tar.bz2", r.root));
    r.write_list();
    let m = manifest(&[("a", sha(b"body"))]);
    let s = go(r.mirrored(m, mirror_policy(""), true)).await.unwrap();
    assert!(s.failed[0].contains("out of"), "{:?}", s.failed);
    assert_eq!(r.s.hits_under("/loc/"), 0);
    assert!(!r.has("a"));
}

#[tokio::test]
async fn redirects_are_paced_and_held_to_the_policy() {
    let mut r = Rig::new().await;
    r.archive("a", b"body");
    r.s.put("/moved/a", b"body".to_vec());
    r.rows[0]["url"] = format!("{}/start/a", r.root).into();
    r.s.redirect("/start/a", "/moved/a");
    r.write_list();
    let mut o = r.opts();
    o.gap = Duration::from_secs(1);
    let s = go(o).await.unwrap();
    assert_eq!(s.fetched_this_run, 1);
    let (a, b) = (r.s.times("/start/a")[0], r.s.times("/moved/a")[0]);
    // The stand-in stamps a request when its handler runs, so a busy machine can delay one stamp
    // and not the next. Half the gap still shows a hop that wasn't paced (milliseconds apart);
    // the exact spacing is checked on a paused clock in `loc/tests/pacer_and_route.rs`.
    assert!(b - a >= Duration::from_millis(500), "{:?}", b - a);
    assert_eq!(r.pacer_state().sent, 2, "each hop is a slot in the budget");
}

/// A redirect to a host with no policy is refused and nothing is asked of it,
/// as is a job on such a host.
#[tokio::test]
async fn hosts_without_a_policy_are_refused() {
    let mut r = Rig::new().await;
    r.archive("a", b"body");
    r.rows[0]["url"] = format!("{}/start/a", r.root).into();
    r.s.redirect("/start/a", "http://unlisted.invalid/a");
    r.archive("b", b"body");
    r.rows[1]["url"] = "https://unlisted.invalid/b".into();
    r.write_list();
    let s = go(r.opts()).await.unwrap();
    assert_eq!(s.fetched_this_run, 0);
    assert_eq!(s.failed.len(), 2, "{:?}", s.failed);
    assert!(
        s.failed.iter().all(|f| f.contains("no policy")),
        "{:?}",
        s.failed
    );
    assert_eq!(r.pacer_state().sent, 1);
    assert!(r.pacer_state().slowed.is_none());
}

#[tokio::test]
async fn a_gap_outlives_a_restart() {
    let mut r = Rig::new().await;
    r.archive("a", b"body");
    r.archive("b", b"body");
    r.write_list();
    let mut o = r.opts();
    o.gap = Duration::from_secs(1);
    o.limit = Some(1);
    go(o.clone()).await.unwrap();
    o.limit = None;
    go(o).await.unwrap();
    let (a, b) = (
        r.s.times("/loc/a.tar.bz2")[0],
        r.s.times("/loc/b.tar.bz2")[0],
    );
    // Half the gap, for the reason given in `redirects_are_paced_and_held_to_the_policy`.
    assert!(b - a >= Duration::from_millis(500), "{:?}", b - a);
}

#[test]
fn a_stamp_from_the_future_is_now() {
    let now = crate::loc::global::epoch_ms_in(Duration::ZERO);
    // `elapsed()` runs after `instant_of`, so a busy machine adds to the 30 s; the margin is
    // wide because only "about 30 s ago" and "about now" matter here.
    let ago = instant_of(now - 30_000).unwrap().elapsed();
    assert!(
        ago >= Duration::from_secs(29) && ago <= Duration::from_secs(60),
        "{ago:?}"
    );
    let ahead = instant_of(now + 600_000).unwrap().elapsed();
    assert!(ahead < Duration::from_secs(30), "{ahead:?}");
}

#[test]
fn a_garbled_stamp_is_no_stamp() {
    let dir = tempfile::tempdir().unwrap();
    let stamp = dir.path().join("s");
    let g = GlobalPacer::new(dir.path().join("p")).with_stamp(stamp.clone());
    assert!(g.read_stamp().is_none());
    std::fs::write(&stamp, "garbage").unwrap();
    assert!(g.read_stamp().is_none());
    g.write_stamp();
    assert!(g.read_stamp().is_some());
}

#[tokio::test]
async fn a_second_run_is_refused_while_one_holds_the_lock() {
    let mut r = Rig::new().await;
    r.archive("a", b"x");
    r.write_list();
    let lock = std::fs::OpenOptions::new()
        .create(true)
        .truncate(false)
        .write(true)
        .open(r.out().join(".bulk.lock"))
        .unwrap();
    rustix::fs::flock(&lock, rustix::fs::FlockOperation::NonBlockingLockExclusive).unwrap();
    let e = go(r.opts()).await.unwrap_err().to_string();
    assert!(e.contains("holds"), "{e}");
    assert_eq!(r.s.hits(".tar.bz2"), 0);
}

/// A child forked while a lock is open shares the open file description, so dropping the
/// parent's file doesn't free the lock until the child execs. `try_clone` is the same dup.
/// The lock is taken once the other holder lets go within the grace, and still refused when
/// the holder stays.
#[test]
fn a_lock_still_held_by_a_forked_child_is_waited_for() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join(".x.lock");
    let first = bulk::hold_lock(&path).unwrap();
    let child = first.try_clone().unwrap();
    drop(first);
    let release = std::thread::spawn(move || {
        std::thread::sleep(Duration::from_millis(200));
        drop(child);
    });
    // A grace far longer than the release takes, so a busy machine that delays the release
    // thread can't use it up. `hold_lock` is this with `LOCK_GRACE`.
    let again = std::fs::OpenOptions::new()
        .create(true)
        .truncate(false)
        .write(true)
        .open(&path)
        .unwrap();
    assert!(bulk::lock_within(&again, Duration::from_secs(120)));
    release.join().unwrap();
    // Held for good: refused once the grace is over, not before. The holder doesn't change, so
    // this can't fail by being slow.
    let other = std::fs::OpenOptions::new().write(true).open(&path).unwrap();
    let t = std::time::Instant::now();
    assert!(!bulk::lock_within(&other, Duration::from_millis(100)));
    assert!(t.elapsed() >= Duration::from_millis(100));
}

#[tokio::test]
async fn the_disk_floor_stops_the_run() {
    let mut r = Rig::new().await;
    r.archive("a", b"x");
    r.write_list();
    let mut o = r.opts();
    o.min_free_bytes = u64::MAX / 2;
    let e = go(o).await.unwrap_err().to_string();
    assert!(e.contains("must stay free"), "{e}");
    assert_eq!(status_of(&r).state, "disk");
    assert_eq!(r.s.hits(".tar.bz2"), 0);
}

#[tokio::test]
async fn max_hours_stops_starting_archives() {
    let mut r = Rig::new().await;
    r.archive("a", b"x");
    r.write_list();
    let mut o = r.opts();
    o.max_hours = 0.0;
    assert_eq!(go(o).await.unwrap().state, "paused");
    assert_eq!(r.s.hits(".tar.bz2"), 0);
}

#[tokio::test]
async fn a_stop_signal_ends_the_run_before_the_next_request() {
    let mut r = Rig::new().await;
    r.archive("a", b"x");
    r.write_list();
    let (tx, rx) = no_stop();
    tx.send_replace(true);
    assert_eq!(bulk::run(r.opts(), rx).await.unwrap().state, "stopped");
    assert_eq!(r.s.hits(".tar.bz2"), 0);
}

#[tokio::test]
async fn a_stop_during_a_wait_ends_it_too() {
    let mut r = Rig::new().await;
    r.archive("a", b"x");
    r.archive("b", b"x");
    r.write_list();
    let mut o = r.opts();
    o.gap = Duration::from_secs(30);
    let (tx, rx) = no_stop();
    let run = tokio::spawn(bulk::run(o, rx));
    wait_for_hits(&r.s, ".tar.bz2", 1).await;
    wait_for_fetched(&r, 1).await;
    tx.send_replace(true);
    // The wait it is in lasts 30 s; the limit only guards against a hang.
    let s = tokio::time::timeout(Duration::from_secs(25), run)
        .await
        .unwrap()
        .unwrap()
        .unwrap();
    assert_eq!(s.state, "stopped");
    assert_eq!(r.s.hits(".tar.bz2"), 1);
}

#[tokio::test]
async fn the_limit_counts_archives_fetched() {
    let mut r = Rig::new().await;
    r.archive("a", b"x");
    r.archive("b", b"x");
    r.write_list();
    let mut o = r.opts();
    o.limit = Some(1);
    assert_eq!(go(o).await.unwrap().state, "limit");
    assert!(r.has("a") && !r.has("b"));
}

#[tokio::test]
async fn a_partial_from_an_earlier_loc_run_is_not_resumed() {
    let mut r = Rig::new().await;
    r.archive("a", b"whole body");
    r.write_list();
    std::fs::write(r.out().join("a.tar.bz2.part"), b"whole").unwrap();
    go(r.opts()).await.unwrap();
    assert_eq!(
        std::fs::read(r.out().join("a.tar.bz2")).unwrap(),
        b"whole body"
    );
}

#[tokio::test]
async fn a_wrong_sized_file_is_set_aside_and_a_good_one_never_replaced() {
    let mut r = Rig::new().await;
    r.archive("a", b"whole body");
    r.write_list();
    std::fs::write(r.out().join("a.tar.bz2"), b"short").unwrap();
    go(r.opts()).await.unwrap();
    assert_eq!(
        std::fs::read(r.out().join("a.tar.bz2")).unwrap(),
        b"whole body"
    );
    // The old bytes are kept beside it, never deleted (2026-11-08).
    let aside: Vec<_> = std::fs::read_dir(r.out())
        .unwrap()
        .map(|e| e.unwrap().file_name().into_string().unwrap())
        .filter(|n| n.starts_with("a.tar.bz2.replaced-"))
        .collect();
    assert_eq!(aside.len(), 1, "{aside:?}");
    assert_eq!(std::fs::read(r.out().join(&aside[0])).unwrap(), b"short");
    let job = Job {
        name: "a".into(),
        size: 10,
        sha256: Some(String::new()),
        dest: r.out().join("a.tar.bz2"),
        sources: Vec::new(),
    };
    let part = r.out().join("late.part");
    std::fs::write(&part, b"other body").unwrap();
    assert!(!super::engine::publish(&part, &job).unwrap());
    assert!(!part.exists());
    assert_eq!(std::fs::read(&job.dest).unwrap(), b"whole body");
}

#[test]
fn an_unlisted_file_fetched_again_keeps_the_old_copy() {
    let dir = tempfile::tempdir().unwrap();
    let job = Job {
        name: "m".into(),
        size: 100,
        sha256: None,
        dest: dir.path().join("m.json"),
        sources: Vec::new(),
    };
    std::fs::write(&job.dest, b"old").unwrap();
    let part = dir.path().join("m.part");
    std::fs::write(&part, b"new").unwrap();
    assert!(super::engine::publish(&part, &job).unwrap());
    assert_eq!(std::fs::read(&job.dest).unwrap(), b"new");
    let kept: Vec<_> = std::fs::read_dir(dir.path())
        .unwrap()
        .map(|e| e.unwrap().path())
        .filter(|p| p != &job.dest)
        .collect();
    assert_eq!(kept.len(), 1, "{kept:?}");
    assert_eq!(std::fs::read(&kept[0]).unwrap(), b"old");
}

// ---- the mirror ----

fn manifest(rows: &[(&str, String)]) -> serde_json::Value {
    let rows: Vec<_> = rows
        .iter()
        .map(|(n, s)| serde_json::json!({"archive_name": format!("{n}.tar.bz2"), "sha256": s}))
        .collect();
    serde_json::json!({"meta": {"generated": "x"}, "files": {"rows": rows}})
}

#[tokio::test]
async fn the_mirror_comes_first_and_loc_covers_what_it_cant_supply() {
    let mut r = Rig::new().await;
    r.archive("a", b"on the mirror");
    r.archive("b", b"not on the mirror");
    r.archive("c", b"differs on the mirror");
    r.s.put("/hf/a.tar.bz2", b"on the mirror".to_vec());
    r.write_list();
    let m = manifest(&[("a", sha(b"on the mirror")), ("c", sha(b"something else"))]);
    let s = go(r.mirrored(m, mirror_policy(""), false)).await.unwrap();
    assert_eq!(s.state, "done");
    assert_eq!(s.held_back, 2);
    assert_eq!(
        (r.s.hits("/hf/a.tar.bz2"), r.s.hits("/loc/a.tar.bz2")),
        (1, 0)
    );
    assert_eq!(r.s.hits("/loc/b.tar.bz2"), 1);
    assert_eq!(
        r.s.hits("/hf/c.tar.bz2"),
        0,
        "a differing mirror is never asked"
    );
    assert_eq!(r.s.hits("/loc/c.tar.bz2"), 1);
    let held = std::fs::read_to_string(r.state().join("held-back.tsv")).unwrap();
    let reasons: Vec<_> = held
        .lines()
        .map(|l| l.split('\t').next().unwrap())
        .collect();
    assert_eq!(reasons, ["absent-from-mirror", "sha256-differs"]);
    assert_eq!(held.lines().next().unwrap().split('\t').count(), 5);
    assert_eq!(r.pacer_state().sent, 2, "LoC's budget counts only LoC");
}

#[tokio::test]
async fn a_mirror_only_run_never_touches_loc_or_its_budget() {
    let mut r = Rig::new().await;
    r.archive("a", b"on the mirror");
    r.archive("b", b"not on the mirror");
    r.s.put("/hf/a.tar.bz2", b"on the mirror".to_vec());
    r.write_list();
    GlobalPacer::new(r.pacer()).slow_down("HTTP 503 (challenge page)");
    let st = r.pacer_state();
    let m = manifest(&[("a", sha(b"on the mirror"))]);
    let s = go(r.mirrored(m, mirror_policy(""), true)).await.unwrap();
    assert_eq!(s.state, "incomplete");
    assert_eq!(s.fetched_this_run, 1);
    assert_eq!(r.s.hits_under("/loc/"), 0);
    assert_eq!(r.pacer_state(), st);
}

#[tokio::test]
async fn a_mirror_only_run_wont_fetch_the_list_from_loc() {
    let r = Rig::new().await;
    let m = manifest(&[("a", sha(b"x"))]);
    let e = go(r.mirrored(m, mirror_policy(""), true))
        .await
        .unwrap_err();
    assert!(e.to_string().contains("never asks LoC"), "{e}");
    assert_eq!(r.s.hits("/list"), 0);
}

/// LoC being slowed stops only what needs LoC.
#[tokio::test]
async fn a_slowed_loc_stops_only_what_needs_loc() {
    let mut r = Rig::new().await;
    r.archive("a", b"not on the mirror");
    r.archive("b", b"on the mirror");
    r.s.put("/hf/b.tar.bz2", b"on the mirror".to_vec());
    r.write_list();
    GlobalPacer::new(r.pacer()).slow_down("HTTP 429");
    let m = manifest(&[("b", sha(b"on the mirror"))]);
    let e = go(r.mirrored(m, mirror_policy(""), false))
        .await
        .unwrap_err();
    assert!(e.to_string().contains("slowed"), "{e}");
    assert!(r.has("b") && !r.has("a"));
    assert_eq!(r.s.hits_under("/loc/"), 0);
    assert_eq!(status_of(&r).state, "slowed");
}

#[tokio::test]
async fn a_mirror_push_back_falls_to_loc_and_leaves_locs_budget_alone() {
    let mut r = Rig::new().await;
    r.archive("a", b"body a");
    r.archive("b", b"body b");
    r.s.put("/hf/a.tar.bz2", b"body a".to_vec());
    r.s.put("/hf/b.tar.bz2", b"body b".to_vec());
    r.s.script("/hf/a.tar.bz2", Scripted::Status(429));
    r.write_list();
    let m = manifest(&[("a", sha(b"body a")), ("b", sha(b"body b"))]);
    let e = go(r.mirrored(m, mirror_policy(""), false))
        .await
        .unwrap_err();
    assert!(e.to_string().contains("nothing more"), "{e}");
    assert!(r.has("a") && r.has("b"));
    assert_eq!(r.s.hits("/hf/b.tar.bz2"), 0, "nothing more to the mirror");
    assert!(r.pacer_state().slowed.is_none());
    assert_eq!(status_of(&r).state, "blocked");
    // No slow rate in its policy, so nothing lasting in its budget.
    let budget = GlobalPacer::new(r.state().join("budgets/mirror.json"));
    assert!(budget.state().unwrap().slowed.is_none());
    assert!(budget.state().unwrap().hold_until_ms > 0);
}

#[tokio::test]
async fn a_mirror_failure_tries_the_next_source() {
    let mut r = Rig::new().await;
    r.archive("a", b"body");
    r.write_list();
    let m = manifest(&[("a", sha(b"body"))]);
    let s = go(r.mirrored(m, mirror_policy(""), false)).await.unwrap();
    assert!(r.has("a"));
    assert_eq!(s.state, "done");
    assert_eq!(s.failed.len(), 1, "the mirror's 404: {:?}", s.failed);
}

#[tokio::test]
async fn checksum_failures_are_kept_and_stop_the_mirror() {
    let mut r = Rig::new().await;
    for n in ["a", "b", "c", "d"] {
        let want = format!("real {n}");
        r.archive(n, want.as_bytes());
        r.s.put(
            &format!("/hf/{n}.tar.bz2"),
            format!("fake {n}").into_bytes(),
        );
    }
    r.write_list();
    let m = manifest(&["a", "b", "c", "d"].map(|n| (n, sha(format!("real {n}").as_bytes()))));
    let o = r.mirrored(m, mirror_policy(""), true);
    let e = go(o.clone()).await.unwrap_err().to_string();
    assert!(e.contains("3 verification failures"), "{e}");
    assert_eq!(status_of(&r).state, "checksum");
    assert_eq!(r.s.hits("/hf/d.tar.bz2"), 0);
    let tsv = std::fs::read_to_string(r.state().join("checksum-failures.tsv")).unwrap();
    assert_eq!(tsv.lines().count(), 3);
    assert_eq!(tsv.lines().next().unwrap().split('\t').count(), 3);
    assert!(tsv.contains("sha256 "), "{tsv}");
    assert!(only_parts(&r.state().join("part")).is_empty());
    // They count across runs: a restart refuses rather than try again.
    let e = go(o).await.unwrap_err().to_string();
    assert!(e.contains("refusing to start"), "{e}");
    assert_eq!(r.s.hits("/hf/d.tar.bz2"), 0);
}

#[tokio::test]
async fn transient_failures_retry_up_to_the_policys_attempts() {
    let mut r = Rig::new().await;
    r.archive("a", b"body");
    r.s.put("/hf/a.tar.bz2", b"body".to_vec());
    r.s.script("/hf/a.tar.bz2", Scripted::Status(500));
    r.s.script("/hf/a.tar.bz2", Scripted::Status(500));
    r.write_list();
    let m = manifest(&[("a", sha(b"body"))]);
    let s = go(r.mirrored(m, mirror_policy("attempts = 3\n"), true))
        .await
        .unwrap();
    assert_eq!(s.state, "done");
    assert_eq!(r.s.hits("/hf/a.tar.bz2"), 3);
}

#[tokio::test]
async fn too_many_failures_in_a_row_end_the_mirror() {
    let mut r = Rig::new().await;
    for n in ["a", "b", "c"] {
        r.archive(n, b"body");
        r.s.put(&format!("/hf/{n}.tar.bz2"), b"body".to_vec());
        r.s.script(&format!("/hf/{n}.tar.bz2"), Scripted::Status(500));
    }
    r.write_list();
    let m = manifest(&["a", "b", "c"].map(|n| (n, sha(b"body"))));
    let policy = mirror_policy("max_failures_in_a_row = 2\n");
    let e = go(r.mirrored(m, policy, true)).await.unwrap_err();
    assert!(e.to_string().contains("2 transient failures"), "{e}");
    assert_eq!(r.s.hits("/hf/c.tar.bz2"), 0);
}

#[tokio::test]
async fn concurrency_is_the_policys_whatever_the_workers() {
    let mut r = Rig::new().await;
    let names = ["a", "b", "c", "d", "e", "f"];
    for n in names {
        r.archive(n, b"body");
        r.s.put(&format!("/hf/{n}.tar.bz2"), b"body".to_vec());
    }
    r.write_list();
    // Each pair of requests waits for the other, so two at once is seen on any machine, and
    // is then held open for a moment so that a third admitted past the policy's limit of two
    // would show in `most_at_once` too. That last part is a short wait, not a guarantee: on a
    // machine slow enough to hold a worker back for longer, a broken limit could go unseen,
    // and a working one is never reported as broken.
    r.s.meet(2);
    let m = manifest(&names.map(|n| (n, sha(b"body"))));
    let mut o = r.mirrored(m, mirror_policy("concurrency = 2\n"), true);
    o.workers = 4;
    let s = go(o).await.unwrap();
    assert_eq!(s.fetched_this_run, 6);
    assert_eq!(r.s.most_at_once(), 2);
    // LoC's concurrency of 1 holds with workers to spare.
    let mut r = Rig::new().await;
    for n in names {
        r.archive(n, b"body");
    }
    r.write_list();
    r.s.delay(Duration::from_millis(50));
    let mut o = r.opts();
    o.workers = 4;
    assert_eq!(go(o).await.unwrap().fetched_this_run, 6);
    assert_eq!(r.s.most_at_once(), 1);
}

/// A server that answers `Range`, as the mirror's CDN does, and notes what it was asked.
async fn range_server(body: &'static [u8]) -> (String, Arc<std::sync::Mutex<Vec<Option<String>>>>) {
    let asked = Arc::new(std::sync::Mutex::new(Vec::new()));
    let seen = Arc::clone(&asked);
    let app = axum::Router::new().fallback(move |headers: HeaderMap| {
        let seen = Arc::clone(&seen);
        async move {
            let range = headers
                .get(header::RANGE)
                .and_then(|v| v.to_str().ok())
                .map(str::to_owned);
            seen.lock().unwrap().push(range.clone());
            let Some(from) = range.and_then(|r| {
                r.strip_prefix("bytes=")?
                    .strip_suffix('-')?
                    .parse::<usize>()
                    .ok()
            }) else {
                return body.into_response();
            };
            if from >= body.len() {
                return StatusCode::RANGE_NOT_SATISFIABLE.into_response();
            }
            (
                StatusCode::PARTIAL_CONTENT,
                [(
                    header::CONTENT_RANGE,
                    format!("bytes {from}-{}/{}", body.len() - 1, body.len()),
                )],
                &body[from..],
            )
                .into_response()
        }
    });
    let l = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let root = format!("http://localhost:{}/hf/", l.local_addr().unwrap().port());
    tokio::spawn(async move { axum::serve(l, app).await.unwrap() });
    (root, asked)
}

async fn resume_rig(body: &'static [u8], part: &[u8]) -> (Rig, Options) {
    let mut r = Rig::new().await;
    r.archive("a", body);
    r.write_list();
    let (root, _) = range_server(body).await;
    let m = manifest(&[("a", sha(body))]);
    let mut o = r.mirrored(m, mirror_policy("resume = true\n"), true);
    o.mirror.as_mut().unwrap().base_url = root;
    std::fs::create_dir_all(r.state().join("part")).unwrap();
    std::fs::write(r.state().join("part/a.tar.bz2.part"), part).unwrap();
    (r, o)
}

#[tokio::test]
async fn a_mirror_download_resumes_and_verifies_the_whole_file() {
    let (r, o) = resume_rig(b"0123456789", b"01234").await;
    let s = go(o).await.unwrap();
    assert_eq!(s.bytes_this_run, 5);
    assert_eq!(s.bytes_done, 10);
    assert_eq!(
        std::fs::read(r.out().join("a.tar.bz2")).unwrap(),
        b"0123456789"
    );
    assert!(only_parts(&r.state().join("part")).is_empty());
}

#[tokio::test]
async fn a_finished_part_needs_no_request() {
    let (r, o) = resume_rig(b"0123456789", b"0123456789").await;
    let s = go(o).await.unwrap();
    assert_eq!(s.bytes_this_run, 0);
    assert!(r.has("a"));
}

#[tokio::test]
async fn a_part_with_wrong_bytes_fails_verification_and_goes() {
    let (r, o) = resume_rig(b"0123456789", b"XXXXX").await;
    let s = go(o).await.unwrap();
    assert!(!r.has("a"));
    assert_eq!(s.checksum_failures, 1);
    assert!(only_parts(&r.state().join("part")).is_empty());
}

#[tokio::test]
async fn a_part_longer_than_the_file_starts_over() {
    let (r, o) = resume_rig(b"0123456789", b"0123456789 and more").await;
    go(o).await.unwrap();
    assert_eq!(
        std::fs::read(r.out().join("a.tar.bz2")).unwrap(),
        b"0123456789"
    );
}

/// A server that ignores `Range` sends the whole file; the part starts over.
#[tokio::test]
async fn a_whole_file_answer_replaces_the_part() {
    let mut r = Rig::new().await;
    r.archive("a", b"0123456789");
    r.s.put("/hf/a.tar.bz2", b"0123456789".to_vec());
    r.write_list();
    let m = manifest(&[("a", sha(b"0123456789"))]);
    let o = r.mirrored(m, mirror_policy("resume = true\n"), true);
    std::fs::create_dir_all(r.state().join("part")).unwrap();
    std::fs::write(r.state().join("part/a.tar.bz2.part"), b"XXXXX").unwrap();
    go(o).await.unwrap();
    assert_eq!(
        std::fs::read(r.out().join("a.tar.bz2")).unwrap(),
        b"0123456789"
    );
}

/// A CDN redirect's query is a signature: it stays out of what's recorded.
#[tokio::test]
async fn a_failure_after_a_signed_redirect_shows_no_signature() {
    let mut r = Rig::new().await;
    r.archive("a", b"body");
    r.s.redirect("/hf/a.tar.bz2", "/cdn/a?Signature=secret");
    r.write_list();
    let m = manifest(&[("a", sha(b"body"))]);
    let s = go(r.mirrored(m, mirror_policy(""), true)).await.unwrap();
    assert_eq!(s.failed.len(), 1, "{:?}", s.failed);
    assert!(s.failed[0].contains("/cdn/a"), "{:?}", s.failed);
    assert!(!s.failed[0].contains("secret"), "{:?}", s.failed);
}

#[tokio::test(start_paused = true)]
async fn the_byte_cap_is_shared_and_keeps_to_its_rate() {
    let cap = ByteCap::new(Some(1_000_000), None);
    let t = Instant::now();
    // The second take starts where the first's second of bytes ends.
    cap.take(1_000_000).await;
    cap.take(1_000_000).await;
    cap.take(1).await;
    assert!(t.elapsed() >= Duration::from_secs(2), "{:?}", t.elapsed());
    assert!(
        t.elapsed() < Duration::from_millis(2100),
        "{:?}",
        t.elapsed()
    );
}

#[test]
fn a_slow_api_halves_the_cap_in_force() {
    let dir = tempfile::tempdir().unwrap();
    let f = dir.path().join("rate-bytes-per-sec");
    std::fs::write(&f, "40000000").unwrap();
    let cap = ByteCap::new(Some(85_000_000), Some(f));
    assert_eq!(cap.halve(15_000_000), Some(20_000_000));
    assert_eq!(cap.current(), Some(20_000_000));
    assert_eq!(cap.halve(15_000_000), Some(15_000_000), "the floor");
    assert_eq!(cap.halve(15_000_000), None);
}

#[tokio::test(start_paused = true)]
async fn a_lone_chunk_pays_for_itself() {
    let cap = ByteCap::new(Some(1_000_000), None);
    let t = Instant::now();
    cap.take(500_000).await;
    assert!(
        t.elapsed() >= Duration::from_millis(500),
        "{:?}",
        t.elapsed()
    );
}

/// Six bytes, a dropped connection, then the rest: all ten count.
#[tokio::test]
async fn bytes_from_earlier_tries_count() {
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    let l = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = l.local_addr().unwrap().port();
    tokio::spawn(async move {
        let answers = [
            "HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\n012345",
            "HTTP/1.1 206 Partial Content\r\nContent-Range: bytes 6-9/10\r\n\
             Content-Length: 4\r\nConnection: close\r\n\r\n6789",
        ];
        for a in answers {
            let (mut c, _) = l.accept().await.unwrap();
            let mut buf = [0u8; 4096];
            let _ = c.read(&mut buf).await.unwrap();
            c.write_all(a.as_bytes()).await.unwrap();
            c.shutdown().await.unwrap();
        }
    });
    let mut r = Rig::new().await;
    r.archive("a", b"0123456789");
    r.write_list();
    let m = manifest(&[("a", sha(b"0123456789"))]);
    let mut o = r.mirrored(m, mirror_policy("attempts = 2\nresume = true\n"), true);
    o.mirror.as_mut().unwrap().base_url = format!("http://localhost:{port}/hf/");
    let s = go(o).await.unwrap();
    assert_eq!(s.bytes_this_run, 10, "{:?}", s.failed);
    assert!(r.has("a"));
}

#[test]
fn a_configured_cap_under_the_floor_stands() {
    let dir = tempfile::tempdir().unwrap();
    let f = dir.path().join("rate-bytes-per-sec");
    std::fs::write(&f, "5").unwrap();
    assert_eq!(
        ByteCap::new(Some(500_000), Some(f)).current(),
        Some(500_000)
    );
}

#[tokio::test]
async fn a_byte_cap_of_zero_is_refused_not_taken_as_none() {
    let mut r = Rig::new().await;
    r.archive("a", b"body");
    r.write_list();
    let m = manifest(&[("a", sha(b"body"))]);
    let mut o = r.mirrored(m, mirror_policy(""), true);
    o.rate_bytes_per_sec = Some(0);
    let e = go(o).await.unwrap_err().to_string();
    assert!(e.contains("byte cap of zero"), "{e}");
    assert_eq!(r.s.hits_under("/hf/"), 0);
    let text = "hosts = [\"a.example\"]\nlabel = \"x\"\nrequests_per_minute = 1\n\
                [push_back]\ndefault_hold_secs = 1\nhtml = true\nmax_hold_secs = 1\n\
                statuses = []\n[serving_probe]\nevery_secs = 1\nfloor_bytes_per_sec = 0\n\
                slow_secs = 1.0\nurl = \"https://a.example/\"\n";
    assert!(Policy::parse("x", text).is_err());
}

#[test]
fn a_rate_file_only_lowers_the_cap() {
    let dir = tempfile::tempdir().unwrap();
    let f = dir.path().join("rate-bytes-per-sec");
    let cap = ByteCap::new(Some(85_000_000), Some(f.clone()));
    assert_eq!(cap.current(), Some(85_000_000));
    std::fs::write(&f, "20000000\n").unwrap();
    cap.refresh();
    assert_eq!(cap.current(), Some(20_000_000));
    std::fs::write(&f, "900000000").unwrap();
    cap.refresh();
    assert_eq!(cap.current(), Some(85_000_000));
    std::fs::write(&f, "5").unwrap();
    cap.refresh();
    assert_eq!(cap.current(), Some(1_000_000), "the floor");
    std::fs::write(&f, "nonsense").unwrap();
    cap.refresh();
    assert_eq!(cap.current(), Some(85_000_000));
    assert_eq!(ByteCap::new(None, Some(f)).current(), None);
}

#[test]
fn a_slow_median_lowers_and_a_fast_one_doesnt() {
    let mut p = Probes::default();
    for t in [0.1, 0.1, 5.0, 5.0] {
        assert!(!p.slow_after(t, 1.0));
    }
    assert!(!p.slow_after(0.2, 1.0), "the median is 0.2");
    assert!(p.slow_after(5.0, 1.0), "the last five's median is 5");
    for _ in 0..4 {
        assert!(!p.slow_after(5.0, 1.0), "it starts counting again");
    }
    assert!(p.slow_after(5.0, 1.0));
}

#[test]
fn a_manifest_is_found_wherever_its_rows_are() {
    let m = bulk::parse_manifest(&manifest(&[("a", "ABC".into())])).unwrap();
    assert_eq!(m["a.tar.bz2"], "abc");
    let flat = serde_json::json!([{"archive_name": "x", "sha256": "1"}]);
    assert_eq!(bulk::parse_manifest(&flat).unwrap().len(), 1);
    assert!(bulk::parse_manifest(&serde_json::json!({"rows": []})).is_none());
}

/// One job failing mustn't lose the job another worker was holding back.
#[tokio::test]
async fn a_failure_frees_the_limit_for_a_job_held_back() {
    let mut r = Rig::new().await;
    r.archive("a", b"body");
    r.archive("b", b"body");
    r.s.put("/hf/b.tar.bz2", b"body".to_vec());
    r.s.delay(Duration::from_millis(100));
    r.write_list();
    let m = manifest(&[("a", sha(b"body")), ("b", sha(b"body"))]);
    let mut o = r.mirrored(m, mirror_policy("concurrency = 2\n"), true);
    o.workers = 2;
    o.limit = Some(1);
    let s = go(o).await.unwrap();
    assert_eq!(s.fetched_this_run, 1);
    assert!(r.has("b"), "{:?}", s.failed);
}

#[tokio::test]
async fn two_runs_cant_share_a_state_directory() {
    let mut r = Rig::new().await;
    r.archive("a", b"body");
    r.write_list();
    let m = manifest(&[("a", sha(b"body"))]);
    let o = r.mirrored(m, mirror_policy(""), true);
    std::fs::create_dir_all(r.state()).unwrap();
    let held = std::fs::File::create(r.state().join(".state.lock")).unwrap();
    rustix::fs::flock(&held, rustix::fs::FlockOperation::NonBlockingLockExclusive).unwrap();
    let e = go(o).await.unwrap_err().to_string();
    assert!(e.contains(".state.lock"), "{e}");
    assert_eq!(r.s.hits_under("/hf/"), 0);
}

#[test]
fn a_reservation_follows_the_bytes_still_to_come() {
    let total = std::sync::atomic::AtomicU64::new(100);
    {
        let room = Reservation::new(&total);
        assert_eq!(room.set(50), 100, "what others hold");
        assert_eq!(total.load(Ordering::SeqCst), 150);
        room.set(10);
        assert_eq!(total.load(Ordering::SeqCst), 110);
        room.set(50);
        assert_eq!(total.load(Ordering::SeqCst), 150, "a restart takes it back");
    }
    assert_eq!(total.load(Ordering::SeqCst), 100);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn failure_records_stay_whole_and_counted() {
    let dir = tempfile::tempdir().unwrap();
    let store = Arc::new(FileJobs::new(
        Vec::new(),
        dir.path().join("s.json"),
        Some(dir.path().to_owned()),
    ));
    let mut set = tokio::task::JoinSet::new();
    for i in 0..64 {
        let store = Arc::clone(&store);
        set.spawn(async move {
            let job = Job {
                name: format!("n{i}"),
                size: 0,
                sha256: Some(String::new()),
                dest: PathBuf::new(),
                sources: Vec::new(),
            };
            store
                .checksum_failed(&job, &"x".repeat(4096))
                .await
                .unwrap()
        });
    }
    let mut counts = Vec::new();
    while let Some(n) = set.join_next().await {
        counts.push(n.unwrap());
    }
    counts.sort_unstable();
    assert_eq!(counts, (1..=64).collect::<Vec<u64>>());
    let text = std::fs::read_to_string(dir.path().join("checksum-failures.tsv")).unwrap();
    assert!(text.lines().all(|l| l.split('\t').count() == 3));
}

/// A low byte cap can mean a long wait, and a stop has to end it.
#[tokio::test]
async fn a_stop_ends_a_throttled_wait_and_keeps_the_part() {
    let mut r = Rig::new().await;
    let body = vec![7u8; 3_000_000];
    r.archive("a", &body);
    r.s.put("/hf/a.tar.bz2", body.clone());
    r.write_list();
    let m = manifest(&[("a", sha(&body))]);
    let mut o = r.mirrored(
        m,
        mirror_policy("max_bytes_per_sec = 10\nresume = true\n"),
        true,
    );
    o.workers = 1;
    let (tx, rx) = no_stop();
    let run = tokio::spawn(bulk::run(o, rx));
    // The part is created empty when the transfer starts. The first chunk is written to it
    // just before the byte cap makes the transfer wait for that chunk's cost, so bytes in the
    // part mean the stop will arrive during that wait. At 10 bytes a second even a 1 KiB chunk
    // costs 100 s, longer than the limit below, so a wait that ignored the stop could not
    // end in time by running out.
    let part_dir = r.state().join("part");
    let deadline = std::time::Instant::now() + Duration::from_secs(60);
    loop {
        let started = only_parts(&part_dir)
            .iter()
            .any(|n| std::fs::metadata(part_dir.join(n)).is_ok_and(|m| m.len() > 0));
        if started {
            break;
        }
        assert!(std::time::Instant::now() < deadline, "no part was started");
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
    tx.send_replace(true);
    let s = tokio::time::timeout(Duration::from_secs(30), run)
        .await
        .expect("a stop doesn't wait for the throttle")
        .unwrap()
        .unwrap();
    assert_eq!(s.state, "stopped");
    assert_eq!(only_parts(&r.state().join("part")).len(), 1);
}

#[tokio::test]
async fn the_limit_holds_with_workers_racing_for_it() {
    let mut r = Rig::new().await;
    let names = ["a", "b", "c", "d", "e", "f", "g", "h"];
    for n in names {
        r.archive(n, b"body");
        r.s.put(&format!("/hf/{n}.tar.bz2"), b"body".to_vec());
    }
    r.write_list();
    r.s.delay(Duration::from_millis(50));
    let m = manifest(&names.map(|n| (n, sha(b"body"))));
    let mut o = r.mirrored(m, mirror_policy("concurrency = 8\n"), true);
    o.workers = 8;
    o.limit = Some(1);
    let s = go(o).await.unwrap();
    assert_eq!(s.fetched_this_run, 1);
    assert_eq!(r.s.hits_under("/hf/"), 1);
}

/// Workers finish together, and the status file has to stay whole throughout.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn status_writes_from_many_workers_stay_whole() {
    let mut r = Rig::new().await;
    let names: Vec<String> = (0..60).map(|i| format!("n{i}")).collect();
    for n in &names {
        r.archive(n, b"body");
        r.s.put(&format!("/hf/{n}.tar.bz2"), b"body".to_vec());
    }
    r.write_list();
    let rows: Vec<(&str, String)> = names.iter().map(|n| (n.as_str(), sha(b"body"))).collect();
    let mut o = r.mirrored(manifest(&rows), mirror_policy("concurrency = 8\n"), true);
    o.workers = 8;
    let status = r.out().join("bulk-status.json");
    let run = tokio::spawn(go(o));
    while !run.is_finished() {
        if let Ok(b) = std::fs::read(&status) {
            assert!(serde_json::from_slice::<Status>(&b).is_ok(), "torn status");
        }
        tokio::task::yield_now().await;
    }
    assert_eq!(run.await.unwrap().unwrap().fetched_this_run, 60);
    assert!(!r.out().join("bulk-status.json.tmp").exists());
}

/// A partial's name comes from a hard link, so the run says so before it downloads.
#[tokio::test]
async fn parts_off_the_destinations_filesystem_are_refused_up_front() {
    if !Path::new("/dev/shm").is_dir() {
        return;
    }
    let shm = tempfile::tempdir_in("/dev/shm").unwrap();
    let r = Rig::new().await;
    std::fs::create_dir_all(r.out()).unwrap();
    let (_tx, rx) = no_stop();
    let engine = Engine::new(
        Policies::new(vec![loc_policy()]).unwrap(),
        Box::new(FileBudgets::new(None)),
        EngineOptions {
            who: "test".into(),
            rate_file: None,
        },
    )
    .unwrap();
    let e = run::run(
        Arc::new(engine),
        Arc::new(FileJobs::new(Vec::new(), r.out().join("s.json"), None)),
        run::RunOptions {
            part_dir: shm.path().to_owned(),
            out: r.out(),
            workers: 1,
            run_for: Duration::from_secs(60),
            min_free_bytes: 0,
            limit: None,
            max_checksum_failures: None,
        },
        Status::default(),
        rx,
    )
    .await
    .unwrap_err()
    .to_string();
    assert!(e.contains("one filesystem"), "{e}");
}

/// A 429 on the mirror holds its budget for an hour. Jobs already queued for
/// that host mustn't wait it out and then ask anyway: they go to LoC now.
async fn closed_while_waiting(extra: &str) {
    let mut r = Rig::new().await;
    r.archive("a", b"body a");
    r.archive("b", b"body b");
    r.s.put("/hf/a.tar.bz2", b"body a".to_vec());
    r.s.put("/hf/b.tar.bz2", b"body b".to_vec());
    // Either worker can get there first.
    r.s.script("/hf/a.tar.bz2", Scripted::RetryAfter(429, 3600));
    r.s.script("/hf/b.tar.bz2", Scripted::RetryAfter(429, 3600));
    r.write_list();
    let m = manifest(&[("a", sha(b"body a")), ("b", sha(b"body b"))]);
    let mut o = r.mirrored(m, mirror_policy(extra), false);
    o.workers = 2;
    // The hold is an hour; the limit only has to be far below that.
    let e = tokio::time::timeout(Duration::from_secs(120), go(o))
        .await
        .expect("a closed host's hold isn't waited out")
        .unwrap_err();
    assert!(e.to_string().contains("nothing more"), "{e}");
    assert_eq!(r.s.hits_under("/hf/"), 1, "one 429 was enough");
    assert!(r.has("a") && r.has("b"), "both came from LoC");
}

#[tokio::test]
async fn a_closed_host_gets_nothing_from_requests_waiting_for_their_turn() {
    closed_while_waiting("concurrency = 2\nrequests_per_minute = 300\n".trim_end()).await;
}

#[tokio::test]
async fn a_closed_host_gets_nothing_from_jobs_waiting_for_a_slot() {
    closed_while_waiting("concurrency = 1\n").await;
}

#[tokio::test]
async fn budgets_are_a_seam_any_implementation_can_fill() {
    /// A budget in memory, standing in for one that isn't a file.
    #[derive(Debug, Default)]
    struct Counted {
        sent: std::sync::atomic::AtomicU64,
    }
    #[async_trait::async_trait]
    impl Budget for Counted {
        async fn reserve(&self, _not_before_ms: u64) -> std::io::Result<(u64, u64)> {
            self.sent.fetch_add(1, Ordering::SeqCst);
            Ok((0, 0))
        }
        async fn still_good(&self, _generation: u64) -> bool {
            true
        }
        async fn hold(&self, _d: Duration) {}
        async fn slow_down(&self, _why: &str) {}
        async fn state(&self) -> std::io::Result<crate::loc::global::State> {
            Ok(crate::loc::global::State::default())
        }
        async fn reset(&self) -> std::io::Result<()> {
            Ok(())
        }
        fn retry_gap(&self) -> Duration {
            Duration::from_millis(1)
        }
    }
    struct One(Arc<Counted>);
    impl Budgets for One {
        fn budget(&self, _policy: &Policy) -> anyhow::Result<Arc<dyn Budget>> {
            Ok(Arc::clone(&self.0) as Arc<dyn Budget>)
        }
    }
    let r = Rig::new().await;
    r.s.put("/f", b"body".to_vec());
    std::fs::create_dir_all(r.out()).unwrap();
    let counted = Arc::new(Counted::default());
    let engine = Engine::new(
        Policies::new(vec![loc_policy()]).unwrap(),
        Box::new(One(Arc::clone(&counted))),
        EngineOptions {
            who: "test".into(),
            rate_file: None,
        },
    )
    .unwrap();
    let job = Job {
        name: "f".into(),
        size: 4,
        sha256: Some(sha(b"body")),
        dest: r.out().join("f"),
        sources: Vec::new(),
    };
    let (_tx, rx) = no_stop();
    let far = Instant::now() + Duration::from_secs(60);
    let total = std::sync::atomic::AtomicU64::new(0);
    let got = engine
        .fetch(
            &job,
            &format!("{}/f", r.root),
            &r.out().join("f.part"),
            &rx,
            far,
            &Reservation::new(&total),
        )
        .await
        .unwrap();
    assert!(got.placed);
    assert_eq!(counted.sent.load(Ordering::SeqCst), 1);
}

// ---- path rules and files with no listed checksum ----

/// An engine with one policy on the stand-in's host, its budget in `dir`.
fn engine_with(p: Policy, dir: &Path) -> Engine {
    Engine::new(
        Policies::new(vec![p]).unwrap(),
        Box::new(FileBudgets::new(Some(dir.to_owned()))),
        EngineOptions {
            who: "test".into(),
            rate_file: None,
        },
    )
    .unwrap()
}

async fn fetch_one(r: &Rig, engine: &Engine, job: &Job, path: &str) -> Result<Got, Fail> {
    std::fs::create_dir_all(r.out()).unwrap();
    let (_tx, rx) = no_stop();
    let total = std::sync::atomic::AtomicU64::new(0);
    let room = Reservation::new(&total);
    let got = engine
        .fetch(
            job,
            &format!("{}{path}", r.root),
            &r.out().join(format!("{}.part", job.name)),
            &rx,
            Instant::now() + Duration::from_secs(60),
            &room,
        )
        .await;
    drop(room);
    got
}

fn unlisted(r: &Rig, name: &str, ceiling: u64) -> Job {
    Job {
        name: name.into(),
        size: ceiling,
        sha256: None,
        dest: r.out().join(name),
        sources: Vec::new(),
    }
}

fn paths_policy() -> Policy {
    test_policy(
        "paths",
        "127.0.0.1",
        "slow_requests_per_minute = 6000\ndisallow_paths = [\"/ok/*.xml$\"]\n\
         allow_paths = [\"/ok/\"]\n",
    )
}

#[tokio::test]
async fn a_path_the_policy_wont_ask_for_is_refused_before_any_request() {
    let r = Rig::new().await;
    r.s.put("/ok/a.xml", b"<x/>".to_vec());
    r.s.put("/other/a", b"body".to_vec());
    let engine = engine_with(paths_policy(), r.dir.path());
    for path in ["/ok/a.xml", "/other/a"] {
        let e = fetch_one(&r, &engine, &unlisted(&r, "a", 100), path).await;
        assert!(matches!(e, Err(Fail::Refused(_))), "{path}: {e:?}");
    }
    assert_eq!(r.s.hits_under("/"), 0);
}

/// GHN sends a page it won't serve to a challenge: being sent off the allowed paths is
/// the host objecting, so it slows the budget, and the challenge is never asked for.
#[tokio::test]
async fn a_redirect_off_the_allowed_paths_is_push_back() {
    let r = Rig::new().await;
    r.s.redirect("/ok/a", "/challenge?ray=1");
    let engine = engine_with(paths_policy(), r.dir.path());
    let e = fetch_one(&r, &engine, &unlisted(&r, "a", 100), "/ok/a").await;
    let Err(Fail::Blocked(m)) = e else {
        panic!("{e:?}");
    };
    assert!(m.contains("not a path") && !m.contains("ray"), "{m}");
    assert_eq!(r.s.hits_under("/challenge"), 0);
    let e = engine
        .check_not_slowed(&format!("{}/ok/b", r.root))
        .await
        .unwrap_err();
    assert!(e.to_string().contains("a redirect it won't follow"), "{e}");
}

/// Path rules hold on a redirect whatever its query: a query ending like an allowed path
/// doesn't get a disallowed one asked for, and an allowed path with a query isn't asked.
#[tokio::test]
async fn a_redirect_cant_use_a_query_to_pass_the_path_rules() {
    for (to, said) in [
        ("/ok/a.xml?f=x.json", "disallows"),
        ("/ok/b?x", "allows no query"),
    ] {
        let r = Rig::new().await;
        r.s.put("/ok/a.xml", b"<x/>".to_vec());
        r.s.put("/ok/b", b"body".to_vec());
        r.s.redirect("/ok/a", to);
        let engine = engine_with(paths_policy(), r.dir.path());
        let e = fetch_one(&r, &engine, &unlisted(&r, "a", 100), "/ok/a").await;
        let Err(Fail::Blocked(m)) = e else {
            panic!("{to}: {e:?}");
        };
        assert!(m.contains(said), "{to}: {m}");
        assert_eq!(
            r.s.hits_under("/ok/a.xml") + r.s.hits_under("/ok/b"),
            0,
            "{to}"
        );
        assert!(!r.out().join("a").exists());
    }
}

/// A file no list describes: its size is only a ceiling, its SHA-256 is what came, and a
/// copy already there is replaced, never trusted.
#[tokio::test]
async fn an_unlisted_file_reports_its_checksum_and_keeps_under_its_ceiling() {
    let r = Rig::new().await;
    r.s.put("/ok/a", b"body".to_vec());
    r.s.put("/ok/big", b"too long".to_vec());
    let engine = engine_with(paths_policy(), r.dir.path());
    let job = unlisted(&r, "a", 100);
    std::fs::create_dir_all(r.out()).unwrap();
    std::fs::write(&job.dest, b"old copy").unwrap();
    let got = fetch_one(&r, &engine, &job, "/ok/a").await.unwrap();
    assert!(got.placed);
    assert_eq!((got.size, got.sha256.as_str()), (4, sha(b"body").as_str()));
    assert_eq!(std::fs::read(&job.dest).unwrap(), b"body");

    let job = unlisted(&r, "big", 4);
    let e = fetch_one(&r, &engine, &job, "/ok/big").await;
    assert!(matches!(e, Err(Fail::Refused(_))), "{e:?}");
    assert!(!job.dest.exists());
    assert!(only_parts(&r.out()).is_empty());
}

// ---- the daily byte budget (#1413) ----

fn budget_policy_text(extra: &str) -> String {
    format!(
        "hosts = [\"a.example\"]\nlabel = \"x\"\nrequests_per_minute = 2\n{extra}\n\
         [push_back]\ndefault_hold_secs = 1\nhtml = true\nmax_hold_secs = 1\nstatuses = []\n"
    )
}

#[test]
fn a_daily_byte_budget_is_parsed_and_checked() {
    let parse = |extra: &str| Policy::parse("x", &budget_policy_text(extra));
    assert_eq!(parse("").unwrap().daily_byte_budget, None);
    assert_eq!(
        parse("daily_byte_budget = 5000000000")
            .unwrap()
            .daily_byte_budget,
        Some(5_000_000_000)
    );
    // Zero would allow nothing, which is a policy mistake, not a budget.
    let e = format!("{:#}", parse("daily_byte_budget = 0").unwrap_err());
    assert!(e.contains("daily byte budget of zero"), "{e}");
    assert!(parse("daily_byte_budget = -1").is_err());
    assert!(parse("daily_byte_budget = \"a lot\"").is_err());
}

/// The numbers are a pending decision: no built-in policy sets a budget yet.
#[test]
fn no_built_in_policy_sets_a_daily_byte_budget() {
    for p in Policies::builtin().iter() {
        assert_eq!(p.daily_byte_budget, None, "{}", p.name);
    }
}

#[test]
fn a_ledger_counts_by_utc_day_and_a_file_ledger_survives_a_restart() {
    let mem = MemoryLedger::default();
    assert_eq!(mem.used("2026-11-12").unwrap(), 0);
    assert_eq!(mem.add("2026-11-12", 5).unwrap(), 5);
    assert_eq!(mem.add("2026-11-12", 7).unwrap(), 12);
    assert_eq!(mem.used("2026-11-13").unwrap(), 0);
    assert_eq!(mem.add("2026-11-13", 1).unwrap(), 1);
    // A late count for the earlier day is dropped, not allowed to undo the new day's total.
    assert_eq!(mem.add("2026-11-12", 50).unwrap(), 1);
    assert_eq!(mem.used("2026-11-13").unwrap(), 1);

    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("x.bytes");
    assert_eq!(
        FileLedger::new(path.clone()).add("2026-11-12", 5).unwrap(),
        5
    );
    let again = FileLedger::new(path.clone());
    assert_eq!(again.used("2026-11-12").unwrap(), 5);
    assert_eq!(again.add("2026-11-12", 5).unwrap(), 10);
    // The next day starts from zero, and the old day is gone.
    assert_eq!(again.used("2026-11-13").unwrap(), 0);
    assert_eq!(again.add("2026-11-13", 3).unwrap(), 3);
    assert_eq!(again.used("2026-11-12").unwrap(), 0);
    assert_eq!(again.add("2026-11-12", 50).unwrap(), 3);
    assert_eq!(again.used("2026-11-13").unwrap(), 3);
    // A file that can't be read is an error, never a fresh day.
    std::fs::write(&path, "not json").unwrap();
    assert!(again.used("2026-11-13").is_err());
    // Nor is an empty one, which a crash could leave: damaged, not fresh.
    std::fs::write(&path, "").unwrap();
    assert!(again.used("2026-11-13").is_err());
    assert!(again.add("2026-11-13", 1).is_err());
    // A reading never changes the file.
    std::fs::remove_file(&path).unwrap();
    assert_eq!(again.used("2026-11-13").unwrap(), 0);
    assert!(!path.exists());
}

type Moving = Arc<std::sync::Mutex<chrono::DateTime<chrono::Utc>>>;

fn day(s: &str) -> chrono::DateTime<chrono::Utc> {
    s.parse().unwrap()
}

fn moving(start: &str) -> (Moving, Clock) {
    let now: Moving = Arc::new(std::sync::Mutex::new(day(start)));
    let c = Arc::clone(&now);
    (now, Arc::new(move || *c.lock().unwrap()))
}

fn budget_jobs(r: &Rig, names: &[&str]) -> Vec<Job> {
    names
        .iter()
        .map(|n| Job {
            name: format!("{n}.tar.bz2"),
            size: 100,
            sha256: None,
            dest: r.out().join(format!("{n}.tar.bz2")),
            sources: vec![format!("{}/loc/{n}.tar.bz2", r.root)],
        })
        .collect()
}

async fn run_jobs(r: &Rig, engine: Engine, jobs: Vec<Job>) -> anyhow::Result<Status> {
    std::fs::create_dir_all(r.out()).unwrap();
    let (_tx, rx) = no_stop();
    run::run(
        Arc::new(engine),
        Arc::new(FileJobs::new(jobs, r.out().join("s.json"), None)),
        run::RunOptions {
            part_dir: r.out(),
            out: r.out(),
            workers: 1,
            run_for: Duration::from_secs(60),
            min_free_bytes: 0,
            limit: None,
            max_checksum_failures: None,
        },
        Status::default(),
        rx,
    )
    .await
}

fn budget_rig_files(r: &mut Rig) {
    for n in ["a", "b", "c"] {
        r.s.put(&format!("/loc/{n}.tar.bz2"), b"six..!".to_vec());
    }
}

/// Two 6-byte files pass 10 bytes. The third isn't asked for, in this run or a later
/// one that day, and goes when the UTC day turns.
#[tokio::test]
async fn a_spent_daily_budget_stops_the_host_until_the_next_utc_day() {
    let mut r = Rig::new().await;
    budget_rig_files(&mut r);
    let dir = r.dir.path().join("budgets");
    let p = test_policy("budgeted", "127.0.0.1", "daily_byte_budget = 10\n");
    let (now, clock) = moving("2026-11-12T23:58:00Z");
    let engine = engine_with(p.clone(), &dir).with_clock(Arc::clone(&clock));
    let s = run_jobs(&r, engine, budget_jobs(&r, &["a", "b", "c"]))
        .await
        .expect("a spent budget is no error");
    assert_eq!(s.fetched_this_run, 2);
    assert_eq!(s.state, "byte_budget");
    assert!(
        s.failed
            .iter()
            .any(|m| m.contains("daily byte budget spent (12 of 10 bytes on 2026-11-12 UTC)")),
        "{:?}",
        s.failed
    );
    assert_eq!(r.s.hits("/loc/c.tar.bz2"), 0);

    // Another run, another process, the same day: nothing is asked for.
    let engine = engine_with(p.clone(), &dir).with_clock(Arc::clone(&clock));
    let s = run_jobs(&r, engine, budget_jobs(&r, &["c"])).await.unwrap();
    assert_eq!((s.fetched_this_run, s.state.as_str()), (0, "byte_budget"));
    assert_eq!(r.s.hits("/loc/c.tar.bz2"), 0);

    // Past midnight UTC it starts from zero.
    *now.lock().unwrap() = day("2026-11-13T00:01:00Z");
    let engine = engine_with(p, &dir).with_clock(clock);
    let s = run_jobs(&r, engine, budget_jobs(&r, &["c"])).await.unwrap();
    assert_eq!(s.fetched_this_run, 1);
    assert_ne!(s.state, "byte_budget");
    assert!(r.out().join("c.tar.bz2").exists());
}

/// The budget also holds a single request: spent, the engine goes nowhere near the host.
#[tokio::test]
async fn a_spent_daily_budget_refuses_a_fetch_before_any_request() {
    let mut r = Rig::new().await;
    budget_rig_files(&mut r);
    let dir = r.dir.path().join("budgets");
    let p = test_policy("budgeted", "127.0.0.1", "daily_byte_budget = 6\n");
    let (now, clock) = moving("2026-11-12T12:00:00Z");
    let engine = engine_with(p, &dir).with_clock(clock);
    let job = unlisted(&r, "a", 100);
    assert!(fetch_one(&r, &engine, &job, "/loc/a.tar.bz2").await.is_ok());
    let job = unlisted(&r, "b", 100);
    let e = fetch_one(&r, &engine, &job, "/loc/b.tar.bz2").await;
    assert!(matches!(e, Err(Fail::Closed)), "{e:?}");
    assert_eq!(r.s.hits("/loc/b.tar.bz2"), 0);
    *now.lock().unwrap() = day("2026-11-13T00:00:00Z");
    assert!(fetch_one(&r, &engine, &job, "/loc/b.tar.bz2").await.is_ok());
}

/// A host with no budget set behaves as before: no limit, and no ledger kept.
#[tokio::test]
async fn a_host_with_no_daily_budget_is_not_limited() {
    let mut r = Rig::new().await;
    budget_rig_files(&mut r);
    let dir = r.dir.path().join("budgets");
    let p = test_policy("open", "127.0.0.1", "");
    let engine = engine_with(p, &dir);
    let s = run_jobs(&r, engine, budget_jobs(&r, &["a", "b", "c"]))
        .await
        .unwrap();
    assert_eq!(s.fetched_this_run, 3);
    assert_ne!(s.state, "byte_budget");
    assert!(!dir.join("open.bytes.json").exists());
}

/// A ledger that can't be read stops the host: a budget that forgot its count is no budget.
#[tokio::test]
async fn an_unreadable_ledger_stops_the_host() {
    let mut r = Rig::new().await;
    budget_rig_files(&mut r);
    let dir = r.dir.path().join("budgets");
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(dir.join("budgeted.bytes.json"), "garbage").unwrap();
    let p = test_policy("budgeted", "127.0.0.1", "daily_byte_budget = 1000\n");
    let engine = engine_with(p, &dir);
    let s = run_jobs(&r, engine, budget_jobs(&r, &["a"])).await.unwrap();
    assert_eq!((s.fetched_this_run, s.state.as_str()), (0, "byte_budget"));
    assert!(
        s.failed.iter().any(|m| m.contains("unreadable")),
        "{:?}",
        s.failed
    );
    assert_eq!(r.s.hits("/loc/a.tar.bz2"), 0);
}

/// A ledger that fails while `broken` is set.
#[derive(Debug, Default)]
struct Flaky {
    broken: std::sync::atomic::AtomicBool,
    inner: MemoryLedger,
}

impl ByteLedger for Flaky {
    fn used(&self, day: &str) -> std::io::Result<u64> {
        self.inner.used(day)
    }

    fn add(&self, day: &str, n: u64) -> std::io::Result<u64> {
        if self.broken.load(Ordering::SeqCst) {
            return Err(std::io::Error::other("disk full"));
        }
        self.inner.add(day, n)
    }
}

/// Bytes that couldn't be recorded aren't forgotten: the host counts as spent until they are.
#[test]
fn bytes_a_ledger_failed_to_record_are_kept_and_stop_the_host() {
    let ledger = Arc::new(Flaky::default());
    let (_now, clock) = moving("2026-11-12T12:00:00Z");
    let d = DailyBytes::new("x", 100, ledger.clone(), clock);
    assert_eq!(d.spent(), None);
    ledger.broken.store(true, Ordering::SeqCst);
    d.note(10);
    let why = d.spent().expect("stopped while unrecorded");
    assert!(why.contains("can't be updated"), "{why}");
    // Still stopped on the next look, with nothing lost.
    assert!(d.spent().is_some());
    ledger.broken.store(false, Ordering::SeqCst);
    assert_eq!(d.spent(), None);
    assert_eq!(ledger.used("2026-11-12").unwrap(), 10);
    d.note(95);
    assert!(d.spent().unwrap().contains("105 of 100 bytes"));
}

/// Bodies read through the engine count against the budget.
#[tokio::test]
async fn read_capped_counts_every_byte_it_receives() {
    let r = Rig::new().await;
    r.s.put("/list.json", vec![b'x'; 40]);
    let dir = r.dir.path().join("budgets");
    let p = test_policy("budgeted", "127.0.0.1", "daily_byte_budget = 1000\n");
    let (_now, clock) = moving("2026-11-12T12:00:00Z");
    let engine = engine_with(p, &dir).with_clock(clock);
    let (_tx, rx) = no_stop();
    let url = format!("{}/list.json", r.root);
    let far = Instant::now() + Duration::from_secs(60);
    let resp = engine.open(&url, None, &rx, far).await.unwrap();
    assert_eq!(
        engine
            .read_capped(&url, resp, 100, &rx)
            .await
            .unwrap()
            .len(),
        40
    );
    let ledger = FileLedger::new(dir.join("budgeted.bytes.json"));
    assert_eq!(ledger.used("2026-11-12").unwrap(), 40);
    // A length over the ceiling is refused before any body arrives, so nothing more counts.
    let resp = engine.open(&url, None, &rx, far).await.unwrap();
    assert!(engine.read_capped(&url, resp, 10, &rx).await.is_err());
    assert_eq!(ledger.used("2026-11-12").unwrap(), 40);
}
