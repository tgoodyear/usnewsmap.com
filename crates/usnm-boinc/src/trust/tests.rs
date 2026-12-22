use super::*;
use std::path::PathBuf;

const MANIFEST: &str = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";

fn scope() -> Scope {
    Scope {
        language: "eng".into(),
        profile: "eng".into(),
        psm: 3,
        dpi: 300,
    }
}

fn row(image: &str, host: Option<u64>, cer: Option<f64>) -> String {
    serde_json::json!({
        "completed_at": "2026-10-15T00:00:00Z",
        "bundle_version": 1,
        "engine_image": image,
        "host_id": host,
        "manifest_sha256": MANIFEST,
        "crops": 2,
        "skipped": 0,
        "complete_loss_crops": 0,
        "profiles": ["eng"],
        "psm": 3,
        "dpi": 300,
        "summary": [
            {"cer": cer, "crops": 2, "ref_chars": 10, "source": "all", "wer": cer},
            {"cer": 0.0, "crops": 1, "ref_chars": 5, "source": "bln600", "wer": 0.0},
        ],
    })
    .to_string()
}

#[test]
fn builds_from_reports_and_refuses_the_rest() {
    let tmp = tempfile::tempdir().unwrap();
    let a = tmp.path().join("a.jsonl");
    let b = tmp.path().join("b.jsonl");
    std::fs::write(
        &a,
        [
            row(&format!("sha256:{}", "a".repeat(64)), Some(1), Some(0.05)),
            row(&format!("sha256:{}", "a".repeat(64)), Some(2), Some(0.30)),
            row(&format!("sha256:{}", "a".repeat(64)), None, Some(0.01)),
            row(&format!("sha256:{}", "a".repeat(64)), Some(3), None),
        ]
        .join("\n"),
    )
    .unwrap();
    let image_a = format!("sha256:{}", "a".repeat(64));
    let image_b = format!("sha256:{}", "b".repeat(64));
    std::fs::write(&b, row(&image_b, Some(2), Some(0.10))).unwrap();
    let t = Trust::build_without_native(&[a, b], 0.10, MANIFEST, scope()).unwrap();
    assert_eq!(t.manifest_sha256.as_deref(), Some(MANIFEST));
    assert_eq!(t.hosts[&image_a], BTreeSet::from([1]));
    assert_eq!(t.hosts[&image_b], BTreeSet::from([2]));
    assert!(t.refuse(&image_a, Some(1)).is_none());
    assert!(t.refuse(&image_a, Some(2)).is_some());
    assert!(t.refuse(&image_b, Some(1)).is_some());
    assert!(t.refuse("sha256:cc", Some(1)).is_some());
    assert!(t.refuse("sha256:aa", None).is_some());
    let p = tmp.path().join("trust.json");
    std::fs::write(&p, serde_json::to_vec(&t).unwrap()).unwrap();
    assert_eq!(Trust::load(&p).unwrap(), t);
    assert!(Trust::build_without_native(&[], 2.0, MANIFEST, scope()).is_err());
    assert!(Trust::build_without_native(&[], 0.1, "not-a-manifest", scope()).is_err());
}

#[test]
fn newest_failure_revokes_in_any_file_order_and_ties_fail_closed() {
    let tmp = tempfile::tempdir().unwrap();
    let a = tmp.path().join("pass");
    let b = tmp.path().join("fail");
    let image = format!("sha256:{}", "a".repeat(64));
    std::fs::write(&a, row(&image, Some(42), Some(0.01))).unwrap();
    std::fs::write(
        &b,
        row(&image, Some(42), Some(0.8)).replace("2026-10-15", "2026-10-16"),
    )
    .unwrap();
    for paths in [vec![a.clone(), b.clone()], vec![b.clone(), a.clone()]] {
        assert!(Trust::build_without_native(&paths, 0.1, MANIFEST, scope())
            .unwrap()
            .refuse(&image, Some(42))
            .is_some());
    }
    std::fs::write(&b, row(&image, Some(42), None)).unwrap();
    assert!(
        Trust::build_without_native(&[a, b.clone()], 0.1, MANIFEST, scope())
            .unwrap()
            .hosts
            .is_empty()
    );
    std::fs::write(&b, row("mutable:latest", Some(42), Some(0.0))).unwrap();
    assert!(Trust::build_without_native(&[b], 0.1, MANIFEST, scope()).is_err());
}

#[test]
fn gold_issuance_treats_missing_or_legacy_lists_as_trusting_no_host() {
    let tmp = tempfile::tempdir().unwrap();
    let p = tmp.path().join("trust.json");
    let image = format!("sha256:{}", "a".repeat(64));
    assert!(Trust::load_or_none_trusted(&p).unwrap().hosts.is_empty());
    for version in [1, 2, 3, 4] {
        let legacy =
            serde_json::json!({"v": version, "max_cer": 0.1, "hosts": {image.clone(): [42]}});
        std::fs::write(&p, legacy.to_string()).unwrap();
        assert!(Trust::load(&p).is_err());
        let t = Trust::load_or_none_trusted(&p).unwrap();
        assert!(t.refuse(&image, Some(42)).is_some());
    }
    std::fs::write(&p, r#"{"v": 99, "max_cer": 0.1, "hosts": {}}"#).unwrap();
    assert!(Trust::load_or_none_trusted(&p).is_err());
    std::fs::write(&p, "not json").unwrap();
    assert!(Trust::load_or_none_trusted(&p).is_err());
    let current = Trust::build_without_native(&[], 0.1, MANIFEST, scope()).unwrap();
    std::fs::write(&p, serde_json::to_vec(&current).unwrap()).unwrap();
    assert_eq!(Trust::load_or_none_trusted(&p).unwrap(), current);
}

#[test]
fn complete_loss_and_incomplete_coverage_revoke_even_below_aggregate_threshold() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("reports.jsonl");
    let image = format!("sha256:{}", "a".repeat(64));
    let good = row(&image, Some(42), Some(0.0551));
    for (field, value) in [("complete_loss_crops", 1), ("skipped", 1), ("crops", 0)] {
        let mut failed: serde_json::Value =
            serde_json::from_str(&row(&image, Some(42), Some(0.0827))).unwrap();
        failed[field] = serde_json::json!(value);
        failed["completed_at"] = serde_json::json!("2026-10-16T00:00:00Z");
        std::fs::write(&path, format!("{good}\n{failed}\n")).unwrap();
        assert!(
            Trust::build_without_native(
                std::slice::from_ref(&path),
                0.08734328574534386,
                MANIFEST,
                scope(),
            )
            .unwrap()
            .refuse(&image, Some(42))
            .is_some(),
            "{field}"
        );
    }
}

#[test]
fn rejects_wrong_challenges_and_missing_or_impossible_crop_quality() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("reports.jsonl");
    let image = format!("sha256:{}", "a".repeat(64));
    let good: serde_json::Value = serde_json::from_str(&row(&image, Some(42), Some(0.01))).unwrap();
    let mut wrong = good.clone();
    wrong["manifest_sha256"] = serde_json::json!("c".repeat(64));
    std::fs::write(&path, wrong.to_string()).unwrap();
    assert!(
        Trust::build_without_native(std::slice::from_ref(&path), 0.1, MANIFEST, scope()).is_err()
    );
    let mut absent = good.clone();
    absent
        .as_object_mut()
        .unwrap()
        .remove("complete_loss_crops");
    std::fs::write(&path, absent.to_string()).unwrap();
    assert!(
        Trust::build_without_native(std::slice::from_ref(&path), 0.1, MANIFEST, scope()).is_err()
    );
    let mut impossible = good;
    impossible["complete_loss_crops"] = serde_json::json!(3);
    std::fs::write(&path, impossible.to_string()).unwrap();
    assert!(Trust::build_without_native(&[path], 0.1, MANIFEST, scope()).is_err());
}

#[test]
fn rejects_unscoped_or_mismatched_evidence() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("reports.jsonl");
    let image = format!("sha256:{}", "a".repeat(64));
    let good: serde_json::Value = serde_json::from_str(&row(&image, Some(42), Some(0.01))).unwrap();
    for (field, value) in [
        ("psm", serde_json::json!(6)),
        ("dpi", serde_json::json!(150)),
    ] {
        let mut wrong = good.clone();
        wrong[field] = value;
        std::fs::write(&path, wrong.to_string()).unwrap();
        assert!(
            Trust::build_without_native(std::slice::from_ref(&path), 0.1, MANIFEST, scope())
                .is_err(),
            "{field}"
        );
        wrong.as_object_mut().unwrap().remove(field);
        std::fs::write(&path, wrong.to_string()).unwrap();
        assert!(
            Trust::build_without_native(std::slice::from_ref(&path), 0.1, MANIFEST, scope())
                .is_err(),
            "missing {field}"
        );
    }
    let mut missing = good;
    missing.as_object_mut().unwrap().remove("profiles");
    std::fs::write(&path, missing.to_string()).unwrap();
    assert!(Trust::build_without_native(&[path], 0.1, MANIFEST, scope()).is_err());
}

#[test]
fn newest_wrong_or_mixed_profile_report_revokes() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("reports.jsonl");
    let image = format!("sha256:{}", "a".repeat(64));
    let good = row(&image, Some(42), Some(0.01));
    for kind in ["wrong-profile", "mixed-profiles"] {
        let mut failed: serde_json::Value = serde_json::from_str(&good).unwrap();
        failed["completed_at"] = serde_json::json!("2026-10-16T00:00:00Z");
        failed["profiles"] = serde_json::json!(["fra"]);
        if kind == "mixed-profiles" {
            failed["profiles"] = serde_json::json!(["eng", "fra"]);
        }
        std::fs::write(&path, format!("{good}\n{failed}\n")).unwrap();
        assert!(
            Trust::build_without_native(std::slice::from_ref(&path), 0.1, MANIFEST, scope())
                .unwrap()
                .hosts
                .is_empty()
        );
    }
}

#[test]
fn rejects_missing_or_invalid_policy_scope() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("trust.json");
    let valid = Trust::build_without_native(&[], 0.1, MANIFEST, scope()).unwrap();
    let mut missing = valid.clone();
    missing.scope = None;
    std::fs::write(&path, serde_json::to_vec(&missing).unwrap()).unwrap();
    assert!(Trust::load(&path).is_err());
    for (field, value) in [
        ("language", serde_json::json!("english")),
        ("profile", serde_json::json!("")),
        ("psm", serde_json::json!(6)),
        ("dpi", serde_json::json!(150)),
    ] {
        let mut invalid = serde_json::to_value(&valid).unwrap();
        invalid["scope"][field] = value;
        std::fs::write(&path, invalid.to_string()).unwrap();
        assert!(Trust::load(&path).is_err(), "{field}");
        let invalid: Trust = serde_json::from_value(invalid).unwrap();
        assert!(
            Trust::build_without_native(&[], 0.1, MANIFEST, invalid.scope.unwrap()).is_err(),
            "{field}"
        );
    }
}

fn job(image: &str, language: &str, profile: &str) -> usnm_ocr_contract::boinc::Job {
    usnm_ocr_contract::boinc::Job {
        retry_of: None,
        lines: None,
        attempt: 0,
        v: 1,
        id: "a".repeat(64),
        message: usnm_ocr_contract::message::OcrMessage {
            v: 1,
            page: "sn83030214/1900-01-01/ed-1/seq-1".into(),
            batch: "batch_test_ver01".into(),
            language: language.into(),
            reason: usnm_ocr_contract::message::Reason::Bulk,
            score: Some(0.5),
            queued_at: "2026-10-17T00:00:00Z".into(),
        },
        batch_version: 1,
        scan: usnm_ocr_contract::boinc::Scan {
            url:
                "https://tile.loc.gov/image-services/iiif/service:ndnp:test/full/full/0/default.jpg"
                    .into(),
            iiif_base: "https://tile.loc.gov/image-services/iiif/service:ndnp:test".into(),
            bytes: 1234,
            sha256: "c".repeat(64),
            md5: None,
        },
        engine: usnm_ocr_contract::boinc::Engine {
            kind: usnm_ocr_contract::routing::EngineKind::Tesseract,
            image: image.into(),
            version: "tesseract 5.5.0".into(),
            profile: profile.into(),
            models: "sha256:001122334455".into(),
            psm: 3,
            dpi: 300,
            timeout_secs: 600,
            column_cut: false,
        },
    }
}

#[allow(clippy::too_many_arguments)]
fn native_report_and_outcome(
    workunit_byte: char,
    result_id: u64,
    image: &str,
    host: u64,
    manifest: &str,
    language: &str,
    profile: &str,
    cer: f64,
    received_at: i64,
) -> (String, String) {
    let workunit = format!("usnm_gold_{}", workunit_byte.to_string().repeat(64));
    let report = serde_json::json!({
        "completed_at": "2026-10-18T00:00:00Z",
        "bundle_version": 1,
        "engine_image": image,
        "host_id": host,
        "manifest_sha256": manifest,
        "workunit": workunit,
        "native_result_id": result_id,
        "server_received_at": received_at,
        "language": language,
        "profile": profile,
        "crops": 12,
        "skipped": 0,
        "complete_loss_crops": 0,
        "profiles": [profile],
        "psm": 3,
        "dpi": 300,
        "summary": [
            {"cer": cer, "crops": 12, "ref_chars": 7786, "source": "all", "wer": cer},
        ],
    })
    .to_string();
    let outcome = serde_json::json!({
        "schema_version": 3,
        "app": "usnm_gold",
        "app_version_id": 40,
        "bundle_version": 1,
        "canonical": true,
        "dpi": 300,
        "engine_image": image,
        "host_id": host,
        "language": language,
        "manifest_sha256": manifest,
        "outcome": crate::gold::collect::BOINC_OUTCOME_SUCCESS,
        "exit_status": 0,
        "profile": profile,
        "psm": 3,
        "received_at": received_at,
        "result_id": result_id,
        "sent_at": received_at - 30,
        "server_state": crate::gold::collect::BOINC_SERVER_STATE_OVER,
        "workunit": workunit,
        "workunit_assimilate_state": crate::gold::collect::BOINC_ASSIMILATE_STATE_DONE,
        "workunit_result_count": 1,
    })
    .to_string();
    (report, outcome)
}

#[test]
fn native_gold_earns_trust_for_its_own_build_at_the_same_threshold() {
    let native = format!("sha256:{}", "8".repeat(64));
    let worker = format!("sha256:{}", "2".repeat(64));
    let manifest = "d".repeat(64);
    let max_cer = 0.08734328574534386;
    let dir = tempfile::tempdir().unwrap();
    let native_app = |outcome: String| outcome.replace("\"usnm_gold\"", "\"usnm_gold_native\"");
    // Host 13 passes on the native build. Host 5 misses by a little: the threshold doesn't move.
    let (r13, o13) = native_report_and_outcome(
        'a',
        1,
        &native,
        13,
        &manifest,
        "eng",
        "eng",
        0.08,
        1_700_000_000,
    );
    let (r5, o5) = native_report_and_outcome(
        'b',
        2,
        &native,
        5,
        &manifest,
        "eng",
        "eng",
        max_cer + 1e-9,
        1_700_000_000,
    );
    let reports = dir.path().join("reports.jsonl");
    let outcomes = dir.path().join("outcomes.jsonl");
    std::fs::write(&reports, [r13, r5].join("\n")).unwrap();
    std::fs::write(&outcomes, [native_app(o13), native_app(o5)].join("\n")).unwrap();
    // The native build has its own recorded run of this challenge (#1418).
    let builds = super::builds::with_build(
        super::BuildTrust::embedded().unwrap().clone(),
        &native,
        "x86_64-pc-linux-gnu",
        &manifest,
        max_cer,
        Some(5929),
    );
    let built = Trust::build_with_builds(
        std::slice::from_ref(&reports),
        std::slice::from_ref(&outcomes),
        max_cer,
        &manifest,
        scope(),
        &builds,
    )
    .unwrap();
    assert_eq!(built.hosts[&native], BTreeSet::from([13]));
    // Without that record, the same passing gold admits nobody for the native build.
    let unrecorded = Trust::build_with_outcomes(
        std::slice::from_ref(&reports),
        std::slice::from_ref(&outcomes),
        max_cer,
        &manifest,
        scope(),
    )
    .unwrap();
    assert!(!unrecorded.hosts.contains_key(&native));
    // A native pass says nothing about the worker image, or the other way round.
    assert!(!built.hosts.contains_key(&worker));
    assert!(built
        .refuse_job(&job(&native, "eng", "eng"), Some(13))
        .is_none());
    assert!(built
        .refuse_job(&job(&worker, "eng", "eng"), Some(13))
        .is_some());
    assert!(built
        .refuse_job(&job(&native, "eng", "eng"), Some(5))
        .is_some());
    // Nor is another app's result gold evidence.
    let (r, o) = native_report_and_outcome(
        'c',
        3,
        &native,
        7,
        &manifest,
        "eng",
        "eng",
        0.01,
        1_700_000_000,
    );
    std::fs::write(&reports, r).unwrap();
    std::fs::write(&outcomes, o.replace("\"usnm_gold\"", "\"usnm_ocr_native\"")).unwrap();
    assert!(Trust::build_with_outcomes(
        std::slice::from_ref(&reports),
        std::slice::from_ref(&outcomes),
        max_cer,
        &manifest,
        scope(),
    )
    .is_err());
}

#[test]
fn native_gold_admits_per_digest_and_never_across_platforms() {
    let macos = "sha256:78065a0a43d8f8bf67c00c014ae2b0540d51d0038e4050dbbd509e14b63fa836";
    let linux = "sha256:4d6e2a3be41b3b9c9cf50e6404c6f056177cef547e9d9675298ee1fec94cc5d1";
    let windows = format!("sha256:{}", "7".repeat(64));
    let manifest = "d8cd7279090a6427c0cc6f0e82573e3771c27f90df6500bf5a44b268f6e0f05f";
    let max_cer = 0.08734328574534386;
    let dir = tempfile::tempdir().unwrap();
    let native_app = |outcome: String| outcome.replace("\"usnm_gold\"", "\"usnm_gold_native\"");
    // Host 13 passes gold on Linux, host 21 on macOS, host 30 on a Windows build.
    let rows: Vec<_> = [
        ('a', 1, linux, 13),
        ('b', 2, macos, 21),
        ('c', 3, windows.as_str(), 30),
    ]
    .into_iter()
    .map(|(c, id, image, host)| {
        native_report_and_outcome(
            c,
            id,
            image,
            host,
            manifest,
            "eng",
            "eng",
            0.07,
            1_700_000_000,
        )
    })
    .collect();
    let reports = dir.path().join("reports.jsonl");
    let outcomes = dir.path().join("outcomes.jsonl");
    std::fs::write(
        &reports,
        rows.iter()
            .map(|(r, _)| r.clone())
            .collect::<Vec<_>>()
            .join("\n"),
    )
    .unwrap();
    std::fs::write(
        &outcomes,
        rows.iter()
            .map(|(_, o)| native_app(o.clone()))
            .collect::<Vec<_>>()
            .join("\n"),
    )
    .unwrap();
    let build = |builds: &super::BuildTrust| {
        Trust::build_with_builds(
            std::slice::from_ref(&reports),
            std::slice::from_ref(&outcomes),
            max_cer,
            manifest,
            scope(),
            builds,
        )
        .unwrap()
    };
    // Each host is trusted for its own digest only. Windows has no recorded run yet.
    let built = build(super::BuildTrust::embedded().unwrap());
    assert_eq!(built.hosts[linux], BTreeSet::from([13]));
    assert_eq!(built.hosts[macos], BTreeSet::from([21]));
    assert!(!built.hosts.contains_key(&windows));
    for (image, host) in [(linux, 21), (macos, 13), (linux, 30)] {
        assert!(built
            .refuse_job(&job(image, "eng", "eng"), Some(host))
            .is_some());
    }
    // With its run recorded, Windows follows the same path.
    let recorded = super::builds::with_build(
        super::BuildTrust::embedded().unwrap().clone(),
        &windows,
        "windows_x86_64",
        manifest,
        max_cer,
        Some(6000),
    );
    assert_eq!(build(&recorded).hosts[&windows], BTreeSet::from([30]));
    // A native job is refused on a recorded build without a passing run, even for a host the
    // list names.
    let failed = super::builds::with_build(
        super::BuildTrust::embedded().unwrap().clone(),
        &windows,
        "windows_x86_64",
        manifest,
        max_cer,
        Some(7300),
    );
    let listed = build(&recorded);
    let job = job(&windows, "eng", "eng");
    assert!(listed
        .refuse_native_job(&job, Some(30), &recorded)
        .is_none());
    assert!(listed.refuse_native_job(&job, Some(30), &failed).is_some());
    assert!(listed
        .refuse_native_job(&job, Some(30), super::BuildTrust::embedded().unwrap())
        .is_some());
    // The admitted set (#1780) is exactly the hosts refuse_native_job lets through.
    let eng = |language: &str| (language == "eng").then(|| "eng".to_string());
    let check = |trust: &Trust, builds: &super::BuildTrust| {
        let admitted = trust.native_admitted(builds, eng);
        for image in [linux, macos, windows.as_str()] {
            for host in [13, 21, 30] {
                let listed = admitted
                    .get(image)
                    .and_then(|l| l.get("eng"))
                    .is_some_and(|h| h.contains(&host));
                let refused = trust
                    .refuse_native_job(&self::job(image, "eng", "eng"), Some(host), builds)
                    .is_some();
                assert_eq!(listed, !refused, "{image} host {host}");
            }
        }
        admitted
    };
    let admitted = check(&listed, &recorded);
    assert_eq!(admitted[&windows]["eng"], BTreeSet::from([30]));
    assert_eq!(admitted[linux]["eng"], BTreeSet::from([13]));
    assert!(!check(&listed, &failed).contains_key(&windows));
    // A held host is left out; a language routed to another profile lists nobody.
    let mut held = listed.clone();
    held.holds.entry(linux.to_string()).or_default().insert(
        13,
        super::Hold {
            at: "2026-11-01T00:00:00Z".into(),
            job: "e".repeat(64),
            peer: 21,
            reason: "spot mismatch".into(),
        },
    );
    assert!(!check(&held, &recorded).contains_key(linux));
    assert!(listed
        .native_admitted(&recorded, |_| Some("other".into()))
        .is_empty());
}

#[test]
fn v4_single_scope_english_policy_remains_backward_compatible() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("host-trust.json");
    let image = "sha256:247c131a599403645c4c96782c0556dc27f27a5d991c764b4b9565182a8c71aa";
    let eng_manifest = "d8cd7279090a6427c0cc6f0e82573e3771c27f90df6500bf5a44b268f6e0f05f";
    let v4_json = serde_json::json!({
        "hosts": {
            image: [1, 8]
        },
        "manifest_sha256": eng_manifest,
        "scope": {
            "language": "eng",
            "profile": "eng",
            "psm": 3,
            "dpi": 300
        },
        "max_cer": 0.08734328574534386,
        "v": 4
    });
    std::fs::write(&path, serde_json::to_vec_pretty(&v4_json).unwrap()).unwrap();

    let loaded = Trust::load(&path).unwrap();
    assert_eq!(loaded.v, 4);
    assert!(loaded.policies.is_empty());
    assert_eq!(Trust::load_or_none_trusted(&path).unwrap(), loaded);
    assert_eq!(
        loaded.policy_for("eng", "eng").unwrap().hosts[image],
        BTreeSet::from([1, 8])
    );
    assert!(loaded.policy_for("deu", "frak2021").is_none());

    let eng_job = job(image, "eng", "eng");
    let deu_job = job(image, "deu", "frak2021");
    let deu_scope = Scope {
        language: "deu".into(),
        profile: "frak2021".into(),
        psm: 3,
        dpi: 300,
    };
    let deu_manifest = "e24325e6ad77df7f5345859b9dfb524b590cb6db728876aefabecdeea35c81cd";
    assert!(loaded.refuse_job(&eng_job, Some(1)).is_none());
    assert!(loaded.refuse_job(&eng_job, Some(8)).is_none());
    assert!(loaded.refuse_job(&eng_job, Some(2)).is_some());
    assert!(loaded
        .refuse_job(&deu_job, Some(1))
        .is_some_and(|r| r.contains("outside calibrated trust")));
    assert!(loaded
        .refuse_campaign(image, eng_manifest, &scope(), Some(1))
        .is_none());
    assert!(loaded
        .refuse_campaign(image, eng_manifest, &scope(), Some(8))
        .is_none());
    assert!(loaded
        .refuse_campaign(image, eng_manifest, &scope(), Some(9))
        .is_some());
    // Loading an English-only v4 policy must NOT skip hosts 1 and 8 for a German campaign or
    // an uncalibrated manifest.
    assert!(loaded
        .refuse_campaign(image, deu_manifest, &deu_scope, Some(1))
        .is_some());
    assert!(loaded
        .refuse_campaign(image, deu_manifest, &deu_scope, Some(8))
        .is_some());
    assert!(loaded
        .refuse_campaign(image, deu_manifest, &scope(), Some(1))
        .is_some());

    // A v4 artifact with multi-scope `policies` is rejected.
    let mut invalid_v4 = v4_json;
    invalid_v4["policies"] = serde_json::json!([{
        "hosts": { image: [1, 8] },
        "manifest_sha256": eng_manifest,
        "scope": { "language": "eng", "profile": "eng", "psm": 3, "dpi": 300 },
        "max_cer": 0.08734328574534386
    }]);
    std::fs::write(&path, invalid_v4.to_string()).unwrap();
    assert!(Trust::load(&path).is_err());
}

#[test]
fn promoting_deu_frak2021_coexists_without_clobbering_eng_and_enforces_per_scope_trust() {
    let tmp = tempfile::tempdir().unwrap();
    let trust_path = tmp.path().join("trust.json");
    let image = "sha256:247c131a599403645c4c96782c0556dc27f27a5d991c764b4b9565182a8c71aa";
    let other_image = format!("sha256:{}", "f".repeat(64));
    let eng_manifest = "d8cd7279090a6427c0cc6f0e82573e3771c27f90df6500bf5a44b268f6e0f05f";
    let deu_manifest = "e24325e6ad77df7f5345859b9dfb524b590cb6db728876aefabecdeea35c81cd";

    // Start with the existing v4 English policy on disk (hosts 1 and 8).
    let v4_eng = serde_json::json!({
        "hosts": { image: [1, 8] },
        "manifest_sha256": eng_manifest,
        "scope": { "language": "eng", "profile": "eng", "psm": 3, "dpi": 300 },
        "max_cer": 0.08734328574534386,
        "v": 4
    });
    std::fs::write(&trust_path, serde_json::to_vec_pretty(&v4_eng).unwrap()).unwrap();

    // Build and promote a calibrated German Fraktur policy (hosts 1 and 9 pass; host 8 fails CER).
    let deu_reports = tmp.path().join("deu-reports.jsonl");
    let deu_outcomes = tmp.path().join("deu-outcomes.jsonl");
    let (r1, o1) = native_report_and_outcome(
        '1',
        101,
        image,
        1,
        deu_manifest,
        "deu",
        "frak2021",
        0.0539,
        1_700_000_100,
    );
    let (r8, o8) = native_report_and_outcome(
        '2',
        102,
        image,
        8,
        deu_manifest,
        "deu",
        "frak2021",
        0.0993,
        1_700_000_200,
    );
    let (r9, o9) = native_report_and_outcome(
        '3',
        103,
        image,
        9,
        deu_manifest,
        "deu",
        "frak2021",
        0.0610,
        1_700_000_300,
    );
    std::fs::write(&deu_reports, [r1, r8, r9].join("\n")).unwrap();
    std::fs::write(&deu_outcomes, [o1, o8, o9].join("\n")).unwrap();

    let deu_scope = Scope {
        language: "deu".into(),
        profile: "frak2021".into(),
        psm: 3,
        dpi: 300,
    };
    let deu_built = Trust::build_with_outcomes(
        std::slice::from_ref(&deu_reports),
        std::slice::from_ref(&deu_outcomes),
        0.06755715386591318,
        deu_manifest,
        deu_scope.clone(),
    )
    .unwrap();
    assert_eq!(deu_built.hosts[image], BTreeSet::from([1, 9]));

    // Promote into the existing trust_path; must merge alongside eng/eng rather than clobbering it.
    let merged = deu_built.promote_to(&trust_path, None).unwrap();
    let reloaded = Trust::load(&trust_path).unwrap();
    assert_eq!(merged, reloaded);
    assert_eq!(reloaded.v, TRUST_VERSION);
    // Primary top-level eng/eng scope and hosts remain intact.
    assert_eq!(reloaded.scope, Some(scope()));
    assert_eq!(reloaded.manifest_sha256.as_deref(), Some(eng_manifest));
    assert_eq!(reloaded.hosts[image], BTreeSet::from([1, 8]));
    assert_eq!(reloaded.policies.len(), 2);

    let eng_policy = reloaded.policy_for("eng", "eng").unwrap();
    assert_eq!(eng_policy.hosts[image], BTreeSet::from([1, 8]));
    assert_eq!(eng_policy.manifest_sha256, eng_manifest);

    let deu_policy = reloaded.policy_for("deu", "frak2021").unwrap();
    assert_eq!(deu_policy.hosts[image], BTreeSet::from([1, 9]));
    assert_eq!(deu_policy.manifest_sha256, deu_manifest);

    let eng_job = job(image, "eng", "eng");
    let deu_job = job(image, "deu", "frak2021");

    // Host 1 is trusted in both scopes.
    assert!(reloaded.refuse_job(&eng_job, Some(1)).is_none());
    assert!(reloaded.refuse_job(&deu_job, Some(1)).is_none());

    // Host 8 is trusted ONLY for eng/eng -> allowed on eng/eng, strictly refused on deu/frak2021.
    assert!(reloaded.refuse_job(&eng_job, Some(8)).is_none());
    assert!(reloaded
        .refuse_job(&deu_job, Some(8))
        .is_some_and(|r| r.contains("in scope deu/frak2021")));

    // Host 9 is trusted ONLY for deu/frak2021 -> allowed on deu/frak2021, strictly refused on eng/eng.
    assert!(reloaded.refuse_job(&deu_job, Some(9)).is_none());
    assert!(reloaded
        .refuse_job(&eng_job, Some(9))
        .is_some_and(|r| r.contains("in scope eng/eng")));

    // Cross-scope profile/language combinations and wrong images are refused even for Host 1.
    assert!(reloaded
        .refuse_job(&job(image, "deu", "eng"), Some(1))
        .is_some_and(|r| r.contains("outside calibrated trust")));
    assert!(reloaded
        .refuse_job(&job(image, "eng", "frak2021"), Some(1))
        .is_some_and(|r| r.contains("outside calibrated trust")));
    assert!(reloaded
        .refuse_job(&job(&other_image, "deu", "frak2021"), Some(1))
        .is_some());

    // Campaign-scoped onboarding eligibility: English skips {1, 8} and offers Gold to {9};
    // German skips {1, 9} and offers Gold to {8}; unscoped `refuse` fails closed on multi-scope.
    assert!(reloaded
        .refuse_campaign(image, eng_manifest, &scope(), Some(1))
        .is_none());
    assert!(reloaded
        .refuse_campaign(image, eng_manifest, &scope(), Some(8))
        .is_none());
    assert!(reloaded
        .refuse_campaign(image, eng_manifest, &scope(), Some(9))
        .is_some());
    assert!(reloaded
        .refuse_campaign(image, deu_manifest, &deu_scope, Some(1))
        .is_none());
    assert!(reloaded
        .refuse_campaign(image, deu_manifest, &deu_scope, Some(9))
        .is_none());
    assert!(reloaded
        .refuse_campaign(image, deu_manifest, &deu_scope, Some(8))
        .is_some());
    assert!(reloaded.refuse(image, Some(1)).is_some());

    // A later terminal client error in deu/frak2021 revokes Host 9 in deu/frak2021 without touching eng/eng.
    let revoke_outcome = serde_json::json!({
        "schema_version": 3,
        "app": "usnm_gold",
        "app_version_id": 40,
        "bundle_version": 1,
        "canonical": false,
        "dpi": 300,
        "engine_image": image,
        "host_id": 9,
        "language": "deu",
        "manifest_sha256": deu_manifest,
        "outcome": crate::gold::collect::BOINC_OUTCOME_CLIENT_ERROR,
        "exit_status": 1,
        "profile": "frak2021",
        "psm": 3,
        "received_at": 1_700_000_400,
        "result_id": 104,
        "sent_at": 1_700_000_350,
        "server_state": crate::gold::collect::BOINC_SERVER_STATE_OVER,
        "workunit": format!("usnm_gold_{}", "4".repeat(64)),
        "workunit_assimilate_state": crate::gold::collect::BOINC_ASSIMILATE_STATE_DONE,
        "workunit_result_count": 1,
    })
    .to_string();
    let existing_outcomes = std::fs::read_to_string(&deu_outcomes).unwrap();
    std::fs::write(
        &deu_outcomes,
        format!("{existing_outcomes}\n{revoke_outcome}"),
    )
    .unwrap();
    let deu_rebuilt = Trust::build_with_outcomes(
        std::slice::from_ref(&deu_reports),
        std::slice::from_ref(&deu_outcomes),
        0.06755715386591318,
        deu_manifest,
        deu_scope,
    )
    .unwrap();
    let updated = deu_rebuilt.promote_to(&trust_path, None).unwrap();
    assert!(updated.refuse_job(&deu_job, Some(9)).is_some());
    assert!(updated.refuse_job(&deu_job, Some(1)).is_none());
    assert!(updated.refuse_job(&eng_job, Some(1)).is_none());
    assert!(updated.refuse_job(&eng_job, Some(8)).is_none());

    // Corrupting `policies` to disagree with top-level primary scope or duplicating a scope fails closed.
    let mut mismatch = serde_json::to_value(&updated).unwrap();
    mismatch["policies"][1]["max_cer"] = serde_json::json!(0.5);
    std::fs::write(&trust_path, mismatch.to_string()).unwrap();
    assert!(Trust::load(&trust_path).is_err());

    let mut duplicate = serde_json::to_value(&updated).unwrap();
    let dup_entry = duplicate["policies"][0].clone();
    duplicate["policies"]
        .as_array_mut()
        .unwrap()
        .push(dup_entry);
    std::fs::write(&trust_path, duplicate.to_string()).unwrap();
    assert!(Trust::load(&trust_path).is_err());
}

#[test]
fn promote_to_preserves_distinct_destination_policies_and_locks_directory() {
    let tmp = tempfile::tempdir().unwrap();
    let out_dir = tmp.path().join("shared");
    let stage_dir = tmp.path().join("stage");
    std::fs::create_dir_all(&out_dir).unwrap();
    std::fs::create_dir_all(&stage_dir).unwrap();
    let out_path = out_dir.join("trust.json");
    let merge_path = stage_dir.join("merge-source.json");
    let image = "sha256:247c131a599403645c4c96782c0556dc27f27a5d991c764b4b9565182a8c71aa";
    let eng_manifest = "d8cd7279090a6427c0cc6f0e82573e3771c27f90df6500bf5a44b268f6e0f05f";
    let deu_manifest = "e24325e6ad77df7f5345859b9dfb524b590cb6db728876aefabecdeea35c81cd";
    let fra_manifest = "b94d27b9934d3e08a52e52d7da7dabfac484efe37a5380ee9088f7ace2efcde9";

    // Existing destination `--out` holds `eng/eng` (hosts {1, 8}) and an older `deu/frak2021` (host {9}).
    let (eng_r1, eng_o1) = native_report_and_outcome(
        '1',
        1,
        image,
        1,
        eng_manifest,
        "eng",
        "eng",
        0.04,
        1_700_000_100,
    );
    let (eng_r8, eng_o8) = native_report_and_outcome(
        '2',
        2,
        image,
        8,
        eng_manifest,
        "eng",
        "eng",
        0.05,
        1_700_000_200,
    );
    let eng_reports = stage_dir.join("eng-reports.jsonl");
    let eng_outcomes = stage_dir.join("eng-outcomes.jsonl");
    std::fs::write(&eng_reports, [eng_r1, eng_r8].join("\n")).unwrap();
    std::fs::write(&eng_outcomes, [eng_o1, eng_o8].join("\n")).unwrap();
    let eng_trust = Trust::build_with_outcomes(
        std::slice::from_ref(&eng_reports),
        std::slice::from_ref(&eng_outcomes),
        0.08734328574534386,
        eng_manifest,
        scope(),
    )
    .unwrap();

    let deu_scope = Scope {
        language: "deu".into(),
        profile: "frak2021".into(),
        psm: 3,
        dpi: 300,
    };
    let (deu_r9, deu_o9) = native_report_and_outcome(
        '3',
        3,
        image,
        9,
        deu_manifest,
        "deu",
        "frak2021",
        0.05,
        1_700_000_300,
    );
    let deu_old_reports = stage_dir.join("deu-old-reports.jsonl");
    let deu_old_outcomes = stage_dir.join("deu-old-outcomes.jsonl");
    std::fs::write(&deu_old_reports, &deu_r9).unwrap();
    std::fs::write(&deu_old_outcomes, &deu_o9).unwrap();
    let deu_old = Trust::build_with_outcomes(
        std::slice::from_ref(&deu_old_reports),
        std::slice::from_ref(&deu_old_outcomes),
        0.06755715386591318,
        deu_manifest,
        deu_scope.clone(),
    )
    .unwrap();
    eng_trust.promote_to(&out_path, None).unwrap();
    deu_old.promote_to(&out_path, None).unwrap();

    // Distinct `--merge` file has `fra/fra` (host {7}) and `deu/frak2021` (hosts {1, 9}),
    // but does NOT contain `eng/eng`.
    let fra_scope = Scope {
        language: "fra".into(),
        profile: "fra".into(),
        psm: 3,
        dpi: 300,
    };
    let (fra_r7, fra_o7) = native_report_and_outcome(
        '4',
        4,
        image,
        7,
        fra_manifest,
        "fra",
        "fra",
        0.03,
        1_700_000_400,
    );
    let fra_reports = stage_dir.join("fra-reports.jsonl");
    let fra_outcomes = stage_dir.join("fra-outcomes.jsonl");
    std::fs::write(&fra_reports, &fra_r7).unwrap();
    std::fs::write(&fra_outcomes, &fra_o7).unwrap();
    let fra_trust = Trust::build_with_outcomes(
        std::slice::from_ref(&fra_reports),
        std::slice::from_ref(&fra_outcomes),
        0.07,
        fra_manifest,
        fra_scope,
    )
    .unwrap();
    let (deu_r1, deu_o1) = native_report_and_outcome(
        '5',
        5,
        image,
        1,
        deu_manifest,
        "deu",
        "frak2021",
        0.05,
        1_700_000_500,
    );
    let deu_mid_reports = stage_dir.join("deu-mid-reports.jsonl");
    let deu_mid_outcomes = stage_dir.join("deu-mid-outcomes.jsonl");
    std::fs::write(&deu_mid_reports, [deu_r1.clone(), deu_r9].join("\n")).unwrap();
    std::fs::write(&deu_mid_outcomes, [deu_o1.clone(), deu_o9].join("\n")).unwrap();
    let deu_mid = Trust::build_with_outcomes(
        std::slice::from_ref(&deu_mid_reports),
        std::slice::from_ref(&deu_mid_outcomes),
        0.06755715386591318,
        deu_manifest,
        deu_scope.clone(),
    )
    .unwrap();
    fra_trust.promote_to(&merge_path, None).unwrap();
    deu_mid.promote_to(&merge_path, None).unwrap();

    // Newly promoted `self` updates `deu/frak2021` to host {1} only (host 9 revoked).
    let deu_new_reports = stage_dir.join("deu-new-reports.jsonl");
    let deu_new_outcomes = stage_dir.join("deu-new-outcomes.jsonl");
    std::fs::write(&deu_new_reports, &deu_r1).unwrap();
    std::fs::write(&deu_new_outcomes, &deu_o1).unwrap();
    let deu_new = Trust::build_with_outcomes(
        std::slice::from_ref(&deu_new_reports),
        std::slice::from_ref(&deu_new_outcomes),
        0.06755715386591318,
        deu_manifest,
        deu_scope,
    )
    .unwrap();

    // Promoting `deu_new` with `--merge merge_path --out out_path` must preserve destination-only
    // `eng/eng` ({1, 8}), merge `fra/fra` ({7}) from `merge_path`, and apply `deu_new` ({1}) with
    // precedence `out < merge_from < self`.
    let promoted = deu_new.promote_to(&out_path, Some(&merge_path)).unwrap();
    assert_eq!(promoted.scope, Some(scope()));
    assert_eq!(
        promoted.policy_for("eng", "eng").unwrap().hosts[image],
        BTreeSet::from([1, 8])
    );
    assert_eq!(
        promoted.policy_for("fra", "fra").unwrap().hosts[image],
        BTreeSet::from([7])
    );
    assert_eq!(
        promoted.policy_for("deu", "frak2021").unwrap().hosts[image],
        BTreeSet::from([1])
    );

    // Holding the destination directory lock blocks/refuses a competing `promote_to` across the
    // entire read–merge–write operation without overwriting `out_path`.
    let held_lock = crate::Lock::take(&out_dir).unwrap();
    assert!(deu_old.promote_to(&out_path, None).is_err());
    drop(held_lock);
    assert_eq!(
        Trust::load(&out_path)
            .unwrap()
            .policy_for("deu", "frak2021")
            .unwrap()
            .hosts[image],
        BTreeSet::from([1])
    );

    // `promote_to` cleanly upgrades a legacy v1–v3 or unscoped v4 `--out` file by discarding
    // uncalibrated legacy eligibility while keeping `Trust::load` strict for collection.
    for version in [1, 2, 3, 4] {
        let legacy = serde_json::json!({
            "v": version,
            "max_cer": 0.1,
            "hosts": { image: [42, 99] }
        });
        std::fs::write(&out_path, serde_json::to_vec_pretty(&legacy).unwrap()).unwrap();
        assert!(Trust::load(&out_path).is_err());
        let upgraded = eng_trust.promote_to(&out_path, None).unwrap();
        assert_eq!(upgraded, eng_trust);
        assert_eq!(Trust::load(&out_path).unwrap(), eng_trust);
        assert_eq!(
            upgraded.campaign_trusted_hosts(image, eng_manifest, &scope()),
            Some(&BTreeSet::from([1, 8]))
        );
    }

    // Corrupt or unsupported-version `--out` files still fail closed during promotion.
    std::fs::write(&out_path, r#"{"v": 99, "max_cer": 0.1, "hosts": {}}"#).unwrap();
    assert!(eng_trust.promote_to(&out_path, None).is_err());

    // An oversized merged policy is rejected before replacing the destination file, leaving
    // the existing readable trust artifact unchanged.
    std::fs::remove_file(&out_path).unwrap();
    eng_trust.promote_to(&out_path, None).unwrap();
    let before_oversized = std::fs::read(&out_path).unwrap();
    assert!(deu_old
        .promote_to_with_limit(&out_path, None, before_oversized.len())
        .is_err());
    assert_eq!(std::fs::read(&out_path).unwrap(), before_oversized);
    assert_eq!(Trust::load(&out_path).unwrap(), eng_trust);
}

const ADMIT_IMAGE: &str = "sha256:247c131a599403645c4c96782c0556dc27f27a5d991c764b4b9565182a8c71aa";
const ADMIT_MANIFEST: &str = "d8cd7279090a6427c0cc6f0e82573e3771c27f90df6500bf5a44b268f6e0f05f";
const ADMIT_CER: f64 = 0.08734328574534386;

fn two_scope_list() -> serde_json::Value {
    let eng = serde_json::json!({
        "hosts": {ADMIT_IMAGE: [1, 8]}, "manifest_sha256": ADMIT_MANIFEST,
        "scope": {"language": "eng", "profile": "eng", "psm": 3, "dpi": 300},
        "max_cer": ADMIT_CER,
    });
    let deu = serde_json::json!({
        "hosts": {ADMIT_IMAGE: [1, 2, 3]}, "manifest_sha256": "7".repeat(64),
        "scope": {"language": "deu", "profile": "frak2021", "psm": 3, "dpi": 300},
        "max_cer": 0.2,
    });
    serde_json::json!({
        "hosts": {ADMIT_IMAGE: [1, 8]}, "manifest_sha256": ADMIT_MANIFEST,
        "scope": {"language": "eng", "profile": "eng", "psm": 3, "dpi": 300},
        "max_cer": ADMIT_CER, "policies": [deu, eng], "v": TRUST_VERSION,
    })
}

#[test]
fn admitting_hosts_adds_to_one_scope_and_keeps_every_other_entry() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("trust.json");
    std::fs::write(&path, serde_json::to_vec_pretty(&two_scope_list()).unwrap()).unwrap();
    let before = std::fs::read(&path).unwrap();
    let admitted = Trust::admit_hosts(
        &path,
        None,
        &scope(),
        ADMIT_MANIFEST,
        ADMIT_CER,
        ADMIT_IMAGE,
        &BTreeSet::from([2, 8]),
    )
    .unwrap()
    .unwrap();
    assert_eq!(admitted.added, BTreeSet::from([2]));
    assert_eq!(
        admitted.before_sha256,
        usnm_ocr_contract::boinc::sha256(&before)
    );
    let after = std::fs::read(&path).unwrap();
    assert_eq!(
        admitted.after_sha256,
        usnm_ocr_contract::boinc::sha256(&after)
    );
    let t = Trust::load(&path).unwrap();
    let eng = t.policy_for("eng", "eng").unwrap();
    assert_eq!(eng.hosts[ADMIT_IMAGE], BTreeSet::from([1, 2, 8]));
    assert_eq!(
        (eng.max_cer, eng.manifest_sha256.as_str()),
        (ADMIT_CER, ADMIT_MANIFEST)
    );
    assert_eq!(t.hosts[ADMIT_IMAGE], BTreeSet::from([1, 2, 8]));
    let deu = t.policy_for("deu", "frak2021").unwrap();
    assert_eq!(deu.hosts[ADMIT_IMAGE], BTreeSet::from([1, 2, 3]));
    assert_eq!(deu.max_cer, 0.2);
    // Again: nothing new, so the file is not rewritten.
    let again = Trust::admit_hosts(
        &path,
        None,
        &scope(),
        ADMIT_MANIFEST,
        ADMIT_CER,
        ADMIT_IMAGE,
        &BTreeSet::from([2]),
    )
    .unwrap()
    .unwrap();
    assert!(again.added.is_empty());
    assert_eq!(again.before_sha256, again.after_sha256);
    assert_eq!(std::fs::read(&path).unwrap(), after);
}

#[test]
fn admitting_into_a_single_scope_list_or_a_new_image_keeps_the_calibration() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("trust.json");
    let list = serde_json::json!({
        "hosts": {ADMIT_IMAGE: [1]}, "manifest_sha256": ADMIT_MANIFEST,
        "scope": {"language": "eng", "profile": "eng", "psm": 3, "dpi": 300},
        "max_cer": ADMIT_CER, "v": 4,
    });
    std::fs::write(&path, serde_json::to_vec(&list).unwrap()).unwrap();
    let other = format!("sha256:{}", "e".repeat(64));
    Trust::admit_hosts(
        &path,
        None,
        &scope(),
        ADMIT_MANIFEST,
        ADMIT_CER,
        &other,
        &BTreeSet::from([5]),
    )
    .unwrap();
    let t = Trust::load(&path).unwrap();
    assert_eq!(t.v, 4);
    assert!(t.policies.is_empty());
    assert_eq!(t.hosts[ADMIT_IMAGE], BTreeSet::from([1]));
    assert_eq!(t.hosts[&other], BTreeSet::from([5]));
    assert_eq!(t.max_cer, ADMIT_CER);
}

#[test]
fn admitting_refuses_a_changed_calibration_an_unknown_scope_or_a_legacy_list() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("trust.json");
    std::fs::write(&path, serde_json::to_vec_pretty(&two_scope_list()).unwrap()).unwrap();
    let before = std::fs::read(&path).unwrap();
    let hosts = BTreeSet::from([2]);
    let fra = Scope {
        language: "fra".into(),
        profile: "fra".into(),
        psm: 3,
        dpi: 300,
    };
    for (scope, manifest, cer, image, hosts) in [
        (
            scope(),
            "c".repeat(64),
            ADMIT_CER,
            ADMIT_IMAGE.to_owned(),
            hosts.clone(),
        ),
        (
            scope(),
            ADMIT_MANIFEST.to_owned(),
            0.09,
            ADMIT_IMAGE.to_owned(),
            hosts.clone(),
        ),
        (
            fra,
            ADMIT_MANIFEST.to_owned(),
            ADMIT_CER,
            ADMIT_IMAGE.to_owned(),
            hosts.clone(),
        ),
        (
            scope(),
            ADMIT_MANIFEST.to_owned(),
            ADMIT_CER,
            "worker:latest".to_owned(),
            hosts.clone(),
        ),
        (
            scope(),
            ADMIT_MANIFEST.to_owned(),
            ADMIT_CER,
            ADMIT_IMAGE.to_owned(),
            BTreeSet::from([0]),
        ),
        (
            scope(),
            ADMIT_MANIFEST.to_owned(),
            ADMIT_CER,
            ADMIT_IMAGE.to_owned(),
            BTreeSet::new(),
        ),
    ] {
        assert!(Trust::admit_hosts(&path, None, &scope, &manifest, cer, &image, &hosts).is_err());
        assert_eq!(std::fs::read(&path).unwrap(), before);
    }
    let legacy = serde_json::json!({"hosts": {ADMIT_IMAGE: [1]}, "max_cer": 0.1, "v": 3});
    std::fs::write(&path, serde_json::to_vec(&legacy).unwrap()).unwrap();
    assert!(Trust::admit_hosts(
        &path,
        None,
        &scope(),
        ADMIT_MANIFEST,
        ADMIT_CER,
        ADMIT_IMAGE,
        &BTreeSet::from([2])
    )
    .is_err());
    assert!(Trust::admit_hosts(
        &tmp.path().join("missing.json"),
        None,
        &scope(),
        ADMIT_MANIFEST,
        ADMIT_CER,
        ADMIT_IMAGE,
        &BTreeSet::from([2])
    )
    .is_err());
}

#[test]
fn admitting_against_an_expected_version_writes_nothing_once_the_list_changed() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("trust.json");
    std::fs::write(&path, serde_json::to_vec_pretty(&two_scope_list()).unwrap()).unwrap();
    let before = std::fs::read(&path).unwrap();
    let hosts = BTreeSet::from([2]);
    let stale = "0".repeat(64);
    let admit = |expected: &str| {
        Trust::admit_hosts(
            &path,
            Some(expected),
            &scope(),
            ADMIT_MANIFEST,
            ADMIT_CER,
            ADMIT_IMAGE,
            &hosts,
        )
        .unwrap()
    };
    assert!(admit(&stale).is_none());
    assert_eq!(std::fs::read(&path).unwrap(), before);
    let current = usnm_ocr_contract::boinc::sha256(&before);
    assert_eq!(admit(&current).unwrap().added, hosts);
}

const HOLD: &str = "German pages stay out of publishing until calibrated";

fn deu_scope() -> Scope {
    Scope {
        language: "deu".into(),
        profile: "frak2021".into(),
        psm: 3,
        dpi: 300,
    }
}

/// Live-shaped v5 list: English trusted for hosts 1 and 8, German held at `cap`.
fn held_list(cap: f64) -> Trust {
    let mut list: Trust = serde_json::from_value(two_scope_list()).unwrap();
    let deu = &mut list.policies[0];
    assert_eq!(deu.scope, deu_scope());
    deu.hosts.clear();
    deu.max_cer = cap;
    deu.hold = Some(HOLD.into());
    list.validate().unwrap();
    list
}

#[test]
fn a_hold_needs_a_one_line_reason_no_hosts_and_a_scope_other_than_the_primary() {
    // The 20 Oct provisional list has no hold and still loads as it is.
    let live: Trust = serde_json::from_value(two_scope_list()).unwrap();
    live.validate().unwrap();
    assert!(live.policies.iter().all(|p| p.hold.is_none()));
    assert!(!serde_json::to_string(&live).unwrap().contains("hold"));

    let held = held_list(0.179);
    let json = serde_json::to_string(&held).unwrap();
    assert_eq!(serde_json::from_str::<Trust>(&json).unwrap(), held);
    for bad in ["", "   ", "two\nlines", &"x".repeat(513)] {
        let mut t = held.clone();
        t.policies[0].hold = Some(bad.into());
        assert!(t.validate().is_err(), "{bad:?}");
    }
    let mut t = held.clone();
    t.policies[0]
        .hosts
        .insert(ADMIT_IMAGE.into(), BTreeSet::from([1]));
    assert!(t
        .validate()
        .unwrap_err()
        .to_string()
        .contains("must list no hosts"));
    let mut t = held.clone();
    t.policies[1].hold = Some(HOLD.into());
    t.policies[1].hosts.clear();
    t.hosts.clear();
    assert!(t
        .validate()
        .unwrap_err()
        .to_string()
        .contains("primary trust scope cannot be held"));
}

#[test]
fn a_held_scope_is_kept_whatever_the_host_and_other_scopes_are_unaffected() {
    let held = held_list(0.179);
    let german = job(ADMIT_IMAGE, "deu", "frak2021");
    let reason = held.scope_hold(&german).unwrap();
    assert_eq!(
        reason,
        format!("scope deu/frak2021 is held from publication: {HOLD}")
    );
    // The hold doesn't depend on the host; a result with no host id is refused for that first.
    for host in [1, 3, 99] {
        assert_eq!(held.refuse_job(&german, Some(host)).as_ref(), Some(&reason));
    }
    assert!(held.refuse_job(&german, None).is_some());
    assert!(held.trusted_hosts_for_job(&german).is_empty());
    assert_eq!(
        held.refuse_campaign(ADMIT_IMAGE, &"7".repeat(64), &deu_scope(), Some(1)),
        Some(reason)
    );
    // Only the exact held scope: another profile, PSM, DPI or engine is outside it, and so
    // refused (not kept) as before.
    let mut other = german.clone();
    other.engine.profile = "deu".into();
    assert!(held.scope_hold(&other).is_none() && held.refuse_job(&other, Some(1)).is_some());
    let mut other = german.clone();
    other.engine.psm = 6;
    assert!(held.scope_hold(&other).is_none() && held.refuse_job(&other, Some(1)).is_some());
    let mut other = german.clone();
    other.engine.kind = usnm_ocr_contract::routing::EngineKind::NdlocrLite;
    assert!(held.scope_hold(&other).is_none());
    let english = job(ADMIT_IMAGE, "eng", "eng");
    assert!(held.scope_hold(&english).is_none());
    assert!(held.refuse_job(&english, Some(1)).is_none());
    assert!(held.refuse_job(&english, Some(3)).is_some());
    assert_eq!(held.trusted_hosts_for_job(&english), BTreeSet::from([1, 8]));
    // An invalid list built in code holds nothing, but refuses every job, so none is published.
    let mut invalid = held.clone();
    invalid.policies[0]
        .hosts
        .insert(ADMIT_IMAGE.into(), BTreeSet::from([1]));
    assert!(invalid.scope_hold(&german).is_none());
    assert!(invalid
        .refuse_job(&german, Some(1))
        .unwrap()
        .starts_with("invalid calibrated trust policy"));
}

#[test]
fn a_hold_is_lifted_only_by_a_calibration_within_its_limit() {
    let held = held_list(0.179);
    let calibrated = |max_cer: f64| Trust {
        hosts: BTreeMap::from([(ADMIT_IMAGE.to_owned(), BTreeSet::from([2]))]),
        manifest_sha256: Some("9".repeat(64)),
        scope: Some(deu_scope()),
        max_cer,
        policies: Vec::new(),
        holds: Default::default(),
        v: TRUST_VERSION,
    };
    // The 20 Oct policy again, or anything above the limit, is refused.
    for max_cer in [1.0, 0.18] {
        assert!(held
            .merge(&calibrated(max_cer))
            .unwrap_err()
            .to_string()
            .contains("held until calibrated with max_cer <= 0.179"));
    }
    // Still held, its limit can be tightened by a merge, but not raised.
    assert!(held
        .merge(&held_list(0.2))
        .unwrap_err()
        .to_string()
        .contains("held until calibrated with max_cer <= 0.179"));
    let tightened = held.merge(&held_list(0.1)).unwrap();
    let deu = tightened.policy_for("deu", "frak2021").unwrap();
    assert_eq!((deu.hold.as_deref(), deu.max_cer), (Some(HOLD), 0.1));
    for max_cer in [0.179, 0.05] {
        let lifted = held.merge(&calibrated(max_cer)).unwrap();
        let deu = lifted.policy_for("deu", "frak2021").unwrap();
        assert_eq!((deu.hold, deu.max_cer), (None, max_cer));
        let german = job(ADMIT_IMAGE, "deu", "frak2021");
        assert!(lifted.scope_hold(&german).is_none());
        assert!(lifted.refuse_job(&german, Some(2)).is_none());
        assert!(lifted.refuse_job(&german, Some(1)).is_some());
    }

    // Re-promoting English (`gold trust` with --merge) keeps the hold, through the file too.
    let tmp = tempfile::tempdir().unwrap();
    let out = tmp.path().join("trust.json");
    std::fs::write(&out, serde_json::to_vec_pretty(&held).unwrap()).unwrap();
    let english = Trust {
        hosts: BTreeMap::from([(ADMIT_IMAGE.to_owned(), BTreeSet::from([1, 8, 9]))]),
        manifest_sha256: Some(ADMIT_MANIFEST.into()),
        scope: Some(scope()),
        max_cer: ADMIT_CER,
        policies: Vec::new(),
        holds: Default::default(),
        v: TRUST_VERSION,
    };
    let merged = english.promote_to(&out, None).unwrap();
    assert_eq!(Trust::load(&out).unwrap(), merged);
    let deu = merged.policy_for("deu", "frak2021").unwrap();
    assert_eq!(
        (deu.hold.as_deref(), deu.max_cer, deu.hosts.is_empty()),
        (Some(HOLD), 0.179, true)
    );
    assert_eq!(merged.hosts[ADMIT_IMAGE], BTreeSet::from([1, 8, 9]));
    // A calibration above the limit leaves the file as it was.
    let before = std::fs::read(&out).unwrap();
    assert!(calibrated(0.2).promote_to(&out, None).is_err());
    assert_eq!(std::fs::read(&out).unwrap(), before);

    // Through `--merge` too: `out` holds German at 0.179, the merge source has an unheld German
    // policy at 0.15, and the new policy is at 0.2. Merged one by one, the second step would no
    // longer see a hold; the result is checked against `out`'s holds and refused.
    let merge_from = tmp.path().join("merge.json");
    let unheld = held.merge(&calibrated(0.15)).unwrap();
    std::fs::write(&merge_from, serde_json::to_vec_pretty(&unheld).unwrap()).unwrap();
    assert_eq!(unheld.policy_for("deu", "frak2021").unwrap().max_cer, 0.15);
    let err = calibrated(0.2)
        .promote_to(&out, Some(&merge_from))
        .unwrap_err()
        .to_string();
    assert!(
        err.contains("held until calibrated with max_cer <= 0.179"),
        "{err}"
    );
    assert_eq!(std::fs::read(&out).unwrap(), before);
    // Within the limit, the same chain lifts the hold.
    let lifted = calibrated(0.1).promote_to(&out, Some(&merge_from)).unwrap();
    let deu = lifted.policy_for("deu", "frak2021").unwrap();
    assert_eq!((deu.hold.as_deref(), deu.max_cer), (None, 0.1));

    // A hold can be put on a calibrated scope, but not on the primary.
    let live: Trust = serde_json::from_value(two_scope_list()).unwrap();
    assert_eq!(live.merge(&held).unwrap(), held);
    let eng_held = ScopedPolicy {
        hosts: BTreeMap::new(),
        manifest_sha256: ADMIT_MANIFEST.into(),
        scope: scope(),
        max_cer: ADMIT_CER,
        hold: Some(HOLD.into()),
        line_basis: None,
    };
    let deu_primary = Trust {
        policies: vec![
            calibrated(0.1).effective_policies().unwrap()[0].clone(),
            eng_held,
        ],
        ..calibrated(0.1)
    };
    assert!(held
        .merge(&deu_primary)
        .unwrap_err()
        .to_string()
        .contains("primary trust scope cannot be held"));
}

#[test]
fn admitting_hosts_refuses_a_held_scope() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("trust.json");
    std::fs::write(&path, serde_json::to_vec_pretty(&held_list(0.179)).unwrap()).unwrap();
    let before = std::fs::read(&path).unwrap();
    let err = Trust::admit_hosts(
        &path,
        None,
        &deu_scope(),
        &"7".repeat(64),
        0.179,
        ADMIT_IMAGE,
        &BTreeSet::from([1]),
    )
    .unwrap_err();
    assert!(err.to_string().contains("held from publication"), "{err}");
    assert_eq!(std::fs::read(&path).unwrap(), before);
}

/// The policy reviewed for the BOINC server container (#835): byte for byte what `gold trust` would write back.
#[test]
fn the_reviewed_german_hold_keeps_english_as_it_is_live() {
    const REVIEWED: &[u8] =
        include_bytes!("../../../../docs/notes/2026-11-05-german-trust-hold.json");
    let t = Trust::from_bytes(REVIEWED, Path::new("reviewed")).unwrap();
    assert_eq!(serde_json::to_vec_pretty(&t).unwrap(), REVIEWED);
    let german = job(ADMIT_IMAGE, "deu", "frak2021");
    let reason = t.scope_hold(&german).unwrap();
    assert!(reason.contains("held from publication") && reason.contains("#835"));
    for host in 1..=20 {
        assert_eq!(t.refuse_job(&german, Some(host)).as_ref(), Some(&reason));
    }
    let deu = t.policy_for("deu", "frak2021").unwrap();
    assert_eq!(deu.max_cer, 0.179);
    let english = job(ADMIT_IMAGE, "eng", "eng");
    let trusted = BTreeSet::from([1, 2, 8, 9, 10, 12]);
    assert_eq!(t.trusted_hosts_for_job(&english), trusted);
    for host in 1..=20 {
        assert_eq!(
            t.refuse_job(&english, Some(host)).is_none(),
            trusted.contains(&host),
            "{host}"
        );
    }
    let eng = t.policy_for("eng", "eng").unwrap();
    assert_eq!(
        (eng.manifest_sha256.as_str(), eng.max_cer),
        (ADMIT_MANIFEST, ADMIT_CER)
    );
}

/// The policy reviewed for the BOINC server container on 7 November: the live German hold plus a Serbian hold, byte
/// for byte what `gold trust` would write back. The Serbian scope is the one a Serbian job
/// carries: `export` routes `srp` to the first catalog profile whose models the image holds.
#[test]
fn the_reviewed_serbian_hold_holds_the_scope_serbian_jobs_carry() {
    const REVIEWED: &[u8] =
        include_bytes!("../../../../docs/notes/2026-11-07-serbian-trust-hold.json");
    const GERMAN: &[u8] =
        include_bytes!("../../../../docs/notes/2026-11-05-german-trust-hold.json");
    let t = Trust::from_bytes(REVIEWED, Path::new("reviewed")).unwrap();
    assert_eq!(serde_json::to_vec_pretty(&t).unwrap(), REVIEWED);
    let route = usnm_ocr_worker::engine::route("srp", &crate::installed_models()).unwrap();
    assert_eq!(route.profile, "srp+srp_latn");
    let serbian = job(ADMIT_IMAGE, "srp", &route.profile);
    let reason = t.scope_hold(&serbian).unwrap();
    assert!(reason.contains("held from publication") && reason.contains("Serbian"));
    for host in 1..=20 {
        assert_eq!(t.refuse_job(&serbian, Some(host)).as_ref(), Some(&reason));
    }
    assert!(t.trusted_hosts_for_job(&serbian).is_empty());
    let srp = t.policy_for("srp", "srp+srp_latn").unwrap();
    assert_eq!((srp.max_cer, srp.hosts.len()), (0.179, 0));
    // Everything else is the German hold as it is live.
    let live = Trust::from_bytes(GERMAN, Path::new("live")).unwrap();
    let mut without = t.clone();
    without.policies.retain(|p| p.scope.language != "srp");
    assert_eq!(without, live);
    let german = job(ADMIT_IMAGE, "deu", "frak2021");
    assert!(t.scope_hold(&german).unwrap().contains("#835"));
    let english = job(ADMIT_IMAGE, "eng", "eng");
    assert!(t.scope_hold(&english).is_none());
    assert_eq!(
        t.trusted_hosts_for_job(&english),
        BTreeSet::from([1, 2, 8, 9, 10, 12])
    );
    // Lifting the hold needs a calibration at or below its limit.
    assert!(t.merge(&calibrated_srp(0.18)).is_err());
    let lifted = t.merge(&calibrated_srp(0.1)).unwrap();
    assert!(lifted.scope_hold(&serbian).is_none());
}

fn calibrated_srp(max_cer: f64) -> Trust {
    let scope = Scope {
        language: "srp".into(),
        profile: "srp+srp_latn".into(),
        psm: 3,
        dpi: 300,
    };
    let hosts = BTreeMap::from([(ADMIT_IMAGE.to_string(), BTreeSet::from([1]))]);
    Trust {
        hosts,
        manifest_sha256: Some("7".repeat(64)),
        scope: Some(scope),
        max_cer,
        policies: Vec::new(),
        holds: Default::default(),
        v: TRUST_VERSION,
    }
}

/// A line-job scope (#1621) at PSM 13 trusting host 9, beside an English page scope trusting
/// host 7, both on the same image.
fn with_line_scope(max_cer: f64) -> Trust {
    let image = format!("sha256:{}", "a".repeat(64));
    let eng = ScopedPolicy {
        hosts: [(image.clone(), [7].into())].into(),
        manifest_sha256: MANIFEST.into(),
        scope: scope(),
        max_cer: 0.1,
        hold: None,
        line_basis: None,
    };
    let lines = ScopedPolicy {
        hosts: [(image, [9].into())].into(),
        manifest_sha256: MANIFEST.into(),
        scope: chr_lines(),
        max_cer,
        hold: None,
        line_basis: Some(LineBasis {
            page_scope: scope(),
            evidence: "#1621 e2e on 3 Phoenix pages".into(),
        }),
    };
    Trust {
        hosts: eng.hosts.clone(),
        manifest_sha256: Some(MANIFEST.into()),
        scope: Some(scope()),
        max_cer: 0.1,
        policies: vec![eng, lines],
        holds: Default::default(),
        v: TRUST_VERSION,
    }
}

fn chr_lines() -> Scope {
    Scope {
        language: "chr".into(),
        profile: "chr_phoenix".into(),
        psm: 13,
        dpi: 300,
    }
}

fn line_job(image: &str) -> usnm_ocr_contract::boinc::Job {
    use usnm_ocr_contract::boinc;
    let mut job: boinc::Job = serde_json::from_str(include_str!(
        "../../../usnm-ocr-contract/src/fixtures/boinc-tesseract.json"
    ))
    .unwrap();
    job.v = boinc::LINES_VERSION;
    job.engine.image = image.into();
    job.engine.profile = "chr_phoenix".into();
    job.engine.psm = boinc::LINE_PSM;
    job.lines = Some(boinc::LineRead {
        language: "chr".into(),
        psm: boinc::LINE_PSM,
        lines: vec![boinc::LineBox {
            id: "b0l0".into(),
            rect: [1, 1, 9, 9],
        }],
    });
    job.id = job.identity().unwrap();
    job.validate().unwrap();
    job
}

#[test]
fn psm_13_is_for_line_job_scopes_on_a_recorded_basis_only() {
    let t = with_line_scope(0.1);
    t.validate().unwrap();
    let round: Trust = serde_json::from_str(&serde_json::to_string(&t).unwrap()).unwrap();
    assert_eq!(round, t);
    // PSM 13 without a basis, or as the primary scope, isn't calibrated.
    let mut bare = t.clone();
    bare.policies[1].line_basis = None;
    assert!(bare.validate().is_err());
    let mut primary = t.clone();
    primary.scope.as_mut().unwrap().psm = 13;
    assert!(primary.validate().is_err());
    // A line scope names its evidence, and its basis is a page configuration.
    let mut silent = t.clone();
    silent.policies[1].line_basis.as_mut().unwrap().evidence = " ".into();
    assert!(silent.validate().is_err());
    let mut basis13 = t.clone();
    basis13.policies[1]
        .line_basis
        .as_mut()
        .unwrap()
        .page_scope
        .psm = 13;
    assert!(basis13.validate().is_err());
    // Its basis need not be in the list: the line scope stands on its own.
    let mut elsewhere = t.clone();
    elsewhere.policies[1]
        .line_basis
        .as_mut()
        .unwrap()
        .page_scope
        .profile = "fra".into();
    elsewhere.validate().unwrap();
    // A page scope at PSM 13 is refused, line basis or not.
    let mut page13 = t.clone();
    page13.policies[1].scope.language = "eng".into();
    assert!(page13.validate().is_err());
}

#[test]
fn line_jobs_take_their_own_hosts_and_page_jobs_theirs() {
    let image = format!("sha256:{}", "a".repeat(64));
    let t = with_line_scope(0.1);
    let job = line_job(&image);
    assert_eq!(t.refuse_job(&job, Some(9)), None);
    assert_eq!(t.trusted_hosts_for_job(&job), BTreeSet::from([9]));
    // The English page scope's host isn't trusted for line jobs, nor the other way round.
    assert!(t.refuse_job(&job, Some(7)).is_some());
    let mut page: usnm_ocr_contract::boinc::Job = serde_json::from_str(include_str!(
        "../../../usnm-ocr-contract/src/fixtures/boinc-tesseract.json"
    ))
    .unwrap();
    page.engine.image = image.clone();
    page.id = page.identity().unwrap();
    assert_eq!(t.refuse_job(&page, Some(7)), None);
    assert!(t.refuse_job(&page, Some(9)).is_some());
    // A line scope's own hold holds its line jobs; nothing else does.
    let mut held = t.clone();
    held.policies[1].hold = Some("held".into());
    held.policies[1].hosts.clear();
    held.validate().unwrap();
    assert!(held.scope_hold(&job).is_some());
    assert!(held.refuse_job(&job, Some(9)).is_some());
    assert!(held.scope_hold(&page).is_none());
    // A looser English page scope changes nothing for line jobs.
    let mut loose = t.clone();
    loose.policies[0].max_cer = 0.5;
    loose.max_cer = 0.5;
    assert_eq!(loose.refuse_job(&job, Some(9)), None);
    // Without a line scope, a PSM-3 page policy refuses every line job; the page job still
    // goes by its page scope, as before.
    let mut page_only = t.clone();
    page_only.policies.clear();
    assert!(page_only.refuse_job(&job, Some(9)).is_some());
    assert_eq!(page_only.refuse_job(&page, Some(7)), None);
    // Host admission never adds to a line scope.
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("trust.json");
    std::fs::write(&path, serde_json::to_vec_pretty(&t).unwrap()).unwrap();
    let err = Trust::admit_hosts(
        &path,
        None,
        &chr_lines(),
        MANIFEST,
        0.1,
        &image,
        &BTreeSet::from([2]),
    )
    .unwrap_err();
    assert!(err.to_string().contains("line-job scope"), "{err}");
}

/// The image line jobs run on (#1621).
const LINE_IMAGE: &str = "sha256:840487b2aaa5a696dae61ded8fdcf0217cdf683e24c14e50ef0e728406aa122c";

/// Gold reports for hosts 2, 9 and 10 on the line worker, and host 11 failing, in the English
/// page configuration, built as `gold trust --line-scope` builds them.
fn line_campaign(dir: &Path, cers: &[(u64, f64)]) -> (PathBuf, PathBuf) {
    let (mut reports, mut outcomes) = (Vec::new(), Vec::new());
    for (i, (host, cer)) in cers.iter().enumerate() {
        let (r, o) = native_report_and_outcome(
            char::from(b'a' + i as u8),
            100 + i as u64,
            LINE_IMAGE,
            *host,
            ADMIT_MANIFEST,
            "eng",
            "eng",
            *cer,
            1_800_000_000,
        );
        reports.push(r);
        outcomes.push(o);
    }
    let (r, o) = (dir.join("reports.jsonl"), dir.join("outcomes.jsonl"));
    std::fs::write(&r, reports.join("\n")).unwrap();
    std::fs::write(&o, outcomes.join("\n")).unwrap();
    (r, o)
}

fn line_policy_from(dir: &Path, cers: &[(u64, f64)]) -> ScopedPolicy {
    let (r, o) = line_campaign(dir, cers);
    Trust::build_with_outcomes(&[r], &[o], ADMIT_CER, ADMIT_MANIFEST, scope())
        .unwrap()
        .line_policy(chr_lines(), "#1621 line jobs on the line worker")
        .unwrap()
}

/// Promoting the line scope from a three-host campaign leaves English, and every other scope
/// of the list as it is live, byte for byte. Re-promoting English keeps the line scope.
#[test]
fn a_line_scope_promotion_never_touches_english_trust() {
    const LIVE: &[u8] = include_bytes!("../../../../docs/notes/2026-11-07-serbian-trust-hold.json");
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("trust.json");
    std::fs::write(&path, LIVE).unwrap();
    let live = Trust::load(&path).unwrap();
    let live_json: serde_json::Value = serde_json::from_slice(LIVE).unwrap();
    let campaign = tmp.path().join("campaign");
    std::fs::create_dir(&campaign).unwrap();
    let policy = line_policy_from(
        &campaign,
        &[(2, 0.0716), (9, 0.0716), (10, 0.0716), (11, 0.2)],
    );
    assert_eq!(policy.hosts[LINE_IMAGE], BTreeSet::from([2, 9, 10]));
    assert_eq!(policy.scope, chr_lines());
    assert_eq!(
        (policy.max_cer, policy.manifest_sha256.as_str()),
        (ADMIT_CER, ADMIT_MANIFEST)
    );
    let promoted = Trust::promote_line_scope(&path, policy.clone()).unwrap();
    assert_eq!(Trust::load(&path).unwrap(), promoted);
    // Everything but the new entry is the live list's JSON exactly.
    let mut after: serde_json::Value =
        serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
    let policies = after["policies"].as_array_mut().unwrap();
    let before_len = live_json["policies"].as_array().unwrap().len();
    assert_eq!(policies.len(), before_len + 1);
    let line_entry = policies
        .iter()
        .position(|p| p["scope"]["language"] == "chr")
        .unwrap();
    policies.remove(line_entry);
    assert_eq!(after, live_json);
    // English jobs are trusted on exactly the hosts and images they were; the line worker
    // gains no English host.
    let english = job(ADMIT_IMAGE, "eng", "eng");
    assert_eq!(
        promoted.trusted_hosts_for_job(&english),
        live.trusted_hosts_for_job(&english)
    );
    assert!(promoted
        .trusted_hosts_for_job(&job(LINE_IMAGE, "eng", "eng"))
        .is_empty());
    assert_eq!(
        promoted.policy_for("eng", "eng"),
        live.policy_for("eng", "eng")
    );
    let line = line_job(LINE_IMAGE);
    assert_eq!(
        promoted.trusted_hosts_for_job(&line),
        BTreeSet::from([2, 9, 10])
    );
    // A second line campaign replaces the line scope only.
    let again = tmp.path().join("again");
    std::fs::create_dir(&again).unwrap();
    let narrower =
        Trust::promote_line_scope(&path, line_policy_from(&again, &[(2, 0.0716)])).unwrap();
    assert_eq!(narrower.trusted_hosts_for_job(&line), BTreeSet::from([2]));
    assert_eq!(
        narrower.policy_for("eng", "eng"),
        live.policy_for("eng", "eng")
    );
    assert_eq!(
        (&narrower.hosts, &narrower.scope, narrower.max_cer),
        (&live.hosts, &live.scope, live.max_cer)
    );
    // Re-promoting English (`gold trust`, no line scope) keeps the line scope as it is.
    let mut eng = calibrated_srp(ADMIT_CER);
    eng.scope = Some(scope());
    eng.manifest_sha256 = Some(ADMIT_MANIFEST.into());
    let english_again = eng.promote_to(&path, None).unwrap();
    assert_eq!(
        english_again.policy_for("chr", "chr_phoenix"),
        narrower.policy_for("chr", "chr_phoenix")
    );
    // A line policy can't take a page scope's place, nor a page policy a line scope's.
    let mut clash = policy.clone();
    clash.scope = Scope { psm: 13, ..scope() };
    assert!(Trust::promote_line_scope(&path, clash).is_err());
    let mut page_chr = calibrated_srp(0.1);
    page_chr.scope = Some(Scope {
        language: "chr".into(),
        profile: "chr_phoenix".into(),
        psm: 3,
        dpi: 300,
    });
    assert!(english_again.merge(&page_chr).is_err());
    // A line scope needs a calibrated list to go into.
    let missing = tmp.path().join("none.json");
    assert!(Trust::promote_line_scope(&missing, policy).is_err());
    assert!(!missing.exists());
}
