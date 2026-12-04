//! `cloud validatord`: the cloud server's validation webhook for the gold apps. Dev only; nothing
//! in the running bridge or the stock validators calls it. See docs/boinc/server/bridge-steps.md,
//! "Validate gold results for the cloud server".
//!
//! The cloud server POSTs `/v1/validate/<app>` with a JSON body (see cloud-boinc
//! `cloud/docs/architecture.md`, "Webhook call") and `Authorization: Bearer <WEBHOOK_TOKEN>`
//! (and, with `WEBHOOK_SIGNING_SECRET` set there, `X-CB-Timestamp` and `X-CB-Signature`, checked
//! when `Config::signing_secret` is set), and reads back a verdict per result. For `usnm_gold` and `usnm_gold_native` this runs what the
//! stock `script_validator --init_script usnm_gold_check` runs: `gold::validate::check`, the
//! function behind `usnm-boinc gold check --file <result> --expected-dir <gold dir>`. Exit 0 of
//! that command is `valid`; any other exit is the validate error (`invalid`). The apps have no
//! compare script, so every valid result matches every other: one constant fingerprint.
//!
//! `usnm_ndlocr` and `usnm_quality` have an init and a compare script and answer in the server's
//! pairwise `matches` form instead; see `pairwise`.
mod pairwise;
use super::hmac::hmac_sha256_hex;
use super::pull::{self, OutFile};
use crate::gold::{job::MAX_RESULT, validate};
use anyhow::{bail, ensure, Context};
use axum::{
    body::Bytes,
    extract::{DefaultBodyLimit, Path as AxPath, State},
    http::{header, HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::{get, post},
    Router,
};
use pairwise::PAIRWISE_APPS;
use serde::Deserialize;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::HashMap,
    path::{Path, PathBuf},
    sync::{Arc, Mutex},
    time::Duration,
};
use usnm_store::ObjectStore;

/// The apps this service validates, all with the gold check.
pub const GOLD_APPS: [&str; 2] = ["usnm_gold", "usnm_gold_native"];
/// Every valid gold result matches every other (the stock apps have no compare script).
const FINGERPRINT: &str = "gold-ok";
const MAX_RESULTS: usize = 64;
const MAX_FILES: usize = 16;

pub struct Config {
    /// The webhook bearer token the cloud server sends (its `WEBHOOK_TOKEN`).
    pub secret: String,
    /// The webhook signing secret (the server's `WEBHOOK_SIGNING_SECRET`). When set, a call needs
    /// a valid `X-CB-Signature` over `X-CB-Timestamp`, `.` and the raw body, and a timestamp
    /// within `SIGNATURE_WINDOW_SECS` of this host's clock. When `None`, nothing is checked.
    pub signing_secret: Option<String>,
    /// Where the durable state goes: the call cache (`calls/`) and quality's side effects
    /// (`quality/seen/`, `quality/pairs/`). A local directory or R2 (`usnm_store::open`); every
    /// write is a whole object, so several instances may share one store.
    pub state: Arc<dyn ObjectStore>,
    /// Local scratch space for the fetched outputs of a call, removed when the call ends.
    pub work_dir: PathBuf,
    pub gold_dir: PathBuf,
    pub fetch: pull::Config,
    pub max_body: usize,
    /// How long one call may take; the server's own limit is `<webhook_timeout_secs>`.
    pub call_timeout: Duration,
    /// How long a gold result for a unit the gold directory does not know stays a `retry`,
    /// counted from the first call that found it unknown. After that it is `invalid`, so a
    /// bundle that never arrives does not keep the server retrying for ever. Zero never retries.
    pub unknown_unit_retry: Duration,
}

struct Shared {
    cfg: Config,
    /// One lock per call id, so concurrent duplicates run once.
    locks: Mutex<HashMap<String, Arc<tokio::sync::Mutex<()>>>>,
}

pub fn router(cfg: Config) -> anyhow::Result<Router> {
    std::fs::create_dir_all(&cfg.work_dir)?;
    let max = cfg.max_body;
    let shared = Arc::new(Shared {
        cfg,
        locks: Mutex::new(HashMap::new()),
    });
    Ok(Router::new()
        .route("/healthz", get(|| async { "ok\n" }))
        .route("/v1/validate/{app}", post(validate_route))
        .layer(DefaultBodyLimit::max(max))
        .with_state(shared))
}

/// Compares in time that does not depend on where the strings differ.
fn token_matches(given: &str, want: &str) -> bool {
    let (a, b) = (
        Sha256::digest(given.as_bytes()),
        Sha256::digest(want.as_bytes()),
    );
    a.iter()
        .zip(b.iter())
        .fold(0u8, |acc, (x, y)| acc | (x ^ y))
        == 0
}

/// Either way, in seconds, a call's timestamp may differ from this host's clock (the spec's
/// recommended freshness window).
const SIGNATURE_WINDOW_SECS: i64 = 300;
const SIGNATURE_PREFIX: &str = "v1=";

/// Checks the signature headers of a call against its raw body. `Err` is the reason to send
/// back; it never says which part of the MAC differed.
fn verify_signature(
    secret: &str,
    headers: &HeaderMap,
    body: &[u8],
    now: i64,
) -> Result<(), &'static str> {
    let text = |name: &str| headers.get(name).and_then(|v| v.to_str().ok());
    let ts_text = text("x-cb-timestamp").ok_or("missing X-CB-Timestamp")?;
    let sig = text("x-cb-signature").ok_or("missing X-CB-Signature")?;
    let ts: i64 = ts_text.parse().map_err(|_| "bad X-CB-Timestamp")?;
    let given = sig
        .strip_prefix(SIGNATURE_PREFIX)
        .ok_or("bad X-CB-Signature")?;
    let want = hmac_sha256_hex(secret.as_bytes(), &[ts_text.as_bytes(), b".", body]);
    // Both are hex of 32 bytes when valid, so the length is not secret.
    let same = given.len() == want.len()
        && given
            .bytes()
            .zip(want.bytes())
            .fold(0u8, |acc, (x, y)| acc | (x ^ y))
            == 0;
    if !same {
        return Err("bad signature");
    }
    if ts.abs_diff(now) > SIGNATURE_WINDOW_SECS as u64 {
        return Err("stale timestamp");
    }
    Ok(())
}

fn bearer(headers: &HeaderMap) -> Option<&str> {
    headers
        .get(header::AUTHORIZATION)?
        .to_str()
        .ok()?
        .strip_prefix("Bearer ")
}

fn reply(status: StatusCode, message: &str) -> Response {
    (status, json!({ "error": message }).to_string()).into_response()
}

async fn validate_route(
    State(s): State<Arc<Shared>>,
    AxPath(app): AxPath<String>,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    // Authentication first; the body was already bounded by the body limit.
    if !bearer(&headers).is_some_and(|t| token_matches(t, &s.cfg.secret)) {
        return reply(StatusCode::UNAUTHORIZED, "missing or wrong bearer token");
    }
    if let Some(key) = &s.cfg.signing_secret {
        let now = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map_or(0, |d| d.as_secs() as i64);
        if let Err(why) = verify_signature(key, &headers, &body, now) {
            return reply(StatusCode::UNAUTHORIZED, why);
        }
    }
    if !GOLD_APPS.contains(&app.as_str()) && !PAIRWISE_APPS.contains(&app.as_str()) {
        return reply(StatusCode::NOT_FOUND, "no validator for this app");
    }
    let req: Request = match serde_json::from_slice(&body) {
        Ok(r) => r,
        Err(e) => return reply(StatusCode::BAD_REQUEST, &format!("bad request: {e}")),
    };
    if let Err(e) = req.check(&app) {
        return reply(StatusCode::BAD_REQUEST, &format!("{e:#}"));
    }
    let digest: String = Sha256::digest(&body)
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect();
    let lock = {
        let mut m = s.locks.lock().unwrap();
        m.entry(req.call_id.clone()).or_default().clone()
    };
    // One budget for waiting behind a duplicate and for the work, so a call is cut off within
    // `call_timeout` of arriving, not after each part in turn.
    let out = tokio::time::timeout(s.cfg.call_timeout, async {
        let _guard = lock.lock().await;
        once(&s.cfg, &req, &digest).await
    })
    .await;
    {
        let mut m = s.locks.lock().unwrap();
        if Arc::strong_count(&lock) <= 2 {
            m.remove(&req.call_id);
        }
    }
    match out {
        Err(_) => reply(StatusCode::SERVICE_UNAVAILABLE, "the call took too long"),
        Ok(Err(e)) => match e.downcast_ref::<Conflict>() {
            Some(_) => reply(StatusCode::CONFLICT, &format!("{e:#}")),
            None => reply(StatusCode::INTERNAL_SERVER_ERROR, &format!("{e:#}")),
        },
        Ok(Ok(v)) => ([(header::CONTENT_TYPE, "application/json")], v.to_string()).into_response(),
    }
}

#[derive(Debug)]
struct Conflict;
impl std::fmt::Display for Conflict {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("this call_id was already answered for a different request")
    }
}
impl std::error::Error for Conflict {}

#[derive(Deserialize)]
struct Request {
    call_id: String,
    /// `check_set` or `check_pair`; only the pairwise apps read it.
    #[serde(default)]
    mode: String,
    #[serde(default)]
    canonical_result_id: Option<i64>,
    workunit: Wu,
    results: Vec<Res>,
}

#[derive(Deserialize)]
struct Wu {
    app: String,
    /// The workunit's name; `usnm_ocr` results are tied to the job it names.
    #[serde(default)]
    name: String,
    #[serde(default)]
    min_quorum: i64,
}

#[derive(Deserialize)]
struct Res {
    id: i64,
    #[serde(default)]
    files: Vec<File>,
}

#[derive(Deserialize)]
struct File {
    name: String,
    #[serde(default)]
    md5: String,
    #[serde(default)]
    nbytes: u64,
}

impl Request {
    fn check(&self, app: &str) -> anyhow::Result<()> {
        ensure!(
            !self.call_id.is_empty()
                && self.call_id.len() <= 128
                && self
                    .call_id
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-'),
            "call_id must be 1 to 128 of [A-Za-z0-9_-]"
        );
        ensure!(
            self.workunit.app == app,
            "the body's app {:?} is not the path's {app:?}",
            self.workunit.app
        );
        ensure!(
            !self.results.is_empty() && self.results.len() <= MAX_RESULTS,
            "1 to {MAX_RESULTS} results"
        );
        let mut ids = std::collections::BTreeSet::new();
        for r in &self.results {
            ensure!(ids.insert(r.id), "result {} appears twice", r.id);
            ensure!(
                r.files.len() <= MAX_FILES,
                "at most {MAX_FILES} files a result"
            );
        }
        if PAIRWISE_APPS.contains(&app) {
            pairwise::check_request(self)?;
        }
        Ok(())
    }
}

/// The reply for a call id. The request's digest is saved under the id, create-only, before any
/// work, so the id belongs to that request whether or not a verdict was ever stored: the same
/// request may run again, a different one is a `Conflict`. A verdict is stored only when every
/// result has a final one (no `retry`), and a repeat of that request gets it with no new work.
/// A store error (anything but "not there") is returned and the entry is left as it is.
async fn once(cfg: &Config, req: &Request, digest: &str) -> anyhow::Result<Value> {
    let id: String = Sha256::digest(req.call_id.as_bytes())
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect();
    let claim = format!("calls/{id}.request");
    if !cfg
        .state
        .put_new(&claim, digest.as_bytes().to_vec(), "text/plain")
        .await
        .with_context(|| format!("claiming {claim}"))?
    {
        let saved = cfg
            .state
            .get(&claim)
            .await
            .with_context(|| format!("reading {claim}"))?;
        match saved {
            Some(saved) if saved == digest.as_bytes() => {}
            Some(_) => return Err(Conflict.into()),
            None => bail!("{claim} was there and is gone"),
        }
    }
    let path = format!("calls/{id}.json");
    let stored = cfg
        .state
        .get(&path)
        .await
        .with_context(|| format!("reading {path}"))?;
    if let Some(bytes) = stored {
        let stored: Value = serde_json::from_slice(&bytes).context("stored verdict")?;
        if stored["request_sha256"] == digest {
            return Ok(stored["reply"].clone());
        }
        return Err(Conflict.into());
    }
    let (reply, final_) = evaluate(cfg, req).await?;
    if final_ {
        let body = serde_json::to_vec(&json!({ "request_sha256": digest, "reply": reply }))?;
        // Create-only. When another instance stored first, its reply is the one every later
        // call gets, so this call answers with it too (the two can differ: each instance's
        // gold mirror refreshes on its own).
        let created = cfg
            .state
            .put_new(&path, body, "application/json")
            .await
            .with_context(|| format!("storing {path}"))?;
        if !created {
            let bytes = cfg
                .state
                .get(&path)
                .await
                .with_context(|| format!("reading {path}"))?
                .with_context(|| format!("{path} was there and is gone"))?;
            let stored: Value = serde_json::from_slice(&bytes).context("stored verdict")?;
            if stored["request_sha256"] != digest {
                return Err(Conflict.into());
            }
            return Ok(stored["reply"].clone());
        }
    }
    Ok(reply)
}

/// A verdict per result. The bool says whether every result has a final verdict.
async fn evaluate(cfg: &Config, req: &Request) -> anyhow::Result<(Value, bool)> {
    if PAIRWISE_APPS.contains(&req.workunit.app.as_str()) {
        return pairwise::evaluate(cfg, req).await;
    }
    let work = tempfile::tempdir_in(&cfg.work_dir)?;
    let mut out = Vec::new();
    let mut all_final = true;
    for r in &req.results {
        let verdict = result_verdict(cfg, r, work.path()).await;
        if verdict.get("retry").is_some() {
            all_final = false;
        }
        out.push(verdict);
    }
    Ok((json!({ "results": out }), all_final))
}

async fn result_verdict(cfg: &Config, r: &Res, work: &Path) -> Value {
    let ok = json!({ "id": r.id, "fingerprint": FINGERPRINT });
    let invalid = json!({ "id": r.id, "invalid": true });
    let retry = json!({ "id": r.id, "retry": true });
    // `usnm_gold_check` takes exactly one file and exits 2 otherwise; script_validator reads
    // any non-zero exit but 3 as the validate error.
    let [file] = &r.files[..] else {
        return invalid;
    };
    // `check` reads at most MAX_RESULT bytes and fails on a larger file, an invalid result.
    if file.nbytes > MAX_RESULT as u64 {
        return invalid;
    }
    let dir = work.join(r.id.to_string());
    if std::fs::create_dir_all(&dir).is_err() {
        return retry;
    }
    // The file keeps its name: `check` takes the unit from `usnm_gold_<job id>_<replica>_<file>`.
    if file.name.is_empty() || file.name.contains(['/', '\\']) || file.name.contains("..") {
        return invalid;
    }
    let path = dir.join(&file.name);
    let listed = OutFile::listed(&file.name, file.nbytes, &file.md5);
    if pull::download(&cfg.fetch, &listed, &path).await.is_err() {
        // The stock validator never fetches; a fetch that fails says nothing about the result.
        return retry;
    }
    let gold = cfg.gold_dir.clone();
    // A unit this copy of the gold directory does not know yet was submitted after its last
    // sync (the container mirrors it from R2): a retry, which is not stored, rather than a
    // final invalid. The server only makes units `gold submit` recorded.
    let verdict = tokio::task::spawn_blocking(move || {
        validate::knows_unit(&path, &gold).then(|| validate::check(&path, &gold))
    })
    .await;
    match verdict {
        Ok(Some(Ok(()))) => ok,
        Ok(Some(Err(_))) => invalid,
        // The retry has an end: the bundle a report names is the host's word, and one that
        // never arrives would otherwise be retried for ever.
        Ok(None) => match unknown_since(cfg, &file.name, now_secs()).await {
            Some(first) if now_secs().saturating_sub(first) >= cfg.unknown_unit_retry.as_secs() => {
                invalid
            }
            _ => retry,
        },
        Err(_) => retry,
    }
}

fn now_secs() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0, |d| d.as_secs())
}

/// Where the time a gold result was first found to be for an unknown unit is kept. The name is
/// the server's, one per result, so the wait is counted per result.
fn unknown_marker(file: &str) -> String {
    let id: String = Sha256::digest(file.as_bytes())
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect();
    format!("gold/unknown/{id}.txt")
}

/// When the result in `file` was first found to be for a unit the gold directory does not know,
/// in seconds since the epoch: `now`, recorded, on the first call. `None` when the state store
/// fails or the record does not read, which leaves the result a retry.
async fn unknown_since(cfg: &Config, file: &str, now: u64) -> Option<u64> {
    let path = unknown_marker(file);
    match cfg
        .state
        .put_new(&path, now.to_string().into_bytes(), "text/plain")
        .await
    {
        Ok(true) => Some(now),
        Ok(false) => {
            let bytes = cfg.state.get(&path).await.ok()??;
            std::str::from_utf8(&bytes).ok()?.trim().parse().ok()
        }
        Err(_) => None,
    }
}

/// Serves until the process is stopped.
pub async fn serve(cfg: Config, listener: tokio::net::TcpListener) -> anyhow::Result<()> {
    let app = router(cfg)?;
    axum::serve(listener, app).await?;
    bail!("the server ended")
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::gold::validate::tests::{report, setup};
    use axum::extract::State as St;
    use std::{
        collections::BTreeMap,
        sync::atomic::{AtomicUsize, Ordering},
    };
    use usnm_ocr_survey::bundle;

    mod pairwise;

    #[derive(Default)]
    struct Mock {
        outputs: Mutex<BTreeMap<String, Vec<u8>>>,
        failing: Mutex<bool>,
        fetches: AtomicUsize,
        /// Output reads that never finish.
        stall: Mutex<bool>,
        /// What the body is changed to on the way out (an md5 mismatch).
        corrupt: Mutex<bool>,
    }

    async fn output(St(m): St<Arc<Mock>>, AxPath(name): AxPath<String>, h: HeaderMap) -> Response {
        if bearer(&h) != Some("adm") {
            return StatusCode::UNAUTHORIZED.into_response();
        }
        m.fetches.fetch_add(1, Ordering::SeqCst);
        if *m.stall.lock().unwrap() {
            tokio::time::sleep(Duration::from_secs(3600)).await;
        }
        tokio::time::sleep(Duration::from_millis(60)).await;
        if *m.failing.lock().unwrap() {
            return StatusCode::INTERNAL_SERVER_ERROR.into_response();
        }
        match m.outputs.lock().unwrap().get(&name) {
            Some(b) if *m.corrupt.lock().unwrap() => {
                let mut b = b.clone();
                b[0] ^= 1;
                b.into_response()
            }
            Some(b) => b.clone().into_response(),
            None => StatusCode::NOT_FOUND.into_response(),
        }
    }

    async fn listen(app: Router) -> String {
        let l = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = l.local_addr().unwrap();
        tokio::spawn(async move { axum::serve(l, app).await.unwrap() });
        format!("http://{addr}")
    }

    struct Fx {
        gold: tempfile::TempDir,
        state: tempfile::TempDir,
        mock: Arc<Mock>,
        mock_base: String,
        e: crate::gold::validate::Expectations,
        id: String,
    }

    impl Fx {
        async fn new() -> Fx {
            let gold = tempfile::tempdir().unwrap();
            let (e, id) = setup(gold.path());
            let mock = Arc::new(Mock::default());
            let app = Router::new()
                .route("/admin/v1/outputs/{name}", get(output))
                .with_state(mock.clone());
            let mock_base = listen(app).await;
            Fx {
                gold,
                state: tempfile::tempdir().unwrap(),
                mock,
                mock_base,
                e,
                id,
            }
        }

        fn config(&self, max_body: usize) -> Config {
            Config {
                secret: "hook".into(),
                signing_secret: None,
                state: Arc::new(usnm_store::LocalStore::new(self.state.path())),
                work_dir: self.state.path().join("work"),
                gold_dir: self.gold.path().to_owned(),
                fetch: pull::Config::new(
                    &self.mock_base,
                    "adm".into(),
                    self.state.path().to_owned(),
                    false,
                    vec![],
                    1,
                )
                .unwrap(),
                max_body,
                unknown_unit_retry: Duration::from_secs(3600),
                call_timeout: Duration::from_secs(10),
            }
        }

        async fn serve(&self) -> String {
            listen(router(self.config(1 << 20)).unwrap()).await
        }

        /// Stores `bytes` as an output named `name`; returns its request entry.
        fn output(&self, name: &str, bytes: &[u8]) -> Value {
            self.mock
                .outputs
                .lock()
                .unwrap()
                .insert(name.into(), bytes.to_vec());
            json!({"name": name, "open_name": "gold-result.json", "index": 0,
                   "md5": md5_hex(bytes), "nbytes": bytes.len()})
        }
    }

    fn md5_hex(b: &[u8]) -> String {
        use md5::{Digest as _, Md5};
        Md5::digest(b).iter().map(|x| format!("{x:02x}")).collect()
    }

    fn body(call_id: &str, app: &str, results: Vec<Value>) -> Value {
        json!({"call_id": call_id, "mode": "check_set",
               "workunit": {"id": 1, "name": "usnm_gold_x", "app": app, "batch": 0, "min_quorum": 1},
               "canonical_result_id": null, "results": results})
    }

    fn res(id: i64, files: Vec<Value>) -> Value {
        json!({"id": id, "name": format!("r{id}"), "host_id": 7, "canonical": false, "files": files})
    }

    async fn post(base: &str, app: &str, token: Option<&str>, body: &Value) -> (u16, Value) {
        let mut rq = reqwest::Client::new()
            .post(format!("{base}/v1/validate/{app}"))
            .json(body);
        if let Some(t) = token {
            rq = rq.bearer_auth(t);
        }
        let r = rq.send().await.unwrap();
        let status = r.status().as_u16();
        (status, r.json().await.unwrap_or(Value::Null))
    }

    fn verdict(reply: &Value, id: i64) -> &'static str {
        let v = reply["results"]
            .as_array()
            .unwrap()
            .iter()
            .find(|r| r["id"] == id)
            .unwrap();
        if v["invalid"] == true {
            "invalid"
        } else if v["retry"] == true {
            "retry"
        } else if v["fingerprint"].is_string() {
            "valid"
        } else {
            "none"
        }
    }

    #[tokio::test]
    async fn the_service_agrees_with_the_stock_gold_check_on_every_fixture() {
        let fx = Fx::new().await;
        let good = report(&fx.e, &fx.id);
        let ser = |r: &crate::gold::Report| serde_json::to_vec(r).unwrap();
        let mut cases: Vec<(&str, String, Vec<u8>)> = vec![("good", fx.id.clone(), ser(&good))];
        cases.push(("replayed into another unit", "f".repeat(64), ser(&good)));
        let mut v = serde_json::to_value(&good).unwrap();
        v["crops"][0]["text"] = "page text".into();
        cases.push((
            "extra field",
            fx.id.clone(),
            serde_json::to_vec(&v).unwrap(),
        ));
        let dup =
            String::from_utf8(ser(&good))
                .unwrap()
                .replacen('{', "{\"completed_at\":\"x\",", 1);
        cases.push(("duplicate key", fx.id.clone(), dup.into_bytes()));
        let mut r = good.clone();
        r.crops[0].result.counts.ref_chars += 1;
        cases.push(("wrong transcription", fx.id.clone(), ser(&r)));
        let mut r = good.clone();
        let c = r.crops.pop().unwrap();
        r.summary = bundle::summarize(&[r.crops[0].result.clone()]);
        cases.push(("a crop missing", fx.id.clone(), ser(&r)));
        r.skipped.push(bundle::Skipped {
            crop_id: c.result.crop_id,
            reason: "no-model:deu".into(),
        });
        cases.push(("a crop skipped for a model", fx.id.clone(), ser(&r)));
        let mut r = good.clone();
        r.crops[0].result.counts.char_edits = 0;
        cases.push(("summary edited", fx.id.clone(), ser(&r)));
        let mut r = good.clone();
        r.boinc.as_mut().unwrap().job_id = "f".repeat(64);
        cases.push(("unknown unit", fx.id.clone(), ser(&r)));
        let mut r = good.clone();
        r.engine.version = "5.4.0".into();
        cases.push(("other engine", fx.id.clone(), ser(&r)));
        let mut r = good.clone();
        r.limit = Some(3);
        cases.push(("partial run", fx.id.clone(), ser(&r)));
        cases.push(("not json", fx.id.clone(), b"not json".to_vec()));
        let mut results = Vec::new();
        let mut want = Vec::new();
        for (i, (label, unit, bytes)) in cases.iter().enumerate() {
            let name = format!("usnm_gold_{unit}_{i}_0");
            // The stock path: the library entry behind `usnm-boinc gold check`.
            let dir = tempfile::tempdir().unwrap();
            let path = dir.path().join(&name);
            std::fs::write(&path, bytes).unwrap();
            want.push((label, validate::check(&path, fx.gold.path()).is_ok()));
            results.push(res(i as i64 + 1, vec![fx.output(&name, bytes)]));
        }
        let base = fx.serve().await;
        let (status, reply) = post(
            &base,
            "usnm_gold",
            Some("hook"),
            &body("wu1-rev1-check_set", "usnm_gold", results),
        )
        .await;
        assert_eq!(status, 200, "{reply}");
        for (i, (label, ok)) in want.iter().enumerate() {
            let got = verdict(&reply, i as i64 + 1);
            assert_eq!(got, if *ok { "valid" } else { "invalid" }, "{label}");
        }
        assert!(want.iter().any(|(_, ok)| *ok) && want.iter().any(|(_, ok)| !*ok));
    }

    #[tokio::test]
    async fn the_file_count_and_size_rules_match_the_init_script() {
        let fx = Fx::new().await;
        let good = serde_json::to_vec(&report(&fx.e, &fx.id)).unwrap();
        let name = |n: u32| format!("usnm_gold_{}_0_{n}", fx.id);
        let one = fx.output(&name(0), &good);
        let two = fx.output(&name(1), &good);
        // Too large for `check`'s read limit: invalid without a fetch.
        let big_name = name(2);
        let big = json!({"name": big_name, "open_name": null, "index": 0,
                         "md5": "0".repeat(32), "nbytes": MAX_RESULT + 1});
        let base = fx.serve().await;
        let results = vec![
            res(1, vec![]),
            res(2, vec![one.clone(), two]),
            res(3, vec![big]),
            res(4, vec![one]),
        ];
        let (_, reply) = post(
            &base,
            "usnm_gold",
            Some("hook"),
            &body("c1", "usnm_gold", results),
        )
        .await;
        assert_eq!(
            [1, 2, 3, 4].map(|i| verdict(&reply, i)),
            ["invalid", "invalid", "invalid", "valid"]
        );
        // Only result 4's file was fetched.
        assert_eq!(fx.mock.fetches.load(Ordering::SeqCst), 1);
    }

    #[tokio::test]
    async fn requests_need_the_bearer_token_and_a_known_app() {
        let fx = Fx::new().await;
        let base = fx.serve().await;
        let b = body("c1", "usnm_gold", vec![res(1, vec![])]);
        assert_eq!(post(&base, "usnm_gold", None, &b).await.0, 401);
        assert_eq!(post(&base, "usnm_gold", Some("nope"), &b).await.0, 401);
        assert_eq!(post(&base, "usnm_gold", Some("hook"), &b).await.0, 200);
        assert_eq!(
            post(
                &base,
                "usnm_gold_native",
                Some("hook"),
                &body("c2", "usnm_gold_native", vec![res(1, vec![])])
            )
            .await
            .0,
            200
        );
        assert_eq!(post(&base, "usnm_other", Some("hook"), &b).await.0, 404);
        // The body's app must be the path's.
        assert_eq!(
            post(&base, "usnm_gold_native", Some("hook"), &b).await.0,
            400
        );
        for bad in ["", "a b", &"x".repeat(129)] {
            let b = body(bad, "usnm_gold", vec![res(1, vec![])]);
            assert_eq!(
                post(&base, "usnm_gold", Some("hook"), &b).await.0,
                400,
                "{bad:?}"
            );
        }
        let dup = body("c3", "usnm_gold", vec![res(1, vec![]), res(1, vec![])]);
        assert_eq!(post(&base, "usnm_gold", Some("hook"), &dup).await.0, 400);
        let none = body("c4", "usnm_gold", vec![]);
        assert_eq!(post(&base, "usnm_gold", Some("hook"), &none).await.0, 400);
        let r = reqwest::get(format!("{base}/healthz")).await.unwrap();
        assert_eq!(r.status(), 200);
        let r = reqwest::Client::new()
            .post(format!("{base}/v1/validate/usnm_gold"))
            .bearer_auth("hook")
            .body("{")
            .send()
            .await
            .unwrap();
        assert_eq!(r.status(), 400);
    }

    fn now() -> i64 {
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_secs() as i64
    }

    fn sign(secret: &str, ts: &str, body: &[u8]) -> String {
        format!(
            "v1={}",
            hmac_sha256_hex(secret.as_bytes(), &[ts.as_bytes(), b".", body])
        )
    }

    /// Posts `body` with the given timestamp and signature headers (each omitted when `None`).
    async fn post_headers(base: &str, body: &[u8], ts: Option<&str>, sig: Option<&str>) -> u16 {
        let mut rq = reqwest::Client::new()
            .post(format!("{base}/v1/validate/usnm_gold"))
            .bearer_auth("hook")
            .header("content-type", "application/json")
            .body(body.to_vec());
        if let Some(t) = ts {
            rq = rq.header("X-CB-Timestamp", t);
        }
        if let Some(s) = sig {
            rq = rq.header("X-CB-Signature", s);
        }
        rq.send().await.unwrap().status().as_u16()
    }

    #[tokio::test]
    async fn a_signing_secret_requires_a_fresh_valid_signature() {
        let fx = Fx::new().await;
        let mut cfg = fx.config(1 << 20);
        cfg.signing_secret = Some("sek".into());
        let base = listen(router(cfg).unwrap()).await;
        let b = serde_json::to_vec(&body("s1", "usnm_gold", vec![res(1, vec![])])).unwrap();
        let ts = now().to_string();
        let good = sign("sek", &ts, &b);
        // A valid signature passes.
        assert_eq!(post_headers(&base, &b, Some(&ts), Some(&good)).await, 200);
        // A tampered body fails: the signature was made over other bytes.
        let other = serde_json::to_vec(&body("s2", "usnm_gold", vec![res(1, vec![])])).unwrap();
        assert_eq!(
            post_headers(&base, &other, Some(&ts), Some(&good)).await,
            401
        );
        // A wrong secret fails.
        let wrong = sign("not-sek", &ts, &b);
        assert_eq!(post_headers(&base, &b, Some(&ts), Some(&wrong)).await, 401);
        // A signature made for another timestamp fails.
        let ts2 = (ts.parse::<i64>().unwrap() - 1).to_string();
        assert_eq!(post_headers(&base, &b, Some(&ts2), Some(&good)).await, 401);
        // A missing header fails, whichever it is.
        assert_eq!(post_headers(&base, &b, Some(&ts), None).await, 401);
        assert_eq!(post_headers(&base, &b, None, Some(&good)).await, 401);
        assert_eq!(post_headers(&base, &b, None, None).await, 401);
        // Malformed headers fail: no `v1=` prefix, a timestamp that is not an integer.
        let bare = good.trim_start_matches("v1=");
        assert_eq!(post_headers(&base, &b, Some(&ts), Some(bare)).await, 401);
        let junk = sign("sek", "soon", &b);
        assert_eq!(
            post_headers(&base, &b, Some("soon"), Some(&junk)).await,
            401
        );
        // A correctly signed but stale (or future) timestamp fails; the edge of the window passes.
        for off in [-(SIGNATURE_WINDOW_SECS + 10), SIGNATURE_WINDOW_SECS + 10] {
            let t = (now() + off).to_string();
            let sig = sign("sek", &t, &b);
            assert_eq!(
                post_headers(&base, &b, Some(&t), Some(&sig)).await,
                401,
                "{off}"
            );
        }
        let t = (now() - SIGNATURE_WINDOW_SECS + 30).to_string();
        let sig = sign("sek", &t, &b);
        assert_eq!(post_headers(&base, &b, Some(&t), Some(&sig)).await, 200);
        // The bearer token is still needed.
        let r = reqwest::Client::new()
            .post(format!("{base}/v1/validate/usnm_gold"))
            .header("X-CB-Timestamp", &ts)
            .header("X-CB-Signature", &good)
            .body(b.clone())
            .send()
            .await
            .unwrap();
        assert_eq!(r.status(), 401);
    }

    #[tokio::test]
    async fn without_a_signing_secret_the_headers_are_not_looked_at() {
        let fx = Fx::new().await;
        let base = fx.serve().await;
        let b = serde_json::to_vec(&body("s3", "usnm_gold", vec![res(1, vec![])])).unwrap();
        assert_eq!(post_headers(&base, &b, None, None).await, 200);
        assert_eq!(post_headers(&base, &b, Some("1"), Some("v1=00")).await, 200);
    }

    #[tokio::test]
    async fn an_oversized_body_is_refused() {
        let fx = Fx::new().await;
        let base = listen(router(fx.config(2048)).unwrap()).await;
        let big = body(
            "c1",
            "usnm_gold",
            vec![res(
                1,
                vec![json!({"name": "x".repeat(4000), "md5": "", "nbytes": 1})],
            )],
        );
        assert_eq!(post(&base, "usnm_gold", Some("hook"), &big).await.0, 413);
    }

    #[tokio::test]
    async fn a_repeated_call_id_gets_the_same_verdict_without_new_work() {
        let fx = Fx::new().await;
        let good = serde_json::to_vec(&report(&fx.e, &fx.id)).unwrap();
        let entry = fx.output(&format!("usnm_gold_{}_0_0", fx.id), &good);
        let base = fx.serve().await;
        let b = body(
            "wu9-rev1-check_set",
            "usnm_gold",
            vec![res(1, vec![entry.clone()])],
        );
        let first = post(&base, "usnm_gold", Some("hook"), &b).await;
        assert_eq!(verdict(&first.1, 1), "valid");
        let fetched = fx.mock.fetches.load(Ordering::SeqCst);
        let again = post(&base, "usnm_gold", Some("hook"), &b).await;
        assert_eq!(again, first);
        assert_eq!(fx.mock.fetches.load(Ordering::SeqCst), fetched);
        // After a restart (a new router on the same state directory) too.
        let base2 = fx.serve().await;
        assert_eq!(post(&base2, "usnm_gold", Some("hook"), &b).await, first);
        assert_eq!(fx.mock.fetches.load(Ordering::SeqCst), fetched);
        // The same id with a different request is refused, not answered.
        let other = body("wu9-rev1-check_set", "usnm_gold", vec![res(2, vec![entry])]);
        assert_eq!(post(&base, "usnm_gold", Some("hook"), &other).await.0, 409);
    }

    #[tokio::test]
    async fn concurrent_duplicates_run_once() {
        let fx = Fx::new().await;
        let good = serde_json::to_vec(&report(&fx.e, &fx.id)).unwrap();
        let entry = fx.output(&format!("usnm_gold_{}_0_0", fx.id), &good);
        let base = fx.serve().await;
        let b = body(
            "wu10-rev3-check_set",
            "usnm_gold",
            vec![res(1, vec![entry])],
        );
        let calls: Vec<_> = (0..8)
            .map(|_| {
                let (base, b) = (base.clone(), b.clone());
                tokio::spawn(async move { post(&base, "usnm_gold", Some("hook"), &b).await })
            })
            .collect();
        let mut replies = Vec::new();
        for c in calls {
            replies.push(c.await.unwrap());
        }
        assert!(
            replies.iter().all(|r| r == &replies[0] && r.0 == 200),
            "{replies:?}"
        );
        assert_eq!(fx.mock.fetches.load(Ordering::SeqCst), 1);
    }

    #[tokio::test]
    async fn a_failed_fetch_is_a_retry_and_is_not_remembered() {
        let fx = Fx::new().await;
        let good = serde_json::to_vec(&report(&fx.e, &fx.id)).unwrap();
        let entry = fx.output(&format!("usnm_gold_{}_0_0", fx.id), &good);
        let base = fx.serve().await;
        let b = body(
            "wu11-rev1-check_set",
            "usnm_gold",
            vec![res(1, vec![entry])],
        );
        *fx.mock.failing.lock().unwrap() = true;
        assert_eq!(
            verdict(&post(&base, "usnm_gold", Some("hook"), &b).await.1, 1),
            "retry"
        );
        // The body not matching its MD5 is a fetch failure too.
        *fx.mock.failing.lock().unwrap() = false;
        *fx.mock.corrupt.lock().unwrap() = true;
        assert_eq!(
            verdict(&post(&base, "usnm_gold", Some("hook"), &b).await.1, 1),
            "retry"
        );
        *fx.mock.corrupt.lock().unwrap() = false;
        assert_eq!(
            verdict(&post(&base, "usnm_gold", Some("hook"), &b).await.1, 1),
            "valid"
        );
        let leftovers = std::fs::read_dir(fx.state.path().join("work"))
            .unwrap()
            .count();
        assert_eq!(leftovers, 0, "work directories are removed");
    }

    #[tokio::test]
    async fn a_call_id_belongs_to_its_first_request_even_without_a_verdict() {
        let fx = Fx::new().await;
        let good = serde_json::to_vec(&report(&fx.e, &fx.id)).unwrap();
        let entry = fx.output(&format!("usnm_gold_{}_0_0", fx.id), &good);
        let other_entry = fx.output(&format!("usnm_gold_{}_1_0", fx.id), &good);
        let base = fx.serve().await;
        let a = body(
            "wu12-rev1-check_set",
            "usnm_gold",
            vec![res(1, vec![entry])],
        );
        *fx.mock.failing.lock().unwrap() = true;
        assert_eq!(
            verdict(&post(&base, "usnm_gold", Some("hook"), &a).await.1, 1),
            "retry"
        );
        // A different request under the same id is refused although no verdict was stored.
        let b = body(
            "wu12-rev1-check_set",
            "usnm_gold",
            vec![res(2, vec![other_entry])],
        );
        assert_eq!(post(&base, "usnm_gold", Some("hook"), &b).await.0, 409);
        // The same request is evaluated again.
        let before = fx.mock.fetches.load(Ordering::SeqCst);
        *fx.mock.failing.lock().unwrap() = false;
        assert_eq!(
            verdict(&post(&base, "usnm_gold", Some("hook"), &a).await.1, 1),
            "valid"
        );
        assert!(fx.mock.fetches.load(Ordering::SeqCst) > before);
    }

    /// A store where another instance stores `calls/*.json` between this one's claim and its
    /// put: `rival` is written first, so the put finds the entry there.
    #[derive(Debug)]
    struct Racing {
        inner: usnm_store::LocalStore,
        rival: Mutex<Option<Vec<u8>>>,
    }

    #[async_trait::async_trait]
    impl ObjectStore for Racing {
        async fn get(&self, path: &str) -> Result<Option<Vec<u8>>, usnm_store::StoreError> {
            self.inner.get(path).await
        }
        async fn put_new(
            &self,
            path: &str,
            body: Vec<u8>,
            ct: &str,
        ) -> Result<bool, usnm_store::StoreError> {
            let rival = if path.ends_with(".json") {
                self.rival.lock().unwrap().take()
            } else {
                None
            };
            if let Some(r) = rival {
                self.inner.put_new(path, r, ct).await?;
            }
            self.inner.put_new(path, body, ct).await
        }
        async fn put(
            &self,
            path: &str,
            body: Vec<u8>,
            ct: &str,
        ) -> Result<(), usnm_store::StoreError> {
            self.inner.put(path, body, ct).await
        }
        async fn list(&self, prefix: &str) -> Result<Vec<String>, usnm_store::StoreError> {
            self.inner.list(prefix).await
        }
    }

    #[tokio::test]
    async fn losing_the_race_to_store_the_verdict_answers_with_the_stored_one() {
        let fx = Fx::new().await;
        std::fs::create_dir_all(fx.state.path().join("work")).unwrap();
        let good = serde_json::to_vec(&report(&fx.e, &fx.id)).unwrap();
        let entry = fx.output(&format!("usnm_gold_{}_0_0", fx.id), &good);
        let req = |call_id: &str| -> Request {
            let b = body(call_id, "usnm_gold", vec![res(1, vec![entry.clone()])]);
            serde_json::from_value(b).unwrap()
        };
        let (req1, req2) = (req("wu15-rev1-check_set"), req("wu15-rev2-check_set"));
        let digest = "d".repeat(64);
        let stored_reply = json!({"results": [{"id": 1, "invalid": true}]});
        let run = |rival: Value| {
            let mut cfg = fx.config(1 << 20);
            cfg.state = Arc::new(Racing {
                inner: usnm_store::LocalStore::new(fx.state.path()),
                rival: Mutex::new(Some(serde_json::to_vec(&rival).unwrap())),
            });
            let (req1, digest) = (&req1, &digest);
            async move { once(&cfg, req1, digest).await }
        };
        // This instance would answer valid; the one that stored first said invalid.
        let got = run(json!({"request_sha256": digest, "reply": stored_reply}))
            .await
            .unwrap();
        assert_eq!(got, stored_reply);
        assert_eq!(verdict(&got, 1), "invalid");
        // Every later call gets the stored reply too.
        assert_eq!(run(json!(null)).await.unwrap(), stored_reply);

        // A rival stored for another request under the same id is a conflict.
        let mut cfg = fx.config(1 << 20);
        cfg.state = Arc::new(Racing {
            inner: usnm_store::LocalStore::new(fx.state.path()),
            rival: Mutex::new(Some(
                serde_json::to_vec(
                    &json!({"request_sha256": "0".repeat(64), "reply": stored_reply}),
                )
                .unwrap(),
            )),
        });
        let err = once(&cfg, &req2, &digest).await.unwrap_err();
        assert!(err.downcast_ref::<Conflict>().is_some(), "{err:#}");
    }

    #[tokio::test]
    async fn a_unit_the_gold_directory_does_not_list_is_a_retry_that_is_not_stored() {
        let fx = Fx::new().await;
        let p = crate::gold::submit::tests::prepared();
        let later = crate::gold::submit::job(&p, &crate::gold::submit::tests::engine(), 1).unwrap();
        assert_ne!(later.id, fx.id);
        // A report for a unit submitted after this copy of the directory was synced.
        let mut r = report(&fx.e, &fx.id);
        r.boinc.as_mut().unwrap().job_id = later.id.clone();
        let entry = fx.output(
            &format!("usnm_gold_{}_0_0", later.id),
            &serde_json::to_vec(&r).unwrap(),
        );
        let base = fx.serve().await;
        let b = body(
            "wu16-rev1-check_set",
            "usnm_gold",
            vec![res(1, vec![entry])],
        );
        let reply = post(&base, "usnm_gold", Some("hook"), &b).await;
        assert_eq!(reply.0, 200);
        assert_eq!(reply.1, json!({"results": [{"id": 1, "retry": true}]}));
        let id: String = Sha256::digest(b"wu16-rev1-check_set")
            .iter()
            .map(|x| format!("{x:02x}"))
            .collect();
        let calls = fx.state.path().join("calls");
        assert!(calls.join(format!("{id}.request")).exists());
        assert!(
            !calls.join(format!("{id}.json")).exists(),
            "a retry is not stored"
        );
        // The same holds with no expectations file for the bundle at all.
        let mut r2 = r.clone();
        r2.manifest_sha256 = "e".repeat(64);
        let entry2 = fx.output(
            &format!("usnm_gold_{}_1_0", later.id),
            &serde_json::to_vec(&r2).unwrap(),
        );
        let b2 = body(
            "wu16-rev2-check_set",
            "usnm_gold",
            vec![res(1, vec![entry2])],
        );
        assert_eq!(
            verdict(&post(&base, "usnm_gold", Some("hook"), &b2).await.1, 1),
            "retry"
        );
        // Once the expectations include the unit, the next call gives the final verdict.
        crate::gold::validate::add_jobs(fx.gold.path(), &p, std::slice::from_ref(&later)).unwrap();
        let reply = post(&base, "usnm_gold", Some("hook"), &b).await;
        assert_eq!(verdict(&reply.1, 1), "valid");
        assert!(calls.join(format!("{id}.json")).exists());
    }

    #[tokio::test]
    async fn a_unit_that_stays_unknown_is_invalid_once_the_retry_limit_has_passed() {
        let fx = Fx::new().await;
        // A report naming a bundle the gold directory has no expectations file for.
        let mut r = report(&fx.e, &fx.id);
        r.manifest_sha256 = "e".repeat(64);
        let name = format!("usnm_gold_{}_0_0", fx.id);
        let entry = fx.output(&name, &serde_json::to_vec(&r).unwrap());
        let base = fx.serve().await;
        let call = |call_id: &str| body(call_id, "usnm_gold", vec![res(1, vec![entry.clone()])]);
        let stored = |call_id: &str| {
            let id: String = Sha256::digest(call_id.as_bytes())
                .iter()
                .map(|x| format!("{x:02x}"))
                .collect();
            fx.state.path().join("calls").join(format!("{id}.json"))
        };
        // The first call records when the unit was first unknown and asks for a retry.
        let b = call("wu17-rev1-check_set");
        let reply = post(&base, "usnm_gold", Some("hook"), &b).await;
        assert_eq!(verdict(&reply.1, 1), "retry");
        let marker = fx.state.path().join(unknown_marker(&name));
        let first: u64 = std::fs::read_to_string(&marker).unwrap().parse().unwrap();
        assert!(now_secs() - first < 60, "{first}");
        // Within the limit it stays a retry, and the first time is kept.
        let reply = post(&base, "usnm_gold", Some("hook"), &b).await;
        assert_eq!(verdict(&reply.1, 1), "retry");
        assert_eq!(std::fs::read_to_string(&marker).unwrap(), first.to_string());
        assert!(!stored("wu17-rev1-check_set").exists());
        // A record that does not read leaves it a retry.
        std::fs::write(&marker, "soon").unwrap();
        let reply = post(&base, "usnm_gold", Some("hook"), &b).await;
        assert_eq!(verdict(&reply.1, 1), "retry");
        // Short of the limit (an hour in this fixture) is still a retry.
        std::fs::write(&marker, (now_secs() - 3500).to_string()).unwrap();
        let reply = post(&base, "usnm_gold", Some("hook"), &b).await;
        assert_eq!(verdict(&reply.1, 1), "retry");
        // Past the limit the verdict is final, and stored like any other.
        std::fs::write(&marker, (now_secs() - 3601).to_string()).unwrap();
        let reply = post(&base, "usnm_gold", Some("hook"), &b).await;
        assert_eq!(reply.1, json!({"results": [{"id": 1, "invalid": true}]}));
        assert!(stored("wu17-rev1-check_set").exists());
        // Another result of the same unit has its own wait.
        let other = format!("usnm_gold_{}_1_0", fx.id);
        let entry2 = fx.output(&other, &serde_json::to_vec(&r).unwrap());
        let b2 = body(
            "wu17-rev2-check_set",
            "usnm_gold",
            vec![res(2, vec![entry2])],
        );
        let reply = post(&base, "usnm_gold", Some("hook"), &b2).await;
        assert_eq!(verdict(&reply.1, 2), "retry");
    }

    #[tokio::test]
    async fn a_zero_retry_limit_answers_invalid_at_once() {
        let fx = Fx::new().await;
        std::fs::create_dir_all(fx.state.path().join("work")).unwrap();
        let mut r = report(&fx.e, &fx.id);
        r.manifest_sha256 = "e".repeat(64);
        let entry = fx.output(
            &format!("usnm_gold_{}_0_0", fx.id),
            &serde_json::to_vec(&r).unwrap(),
        );
        let b = body(
            "wu18-rev1-check_set",
            "usnm_gold",
            vec![res(1, vec![entry])],
        );
        let req: Request = serde_json::from_value(b).unwrap();
        let mut cfg = fx.config(1 << 20);
        cfg.unknown_unit_retry = Duration::ZERO;
        let got = once(&cfg, &req, &"d".repeat(64)).await.unwrap();
        assert_eq!(verdict(&got, 1), "invalid");
    }

    #[tokio::test]
    async fn an_unreadable_cache_entry_is_an_error_and_is_left_alone() {
        let fx = Fx::new().await;
        let base = fx.serve().await;
        let b = body("wu13-rev1-check_set", "usnm_gold", vec![res(1, vec![])]);
        let id: String = Sha256::digest(b"wu13-rev1-check_set")
            .iter()
            .map(|x| format!("{x:02x}"))
            .collect();
        // A directory where the entry should be: reading it fails with something but NotFound.
        let entry = fx.state.path().join("calls").join(format!("{id}.request"));
        std::fs::create_dir_all(entry.join("keep")).unwrap();
        assert_eq!(post(&base, "usnm_gold", Some("hook"), &b).await.0, 500);
        assert!(entry.join("keep").is_dir());
    }

    #[tokio::test(start_paused = true)]
    async fn one_timeout_covers_waiting_for_a_duplicate_and_the_work() {
        let fx = Fx::new().await;
        let good = serde_json::to_vec(&report(&fx.e, &fx.id)).unwrap();
        let entry = fx.output(&format!("usnm_gold_{}_0_0", fx.id), &good);
        *fx.mock.stall.lock().unwrap() = true;
        let base = fx.serve().await;
        let b = body(
            "wu14-rev1-check_set",
            "usnm_gold",
            vec![res(1, vec![entry])],
        );
        let start = tokio::time::Instant::now();
        let calls: Vec<_> = (0..2)
            .map(|_| {
                let (base, b) = (base.clone(), b.clone());
                tokio::spawn(async move { post(&base, "usnm_gold", Some("hook"), &b).await })
            })
            .collect();
        for c in calls {
            assert_eq!(c.await.unwrap().0, 503);
        }
        // Budget 10 s. The second call waiting its turn and then running for its own 10 s would
        // take about 20 s.
        assert!(
            start.elapsed() < Duration::from_secs(15),
            "{:?}",
            start.elapsed()
        );
    }
}
