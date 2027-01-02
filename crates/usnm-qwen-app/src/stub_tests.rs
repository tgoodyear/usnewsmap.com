//! The whole task loop against a stand-in `llama-server`: a small Python HTTP server the client
//! launches itself, found as `llama-server` in the slot, as it finds the real one. The stub reads
//! the first crop normally, then dies in the middle of the second crop's request. What the
//! restarted copies answer is the case under test (#1919).
use super::*;
use crate::test_support::{qwen_models, write_qwen_unit};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use usnm_ocr_contract::qwen::Readings;

/// `__STATE__` is a directory counting launches; `__RESTARTED__` is the stub's reply to a crop
/// once it has been restarted: `blank` (HTTP 200, empty text, 0 tokens) or `text`.
const STUB: &str = r#"#!/usr/bin/env python3
import http.server, json, os, sys, time
state, restarted = "__STATE__", "__RESTARTED__"
port = int(sys.argv[sys.argv.index("--port") + 1])
# A port that another process took ends the stub here, before it counts as launched.
server = http.server.ThreadingHTTPServer(("127.0.0.1", port), http.server.BaseHTTPRequestHandler)
launch_file = os.path.join(state, "launches")
n = int(open(launch_file).read()) + 1 if os.path.exists(launch_file) else 1
open(launch_file, "w").write(str(n))
served = 0

class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def do_GET(self):
        self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers()
        self.wfile.write(b"ok")
    def do_POST(self):
        global served
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        served += 1
        if n == 1 and served == 2:
            time.sleep(0.2)
            os._exit(1)  # the GPU reset: gone before any reply
        text, tokens = ("first reading", 3) if n == 1 else (("" if restarted == "blank" else "real text"), 0 if restarted == "blank" else 4)
        if b'"stream":true' in body:
            ev = {"choices": [{"delta": {"content": text}, "finish_reason": "stop"}], "usage": {"completion_tokens": tokens}}
            out = ("data: %s\n\ndata: [DONE]\n\n" % json.dumps(ev)).encode()
            ctype = "text/event-stream"
        else:
            out = json.dumps({"choices": [{"message": {"content": text}, "finish_reason": "stop"}], "usage": {"completion_tokens": tokens}}).encode()
            ctype = "application/json"
        self.send_response(200); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(out))); self.send_header("Connection", "close"); self.end_headers()
        self.wfile.write(out)

server.RequestHandlerClass = H
server.serve_forever()
"#;

fn python_available() -> bool {
    Command::new("python3")
        .arg("--version")
        .stdout(Stdio::null())
        .status()
        .is_ok_and(|s| s.success())
}

/// A staged CPU unit of two crops whose `llama-server` is the stub.
fn staged(restarted: &str) -> (tempfile::TempDir, PathBuf, PathBuf) {
    let tmp = tempfile::tempdir().unwrap();
    let slot = tmp.path().join("slot");
    let state = tmp.path().join("stub-state");
    std::fs::create_dir_all(&state).unwrap();
    write_qwen_unit(&slot);
    for m in qwen_models() {
        std::fs::write(slot.join(&m.file), crate::test_support::FAKE_GGUF).unwrap();
        std::fs::write(slot.join(&m.mmproj), crate::test_support::FAKE_MMPROJ).unwrap();
    }
    std::fs::write(
        slot.join("init_data.xml"),
        "<app_init_data><plan_class>mt</plan_class></app_init_data>",
    )
    .unwrap();
    let script = STUB
        .replace("__STATE__", &state.to_string_lossy())
        .replace("__RESTARTED__", restarted);
    let bin = slot.join("llama-server");
    usnm_test_support::write_executable(&bin, script).unwrap();
    (tmp, slot, state)
}

/// A stand-in that refuses the first crop with `__STATUS__` (llama-server's reply to a request
/// past its context is a 400 `exceed_context_size_error`) and reads the second normally.
const REFUSE_STUB: &str = r#"#!/usr/bin/env python3
import http.server, json, os, sys
state, status = "__STATE__", int("__STATUS__")
port = int(sys.argv[sys.argv.index("--port") + 1])
# A port that another process took ends the stub here, before it counts as launched.
server = http.server.ThreadingHTTPServer(("127.0.0.1", port), http.server.BaseHTTPRequestHandler)
launch_file = os.path.join(state, "launches")
n = int(open(launch_file).read()) + 1 if os.path.exists(launch_file) else 1
open(launch_file, "w").write(str(n))
served = 0

class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def do_GET(self):
        self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers()
        self.wfile.write(b"ok")
    def do_POST(self):
        global served
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        served += 1
        if served == 1:
            out = json.dumps({"error": {"code": status, "message": "request (4099 tokens) exceeds the available context size (4096 tokens)", "type": "exceed_context_size_error"}}).encode()
            self.send_response(status); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out))); self.send_header("Connection", "close"); self.end_headers()
            self.wfile.write(out)
            return
        text, tokens = "second reading", 3
        if b'"stream":true' in body:
            ev = {"choices": [{"delta": {"content": text}, "finish_reason": "stop"}], "usage": {"completion_tokens": tokens}}
            out = ("data: %s\n\ndata: [DONE]\n\n" % json.dumps(ev)).encode()
            ctype = "text/event-stream"
        else:
            out = json.dumps({"choices": [{"message": {"content": text}, "finish_reason": "stop"}], "usage": {"completion_tokens": tokens}}).encode()
            ctype = "application/json"
        self.send_response(200); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(out))); self.send_header("Connection", "close"); self.end_headers()
        self.wfile.write(out)

server.RequestHandlerClass = H
server.serve_forever()
"#;

/// [`staged`], with [`REFUSE_STUB`] answering `status` to the first crop.
fn staged_refusing(status: u16) -> (tempfile::TempDir, PathBuf, PathBuf) {
    let (tmp, slot, state) = staged("text");
    let script = REFUSE_STUB
        .replace("__STATE__", &state.to_string_lossy())
        .replace("__STATUS__", &status.to_string());
    let bin = slot.join("llama-server");
    usnm_test_support::write_executable(&bin, script).unwrap();
    (tmp, slot, state)
}

#[test]
fn a_crop_the_server_refuses_fails_alone_and_the_unit_goes_on() {
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    let (_tmp, slot, state) = staged_refusing(400);
    run_slot_with(&slot, None, Some(Duration::from_secs(120))).unwrap();
    let result: ResultManifest =
        serde_json::from_slice(&std::fs::read(slot.join(RESULT_FILE)).unwrap()).unwrap();
    assert_eq!(result.outcome, Outcome::Ok);
    let readings: Readings =
        serde_json::from_slice(&std::fs::read(slot.join(READINGS_FILE)).unwrap()).unwrap();
    // The refused crop has no reading (so it can't count as read, let alone agree); the
    // next crop is read, on the same server, and the refusal is in the diagnostics.
    let texts: Vec<_> = readings.readings.iter().map(|r| r.text.as_str()).collect();
    assert_eq!(texts, ["second reading"]);
    assert_eq!(readings.diag["crop_errors"], "1");
    assert_eq!(readings.refused.len(), 1);
    assert!(!readings
        .readings
        .iter()
        .any(|r| r.id == readings.refused[0]));
    // The partial result passes the contract's own check, as the validator runs it.
    let result: ResultManifest =
        serde_json::from_slice(&std::fs::read(slot.join(RESULT_FILE)).unwrap()).unwrap();
    let checked = result
        .check(
            &std::fs::read(slot.join(READINGS_FILE)).unwrap(),
            &std::fs::read(slot.join(DIAG_FILE)).unwrap(),
        )
        .unwrap();
    assert_eq!(checked.refused, readings.refused);
    assert_eq!(launches(&state), 1);
    assert!(!slot.join(CHECKPOINT_FILE).exists());
}

/// The unit of two crops under the loop guard, whose first crop has about 20 KB of text. The
/// server sends it a few letters at a time, 2.7 MB in all.
#[test]
fn a_long_reading_is_cut_and_the_unit_goes_on() {
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    let (_tmp, slot, state) = staged_refusing(400);
    let bin = slot.join("llama-server");
    let script = std::fs::read_to_string(&bin).unwrap();
    let (head, rest) = script.split_once("        if served == 1:\n").unwrap();
    let (_, tail) = rest.split_once("            return\n").unwrap();
    let long = r#"        if served == 1:
            assert b'"stream":true' in body
            text = " ".join("word%d" % i for i in range(2200))
            self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.send_header("Connection", "close"); self.end_headers()
            try:
                for i in range(0, len(text), 3):
                    ev = {"id": "x" * 300, "choices": [{"delta": {"content": text[i:i + 3]}, "finish_reason": None}]}
                    self.wfile.write(("data: %s\n\n" % json.dumps(ev)).encode())
                self.wfile.write(b'data: {"choices": [{"delta": {}, "finish_reason": "stop"}]}\n\ndata: [DONE]\n\n')
            except OSError:
                pass  # the reader has enough
            return
"#;
    usnm_test_support::write_executable(&bin, format!("{head}{long}{tail}")).unwrap();
    let mut job: usnm_ocr_contract::qwen::Job =
        serde_json::from_slice(&std::fs::read(slot.join(JOB_FILE)).unwrap()).unwrap();
    job.prompt_version = usnm_ocr_contract::qwen::PROMPT_VERSION_LOOP_GUARD;
    job.id = job.identity().unwrap();
    std::fs::write(
        slot.join(JOB_FILE),
        serde_json::to_vec_pretty(&job).unwrap(),
    )
    .unwrap();

    run_slot_with(&slot, None, Some(Duration::from_secs(120))).unwrap();
    let result: ResultManifest =
        serde_json::from_slice(&std::fs::read(slot.join(RESULT_FILE)).unwrap()).unwrap();
    let diag = std::fs::read_to_string(slot.join(DIAG_FILE)).unwrap();
    assert_eq!(result.outcome, Outcome::Ok, "{diag}");
    let readings: Readings =
        serde_json::from_slice(&std::fs::read(slot.join(READINGS_FILE)).unwrap()).unwrap();
    assert_eq!(readings.readings.len(), 2);
    let whole: Vec<String> = (0..2200).map(|i| format!("word{i}")).collect();
    assert_eq!(
        readings.readings[0].text,
        whole.join(" ")[..usnm_ocr_contract::qwen::MAX_CROP_TEXT].trim_end()
    );
    assert_eq!(readings.readings[1].text, "second reading");
    assert!(diag.contains("reading_cut_at_size_limit"), "{diag}");
    assert_eq!(launches(&state), 1);
}

#[test]
fn a_server_error_still_fails_the_unit() {
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    let (_tmp, slot, _state) = staged_refusing(500);
    run_slot_with(&slot, None, Some(Duration::from_secs(120))).unwrap();
    let result: ResultManifest =
        serde_json::from_slice(&std::fs::read(slot.join(RESULT_FILE)).unwrap()).unwrap();
    assert_eq!(result.outcome, Outcome::Failed);
}

fn launches(state: &Path) -> u32 {
    std::fs::read_to_string(state.join("launches"))
        .unwrap()
        .trim()
        .parse()
        .unwrap()
}

#[test]
fn a_restarted_server_that_answers_blank_fails_the_unit_and_uploads_no_result() {
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    let (_tmp, slot, state) = staged("blank");
    // Each run reads c01 from the checkpoint, loses the server in c02, and restarts it twice;
    // both restarts answer blank 200s. The client asks to be restarted until its budget is spent.
    for exit in 1..=MAX_TEMPORARY_EXITS {
        run_slot_with(&slot, None, Some(Duration::from_secs(120))).unwrap();
        let t = std::fs::read_to_string(slot.join(TEMPORARY_EXIT_FILE)).unwrap();
        assert!(
            t.contains(&format!("({exit}/{MAX_TEMPORARY_EXITS})")),
            "{t}"
        );
        assert!(!slot.join(RESULT_FILE).exists(), "no result on exit {exit}");
        assert!(!slot.join(READINGS_FILE).exists());
        assert!(!slot.join(FINISH_FILE).exists());
    }
    // Budget spent: the unit fails, so BOINC reports an error and the server reissues it.
    run_slot_with(&slot, None, Some(Duration::from_secs(120))).unwrap();
    assert_eq!(
        std::fs::read_to_string(slot.join(FINISH_FILE)).unwrap(),
        "1\n"
    );
    let result: ResultManifest =
        serde_json::from_slice(&std::fs::read(slot.join(RESULT_FILE)).unwrap()).unwrap();
    assert_eq!(result.outcome, Outcome::Failed);
    let readings: Readings =
        serde_json::from_slice(&std::fs::read(slot.join(READINGS_FILE)).unwrap()).unwrap();
    // Only the crop read before the crash; the blank one was never recorded.
    assert_eq!(readings.readings.len(), 1);
    assert_eq!(readings.readings[0].text, "first reading");
    assert!(readings
        .readings
        .iter()
        .all(|r| !r.text.is_empty() && r.tokens > 0));
    assert!(launches(&state) >= 5, "launches: {}", launches(&state));
}

#[test]
fn a_restarted_server_that_answers_with_text_finishes_the_unit() {
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    let (_tmp, slot, state) = staged("text");
    run_slot_with(&slot, None, Some(Duration::from_secs(120))).unwrap();
    assert!(!slot.join(TEMPORARY_EXIT_FILE).exists());
    assert_eq!(
        std::fs::read_to_string(slot.join(FINISH_FILE)).unwrap(),
        "0\n"
    );
    let result: ResultManifest =
        serde_json::from_slice(&std::fs::read(slot.join(RESULT_FILE)).unwrap()).unwrap();
    assert_eq!(result.outcome, Outcome::Ok);
    let readings: Readings =
        serde_json::from_slice(&std::fs::read(slot.join(READINGS_FILE)).unwrap()).unwrap();
    let texts: Vec<_> = readings.readings.iter().map(|r| r.text.as_str()).collect();
    assert_eq!(texts, ["first reading", "real text"]);
    assert_eq!(launches(&state), 2);
}

/// Reads every crop, except that it dies at any request holding the text in `__STATE__/poison`.
/// Counts its launches and requests.
const POISON_STUB: &str = r#"#!/usr/bin/env python3
import http.server, json, os, sys
state = "__STATE__"
port = int(sys.argv[sys.argv.index("--port") + 1])
# A port that another process took ends the stub here, before it counts as launched.
server = http.server.ThreadingHTTPServer(("127.0.0.1", port), http.server.BaseHTTPRequestHandler)
poison = open(os.path.join(state, "poison"), "rb").read()
open(os.path.join(state, "log"), "a").write("launch\n")

class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def do_GET(self):
        self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers()
        self.wfile.write(b"ok")
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        open(os.path.join(state, "log"), "a").write("request\n")
        if poison in body:
            os._exit(1)
        if b'"stream":true' in body:
            ev = {"choices": [{"delta": {"content": "a reading"}, "finish_reason": "stop"}], "usage": {"completion_tokens": 3}}
            out = ("data: %s\n\ndata: [DONE]\n\n" % json.dumps(ev)).encode()
            ctype = "text/event-stream"
        else:
            out = json.dumps({"choices": [{"message": {"content": "a reading"}, "finish_reason": "stop"}], "usage": {"completion_tokens": 3}}).encode()
            ctype = "application/json"
        self.send_response(200); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(out))); self.send_header("Connection", "close"); self.end_headers()
        self.wfile.write(out)

server.RequestHandlerClass = H
server.serve_forever()
"#;

/// Makes `stub` the slot's server, and the crop `wide`, 41 px wide, the one it does not survive.
fn poison(slot: &Path, state: &Path, wide: &Crop, stub: &str) {
    use base64::Engine as _;
    // The start of the crop's PNG, which holds its width.
    let png = crop_png(
        &image::DynamicImage::new_luma8(41, 24),
        &Crop {
            rect: [0, 0, 41, 24],
            ..wide.clone()
        },
    )
    .unwrap();
    let start = base64::engine::general_purpose::STANDARD.encode(&png[..24]);
    std::fs::write(state.join("poison"), start).unwrap();
    usnm_test_support::write_executable(
        slot.join("llama-server"),
        stub.replace("__STATE__", &state.to_string_lossy()),
    )
    .unwrap();
}

fn read_result(slot: &Path) -> (ResultManifest, Readings, String) {
    let result: ResultManifest =
        serde_json::from_slice(&std::fs::read(slot.join(RESULT_FILE)).unwrap()).unwrap();
    let diag = std::fs::read(slot.join(DIAG_FILE)).unwrap();
    let readings = result
        .check(&std::fs::read(slot.join(READINGS_FILE)).unwrap(), &diag)
        .unwrap();
    (result, readings, String::from_utf8(diag).unwrap())
}

/// A server that never answers one crop costs a long unit that crop's two tries, not the rest of
/// its time and every reading.
#[test]
fn a_long_unit_goes_on_without_a_crop_the_server_hangs_at() {
    const WIDE: usize = 100;
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    let (_tmp, slot, state) = staged("text");
    let job = crate::test_support::write_precut_unit(&slot, 9, WIDE);
    assert_eq!(job.crops.len(), 288);
    poison(&slot, &state, &job.crops[WIDE], &hang_stub());
    crate::retry::TEST_CROP_TIME_LIMIT.set(Some(Duration::from_secs(5)));
    let clock = Instant::now();
    run_slot_with(&slot, None, Some(Duration::from_secs(600))).unwrap();
    assert!(clock.elapsed() < Duration::from_secs(300));
    assert!(!slot.join(TEMPORARY_EXIT_FILE).exists());
    let (result, readings, diag) = read_result(&slot);
    assert_eq!(result.outcome, Outcome::Ok);
    assert_eq!(readings.readings.len(), 287);
    assert_eq!(readings.refused, [job.crops[WIDE].id.clone()]);
    assert!(diag.contains("no answer in 5 s"), "{diag}");
    assert!(diag.contains("== crop hung"), "{diag}");
    // The first server, one for the second try, and one for the crops that follow.
    let log = std::fs::read_to_string(state.join("log")).unwrap();
    assert_eq!(log.matches("launch").count(), 3);
    assert_eq!(log.matches("request").count(), 287 + 2);

    // With as many crops left out as the unit may have, the task restarts for it instead.
    let mut left_out = QwenCheckpoint {
        v: VERSION,
        job_id: job.id.clone(),
        engine: job.engine.clone(),
        model: "qwen3-vl-2b-q8".into(),
        device: "cpu".into(),
        readings: readings.readings[2..WIDE].to_vec(),
        generation_metadata: BTreeMap::new(),
        temporary_exits: 0,
        crop_exits: Default::default(),
        current: None,
        left_out: 2,
        llama_restarts: 0,
        gpu_ms: 0,
        run_ms: 0,
        active_clock: true,
        elapsed_ms: 0,
        restart_log: vec![],
        crop_errors: vec![job.crops[0].id.clone(), job.crops[1].id.clone()],
        discarded_tokens: BTreeMap::new(),
    };
    left_out.save(&slot).unwrap();
    std::fs::remove_file(slot.join(RESULT_FILE)).unwrap();
    run_slot_with(&slot, None, Some(Duration::from_secs(600))).unwrap();
    let t = std::fs::read_to_string(slot.join(TEMPORARY_EXIT_FILE)).unwrap();
    assert!(t.contains("(1/6)"), "{t}");
    assert!(!slot.join(RESULT_FILE).exists());

    // After its three restarts the unit fails: the server would refuse a third crop left out.
    left_out.temporary_exits = MAX_TEMPORARY_EXITS;
    left_out.crop_exits = BTreeMap::from([(job.crops[WIDE].id.clone(), MAX_TEMPORARY_EXITS)]);
    left_out.save(&slot).unwrap();
    run_slot_with(&slot, None, Some(Duration::from_secs(600))).unwrap();
    crate::retry::TEST_CROP_TIME_LIMIT.set(None);
    let (result, readings, diag) = read_result(&slot);
    assert_eq!(result.outcome, Outcome::Failed);
    assert_eq!(readings.refused.len(), 2);
    assert!(diag.contains("left out 2 crops of the 2 it may"), "{diag}");
}

/// A crop that keeps killing the server is left out of a long unit only while the unit may leave
/// one out. Crops the server refused do not use that up: the other host's server refuses them too.
#[test]
fn a_long_unit_fails_rather_than_leave_out_more_crops_than_the_server_allows() {
    const WIDE: usize = 280;
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    let (_tmp, slot, state) = staged("text");
    let job = crate::test_support::write_precut_unit(&slot, 9, WIDE);
    poison(&slot, &state, &job.crops[WIDE], POISON_STUB);
    for (left_out, outcome) in [(2, Outcome::Failed), (1, Outcome::Ok)] {
        let cp = QwenCheckpoint {
            v: VERSION,
            job_id: job.id.clone(),
            engine: job.engine.clone(),
            model: "qwen3-vl-2b-q8".into(),
            device: "cpu".into(),
            readings: (job.crops[3..WIDE].iter())
                .map(|c| Reading {
                    id: c.id.clone(),
                    ms: 1,
                    text: "kept reading".into(),
                    tokens: 2,
                })
                .collect(),
            generation_metadata: BTreeMap::new(),
            temporary_exits: MAX_TEMPORARY_EXITS,
            crop_exits: BTreeMap::from([(job.crops[WIDE].id.clone(), MAX_TEMPORARY_EXITS)]),
            current: None,
            left_out,
            llama_restarts: 0,
            gpu_ms: 0,
            run_ms: 0,
            active_clock: true,
            elapsed_ms: 0,
            restart_log: vec![],
            crop_errors: job.crops[..3].iter().map(|c| c.id.clone()).collect(),
            discarded_tokens: BTreeMap::new(),
        };
        cp.save(&slot).unwrap();
        run_slot_with(&slot, None, Some(Duration::from_secs(600))).unwrap();
        assert!(!slot.join(TEMPORARY_EXIT_FILE).exists());
        let (result, readings, diag) = read_result(&slot);
        assert_eq!(result.outcome, outcome, "{left_out}: {diag}");
        let failed = outcome == Outcome::Failed;
        assert_eq!(readings.refused.len(), if failed { 3 } else { 4 });
        assert_eq!(diag.contains("left out 2 crops of the 2 it may"), failed);
        for f in [RESULT_FILE, FINISH_FILE] {
            std::fs::remove_file(slot.join(f)).unwrap();
        }
    }
}

/// The crop after one that kept killing the server is read by a new server, so that a blank one is
/// believed.
#[test]
fn a_blank_crop_after_one_left_out_for_crashing_is_read() {
    const WIDE: usize = 285;
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    let (_tmp, slot, state) = staged("text");
    let job = crate::test_support::write_precut_unit(&slot, 9, WIDE);
    let blank = (POISON_STUB.replace("\"a reading\"", "\"\""))
        .replace("\"completion_tokens\": 3", "\"completion_tokens\": 0");
    poison(&slot, &state, &job.crops[WIDE], &blank);
    let cp = QwenCheckpoint {
        v: VERSION,
        job_id: job.id.clone(),
        engine: job.engine.clone(),
        model: "qwen3-vl-2b-q8".into(),
        device: "cpu".into(),
        readings: (job.crops[..WIDE].iter())
            .map(|c| Reading {
                id: c.id.clone(),
                ms: 1,
                text: "kept reading".into(),
                tokens: 2,
            })
            .collect(),
        generation_metadata: BTreeMap::new(),
        temporary_exits: MAX_TEMPORARY_EXITS,
        crop_exits: BTreeMap::from([(job.crops[WIDE].id.clone(), MAX_TEMPORARY_EXITS)]),
        current: None,
        left_out: 0,
        llama_restarts: 0,
        gpu_ms: 0,
        run_ms: 0,
        active_clock: true,
        elapsed_ms: 0,
        restart_log: vec![],
        crop_errors: vec![],
        discarded_tokens: BTreeMap::new(),
    };
    cp.save(&slot).unwrap();
    run_slot_with(&slot, None, Some(Duration::from_secs(600))).unwrap();
    assert!(!slot.join(TEMPORARY_EXIT_FILE).exists());
    let (result, readings, diag) = read_result(&slot);
    assert_eq!(result.outcome, Outcome::Ok, "{diag}");
    assert_eq!(readings.refused, [job.crops[WIDE].id.clone()]);
    assert_eq!(readings.readings.len(), 287);
    assert!(readings.readings[WIDE..].iter().all(|r| r.text.is_empty()));
    // Three servers died at the crop, and one read the rest.
    let log = read_state(&state, "log");
    assert_eq!(log.matches("launch").count(), 4);
    assert_eq!(log.matches("request").count(), 3 + 2);
}

/// The exits at a crop are counted, not read from notes that newer ones push out, and the notes
/// of a checkpoint that has no count still do.
#[test]
fn exits_at_a_crop_are_counted_after_their_notes_are_gone() {
    let tmp = tempfile::tempdir().unwrap();
    let job = write_qwen_unit(tmp.path());
    let id = job.crops[0].id.as_str();
    let mut cp = QwenCheckpoint {
        v: VERSION,
        job_id: job.id.clone(),
        engine: job.engine.clone(),
        model: "m".into(),
        device: "cpu".into(),
        readings: vec![],
        generation_metadata: BTreeMap::new(),
        temporary_exits: 0,
        crop_exits: Default::default(),
        current: None,
        left_out: 0,
        llama_restarts: 0,
        gpu_ms: 0,
        run_ms: 0,
        active_clock: true,
        elapsed_ms: 0,
        restart_log: vec![],
        crop_errors: vec![],
        discarded_tokens: BTreeMap::new(),
    };
    // As an app version up to 1.23 wrote it.
    cp.log_note(&format!("{id}: temporary exit 1"));
    cp.temporary_exits = 1;
    cp.save(tmp.path()).unwrap();
    let text = std::fs::read_to_string(tmp.path().join(CHECKPOINT_FILE)).unwrap();
    assert!(!text.contains("crop_exits") && !text.contains("left_out"));
    assert!(!text.contains("\"current\""));

    let broke = anyhow::anyhow!("the connection broke");
    for _ in 2..=MAX_TEMPORARY_EXITS {
        let mut cp = QwenCheckpoint::load_valid(tmp.path(), &job, "m", "cpu").unwrap();
        let end = give_up(tmp.path(), &mut cp, &mut Diag::new(), id, &broke, 24, 8);
        assert_eq!(end, GaveUp::Restarting);
        for n in 0..crate::checkpoint::MAX_RESTART_NOTES {
            cp.log_note(&format!("{SERVER_START_NOTE}temporary exit {n}"));
        }
        cp.save(tmp.path()).unwrap();
    }
    let mut cp = QwenCheckpoint::load_valid(tmp.path(), &job, "m", "cpu").unwrap();
    assert_eq!(cp.exits_at(id), MAX_TEMPORARY_EXITS);
    let end = give_up(tmp.path(), &mut cp, &mut Diag::new(), id, &broke, 24, 8);
    assert_eq!(end, GaveUp::CropAlone);
}

fn tell(slot: &Path, message: &str) {
    use usnm_ocr_quality::slot::{write_mmap_channel, MMAP_FILE, PROCESS_CONTROL_REQUEST_OFFSET};
    write_mmap_channel(
        &slot.join(MMAP_FILE),
        PROCESS_CONTROL_REQUEST_OFFSET,
        message,
    )
    .unwrap();
}

/// Ends the task if the thread that steers it panics, or the test would wait for ever.
struct QuitOnPanic<'a>(&'a Path);

impl Drop for QuitOnPanic<'_> {
    fn drop(&mut self) {
        if std::thread::panicking() {
            tell(self.0, "<quit/>");
        }
    }
}

/// Waits until `done` holds, for at most 20 seconds.
fn wait_for(what: &str, done: impl Fn() -> bool) {
    let from = Instant::now();
    while !done() {
        assert!(from.elapsed() < Duration::from_secs(20), "{what}");
        std::thread::sleep(Duration::from_millis(20));
    }
}

/// [`POISON_STUB`] that never answers the poison crop instead of dying at it.
fn hang_stub() -> String {
    POISON_STUB
        .replace("os._exit(1)", "time.sleep(600)")
        .replace("json, os, sys", "json, os, sys, time")
}

/// BOINC suspends the task while a request hangs: what was read is saved then, and the crop gets
/// no more time than it had left.
#[test]
fn a_suspension_during_a_hung_request_saves_the_readings_and_grants_no_time() {
    const WIDE: usize = 5;
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    let (_tmp, slot, state) = staged("text");
    let job = crate::test_support::write_precut_unit(&slot, 9, WIDE);
    poison(&slot, &state, &job.crops[WIDE], &hang_stub());
    tell(&slot, "<resume/>");
    let log = || read_state(&state, "log");
    crate::retry::TEST_CROP_TIME_LIMIT.set(Some(Duration::from_secs(4)));
    // Longer between writes than a try lasts before each suspension, and no write for the time.
    crate::checkpoint::TEST_SAVE_EVERY.set(Some((Duration::from_secs(2), HOUR)));
    std::thread::scope(|s| {
        s.spawn(|| {
            let _quit = QuitOnPanic(&slot);
            wait_for("the hung request", || {
                log().matches("request").count() > WIDE
            });
            for n in 1..=3 {
                std::thread::sleep(Duration::from_millis(800));
                tell(&slot, "<suspend/>");
                wait_for("the readings and the crop's time in the checkpoint", || {
                    QwenCheckpoint::load_valid(&slot, &job, "qwen3-vl-2b-q8", "cpu").is_some_and(
                        |cp| {
                            let spent = cp.current.map_or(0, |c| c.spent_ms);
                            cp.readings.len() == WIDE && spent >= n * 700 && cp.elapsed_ms >= spent
                        },
                    )
                });
                // Longer than the crop's limit: none of it counts.
                std::thread::sleep(Duration::from_millis(4_500));
                assert_eq!(log().matches("launch").count(), 1);
                tell(&slot, "<resume/>");
            }
            // 2.4 of the 4 seconds are gone, so the second server follows soon.
            let resumed = Instant::now();
            wait_for("the second try", || log().matches("launch").count() > 1);
            assert!(resumed.elapsed() < Duration::from_millis(3_800));
        });
        run_slot_with(&slot, None, Some(Duration::from_secs(600))).unwrap();
    });
    crate::retry::TEST_CROP_TIME_LIMIT.set(None);
    crate::checkpoint::TEST_SAVE_EVERY.set(None);
    let (result, readings, _) = read_result(&slot);
    assert_eq!(result.outcome, Outcome::Ok);
    assert_eq!(readings.refused, [job.crops[WIDE].id.clone()]);
    // The hung crop was asked for twice, whatever the suspensions.
    assert_eq!(log().matches("request").count(), 287 + 2);
}

const HOUR: Duration = Duration::from_secs(3_600);

/// The computer loses power while a request hangs: the checkpoint then on disk has the crops read
/// before it and nearly all the time the hung crop used, so the next run does not start that again.
#[test]
fn a_hung_requests_time_is_saved_while_it_runs() {
    const WIDE: usize = 3;
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    let (_tmp, slot, state) = staged("text");
    let job = crate::test_support::write_precut_unit(&slot, 9, WIDE);
    poison(&slot, &state, &job.crops[WIDE], &hang_stub());
    tell(&slot, "<resume/>");
    crate::retry::TEST_CROP_TIME_LIMIT.set(Some(HOUR));
    let every = Duration::from_millis(200);
    crate::checkpoint::TEST_SAVE_EVERY.set(Some((every, every)));
    let load = || QwenCheckpoint::load_valid(&slot, &job, "qwen3-vl-2b-q8", "cpu");
    let on_disk = std::thread::scope(|s| {
        let steer = s.spawn(|| {
            let _quit = QuitOnPanic(&slot);
            wait_for("the time of the hung request", || {
                load()
                    .and_then(|cp| cp.current)
                    .is_some_and(|c| c.spent_ms >= 1_500)
            });
            let on_disk = std::fs::read(slot.join(CHECKPOINT_FILE)).unwrap();
            tell(&slot, "<quit/>");
            on_disk
        });
        run_slot_with(&slot, None, Some(HOUR)).unwrap();
        steer.join().unwrap()
    });
    // What the end of the task wrote is lost with the power.
    std::fs::write(slot.join(CHECKPOINT_FILE), on_disk).unwrap();
    let cp = load().unwrap();
    assert_eq!(cp.readings.len(), WIDE);
    assert_eq!(cp.current.as_ref().unwrap().id, job.crops[WIDE].id);
    assert!(cp.elapsed_ms >= 1_500, "{}", cp.elapsed_ms);

    // With that time used up, the next run is done with the first try at once.
    crate::retry::TEST_CROP_TIME_LIMIT.set(Some(Duration::from_millis(1_500)));
    tell(&slot, "<resume/>");
    run_slot_with(&slot, None, Some(HOUR)).unwrap();
    crate::retry::TEST_CROP_TIME_LIMIT.set(None);
    crate::checkpoint::TEST_SAVE_EVERY.set(None);
    let (result, readings, _) = read_result(&slot);
    assert_eq!(result.outcome, Outcome::Ok);
    assert_eq!(readings.refused, [job.crops[WIDE].id.clone()]);
}

/// No server is started again when the crop that hung was the unit's last.
#[test]
fn no_server_is_started_after_the_last_crop() {
    const WIDE: usize = 287;
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    let (_tmp, slot, state) = staged("text");
    let job = crate::test_support::write_precut_unit(&slot, 9, WIDE);
    assert_eq!(job.crops.len(), WIDE + 1);
    poison(&slot, &state, &job.crops[WIDE], &hang_stub());
    crate::retry::TEST_CROP_TIME_LIMIT.set(Some(Duration::from_secs(5)));
    run_slot_with(&slot, None, Some(Duration::from_secs(600))).unwrap();
    crate::retry::TEST_CROP_TIME_LIMIT.set(None);
    let (result, readings, _) = read_result(&slot);
    assert_eq!(result.outcome, Outcome::Ok);
    assert_eq!(readings.readings.len(), WIDE);
    assert_eq!(readings.refused, [job.crops[WIDE].id.clone()]);
    // One server for the unit and one for the crop's second try.
    assert_eq!(read_state(&state, "log").matches("launch").count(), 2);
}

/// The checkpoint is there until the result is: a task that ends in between loses no reading.
#[test]
fn the_checkpoint_is_kept_until_the_result_is_written() {
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    let (_tmp, slot, state) = staged("text");
    let job = write_qwen_unit(&slot);
    // BOINC's link to the output file leads through a plain file: it cannot be written.
    std::fs::write(slot.join("blocked"), "").unwrap();
    let link = "<soft_link>blocked/readings.json</soft_link>\n";
    std::fs::write(slot.join(READINGS_FILE), link).unwrap();
    run_slot_with(&slot, None, Some(Duration::from_secs(120))).unwrap_err();
    let cp = QwenCheckpoint::load_valid(&slot, &job, "qwen3-vl-2b-q8", "cpu").unwrap();
    assert_eq!(cp.readings.len(), job.crops.len());

    std::fs::remove_file(slot.join(READINGS_FILE)).unwrap();
    let before = launches(&state);
    run_slot_with(&slot, None, Some(Duration::from_secs(120))).unwrap();
    let (result, readings, _) = read_result(&slot);
    assert_eq!(result.outcome, Outcome::Ok);
    assert_eq!(readings.readings, cp.readings);
    // Nothing was left to ask a server.
    assert_eq!(launches(&state), before);
    assert!(!slot.join(CHECKPOINT_FILE).exists());
}

/// A task that BOINC stops keeps the time it spent on a crop it did not finish.
#[test]
fn a_task_stopped_during_a_crop_saves_the_time_it_spent_on_it() {
    const WIDE: usize = 1;
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    let (_tmp, slot, state) = staged("text");
    let job = crate::test_support::write_precut_unit(&slot, 9, WIDE);
    poison(&slot, &state, &job.crops[WIDE], &hang_stub());
    tell(&slot, "<resume/>");
    std::thread::scope(|s| {
        s.spawn(|| {
            wait_for("the hung request", || {
                read_state(&state, "log").matches("request").count() > WIDE
            });
            std::thread::sleep(Duration::from_millis(2_500));
            tell(&slot, "<quit/>");
        });
        run_slot_with(&slot, None, Some(Duration::from_secs(600))).unwrap();
    });
    let cp = QwenCheckpoint::load_valid(&slot, &job, "qwen3-vl-2b-q8", "cpu").unwrap();
    assert_eq!(cp.readings.len(), WIDE);
    assert!(cp.elapsed_ms >= 2_400, "{}", cp.elapsed_ms);
}

/// BOINC ends the task again and again while a crop hangs: the crop's time and its hangs count over
/// all those runs, so it is left out in the end.
#[test]
fn a_crop_that_hangs_is_left_out_however_often_the_task_is_ended() {
    const WIDE: usize = 1;
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    let (_tmp, slot, state) = staged("text");
    let job = crate::test_support::write_precut_unit(&slot, 9, WIDE);
    poison(&slot, &state, &job.crops[WIDE], &hang_stub());
    crate::retry::TEST_CROP_TIME_LIMIT.set(Some(Duration::from_secs(6)));
    let requests = || read_state(&state, "log").matches("request").count();
    // Runs the task until `n` requests were sent in all and 2.5 seconds more have passed.
    let run_until = |n: usize| {
        tell(&slot, "<resume/>");
        std::thread::scope(|s| {
            s.spawn(|| {
                let _quit = QuitOnPanic(&slot);
                wait_for("the hung request", || requests() >= n);
                std::thread::sleep(Duration::from_millis(2_500));
                tell(&slot, "<quit/>");
            });
            run_slot_with(&slot, None, Some(Duration::from_secs(600))).unwrap();
        });
        let cp = QwenCheckpoint::load_valid(&slot, &job, "qwen3-vl-2b-q8", "cpu").unwrap();
        assert_eq!(cp.readings.len(), WIDE);
        let current = cp.current.unwrap();
        assert_eq!(current.id, job.crops[WIDE].id);
        current
    };
    std::fs::write(state.join("log"), "").unwrap();
    let first = run_until(2);
    assert!((2_400..6_000).contains(&first.spent_ms), "{first:?}");
    let second = run_until(3);
    assert!(second.spent_ms >= first.spent_ms + 2_400, "{second:?}");
    assert_eq!(second.hangs, 0);
    // The rest of the limit passes, and the second try on a new server is cut short.
    let third = run_until(5);
    assert!((2_400..6_000).contains(&third.spent_ms), "{third:?}");
    assert_eq!(third.hangs, 1);

    // What is left of the second try ends it.
    tell(&slot, "<resume/>");
    run_slot_with(&slot, None, Some(Duration::from_secs(600))).unwrap();
    crate::retry::TEST_CROP_TIME_LIMIT.set(None);
    let (result, readings, _) = read_result(&slot);
    assert_eq!(result.outcome, Outcome::Ok);
    assert_eq!(readings.refused, [job.crops[WIDE].id.clone()]);
    assert_eq!(requests(), 5 + 1 + 286);
}

/// A task that had read everything before it was ended gives its result from the checkpoint,
/// though its server no longer starts: a unit read crop by crop and a page-mode one.
#[test]
fn a_complete_checkpoint_needs_no_server() {
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    let (_a, crops, _) = staged("text");
    write_qwen_unit(&crops);
    let (_b, page, _) = staged_page("long", 9, 3);
    for (slot, read, refused) in [(crops, 2, 0), (page, 8, 1)] {
        // BOINC's link to the output file leads through a plain file: it cannot be written.
        std::fs::write(slot.join("blocked"), "").unwrap();
        let link = "<soft_link>blocked/readings.json</soft_link>\n";
        std::fs::write(slot.join(READINGS_FILE), link).unwrap();
        run_slot_with(&slot, None, Some(Duration::from_secs(120))).unwrap_err();
        std::fs::remove_file(slot.join(READINGS_FILE)).unwrap();

        let broken = "#!/bin/sh\necho no device >&2\nexit 1\n";
        usnm_test_support::write_executable(slot.join("llama-server"), broken).unwrap();
        run_slot_with(&slot, None, Some(Duration::from_secs(120))).unwrap();
        let (result, readings, diag) = read_result(&slot);
        assert_eq!(result.outcome, Outcome::Ok);
        assert_eq!(
            (readings.readings.len(), readings.refused.len()),
            (read, refused)
        );
        let bytes = std::fs::read(slot.join(READINGS_FILE)).unwrap();
        result.check(&bytes, diag.as_bytes()).unwrap();
        assert!(!slot.join(TEMPORARY_EXIT_FILE).exists());
    }
}

/// Regions that finish soon after another are written together, and none is missing at the end.
#[test]
fn page_mode_does_not_write_the_checkpoint_for_every_region() {
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    // One region at a time, of which the last in reading order is over its budget.
    let (_tmp, slot, _) = staged_page("long", 9, 1);
    let blocked = slot.join("blocked");
    std::fs::write(&blocked, "").unwrap();
    let link = "<soft_link>blocked/readings.json</soft_link>\n";
    std::fs::write(slot.join(READINGS_FILE), link).unwrap();
    crate::checkpoint::TEST_SAVE_EVERY.set(Some((HOUR, HOUR)));
    let done = std::sync::atomic::AtomicBool::new(false);
    let seen = std::thread::scope(|s| {
        let watch = s.spawn(|| {
            let mut seen = std::collections::BTreeSet::new();
            while !done.load(std::sync::atomic::Ordering::SeqCst) {
                seen.extend(
                    page_checkpoint(&slot).map(|cp| cp.readings.len() + cp.crop_errors.len()),
                );
                std::thread::sleep(Duration::from_millis(10));
            }
            seen
        });
        let end = run_slot_with(&slot, None, Some(Duration::from_secs(120)));
        done.store(true, std::sync::atomic::Ordering::SeqCst);
        end.unwrap_err();
        watch.join().unwrap()
    });
    crate::checkpoint::TEST_SAVE_EVERY.set(None);
    // The first region finished is written at once; the eight after it wait for the end.
    assert!(seen.is_subset(&[1, 9].into()), "{seen:?}");
    let cp = page_checkpoint(&slot).unwrap();
    assert_eq!((cp.readings.len(), cp.crop_errors.len()), (8, 1));
}

/// A resumed task whose server does not start asks to be restarted and keeps what it has read,
/// three times in a row. One that has read nothing fails at once, as before.
#[test]
fn a_resumed_task_whose_server_does_not_start_keeps_its_readings() {
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    let (_tmp, slot, state) = staged("text");
    let job = write_qwen_unit(&slot);
    let good = std::fs::read(slot.join("llama-server")).unwrap();
    let broken = "#!/bin/sh\nsleep 0.1\necho no device >&2\nexit 1\n";
    let run = || run_slot_with(&slot, None, Some(Duration::from_secs(120))).unwrap();
    let load = || QwenCheckpoint::load_valid(&slot, &job, "qwen3-vl-2b-q8", "cpu").unwrap();
    usnm_test_support::write_executable(slot.join("llama-server"), broken).unwrap();
    run();
    assert!(!slot.join(TEMPORARY_EXIT_FILE).exists());
    assert_eq!(read_result(&slot).0.outcome, Outcome::Failed);

    let clean = || {
        for f in [RESULT_FILE, FINISH_FILE, TEMPORARY_EXIT_FILE] {
            let _ = std::fs::remove_file(slot.join(f));
        }
    };
    let cp = QwenCheckpoint {
        v: VERSION,
        job_id: job.id.clone(),
        engine: job.engine.clone(),
        model: "qwen3-vl-2b-q8".into(),
        device: "cpu".into(),
        readings: vec![Reading {
            id: job.crops[0].id.clone(),
            ms: 1,
            text: "kept reading".into(),
            tokens: 2,
        }],
        generation_metadata: BTreeMap::new(),
        temporary_exits: 0,
        crop_exits: Default::default(),
        current: None,
        left_out: 0,
        llama_restarts: 0,
        gpu_ms: 0,
        run_ms: 0,
        active_clock: true,
        elapsed_ms: 0,
        restart_log: vec![],
        crop_errors: vec![],
        discarded_tokens: BTreeMap::new(),
    };
    cp.save(&slot).unwrap();
    for exit in 1..=MAX_TEMPORARY_EXITS {
        clean();
        run();
        let t = std::fs::read_to_string(slot.join(TEMPORARY_EXIT_FILE)).unwrap();
        assert!(t.contains(&format!("({exit}/3)")), "{t}");
        assert!(!slot.join(RESULT_FILE).exists() && !slot.join(FINISH_FILE).exists());
        let saved = load();
        assert_eq!(saved.readings[0].text, "kept reading");
        // Each failed start's GPU time is kept for the next run.
        assert!(saved.gpu_ms + saved.run_ms >= 100 * u64::from(exit));
    }
    clean();
    run();
    assert!(!slot.join(TEMPORARY_EXIT_FILE).exists());
    assert_eq!(read_result(&slot).0.outcome, Outcome::Failed);

    // One that starts in time goes on from the checkpoint.
    clean();
    cp.save(&slot).unwrap();
    run();
    clean();
    // The stub counts this launch as a restarted one, which answers every crop.
    std::fs::write(state.join("launches"), "1").unwrap();
    usnm_test_support::write_executable(slot.join("llama-server"), good).unwrap();
    run();
    let (result, readings, diag) = read_result(&slot);
    assert_eq!(result.outcome, Outcome::Ok);
    let texts: Vec<_> = readings.readings.iter().map(|r| r.text.as_str()).collect();
    assert_eq!(texts, ["kept reading", "real text"]);
    assert!(diag.contains("server start: temporary exit 1"), "{diag}");
    assert!(diag.contains("the server started"), "{diag}");
}

/// 1,920 crops, of which the 1,901st kills the server each time it is sent: the crops before it
/// are read once, the task restarts three times for it, and the unit then ends without it.
#[test]
fn a_unit_of_1920_crops_loses_only_the_crop_that_keeps_killing_the_server() {
    const WIDE: usize = 1900;
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    let (_tmp, slot, state) = staged("text");
    let job = crate::test_support::write_precut_unit(&slot, 60, WIDE);
    assert_eq!(job.crops.len(), 1920);
    poison(&slot, &state, &job.crops[WIDE], POISON_STUB);

    for exit in 1..=MAX_TEMPORARY_EXITS {
        run_slot_with(&slot, None, Some(Duration::from_secs(600))).unwrap();
        let t = std::fs::read_to_string(slot.join(TEMPORARY_EXIT_FILE)).unwrap();
        assert!(t.contains(&format!("({exit}/24)")), "{t}");
        let cp = QwenCheckpoint::load_valid(&slot, &job, "qwen3-vl-2b-q8", "cpu").unwrap();
        assert_eq!(cp.readings.len(), WIDE, "nothing read is lost");
        assert!(cp.elapsed_ms > 0);
    }
    run_slot_with(&slot, None, Some(Duration::from_secs(600))).unwrap();
    assert!(!slot.join(TEMPORARY_EXIT_FILE).exists());
    let result: ResultManifest =
        serde_json::from_slice(&std::fs::read(slot.join(RESULT_FILE)).unwrap()).unwrap();
    assert_eq!(result.outcome, Outcome::Ok);
    let diag = std::fs::read(slot.join(DIAG_FILE)).unwrap();
    let readings = result
        .check(&std::fs::read(slot.join(READINGS_FILE)).unwrap(), &diag)
        .unwrap();
    assert_eq!(readings.readings.len(), 1919);
    assert_eq!(readings.refused, [job.crops[WIDE].id.clone()]);
    assert_eq!(
        readings.diag[usnm_ocr_contract::qwen::LOOP_BITS_KEY].len(),
        480
    );
    // The generation records are cut short, not what follows them.
    let diag = String::from_utf8(diag).unwrap();
    assert!(diag.contains("more crops left out, no room"));
    assert!(diag.contains("== llama-server restarts (whole task)"));
    assert!(!diag.contains("[diagnostics cut at the size limit]"));
    // Three tries at the crop in each of the four runs, every other crop once.
    let log = std::fs::read_to_string(state.join("log")).unwrap();
    assert_eq!(log.matches("request").count(), 1919 + 4 * 3);
    assert!(!slot.join(CHECKPOINT_FILE).exists());
}

/// The time limit counts what earlier runs of the task used.
#[test]
fn a_resumed_task_goes_on_with_the_time_it_had_left() {
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    let (_tmp, slot, state) = staged("text");
    let job = write_qwen_unit(&slot);
    let cp = |elapsed_ms| QwenCheckpoint {
        v: VERSION,
        job_id: job.id.clone(),
        engine: job.engine.clone(),
        model: "qwen3-vl-2b-q8".into(),
        device: "cpu".into(),
        readings: vec![],
        generation_metadata: BTreeMap::new(),
        temporary_exits: 0,
        crop_exits: Default::default(),
        current: None,
        left_out: 0,
        llama_restarts: 0,
        gpu_ms: 0,
        run_ms: 0,
        active_clock: true,
        elapsed_ms,
        restart_log: vec![],
        crop_errors: vec![],
        discarded_tokens: BTreeMap::new(),
    };
    for (elapsed_ms, outcome) in [(120_000, Outcome::Timeout), (1_000, Outcome::Ok)] {
        let _ = std::fs::remove_file(state.join("launches"));
        cp(elapsed_ms).save(&slot).unwrap();
        run_slot_with(&slot, None, Some(Duration::from_secs(120))).unwrap();
        let result: ResultManifest =
            serde_json::from_slice(&std::fs::read(slot.join(RESULT_FILE)).unwrap()).unwrap();
        assert_eq!(result.outcome, outcome, "{elapsed_ms}");
        // No server is loaded for a task that has no time left.
        let started = state.join("launches").exists();
        assert_eq!(started, outcome == Outcome::Ok, "{elapsed_ms}");
    }
}

/// Fails its first launch as a server whose port was taken between the client choosing it and
/// the server binding it does, then runs `llama-server.stub` with the same arguments.
const PORT_TAKEN_WRAPPER: &str = r#"#!/usr/bin/env python3
import os, sys
marker = os.path.join("__STATE__", "port-taken")
if not os.path.exists(marker):
    open(marker, "w").close()
    sys.stderr.write("OSError: [Errno 98] Address already in use\n")
    sys.exit(1)
stub = os.path.join(os.path.dirname(os.path.abspath(__file__)), "llama-server.stub")
os.execv(stub, [stub] + sys.argv[1:])
"#;

#[test]
fn a_server_whose_port_was_taken_starts_again_on_another_port() {
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    let (_tmp, slot, state) = staged("text");
    std::fs::rename(slot.join("llama-server"), slot.join("llama-server.stub")).unwrap();
    let bin = slot.join("llama-server");
    usnm_test_support::write_executable(
        &bin,
        PORT_TAKEN_WRAPPER.replace("__STATE__", &state.to_string_lossy()),
    )
    .unwrap();
    run_slot_with(&slot, None, Some(Duration::from_secs(120))).unwrap();
    // The failed bind costs no temporary exit and no crop retry: the unit reads as if it had
    // not happened, with the stub's own crash and restart (#1919) as the only restart.
    assert!(state.join("port-taken").exists());
    assert!(!slot.join(TEMPORARY_EXIT_FILE).exists());
    let result: ResultManifest =
        serde_json::from_slice(&std::fs::read(slot.join(RESULT_FILE)).unwrap()).unwrap();
    assert_eq!(result.outcome, Outcome::Ok);
    let readings: Readings =
        serde_json::from_slice(&std::fs::read(slot.join(READINGS_FILE)).unwrap()).unwrap();
    let texts: Vec<_> = readings.readings.iter().map(|r| r.text.as_str()).collect();
    assert_eq!(texts, ["first reading", "real text"]);
    assert_eq!(launches(&state), 2);
}

/// A stand-in for page mode. `__MODE__` is `ok` (every request answers after 0.3 s, and the most
/// requests in flight at once is kept), `oom` (a launch with more than 2 slots dies out of
/// memory before it is ready), `crash_blank` or `crash_text` (the first launch dies with
/// requests in flight; the later ones answer blank or with text), `long` (the third request's
/// answer is far longer than any region's LoC text), `hang` (the third request gets none) or `huge` (the third request's answer is
/// about twice the 8 KiB a reading may be at all).
const PAGE_STUB: &str = r#"#!/usr/bin/env python3
import http.server, json, os, sys, threading, time
state, mode = "__STATE__", "__MODE__"
port = int(sys.argv[sys.argv.index("--port") + 1])
# A port that another process took ends the stub here, before it counts as launched.
server = http.server.ThreadingHTTPServer(("127.0.0.1", port), http.server.BaseHTTPRequestHandler)
parallel = int(sys.argv[sys.argv.index("--parallel") + 1])
launch_file = os.path.join(state, "launches")
n = int(open(launch_file).read()) + 1 if os.path.exists(launch_file) else 1
open(launch_file, "w").write(str(n))
open(os.path.join(state, "args"), "a").write(" ".join(sys.argv[1:]) + "\n")
if mode == "oom" and parallel > 2:
    sys.stderr.write("ggml_vulkan: Device memory allocation failed: out of memory\n")
    sys.exit(1)
lock = threading.Lock()
flight = 0
served = 0

class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def do_GET(self):
        self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers()
        self.wfile.write(b"ok")
    def do_POST(self):
        global flight, served
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        with lock:
            flight += 1
            served += 1
            mine = served
            open(os.path.join(state, "requests"), "a").write(".")
            peak_file = os.path.join(state, "peak")
            peak = int(open(peak_file).read()) if os.path.exists(peak_file) else 0
            if flight > peak:
                open(peak_file, "w").write(str(flight))
        if mode.startswith("crash") and n == 1 and mine == 3:
            time.sleep(0.3)
            os._exit(1)
        time.sleep(600 if mode == "hang" and mine == 3 else 0.3)
        blank = mode == "crash_blank" and n > 1
        text, tokens = ("", 0) if blank else ("region text", 4)
        if mode == "long" and mine == 3:
            text, tokens = " ".join("word%d" % i for i in range(120)), 240
        if mode == "huge" and mine == 3:
            text, tokens = " ".join("word%d" % i for i in range(2000)), 4000
        out = json.dumps({"choices": [{"message": {"content": text}, "finish_reason": "stop"}], "usage": {"completion_tokens": tokens}}).encode()
        with lock:
            flight -= 1
        self.send_response(200); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out))); self.send_header("Connection", "close"); self.end_headers()
        self.wfile.write(out)

server.RequestHandlerClass = H
server.serve_forever()
"#;

/// A staged page-mode unit of `regions` regions whose `llama-server` is [`PAGE_STUB`].
fn staged_page(mode: &str, regions: usize, slots: u32) -> (tempfile::TempDir, PathBuf, PathBuf) {
    let tmp = tempfile::tempdir().unwrap();
    let slot = tmp.path().join("slot");
    let state = tmp.path().join("stub-state");
    std::fs::create_dir_all(&state).unwrap();
    crate::test_support::write_page_unit(&slot, regions, Some(slots));
    std::fs::write(
        slot.join(crate::test_support::xiaomi_model().file),
        crate::test_support::FAKE_GGUF,
    )
    .unwrap();
    std::fs::write(
        slot.join(crate::test_support::xiaomi_model().mmproj),
        crate::test_support::FAKE_MMPROJ,
    )
    .unwrap();
    std::fs::write(
        slot.join("init_data.xml"),
        "<app_init_data><plan_class>mt_x08</plan_class></app_init_data>",
    )
    .unwrap();
    let script = PAGE_STUB
        .replace("__STATE__", &state.to_string_lossy())
        .replace("__MODE__", mode);
    let bin = slot.join("llama-server");
    usnm_test_support::write_executable(&bin, script).unwrap();
    (tmp, slot, state)
}

fn read_state(state: &Path, name: &str) -> String {
    std::fs::read_to_string(state.join(name)).unwrap_or_default()
}

fn page_readings(slot: &Path) -> Readings {
    serde_json::from_slice(&std::fs::read(slot.join(READINGS_FILE)).unwrap()).unwrap()
}

#[test]
fn page_mode_reads_regions_concurrently_on_one_server() {
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    let (_tmp, slot, state) = staged_page("ok", 9, 3);
    run_slot_with(&slot, None, Some(Duration::from_secs(120))).unwrap();
    assert_eq!(
        std::fs::read_to_string(slot.join(FINISH_FILE)).unwrap(),
        "0\n"
    );
    // One server, with three slots sharing a context three slots wide.
    assert_eq!(launches(&state), 1);
    let args = read_state(&state, "args");
    assert!(args.contains("--parallel 3 "), "{args}");
    assert!(args.contains("--ctx-size 24576 "), "{args}");
    assert!(args.contains("--cont-batching"), "{args}");
    // Three requests were in flight together, and never more.
    assert_eq!(read_state(&state, "peak"), "3");
    let readings = page_readings(&slot);
    assert_eq!(readings.outcome, Outcome::Ok);
    // All nine regions, reported in the unit's order whatever order they finished in.
    let ids: Vec<_> = readings.readings.iter().map(|r| r.id.clone()).collect();
    let want: Vec<_> = (0..9).map(|i| format!("r{i:03}")).collect();
    assert_eq!(ids, want);
    assert!(readings.readings.iter().all(|r| r.text == "region text"));
    for (k, v) in [
        ("slots", "3"),
        ("ctx_size", "24576"),
        ("page_mode", "1"),
        ("slots_forced", "true"),
    ] {
        assert_eq!(readings.diag[k], v, "{k}");
    }
    // The page's GPU time is the unit's whole load and read time.
    let result: ResultManifest =
        serde_json::from_slice(&std::fs::read(slot.join(RESULT_FILE)).unwrap()).unwrap();
    let ms: u64 = readings.diag["gpu_ms_by_page"]
        .strip_prefix("0=")
        .unwrap()
        .parse()
        .unwrap();
    // It holds the whole load, which is timed from before the launch, and the whole read: nine
    // 0.3 s requests, three at a time, take 0.9 s at least (850 allows for rounding). The
    // manifest's engine time is not a lower bound: it stops later, after the checkpoint is
    // written, and a loaded CI runner put 109 ms between the two (8 Dec 2026, #2405).
    assert!(
        ms >= result.load_ms + 850,
        "{ms} against load {}",
        result.load_ms
    );
    assert!(ms < result.load_ms + result.engine_ms + 3000, "{ms}");
    // Concurrency is proven by the stub's peak of three requests in flight (above), not by
    // timing: a loaded CI runner took 2452 ms here (29 Nov 2026), against about 900 ms ideal.
    // This only checks that nothing stalled: nine 0.3 s requests in a row, plus margin.
    assert!(result.engine_ms < 9 * 300 + 5000, "{}", result.engine_ms);
    let diag = std::fs::read_to_string(slot.join(DIAG_FILE)).unwrap();
    assert!(diag.contains("r008 block=P1_TB00008"), "{diag}");
    // The result passes the server's own checks.
    result
        .check(
            &std::fs::read(slot.join(READINGS_FILE)).unwrap(),
            diag.as_bytes(),
        )
        .unwrap();
}

fn page_checkpoint(slot: &Path) -> Option<QwenCheckpoint> {
    let job: Job = serde_json::from_slice(&std::fs::read(slot.join(JOB_FILE)).unwrap()).unwrap();
    QwenCheckpoint::load_valid(slot, &job, &crate::test_support::xiaomi_model().name, "cpu")
}

/// Time BOINC has the task suspended is not time the page's deadline or its GPU cost counts.
#[test]
fn page_mode_does_not_count_a_suspension() {
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    const DEADLINE: Duration = Duration::from_secs(8);
    let (_tmp, slot, state) = staged_page("ok", 9, 1);
    tell(&slot, "<resume/>");
    std::thread::scope(|s| {
        s.spawn(|| {
            let _quit = QuitOnPanic(&slot);
            wait_for("a region", || {
                page_checkpoint(&slot).is_some_and(|cp| !cp.readings.is_empty())
            });
            tell(&slot, "<suspend/>");
            std::thread::sleep(DEADLINE + Duration::from_secs(1));
            tell(&slot, "<resume/>");
        });
        run_slot_with(&slot, None, Some(DEADLINE)).unwrap();
    });
    let readings = page_readings(&slot);
    assert_eq!(readings.outcome, Outcome::Ok);
    assert_eq!(readings.readings.len(), 9);
    assert_eq!(launches(&state), 1);
    let (result, ..) = read_result(&slot);
    assert_eq!(readings.diag["gpu_ms_clock"], "active");
    let gpu = readings.diag["gpu_ms_by_page"].strip_prefix("0=").unwrap();
    let gpu: u64 = gpu.parse().unwrap();
    assert!(gpu < result.load_ms + 8_500, "{gpu}");
}

/// Time an older app saved may have suspensions in it, so the result does not call it active.
#[test]
fn a_page_resumed_from_an_older_app_is_not_marked_active() {
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    // A checkpoint with no time in it yet has nothing of the older app's.
    for (gpu_ms, marker) in [(500, None), (0, Some("active"))] {
        let (_tmp, slot, _state) = staged_page("ok", 2, 1);
        let job: Job =
            serde_json::from_slice(&std::fs::read(slot.join(JOB_FILE)).unwrap()).unwrap();
        let cp = serde_json::json!({
            "v": VERSION, "job_id": job.id, "engine": job.engine,
            "model": crate::test_support::xiaomi_model().name, "device": "cpu",
            "readings": [], "gpu_ms": gpu_ms,
        });
        std::fs::write(slot.join(CHECKPOINT_FILE), cp.to_string()).unwrap();
        assert!(page_checkpoint(&slot).is_some());
        run_slot_with(&slot, None, None).unwrap();
        let readings = page_readings(&slot);
        assert_eq!(readings.outcome, Outcome::Ok);
        let got = readings.diag.get("gpu_ms_clock").map(String::as_str);
        assert_eq!(got, marker, "{gpu_ms}");
    }
}

/// The time a page-mode task used is saved while a request hangs, and a later run goes on from it.
#[test]
fn page_mode_counts_its_time_over_every_run() {
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    let (_tmp, slot, state) = staged_page("hang", 4, 1);
    tell(&slot, "<resume/>");
    let every = Duration::from_millis(200);
    crate::checkpoint::TEST_SAVE_EVERY.set(Some((every, every)));
    let on_disk = std::thread::scope(|s| {
        let steer = s.spawn(|| {
            let _quit = QuitOnPanic(&slot);
            wait_for("two regions", || {
                page_checkpoint(&slot).is_some_and(|cp| cp.readings.len() == 2)
            });
            let then = page_checkpoint(&slot).unwrap();
            wait_for("the time of the hung request", || {
                page_checkpoint(&slot).is_some_and(|cp| {
                    cp.elapsed_ms >= then.elapsed_ms + 1_500 && cp.run_ms >= then.run_ms + 1_500
                })
            });
            let on_disk = page_checkpoint(&slot).unwrap();
            tell(&slot, "<quit/>");
            on_disk
        });
        run_slot_with(&slot, None, Some(HOUR)).unwrap();
        steer.join().unwrap()
    });
    crate::checkpoint::TEST_SAVE_EVERY.set(None);
    assert!(!slot.join(RESULT_FILE).exists());
    assert!(page_checkpoint(&slot).unwrap().elapsed_ms >= on_disk.elapsed_ms);

    // A run whose earlier runs used the whole deadline reads nothing more.
    on_disk.save(&slot).unwrap();
    let requests = || read_state(&state, "requests").len();
    let (before, started) = (requests(), launches(&state));
    tell(&slot, "<resume/>");
    run_slot_with(&slot, None, Some(Duration::from_millis(on_disk.elapsed_ms))).unwrap();
    assert_eq!(read_result(&slot).0.outcome, Outcome::Timeout);
    assert_eq!((requests(), launches(&state)), (before, started));

    // A checkpoint of an app version that did not record the time is read, as with none used.
    let mut old = serde_json::to_value(&on_disk).unwrap();
    old.as_object_mut().unwrap().remove("elapsed_ms").unwrap();
    std::fs::write(slot.join(CHECKPOINT_FILE), old.to_string()).unwrap();
    run_slot_with(&slot, None, Some(Duration::from_secs(120))).unwrap();
    let (result, readings, _) = read_result(&slot);
    assert_eq!(result.outcome, Outcome::Ok);
    assert_eq!(readings.readings.len(), 4);
    assert_eq!(requests(), before + 2);
}

#[test]
fn page_mode_halves_the_slots_when_the_server_runs_out_of_memory() {
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    let (_tmp, slot, state) = staged_page("oom", 4, 8);
    run_slot_with(&slot, None, Some(Duration::from_secs(120))).unwrap();
    // 8 slots fail, 4 fail, 2 start.
    assert_eq!(launches(&state), 3);
    let args: Vec<_> = read_state(&state, "args")
        .lines()
        .map(|l| l.split_whitespace().collect::<Vec<_>>().join(" "))
        .collect();
    let parallel = |l: &str| {
        let w: Vec<_> = l.split(' ').collect();
        w[w.iter().position(|a| *a == "--parallel").unwrap() + 1].to_owned()
    };
    assert_eq!(
        args.iter().map(|l| parallel(l)).collect::<Vec<_>>(),
        ["8", "4", "2"]
    );
    assert!(args[2].contains("--ctx-size 16384"), "{}", args[2]);
    let readings = page_readings(&slot);
    assert_eq!(readings.outcome, Outcome::Ok);
    assert_eq!(readings.readings.len(), 4);
    assert_eq!(readings.diag["slots"], "2");
    assert_eq!(readings.diag["slots_planned"], "8");
    assert_eq!(readings.diag["slot_halvings"], "2");
    assert_eq!(readings.diag["ctx_size"], "16384");
    assert_eq!(read_state(&state, "peak"), "2");
}

#[test]
fn page_mode_counts_a_blank_reply_after_a_crash_as_a_failed_attempt() {
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    let (_tmp, slot, state) = staged_page("crash_blank", 6, 3);
    run_slot_with(&slot, None, Some(Duration::from_secs(120))).unwrap();
    // The server died with requests in flight and every replacement answered blank 200s: no
    // blank reading was kept, no result was written, and the client was asked to restart the task.
    let t = std::fs::read_to_string(slot.join(TEMPORARY_EXIT_FILE)).unwrap();
    assert!(t.contains(&format!("(1/{MAX_TEMPORARY_EXITS})")), "{t}");
    assert!(!slot.join(RESULT_FILE).exists());
    assert!(!slot.join(READINGS_FILE).exists());
    assert!(!slot.join(FINISH_FILE).exists());
    assert!(launches(&state) >= 2, "launches: {}", launches(&state));
    let cp: crate::checkpoint::QwenCheckpoint =
        serde_json::from_slice(&std::fs::read(slot.join(crate::CHECKPOINT_FILE)).unwrap()).unwrap();
    assert!(cp
        .readings
        .iter()
        .all(|r| !r.text.is_empty() && r.tokens > 0));
    assert!(cp.readings.len() < 6);
    // The run's GPU time is kept for the cost of the unit across restarts.
    assert!(cp.gpu_ms > 0);
    assert_eq!(cp.run_ms, 0);
}

#[test]
fn page_mode_finishes_after_a_crash_when_the_restarted_server_answers() {
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    let (_tmp, slot, state) = staged_page("crash_text", 6, 3);
    run_slot_with(&slot, None, Some(Duration::from_secs(120))).unwrap();
    assert!(!slot.join(TEMPORARY_EXIT_FILE).exists());
    assert_eq!(
        std::fs::read_to_string(slot.join(FINISH_FILE)).unwrap(),
        "0\n"
    );
    // The server was started again once, however many requests it dropped.
    assert_eq!(launches(&state), 2);
    let readings = page_readings(&slot);
    assert_eq!(readings.readings.len(), 6);
    assert!(readings.readings.iter().all(|r| r.text == "region text"));
}

#[test]
fn page_mode_fails_a_region_whose_reading_is_over_its_budget_and_reads_the_rest() {
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    let (_tmp, slot, state) = staged_page("long", 9, 3);
    let job: usnm_ocr_contract::qwen::Job =
        serde_json::from_slice(&std::fs::read(slot.join(JOB_FILE)).unwrap()).unwrap();
    // The longest region's LoC text is 45 bytes: none is sized for an answer of about 800 bytes.
    assert!(job.crops.iter().all(|c| job.reading_budget(c) < 200));
    run_slot_with(&slot, None, Some(Duration::from_secs(120))).unwrap();
    assert_eq!(
        std::fs::read_to_string(slot.join(FINISH_FILE)).unwrap(),
        "0\n"
    );
    assert_eq!(launches(&state), 1);
    // The unit finished: eight regions read, and the ninth listed as failed alone, with no
    // reading, cut or whole.
    let readings = page_readings(&slot);
    assert_eq!(readings.outcome, Outcome::Ok);
    assert_eq!(readings.readings.len(), 8);
    assert!(readings.readings.iter().all(|r| r.text == "region text"));
    assert_eq!(readings.refused.len(), 1);
    assert!(job.crops.iter().any(|c| c.id == readings.refused[0]));
    assert!(!readings
        .readings
        .iter()
        .any(|r| r.id == readings.refused[0]));
    assert_eq!(readings.diag["crop_errors"], "1");
    let diag = std::fs::read_to_string(slot.join(DIAG_FILE)).unwrap();
    assert!(diag.contains("reading over the region's budget"), "{diag}");
    assert!(
        diag.contains(&format!("{}: ", readings.refused[0])),
        "{diag}"
    );
    // The result passes the server's own checks.
    let result: ResultManifest =
        serde_json::from_slice(&std::fs::read(slot.join(RESULT_FILE)).unwrap()).unwrap();
    assert_eq!((result.read, result.crops), (8, 9));
    result
        .check(
            &std::fs::read(slot.join(READINGS_FILE)).unwrap(),
            diag.as_bytes(),
        )
        .unwrap();
}

#[test]
fn page_mode_fails_a_region_whose_reading_was_cut_at_the_size_limit() {
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    let (_tmp, slot, state) = staged_page("huge", 9, 3);
    // Every region has enough LoC text for the largest budget, 8 KiB, which is also where a
    // reading is cut: what is left of the oversized answer is within the budget by length.
    let mut job: usnm_ocr_contract::qwen::Job =
        serde_json::from_slice(&std::fs::read(slot.join(JOB_FILE)).unwrap()).unwrap();
    for crop in &mut job.crops {
        crop.loc_text = "word ".repeat(1000);
    }
    job.id = job.identity().unwrap();
    std::fs::write(
        slot.join(JOB_FILE),
        serde_json::to_vec_pretty(&job).unwrap(),
    )
    .unwrap();
    assert!(job
        .crops
        .iter()
        .all(|c| job.reading_budget(c) == usnm_ocr_contract::qwen::MAX_CROP_TEXT));
    run_slot_with(&slot, None, Some(Duration::from_secs(120))).unwrap();
    assert_eq!(
        std::fs::read_to_string(slot.join(FINISH_FILE)).unwrap(),
        "0\n"
    );
    assert_eq!(launches(&state), 1);
    // The cut answer is not stored as a reading: its region failed alone.
    let readings = page_readings(&slot);
    assert_eq!(readings.outcome, Outcome::Ok);
    assert_eq!(readings.readings.len(), 8);
    assert!(readings.readings.iter().all(|r| r.text == "region text"));
    assert_eq!(readings.refused.len(), 1);
    assert!(!readings
        .readings
        .iter()
        .any(|r| r.id == readings.refused[0]));
    let diag = std::fs::read_to_string(slot.join(DIAG_FILE)).unwrap();
    assert!(
        diag.contains(&format!(
            "{}: over 8192 bytes read, 8192 allowed",
            readings.refused[0]
        )),
        "{diag}"
    );
    let result: ResultManifest =
        serde_json::from_slice(&std::fs::read(slot.join(RESULT_FILE)).unwrap()).unwrap();
    assert_eq!((result.read, result.crops), (8, 9));
    result
        .check(
            &std::fs::read(slot.join(READINGS_FILE)).unwrap(),
            diag.as_bytes(),
        )
        .unwrap();
}

/// An app that is killed, crashes or gets a plain SIGTERM stops nothing itself. Its server must
/// still go at once, or it holds the GPU's memory and the restarted task finds the card full.
/// The app here is this test binary, started again to run only this test.
#[cfg(target_os = "linux")]
#[test]
fn the_server_dies_with_an_app_that_was_killed() {
    use std::os::unix::process::ExitStatusExt as _;
    const SLOT: &str = "USNM_TEST_KILLED_APP_SLOT";
    const NAME: &str = "stub_tests::the_server_dies_with_an_app_that_was_killed";
    const HANG_STUB: &str = r#"#!/usr/bin/env python3
import http.server, os, sys, time
port = int(sys.argv[sys.argv.index("--port") + 1])

class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def do_GET(self):
        self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers()
        self.wfile.write(b"ok")
    def do_POST(self):
        open("__STATE__/pid.new", "w").write(str(os.getpid()))
        os.rename("__STATE__/pid.new", "__STATE__/pid")
        time.sleep(120)

http.server.ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
"#;
    if let Some(slot) = std::env::var_os(SLOT) {
        let _ = run_slot_with(Path::new(&slot), None, Some(Duration::from_secs(600)));
        return;
    }
    if !python_available() {
        eprintln!("skipped: no python3");
        return;
    }
    // Gone, or a zombie that whoever inherited it has not reaped yet.
    let dead = |pid: &str| {
        std::fs::read_to_string(format!("/proc/{pid}/stat")).map_or(true, |stat| {
            stat.rsplit(')').next().unwrap().trim().starts_with('Z')
        })
    };
    let wait_for = |what: &str, limit: u64, done: &mut dyn FnMut() -> bool| {
        let started = std::time::Instant::now();
        while !done() {
            if started.elapsed() > Duration::from_secs(limit) {
                return Err(format!("no {what} within {limit} s"));
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        Ok(())
    };
    for signal in [rustix::process::Signal::KILL, rustix::process::Signal::TERM] {
        let (_tmp, slot, state) = staged("text");
        let script = HANG_STUB.replace("__STATE__", &state.to_string_lossy());
        usnm_test_support::write_executable(slot.join("llama-server"), script).unwrap();
        let mut app = Command::new(std::env::current_exe().unwrap())
            .args([NAME, "--exact", "--nocapture"])
            .env(SLOT, &slot)
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .unwrap();
        let reading = wait_for("request", 60, &mut || state.join("pid").exists());
        let alive = app.try_wait().unwrap().is_none();
        let app_pid = rustix::process::Pid::from_raw(app.id() as i32).unwrap();
        if alive {
            rustix::process::kill_process(app_pid, signal).unwrap();
        }
        let status = app.wait().unwrap();
        reading.unwrap();
        assert_eq!(status.signal(), Some(signal.as_raw()));
        let server = std::fs::read_to_string(state.join("pid")).unwrap();
        let ended = wait_for("end of the server", 10, &mut || dead(&server));
        if ended.is_err() {
            // Ours still: nothing has reaped it. Don't leave it behind a failed test.
            let pid = rustix::process::Pid::from_raw(server.parse().unwrap()).unwrap();
            let _ = rustix::process::kill_process(pid, rustix::process::Signal::KILL);
        }
        ended.unwrap();
    }
}
