//! A `fetch` command's stdout is its result, one JSON value, for whatever reads it: its log
//! goes to stderr. These run the built binary with no database.

use std::path::Path;
use std::process::{Command, Output};

fn fetch(dir: &Path, args: &[&str]) -> Output {
    Command::new(env!("CARGO_BIN_EXE_usnm-ocr-worker"))
        .env_remove("APPLICATIONINSIGHTS_CONNECTION_STRING")
        .env_remove("RUST_LOG")
        .env_remove("USNM_FETCH_DB")
        .env_remove("USNM_FETCH_QUEUE")
        .current_dir(dir)
        .arg("fetch")
        .args(args)
        // Nothing listens here, and a dry run never asks.
        .args(["--db", "postgres://127.0.0.1:9/none?user=nobody"])
        .args(["--queue", "test"])
        .output()
        .unwrap()
}

fn text(bytes: &[u8]) -> String {
    String::from_utf8_lossy(bytes).into_owned()
}

#[test]
fn a_dry_run_prints_one_json_value_on_stdout_and_nothing_else() {
    let dir = tempfile::tempdir().unwrap();
    let list = dir.path().join("jobs.txt");
    std::fs::write(
        &list,
        "# two files\nhttps://example.org/files/one.tar\nhttps://example.org/files/two.tar\n",
    )
    .unwrap();
    let output = fetch(
        dir.path(),
        &[
            "add",
            "--dry-run",
            "--urls-file",
            list.to_str().unwrap(),
            "--dest-dir",
            "/data/in",
            "--max-bytes",
            "1000",
            "--requested-by",
            "test",
        ],
    );
    assert!(output.status.success(), "{}", text(&output.stderr));
    let stdout = text(&output.stdout);
    assert_eq!(stdout.lines().count(), 1, "{stdout}");
    let jobs: serde_json::Value = serde_json::from_str(&stdout).unwrap();
    let names: Vec<&str> = jobs
        .as_array()
        .unwrap()
        .iter()
        .map(|j| j["name"].as_str().unwrap())
        .collect();
    assert_eq!(names, ["one.tar", "two.tar"]);
    assert_eq!(jobs[0]["dest"], "/data/in/one.tar");
}

#[test]
fn a_failed_fetch_command_logs_to_stderr_and_leaves_stdout_empty() {
    let dir = tempfile::tempdir().unwrap();
    let missing = dir.path().join("no-such-list.txt");
    let output = fetch(
        dir.path(),
        &[
            "add",
            "--urls-file",
            missing.to_str().unwrap(),
            "--requested-by",
            "test",
        ],
    );
    assert_eq!(output.status.code(), Some(1));
    assert_eq!(text(&output.stdout), "");
    // The log is JSON lines, and the failure is one of them.
    let stderr = text(&output.stderr);
    let failure = stderr
        .lines()
        .filter_map(|line| serde_json::from_str::<serde_json::Value>(line).ok())
        .find(|line| line["fields"]["message"] == "usnm-ocr-worker failed")
        .unwrap_or_else(|| panic!("no failure line in the log: {stderr}"));
    assert_eq!(failure["level"], "ERROR");
    assert!(
        failure["fields"]["error"]
            .as_str()
            .unwrap()
            .contains("no-such-list.txt"),
        "{failure}"
    );
}

/// The contrast: a command whose stdout is not a result keeps its log there.
#[test]
fn another_command_still_logs_to_stdout() {
    let dir = tempfile::tempdir().unwrap();
    let output = Command::new(env!("CARGO_BIN_EXE_usnm-ocr-worker"))
        .env_remove("APPLICATIONINSIGHTS_CONNECTION_STRING")
        .env_remove("RUST_LOG")
        .current_dir(dir.path())
        .args(["routes", "check"])
        .output()
        .unwrap();
    assert!(!output.status.success());
    let stdout = text(&output.stdout);
    assert!(stdout.contains("usnm-ocr-worker failed"), "{stdout}");
    assert!(!text(&output.stderr).contains("usnm-ocr-worker failed"));
}
