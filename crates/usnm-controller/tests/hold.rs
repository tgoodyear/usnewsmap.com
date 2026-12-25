//! `usnm-controller hold` and `restore` as processes, against the PostgreSQL of `src/pgtests.rs`.

use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::time::Duration;

use usnm_controller::db::Db;
use usnm_controller::lease::{acquire, Taken};
use usnm_controller::ledger::{join, leave, stay, Fence};

const TTL: Duration = Duration::from_secs(60);
const PLAN: &str = "hold-test";

fn location() -> Option<String> {
    let location = std::env::var("USNM_TEST_CONTROLLER").ok();
    assert!(
        location.is_some() || std::env::var_os("USNM_TEST_CONTROLLER_REQUIRED").is_none(),
        "USNM_TEST_CONTROLLER is not set"
    );
    location
}

fn command(name: &str, dir: &Path) -> Command {
    let mut command = Command::new(env!("CARGO_BIN_EXE_usnm-controller"));
    command.arg(name);
    command.arg("--database-file").arg(dir.join("location"));
    command
}

/// The command's JSON line, or None when it failed.
fn restore(dir: &Path, args: &[&str]) -> Option<serde_json::Value> {
    let done = command("restore", dir).args(args).output().unwrap();
    done.status
        .success()
        .then(|| serde_json::from_slice(&done.stdout).unwrap())
}

fn hold(dir: &Path) -> Child {
    command("hold", dir)
        .arg("--config")
        .arg(dir.join("config.json"))
        .arg("--seen-file")
        .arg(dir.join("seen"))
        .stderr(Stdio::null())
        .spawn()
        .unwrap()
}

async fn joined(db: &Db) -> Fence {
    for _ in 0..400 {
        if let Some(fence) = join(db, PLAN, "w", TTL).await.unwrap() {
            return fence;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    panic!("nobody holds the lease");
}

async fn expire(db: &Db) {
    db.transaction(async |t| {
        Ok(t.batch_execute(
            "UPDATE usnm_controller.plan_leases SET expires_at = now() - interval '1 s'
             WHERE holder IS NOT NULL",
        )
        .await?)
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn pg_controller_a_killed_holder_is_replaced_and_a_stopped_one_releases() {
    let Some(location) = location() else {
        return;
    };
    let dir: PathBuf = std::env::temp_dir().join(format!("usnm-hold-{}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(dir.join("location"), &location).unwrap();
    std::fs::write(
        dir.join("config.json"),
        format!(
            r#"{{"server_status_url":"https://unused.invalid/",
                "plans":[{{"plan":"{PLAN}","app":"app","low_unsent":1}}]}}"#
        ),
    )
    .unwrap();
    let db = Db::new(&location).unwrap();

    // The restore command changes nothing without --apply, and opens nothing that is not closed.
    let begun = restore(&dir, &["--begin", "--apply"]).unwrap();
    let restore_no = begun["after"]["restore_no"].as_i64().unwrap();
    let dry = restore(&dir, &["--begin"]).unwrap();
    assert_eq!(dry["before"], begun["after"]);
    let input = dir.join("input.json");
    let input = input.to_str().unwrap();
    std::fs::write(
        input,
        format!(r#"{{"restore_no":{restore_no},"pages":[],"charges":[]}}"#),
    )
    .unwrap();
    assert!(restore(&dir, &["--mode", "live"]).is_none());
    assert!(restore(&dir, &["--mode", "shadow", "--input", input]).is_none());
    let live = ["--mode", "live", "--input", input];
    let dry = restore(&dir, &live).unwrap();
    assert_eq!(dry["before"]["mode"], "closed");
    assert_eq!(join(&db, PLAN, "w", TTL).await.unwrap(), None);
    let opened = restore(&dir, &["--mode", "live", "--input", input, "--apply"]).unwrap();
    assert_eq!(opened["before"]["mode"], "closed");
    assert_eq!(opened["after"]["mode"], "live");
    assert!(restore(&dir, &live).is_none());

    let mut holder = hold(&dir);
    let first = joined(&db).await;
    holder.kill().unwrap();
    holder.wait().unwrap();
    // Started again under its name, it goes on: the worker notices nothing.
    expire(&db).await;
    let mut holder = hold(&dir);
    assert_eq!(joined(&db).await, first);
    holder.kill().unwrap();
    holder.wait().unwrap();
    // Another holder waits for the lease to run out, and then fences the old worker.
    let other = || acquire(&db, PLAN, "other", TTL);
    assert_eq!(other().await.unwrap(), Taken::Busy);
    expire(&db).await;
    assert_eq!(other().await.unwrap(), Taken::Held(first.generation + 1));
    assert!(!stay(&db, &first, TTL).await.unwrap());

    // SIGTERM: the lease is given back when no worker is under it.
    expire(&db).await;
    let mut holder = hold(&dir);
    let last = loop {
        let fence = joined(&db).await;
        if fence.generation == first.generation + 2 {
            break fence;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    };
    leave(&db, &last).await.unwrap();
    let pid = holder.id().to_string();
    let sent = Command::new("kill").args(["-TERM", &pid]).status().unwrap();
    assert!(sent.success());
    assert!(holder.wait().unwrap().success());
    assert_eq!(join(&db, PLAN, "w", TTL).await.unwrap(), None);
    assert_eq!(other().await.unwrap(), Taken::Held(last.generation + 1));

    // The database's disk was put back: the ledger is behind the holder's note, and is closed.
    let seen = std::fs::read_to_string(dir.join("seen")).unwrap();
    let mut seen: serde_json::Value = serde_json::from_str(&seen).unwrap();
    assert_eq!(seen["restore_no"], restore_no);
    seen["event_no"] = (seen["event_no"].as_i64().unwrap() + 1000).into();
    std::fs::write(dir.join("seen"), seen.to_string()).unwrap();
    let mut holder = hold(&dir);
    let mut state = serde_json::Value::Null;
    for _ in 0..400 {
        state = restore(&dir, &["--begin"]).unwrap()["before"].take();
        if state["mode"] == "closed" {
            break;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    holder.kill().unwrap();
    holder.wait().unwrap();
    assert_eq!(state["mode"], "closed");
    assert!(state["restore_no"].as_i64().unwrap() > restore_no);
    std::fs::remove_dir_all(&dir).unwrap();
}
