//! bridge-job.sh's submit-remote branch, in its own test binary: it spawns shells, and a
//! forked child briefly holds copies of every open descriptor, journal locks included.
#![cfg(unix)]
use std::path::Path;

/// bridge-job.sh's submit-remote: pull, then submit only a job that is still reserved.
#[test]
fn bridge_submit_remote_submits_only_a_reserved_job() {
    let id = "b".repeat(64);
    for (step, state, submits, url, native) in [
        (
            "submit-remote",
            "reserved",
            true,
            "https://stusnmoexample.blob.core.windows.net/boinc-handoff",
            false,
        ),
        (
            "submit-remote",
            "submitted",
            false,
            "https://stusnmoexample.blob.core.windows.net/boinc-handoff",
            false,
        ),
        (
            "submit-remote",
            "reserved",
            false,
            "https://example.org/boinc-handoff",
            false,
        ),
        (
            "submit-remote",
            "reserved",
            true,
            "https://stusnmoexample.blob.core.windows.net/boinc-handoff",
            true,
        ),
        (
            "submit",
            "reserved",
            true,
            "https://stusnmoexample.blob.core.windows.net/boinc-handoff",
            true,
        ),
        (
            "submit",
            "reserved",
            true,
            "https://stusnmoexample.blob.core.windows.net/boinc-handoff",
            false,
        ),
    ] {
        let tmp = tempfile::tempdir().unwrap();
        let bin = tmp.path().join("bin");
        std::fs::create_dir_all(&bin).unwrap();
        let calls = tmp.path().join("calls");
        let library = tmp.path().join("lib.sh");
        std::fs::write(
            &library,
            "PROJ=/nonexistent/proj\nfetch_secrets() { :; }\nrender_config() { :; }\n\
             log() { echo \"$*\" >&2; }\nfail() { log \"$*\"; exit 1; }\n",
        )
        .unwrap();
        let stub = bin.join("usnm-boinc");
        usnm_test_support::write_executable(&stub, format!(
                "#!/bin/sh\necho \"$*\" >> '{}'\ncase \"$1 $2\" in 'handoff pull') echo {state} ;; esac\n",
                calls.display()
            )).unwrap();
        let source =
            Path::new(env!("CARGO_MANIFEST_DIR")).join("../../boinc/images/server/bridge-job.sh");
        let script = std::fs::read_to_string(source)
            .unwrap()
            .replace(
                ". /usr/local/lib/usnm-boinc/lib.sh",
                &format!(". '{}'", library.display()),
            )
            .replace("[ -e \"$PROJ/.usnm-initialised\" ] ||", "true ||");
        let wrapper = tmp.path().join("bridge-job.sh");
        std::fs::write(&wrapper, script).unwrap();
        let out = std::process::Command::new("bash")
            .arg(&wrapper)
            .env(
                "PATH",
                format!("{}:{}", bin.display(), std::env::var("PATH").unwrap()),
            )
            .env("BRIDGE_STEP", step)
            .env(
                "COSMOS_ENDPOINT",
                if native {
                    "https://native.documents.azure.com:443"
                } else {
                    ""
                },
            )
            .env(
                "CURATED_URL",
                if native {
                    "https://native.blob.core.windows.net/curated"
                } else {
                    ""
                },
            )
            .env("JOB_ID", &id)
            .env("HANDOFF_DIR", tmp.path().join("handoff"))
            .env("HANDOFF_URL", url)
            .output()
            .unwrap();
        if !url.contains(".blob.core.windows.net/") {
            // Only an Azure blob container is accepted, and nothing runs before that check.
            assert!(!out.status.success() && !calls.exists());
            continue;
        }
        assert!(
            out.status.success(),
            "{}",
            String::from_utf8_lossy(&out.stderr)
        );
        let calls = std::fs::read_to_string(&calls).unwrap();
        if step == "submit-remote" {
            assert!(calls.starts_with("handoff pull --from-url"), "{calls}");
        }
        assert_eq!(calls.contains("submit --root"), submits, "{calls}");
        assert_eq!(calls.contains("--cosmos https://native.documents.azure.com:443 --curated-url https://native.blob.core.windows.net/curated"),
                   native && submits, "{calls}");
    }
}

#[test]
fn gold_mirror_loc_dispatch_never_fetches_secrets_or_submits_work() {
    use std::os::unix::fs::symlink;
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path().canonicalize().unwrap();
    let bin = root.join("bin");
    std::fs::create_dir_all(&bin).unwrap();
    let calls = root.join("calls");
    let library = root.join("lib.sh");
    let templates = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../boinc/images/server")
        .canonicalize()
        .unwrap();
    let config_template =
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../../boinc/project/config.xml.template");
    std::fs::create_dir_all(root.join("project")).unwrap();
    std::fs::create_dir_all(root.join("templates")).unwrap();
    std::fs::copy(
        templates.join("gold-mirror-config.py"),
        root.join("templates/gold-mirror-config.py"),
    )
    .unwrap();
    std::fs::copy(config_template, root.join("templates/config.xml.template")).unwrap();
    symlink(
        root.join("local/config.xml"),
        root.join("project/config.xml"),
    )
    .unwrap();
    std::fs::write(
        &library,
        format!(
            "PROJ='{0}/project'\nSECRETS='{0}/local'\nTEMPLATES='{0}/templates'\nfetch_secrets() {{ exit 91; }}\nrender_config() {{ exit 92; }}\n\
         log() {{ echo \"$*\" >&2; }}\nfail() {{ log \"$*\"; exit 1; }}\n",
            root.display()
        ),
    )
    .unwrap();
    let stub = bin.join("usnm-boinc");
    usnm_test_support::write_executable(
        &stub,
        format!("#!/bin/sh\nprintf '%s\\n' \"$*\" > '{}'\n", calls.display()),
    )
    .unwrap();
    let script = std::fs::read_to_string(
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../../boinc/images/server/bridge-job.sh"),
    )
    .unwrap()
    .replace(
        ". /usr/local/lib/usnm-boinc/lib.sh",
        &format!(". '{}'", library.display()),
    )
    .replace("[ -e \"$PROJ/.usnm-initialised\" ] ||", "true ||");
    let wrapper = root.join("bridge-job.sh");
    std::fs::write(&wrapper, script).unwrap();
    let out = std::process::Command::new("bash")
        .arg(wrapper)
        .env(
            "PATH",
            format!("{}:{}", bin.display(), std::env::var("PATH").unwrap()),
        )
        .env("BRIDGE_STEP", "gold-mirror-loc")
        .env("GOLD_CAMPAIGN", "v1-tess550")
        .env("PROJECT_DIR", &root)
        .env("SHARE_DIR", &root)
        .output()
        .unwrap();
    assert!(
        out.status.success(),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
    assert_eq!(
        std::fs::read_to_string(calls).unwrap().trim(),
        format!(
            "gold mirror-loc --root {}/gold/v1-tess550 --project {}/project",
            root.display(),
            root.display()
        )
    );
    let config = std::fs::read_to_string(root.join("local/config.xml")).unwrap();
    assert!(config.contains("<uldl_dir_fanout>1024</uldl_dir_fanout>"));
    assert!(config.contains(&format!(
        "<download_dir>{}/project/download/</download_dir>",
        root.display()
    )));
    assert!(!config.contains("db_"));
    assert_eq!(
        std::fs::read_link(root.join("project/config.xml")).unwrap(),
        root.join("local/config.xml")
    );
}

/// A trial's steps need the pin and the free space, need no JOB_ID, and reach only `trial`.
#[test]
fn trial_steps_run_only_the_trial_commands() {
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path().canonicalize().unwrap();
    std::fs::create_dir_all(root.join("bin")).unwrap();
    let (calls, library) = (root.join("calls"), root.join("lib.sh"));
    std::fs::write(
        &library,
        format!(
            "PROJ=/nonexistent/proj\nSECRETS='{}'\nDB_NAME=usnmocr\nfetch_secrets() {{ :; }}\n\
             render_config() {{ :; }}\nkv_get() {{ echo not-a-password > \"$2\"; }}\n\
             log() {{ echo \"$*\" >&2; }}\nfail() {{ log \"$*\"; exit 1; }}\n",
            root.join("secrets").display()
        ),
    )
    .unwrap();
    // The platforms with a live container version, and whether the asked version is live there.
    usnm_test_support::write_executable(
        root.join("bin/mysql"),
        "#!/bin/sh\n[ -n \"$LIVE\" ] || exit 1\nprintf '%b' \"$LIVE\"\n",
    )
    .unwrap();
    usnm_test_support::write_executable(
        root.join("bin/usnm-boinc"),
        format!("#!/bin/sh\necho \"$*\" >> '{}'\n", calls.display()),
    )
    .unwrap();
    let script = std::fs::read_to_string(
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../../boinc/images/server/bridge-job.sh"),
    )
    .unwrap()
    .replace(
        ". /usr/local/lib/usnm-boinc/lib.sh",
        &format!(". '{}'", library.display()),
    )
    .replace("[ -e \"$PROJ/.usnm-initialised\" ] ||", "true ||");
    let wrapper = root.join("bridge-job.sh");
    std::fs::write(&wrapper, script).unwrap();
    // The one command the step ran, or what it said when it ran none.
    let run = |step: &str, env: &[(&str, &str)]| {
        let _ = std::fs::remove_file(&calls);
        let out = std::process::Command::new("bash")
            .arg(&wrapper)
            .env(
                "PATH",
                format!(
                    "{}:{}",
                    root.join("bin").display(),
                    std::env::var("PATH").unwrap()
                ),
            )
            .env("BRIDGE_STEP", step)
            .env("SHARE_DIR", "/share")
            .env("DB_HOST", "db")
            .env("DB_RUNTIME_USER", "usnm")
            .env(
                "LIVE",
                "1\\tarm64-apple-darwin\\n1\\tx86_64-pc-linux-gnu\\n",
            )
            .envs(env.iter().copied())
            .output()
            .unwrap();
        let said = String::from_utf8_lossy(&out.stderr).into_owned();
        match std::fs::read_to_string(&calls) {
            Ok(ran) => {
                assert!(out.status.success(), "{said}");
                Ok(ran)
            }
            Err(_) => {
                assert!(!out.status.success(), "{said}");
                Err(said)
            }
        }
    };
    let campaign = ("TRIAL_CAMPAIGN", "one");
    let version = ("TRIAL_APP_VERSION_NUM", "116");
    let submit = "trial submit --root /share/trial/one --project /nonexistent/proj";
    assert_eq!(
        run("trial-submit", &[campaign, version]).unwrap(),
        format!(
            "{submit} --scans /project/handoff-scans --app-version-num 116 --max-units 24 \
             --priority 0\n"
        )
    );
    // The host's kept scans, in every directory it lists.
    let kept = ("USNM_KEPT_SCANS", "/a:/b");
    let ran = run("trial-submit", &[campaign, version, kept]).unwrap();
    assert!(ran.contains(" --scans /a:/b --app-version-num "), "{ran}");
    assert_eq!(
        run(
            "trial-submit",
            &[
                campaign,
                version,
                ("TRIAL_MAX", "3"),
                ("TRIAL_PRIORITY", "-2"),
                ("TRIAL_TARGET_HOST", "7"),
                ("TRIAL_SCANS", "/scans"),
                ("TRIAL_MAX_GB", "5"),
                ("TRIAL_MIN_FREE_GB", "200"),
                ("TRIAL_MAX_UNFINISHED", "0"),
                kept,
            ],
        )
        .unwrap(),
        format!(
            "{submit} --scans /scans --app-version-num 116 --max-units 3 --priority -2 \
             --max-trial-gb 5 --min-free-gb 200 --max-unfinished 0 --target-host 7\n"
        )
    );
    // Units without a target need the version on every platform; one computer doesn't, and a
    // trial can be sent all the same when that is asked for.
    let partly = (
        "LIVE",
        "0\\tarm64-apple-darwin\\n1\\tx86_64-pc-linux-gnu\\n",
    );
    let anyway = ("TRIAL_ALLOW_MISSING_PLATFORMS", "1");
    let target = ("TRIAL_TARGET_HOST", "7");
    run("trial-submit", &[campaign, version, partly, target]).unwrap();
    run("trial-submit", &[campaign, version, partly, anyway]).unwrap();
    // But never a version that no computer can get.
    let nowhere = (
        "LIVE",
        "0\\tarm64-apple-darwin\\n0\\tx86_64-pc-linux-gnu\\n",
    );
    assert_eq!(
        run("trial-collect", &[campaign]).unwrap(),
        "trial collect --root /share/trial/one --project /nonexistent/proj \
         --out /share/trial/one/out\n"
    );
    for (step, env, says) in [
        ("trial-submit", vec![version], "TRIAL_CAMPAIGN"),
        (
            "trial-submit",
            vec![("TRIAL_CAMPAIGN", "../one"), version],
            "TRIAL_CAMPAIGN",
        ),
        ("trial-submit", vec![campaign], "TRIAL_APP_VERSION_NUM"),
        (
            "trial-submit",
            vec![campaign, version, ("TRIAL_MIN_FREE_GB", "150G")],
            "TRIAL_MIN_FREE_GB",
        ),
        (
            "trial-submit",
            vec![campaign, version, ("TRIAL_TARGET_HOST", "0")],
            "TRIAL_TARGET_HOST",
        ),
        (
            "trial-submit",
            vec![campaign, version, partly],
            "116 is not live on arm64-apple-darwin, whose",
        ),
        (
            "trial-submit",
            vec![campaign, version, nowhere],
            "live on no platform",
        ),
        (
            "trial-submit",
            vec![campaign, version, nowhere, anyway],
            "live on no platform",
        ),
        (
            "trial-submit",
            vec![campaign, version, nowhere, target],
            "live on no platform",
        ),
        (
            "trial-submit",
            vec![campaign, version, ("LIVE", "")],
            "could not read the usnm_ocr versions",
        ),
        (
            "trial-submit",
            vec![campaign, version, anyway, target],
            "takes no TRIAL_TARGET_HOST",
        ),
        (
            "trial-submit",
            vec![campaign, version, ("TRIAL_ALLOW_MISSING_PLATFORMS", "yes")],
            "must be 0 or 1",
        ),
        ("trial-collect", vec![], "TRIAL_CAMPAIGN"),
        ("trial-other", vec![campaign], "JOB_ID"),
    ] {
        let said = run(step, &env).unwrap_err();
        assert!(said.contains(says), "{step} {env:?}: {said}");
    }
}
