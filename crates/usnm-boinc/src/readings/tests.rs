use super::*;
use serde_json::json;
use std::fmt::Write as _;

struct Project {
    dir: tempfile::TempDir,
}

/// One attempt to write into an export.
struct Try<'a> {
    id: i64,
    unit: i64,
    outcome: u8,
    exit: i64,
    log: &'a str,
}

const OK: Try = Try {
    id: 0,
    unit: 0,
    outcome: 1,
    exit: 0,
    log: "",
};

const BUNDLE: &str = "3aa/b1_ocr_bundle_json";
const CROPS: &str = "0f/c1_qwen_json";

impl Project {
    fn new() -> Self {
        let p = Self {
            dir: tempfile::tempdir().unwrap(),
        };
        for d in ["archives", "download/3aa", "download/0f"] {
            std::fs::create_dir_all(p.path(d)).unwrap();
        }
        let job = |page: &str| {
            json!({"job": {
                "message": {"page": page, "language": "eng", "reason": "worst"},
                "scan": {"sha256": "5ca"},
                "engine": {"version": "5.5.0", "profile": "eng", "psm": 3, "dpi": 300,
                           "timeout_secs": 1800, "image": "sha256:1", "models": "sha256:2"},
            }})
        };
        p.list(
            BUNDLE,
            &json!({"pages": [job("sn1/1900-01-02/ed-1/seq-1"), job("sn1/1900-01-02/ed-1/seq-2")]}),
        );
        p.list(
            CROPS,
            &json!({
                "doc_id": "sn2_1880-05-06_ed-1_seq-3", "language": "ger", "group": "g1",
                "input": {"sha256": "5cb"}, "model": "m1", "prompt_version": 3,
                "engine": {"image": "sha256:3", "llama": "sha256:4", "weights": "sha256:5"},
                "crops": [{"box": [1, 2, 30, 40], "loc": "words of LoC"}, {"box": [5, 6, 70, 80]}],
            }),
        );
        p
    }

    fn path(&self, at: &str) -> PathBuf {
        self.dir.path().join(at)
    }

    fn list(&self, at: &str, v: &serde_json::Value) {
        std::fs::write(self.path("download").join(at), v.to_string()).unwrap();
    }

    /// `units` are (id, page list or another input).
    fn export(&self, stamp: u64, units: &[(i64, &str)], tries: &[Try], end: &str) {
        let mut wu = String::from("<archive>\n");
        for (id, input) in units {
            write!(
                wu,
                "<workunit_archive>\n  <id>{id}</id>\n  <name>unit_{id}</name>\n  \
                 <xml_doc><file_info>\n    <name>x</name>\n    \
                 <url>https://boinc.example/usnmocr_download/{input}</url>\n    \
                 <url>https://boinc.example/usnmocr_download/3aa/other_pack</url>\n\
                 </file_info>\n</xml_doc>\n  <canonical_resultid>{}</canonical_resultid>\n\
                 </workunit_archive>\n",
                id * 10
            )
            .unwrap();
        }
        let mut results = String::from("<archive>\n");
        for t in tries {
            write!(
                results,
                "<result_archive>\n  <id>{}</id>\n  <workunitid>{}</workunitid>\n  \
                 <outcome>{}</outcome>\n  <hostid>7</hostid>\n  <sent_time>1700000000</sent_time>\n  \
                 <received_time>0</received_time>\n  <cpu_time>12.5</cpu_time>\n  \
                 <xml_doc_out><file_info>\n  <hostid>99</hostid>\n</file_info>\n</xml_doc_out>\n  \
                 <stderr_out>&lt;core_client_version&gt;\n{}\n</stderr_out>\n  \
                 <exit_status>{}</exit_status>\n  <validate_state>1</validate_state>\n\
                 </result_archive>\n",
                t.id, t.unit, t.outcome, t.log, t.exit
            )
            .unwrap();
        }
        std::fs::write(workunit_file(&self.path("archives"), stamp), wu + end).unwrap();
        std::fs::write(result_file(&self.path("archives"), stamp), results + end).unwrap();
    }

    fn args(&self) -> ReadingsArgs {
        ReadingsArgs {
            archives: self.path("archives"),
            download: self.path("download"),
            out: self.path("out"),
            withhold: Vec::new(),
            keep: 7,
            from_scratch: false,
            max_attempts: None,
        }
    }

    fn rows(&self, p: &Pointer) -> Vec<serde_json::Value> {
        use arrow_array::{cast::AsArray, types::Int64Type, Array};
        let file = File::open(self.path("out").join(&p.table)).unwrap();
        let reader = parquet::arrow::arrow_reader::ParquetRecordBatchReaderBuilder::try_new(file)
            .unwrap()
            .build()
            .unwrap();
        let mut rows = Vec::new();
        for b in reader {
            let b = b.unwrap();
            let int = |name: &str, i: usize| {
                let c = b.column_by_name(name).unwrap().as_primitive::<Int64Type>();
                c.is_valid(i).then(|| c.value(i))
            };
            let text = |name: &str, i: usize| {
                let c = b.column_by_name(name).unwrap().as_string::<i32>();
                c.is_valid(i).then(|| c.value(i).to_owned())
            };
            for i in 0..b.num_rows() {
                rows.push(json!({
                    "id": int("result_id", i), "host": int("host_id", i),
                    "outcome": text("outcome", i), "reason": text("reason", i),
                    "doc": text("doc_id", i), "reader": text("reader", i),
                    "regions": int("regions", i), "pages": int("pages_in_job", i),
                    "accepted": b.column_by_name("accepted").unwrap().as_boolean().value(i),
                }));
            }
        }
        rows
    }
}

fn at(second: i64) -> DateTime<Utc> {
    DateTime::from_timestamp(1_800_000_000 + second, 0).unwrap()
}

const END: &str = "</archive>\n";

#[test]
fn a_row_for_each_page_of_each_attempt_failures_included() {
    let p = Project::new();
    p.export(
        100,
        &[(1, BUNDLE), (2, CROPS), (3, "3aa/iris_job")],
        &[
            Try {
                id: 10,
                unit: 1,
                ..OK
            },
            Try {
                id: 11,
                unit: 1,
                outcome: 3,
                exit: 1,
                log: "Deadline exceeded",
            },
            Try {
                id: 20,
                unit: 2,
                ..OK
            },
            Try {
                id: 30,
                unit: 3,
                ..OK
            },
        ],
        END,
    );
    let pointer = update(&p.args(), at(0)).unwrap().unwrap();
    let e = &pointer.exports[&100];
    assert_eq!((e.rows, e.other_work, e.list_gone), (5, 1, 0));
    assert_eq!(e.attempts["ok"], 3);
    assert_eq!(
        e.kept,
        BTreeMap::from([("ok".into(), 2), ("client_error".into(), 1)])
    );
    assert_eq!(pointer, super::pointer(&p.path("out")).unwrap().unwrap());

    let rows = p.rows(&pointer);
    // The columns are read, not lines that look like them inside a document.
    assert!(rows.iter().all(|r| r["host"] == 7));
    assert_eq!(rows[1]["doc"], "sn1_1900-01-02_ed-1_seq-2");
    assert_eq!(rows[1]["accepted"], true);
    assert_eq!(rows[1]["reader"], "tesseract");
    assert_eq!(rows[1]["regions"], json!(null));
    assert_eq!(
        (&rows[2]["reason"], &rows[2]["accepted"]),
        (&json!("timed_out"), &json!(false))
    );
    assert_eq!(
        (&rows[4]["reader"], &rows[4]["regions"]),
        (&json!("llama.cpp"), &json!(2))
    );
}

#[test]
fn only_new_exports_are_added_and_the_newest_waits_until_it_is_finished() {
    let p = Project::new();
    // An older export may lack its end: db_purge was stopped, and nothing writes to it now.
    p.export(
        100,
        &[(1, BUNDLE)],
        &[Try {
            id: 10,
            unit: 1,
            ..OK
        }],
        "",
    );
    p.export(
        200,
        &[(2, CROPS)],
        &[Try {
            id: 20,
            unit: 2,
            ..OK
        }],
        "",
    );
    let first = update(&p.args(), at(0)).unwrap().unwrap();
    assert_eq!(first.exports.keys().collect::<Vec<_>>(), [&100]);
    assert_eq!(update(&p.args(), at(1)).unwrap(), None);

    // Purged twice: the attempt stays one attempt.
    p.export(
        200,
        &[(1, BUNDLE), (2, CROPS)],
        &[
            Try {
                id: 10,
                unit: 1,
                ..OK
            },
            Try {
                id: 20,
                unit: 2,
                ..OK
            },
        ],
        END,
    );
    // The first export's page list may go once it has been read.
    std::fs::remove_file(p.path("download").join(BUNDLE)).unwrap();
    let second = update(&p.args(), at(2)).unwrap().unwrap();
    assert_eq!((second.rows, second.exports[&200].repeated), (3, 1));
    let rows = p.rows(&second);
    assert_eq!(rows[0]["doc"], "sn1_1900-01-02_ed-1_seq-1");
    assert_eq!(rows[2]["id"], 20);
}

#[test]
fn a_limited_run_takes_whole_exports_and_the_next_goes_on() {
    let p = Project::new();
    let two = |id| [id, id + 1].map(|id| Try { id, unit: 1, ..OK });
    for (stamp, id) in [(100, 10), (200, 20), (300, 30)] {
        p.export(stamp, &[(1, BUNDLE)], &two(id), END);
    }
    let args = ReadingsArgs {
        max_attempts: Some(3),
        ..p.args()
    };
    let first = update(&args, at(0)).unwrap().unwrap();
    assert_eq!(
        first.exports.keys().copied().collect::<Vec<_>>(),
        [100, 200]
    );
    assert_eq!(first.waiting, 1);
    let second = update(&args, at(1)).unwrap().unwrap();
    assert_eq!((second.exports.len(), second.waiting), (3, 0));
    assert_eq!(update(&args, at(2)).unwrap(), None);
}

#[test]
fn an_export_that_changed_after_it_was_read_is_an_error() {
    let p = Project::new();
    p.export(
        100,
        &[(1, BUNDLE)],
        &[Try {
            id: 10,
            unit: 1,
            ..OK
        }],
        END,
    );
    let first = update(&p.args(), at(0)).unwrap().unwrap();
    p.export(100, &[(1, BUNDLE)], &[], END);
    let error = update(&p.args(), at(1)).unwrap_err().to_string();
    assert!(error.contains("changed after it was read"), "{error}");
    assert_eq!(pointer(&p.path("out")).unwrap(), Some(first));
}

#[test]
fn a_cut_off_record_is_counted_and_left_out() {
    let p = Project::new();
    p.export(
        100,
        &[(1, BUNDLE)],
        &[Try {
            id: 10,
            unit: 1,
            ..OK
        }],
        "<result_archive>\n  <id>11</id>\n",
    );
    p.export(200, &[(2, CROPS)], &[], END);
    let pointer = update(&p.args(), at(0)).unwrap().unwrap();
    let e = &pointer.exports[&100];
    assert_eq!((e.attempts["ok"], e.cut_off, e.rows), (1, 1, 2));
}

#[test]
fn a_lost_page_list_leaves_one_row_but_a_missing_download_directory_fails() {
    let p = Project::new();
    let tries = [
        Try {
            id: 10,
            unit: 1,
            ..OK
        },
        Try {
            id: 20,
            unit: 2,
            ..OK
        },
    ];
    p.export(100, &[(1, BUNDLE), (2, CROPS)], &tries, END);
    std::fs::remove_file(p.path("download").join(BUNDLE)).unwrap();
    p.list(
        CROPS,
        &json!({"doc_id": "x", "crops": [{"box": [1, 2, 3]}]}),
    );
    let pointer = update(&p.args(), at(0)).unwrap().unwrap();
    let e = &pointer.exports[&100];
    assert_eq!((e.list_gone, e.list_unreadable, e.rows), (1, 1, 2));
    assert!(p
        .rows(&pointer)
        .iter()
        .all(|r| r["doc"].is_null() && r["pages"].is_null()));

    std::fs::remove_dir(p.path("download/3aa")).unwrap();
    let again = ReadingsArgs {
        from_scratch: true,
        ..p.args()
    };
    let error = format!("{:#}", update(&again, at(1)).unwrap_err());
    assert!(error.contains("is the download directory there"), "{error}");
    assert_eq!(super::pointer(&p.path("out")).unwrap(), Some(pointer));
}

#[test]
fn withheld_work_stays_out_and_an_empty_list_is_refused() {
    let p = Project::new();
    let tries = [
        Try {
            id: 10,
            unit: 1,
            ..OK
        },
        Try {
            id: 20,
            unit: 2,
            ..OK
        },
    ];
    p.export(100, &[(1, BUNDLE), (2, CROPS)], &tries, END);
    let names = p.path("closed.txt");
    let args = ReadingsArgs {
        withhold: vec![names.clone()],
        ..p.args()
    };
    std::fs::write(&names, "\n").unwrap();
    assert!(update(&args, at(0)).is_err());
    std::fs::write(&names, "unit_2\n").unwrap();
    let pointer = update(&args, at(0)).unwrap().unwrap();
    assert_eq!(pointer.exports[&100].withheld, 1);
    assert!(p.rows(&pointer).iter().all(|r| r["id"] == 10));
}

#[test]
fn old_tables_go_and_other_files_stay() {
    let p = Project::new();
    let args = ReadingsArgs {
        keep: 2,
        ..p.args()
    };
    for n in 1..=4 {
        p.export(
            n * 100,
            &[(1, BUNDLE)],
            &[Try {
                id: n as i64,
                unit: 1,
                ..OK
            }],
            END,
        );
        update(&args, at(n as i64)).unwrap().unwrap();
        std::fs::write(p.path("out").join("readings-notes.parquet"), "").unwrap();
    }
    let mut names: Vec<String> = std::fs::read_dir(p.path("out"))
        .unwrap()
        .map(|e| e.unwrap().file_name().into_string().unwrap())
        .filter(|n| n.ends_with(".parquet"))
        .collect();
    names.sort();
    assert_eq!(names.len(), 3, "{names:?}");
    assert!(names.contains(&pointer(&p.path("out")).unwrap().unwrap().table));
}

#[test]
fn unknown_export_names_and_an_empty_directory_are_errors() {
    let p = Project::new();
    assert!(update(&p.args(), at(0)).is_err());
    std::fs::write(p.path("archives/result_archive_100.xml.gz"), "").unwrap();
    let error = update(&p.args(), at(0)).unwrap_err().to_string();
    assert!(error.contains("unexpected export name"), "{error}");
}

#[test]
fn a_reason_is_a_fixed_word() {
    use purged::reason;
    assert_eq!(reason("ok", Some(1), "SIGKILL"), None);
    for (status, word) in [
        (197, "timed_out"),
        (purged::CPU_LIMIT, "timed_out"),
        (-177, "resource_limit"),
        (196, "resource_limit"),
        (198, "resource_limit"),
    ] {
        assert_eq!(reason("client_error", Some(status), ""), Some(word));
    }
    #[cfg(any(
        target_os = "linux",
        target_os = "macos",
        all(target_os = "windows", target_arch = "x86_64")
    ))]
    assert_eq!(purged::CPU_LIMIT, i64::from(crate::native::CPU_LIMIT_EXIT));
    assert_eq!(
        reason("validate_error", Some(0), ""),
        Some("validate_error")
    );
    assert_eq!(
        reason("client_error", Some(1), "got SIGKILL"),
        Some("killed")
    );
    // The cause counts, not what followed from it.
    assert_eq!(
        reason(
            "client_error",
            Some(1),
            "ErrorDeviceLost\nusnm_qwen_failure"
        ),
        Some("gpu_lost")
    );
    assert_eq!(
        reason("client_error", Some(1), "/home/someone"),
        Some("unknown")
    );
}

#[test]
fn a_page_list_path_cannot_leave_the_download_directory() {
    let p = Project::new();
    for bad in [
        "../x_qwen_json",
        "0f/../x_qwen_json",
        "/etc/x_qwen_json",
        "x_qwen_json",
    ] {
        assert!(lists::load(&p.path("download"), bad).is_err(), "{bad}");
    }
}

#[test]
fn a_job_purged_after_its_attempts_is_found_in_the_next_export() {
    let p = Project::new();
    let tries = [
        Try {
            id: 10,
            unit: 1,
            ..OK
        },
        Try {
            id: 20,
            unit: 2,
            ..OK
        },
    ];
    // db_purge stopped after unit 1's attempts and before unit 1.
    p.export(100, &[(2, CROPS)], &tries, "");
    p.export(200, &[(1, BUNDLE)], &[], "");
    let error = format!("{:#}", update(&p.args(), at(0)).unwrap_err());
    assert!(error.contains("no finished export holds"), "{error}");
    assert_eq!(pointer(&p.path("out")).unwrap(), None);

    p.export(200, &[(1, BUNDLE)], &[], END);
    let done = update(&p.args(), at(1)).unwrap().unwrap();
    let e = &done.exports[&100];
    assert_eq!((e.unit_elsewhere, e.kept["ok"], e.rows), (1, 2, 3));
}

#[test]
fn lines_inside_a_document_are_not_a_record() {
    let p = Project::new();
    let log = "<result_archive>\n  <id>999</id>\n  <outcome>1</outcome>\n</result_archive>";
    p.export(
        100,
        &[(1, BUNDLE)],
        &[Try {
            id: 10,
            unit: 1,
            outcome: 3,
            exit: 196,
            log,
        }],
        END,
    );
    let pointer = update(&p.args(), at(0)).unwrap().unwrap();
    let e = &pointer.exports[&100];
    assert_eq!(e.attempts, BTreeMap::from([("client_error".into(), 1)]));
    assert_eq!(e.cut_off, 0);
    let rows = p.rows(&pointer);
    assert_eq!((rows.len(), &rows[0]["id"]), (2, &json!(10)));
}

#[test]
fn a_finished_export_with_an_endless_record_is_an_error() {
    let p = Project::new();
    p.export(
        100,
        &[(1, BUNDLE)],
        &[],
        "<result_archive>\n  <id>1</id>\n  <stderr_out>x\n</archive>\n",
    );
    let error = format!("{:#}", update(&p.args(), at(0)).unwrap_err());
    assert!(error.contains("a record has no end"), "{error}");
}

#[test]
fn an_export_that_has_gone_is_an_error() {
    let p = Project::new();
    for stamp in [100, 200] {
        p.export(stamp, &[(1, BUNDLE)], &[], END);
    }
    update(&p.args(), at(0)).unwrap().unwrap();
    std::fs::remove_file(p.path("archives/result_archive_100.xml")).unwrap();
    std::fs::remove_file(p.path("archives/wu_archive_100.xml")).unwrap();
    assert!(update(&p.args(), at(1)).is_err());
}

fn only(kind: lists::Kind, v: &serde_json::Value) -> lists::Page {
    let mut pages = lists::parse(kind, v.to_string().as_bytes()).unwrap();
    assert_eq!(pages.len(), 1);
    pages.remove(0)
}

#[test]
fn a_tesseract_job_on_lines_gives_their_language_and_boxes() {
    let page = only(
        lists::Kind::Request,
        &json!({
            "message": {"page": "sn1/1900-01-02/ed-1/seq-1", "language": "eng",
                        "batch": "psu_x_ver01"},
            "engine": {"psm": 3, "timeout_secs": 60, "column_cut": true},
            "lines": {"language": "chr", "psm": 13,
                      "lines": [{"id": "a", "box": [1, 2, 3, 4]}, {"id": "b", "box": [5, 6, 7, 8]}]},
        }),
    );
    assert_eq!(page.language.as_deref(), Some("chr"));
    assert_eq!(page.batch.as_deref(), Some("psu_x_ver01"));
    assert_eq!(page.regions, Some(vec![[1, 2, 3, 4], [5, 6, 7, 8]]));
    assert_eq!(
        page.settings,
        "psm=3 timeout_secs=60 column_cut=true lines_psm=13"
    );
}

#[test]
fn a_model_is_named_only_when_it_is_certain() {
    let list = |models: serde_json::Value, pinned: Option<&str>| {
        let mut v = json!({"doc_id": "d", "crops": [], "gpu_timeout_secs": 9,
            "cpu_timeout_secs": 99, "engine": {"models": models}});
        if let Some(m) = pinned {
            v["model"] = json!(m);
        }
        let page = only(lists::Kind::Qwen, &v);
        (page.model, page.settings)
    };
    let two = json!([{"name": "a"}, {"name": "b"}]);
    let times = "gpu_timeout_secs=9 cpu_timeout_secs=99";
    assert_eq!(
        list(two.clone(), None),
        (None, format!("{times} models=a|b"))
    );
    assert_eq!(list(two, Some("b")), (Some("b".into()), times.into()));
    assert_eq!(
        list(json!([{"name": "a"}]), None),
        (Some("a".into()), times.into())
    );
}

#[test]
fn the_other_readers_lists_are_known() {
    assert_eq!(
        lists::Kind::of("0f/x_ndlocr_json"),
        Some(lists::Kind::Ndlocr)
    );
    assert_eq!(lists::Kind::of("0f/x_surya_json"), Some(lists::Kind::Surya));
    let page = only(
        lists::Kind::Ndlocr,
        &json!({"page": "sn1/1900-01-02/ed-1/seq-1", "batch": "b_ver01",
                "scan": {"sha256": "5ca"}, "engine": {"version": "c0", "timeout_secs": 60}}),
    );
    assert_eq!(
        (page.doc_id.as_str(), page.reader, page.language.as_deref()),
        ("sn1_1900-01-02_ed-1_seq-1", "ndlocr-lite", Some("jpn"))
    );
    let page = only(
        lists::Kind::Surya,
        &json!({"doc_id": "d", "language": "srp", "engine": {"surya": "0.17"},
                "gpu_modes": ["tiled"], "crop": {"id": "c01", "box": [1, 2, 3, 4]}}),
    );
    assert_eq!(
        (page.reader, page.regions),
        ("surya", Some(vec![[1, 2, 3, 4]]))
    );
}
