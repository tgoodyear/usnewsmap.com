use super::*;
use crate::trial::MAX_DETAIL_CHARS;

fn sauvola() -> Settings {
    Settings {
        psm: 4,
        dpi: 400,
        preparation: Preparation::None,
        binarisation: Binarisation::Sauvola {
            window_size_milli: 330,
            kfactor_milli: 340,
        },
        invert_threshold_milli: 0,
        tsv: true,
        hocr: true,
        hocr_char_boxes: true,
    }
}

fn reading(name: &str, model: &str, variant: &str) -> JobReading {
    JobReading {
        name: name.into(),
        model: model.into(),
        variant: variant.into(),
    }
}

fn page(n: u64, offset: u64) -> Page {
    Page {
        doc_id: format!("sn00000001_1900-01-01_ed-1_seq-{n}"),
        r#try: 1,
        offset,
        bytes: 10 + n,
        sha256: "a".repeat(64),
    }
}

fn job() -> Job {
    Job {
        v: VERSION,
        kind: KIND.into(),
        campaign: "test-1".into(),
        scans: Scan {
            sha256: "9".repeat(64),
            bytes: 23,
        },
        pages: vec![page(1, 0), page(2, 11)],
        engine: Engine {
            image: format!("sha256:{}", "b".repeat(64)),
            bases: vec![format!("registry.example/t@sha256:{}", "c".repeat(64))],
            version: "5.5.0".into(),
            timeout_secs: 1200,
        },
        control: Control {
            name: CONTROL.into(),
            sha256: "d".repeat(64),
        },
        models: vec![Model {
            name: "first".into(),
            sha256: "e".repeat(64),
            bytes: 5,
        }],
        variants: vec![
            Variant::new(PRODUCTION, Settings::production()).unwrap(),
            Variant::new("sauvola", sauvola()).unwrap(),
        ],
        readings: vec![
            reading("eng", "eng", PRODUCTION),
            reading("first", "first", PRODUCTION),
            reading("eng_sauvola", "eng", "sauvola"),
        ],
        measure_pages: true,
        budget_secs: 21_600,
        page_margin_secs: 43_200,
        reading_margin_secs: 14_400,
    }
}

/// The most of everything that one unit can hold at once.
fn largest() -> Job {
    let mut j = job();
    j.pages = vec![];
    for n in 0..10 {
        j.pages.push(page(n, j.pages.iter().map(|p| p.bytes).sum()));
    }
    j.scans.bytes = j.pages.iter().map(|p| p.bytes).sum();
    j.models = (0..MAX_MODELS)
        .map(|i| Model {
            name: format!("{i}").repeat(32),
            ..j.models[0].clone()
        })
        .collect();
    j.variants.truncate(1);
    j.readings.truncate(1);
    for m in &j.models {
        j.readings.push(reading(&m.name, &m.name, PRODUCTION));
    }
    j
}

#[test]
fn a_job_round_trips_and_is_named_by_its_file() {
    for j in [job(), largest()] {
        j.validate().unwrap();
        let file = j.to_file().unwrap();
        assert_eq!(Job::from_file(&file).unwrap(), j);
        assert_eq!(j.identity().unwrap(), sha256(&file));
        assert_eq!(
            j.workunit().unwrap(),
            format!("usnm_trial_{}", sha256(&file))
        );
        // Spelled otherwise, the file would have another sum than the job.
        let pretty = serde_json::to_vec_pretty(&j).unwrap();
        assert!(Job::from_file(&pretty).is_err());
    }
    // One page and one reading are allowed.
    let mut j = job();
    j.pages.truncate(1);
    j.scans.bytes = 11;
    j.models.clear();
    j.variants.truncate(1);
    j.readings.truncate(1);
    j.validate().unwrap();
}

#[test]
fn a_second_try_is_another_unit() {
    let mut j = job();
    j.pages[1].r#try = 2;
    j.validate().unwrap();
    assert_ne!(j.identity().unwrap(), job().identity().unwrap());
}

#[test]
fn a_job_outside_the_rules_is_refused() {
    type Change = fn(&mut Job);
    let bad: [(&str, Change); 41] = [
        ("version", |j| j.v = 2),
        ("not a trial bundle", |j| j.kind = "trial".into()),
        ("campaign", |j| j.campaign = "../a".into()),
        ("1 to 32 pages", |j| j.pages.clear()),
        ("1 to 32 pages", |j| j.pages = vec![page(1, 0); 33]),
        ("doc", |j| j.pages[0].doc_id = "../a".into()),
        ("there twice", |j| {
            j.pages[1].doc_id = j.pages[0].doc_id.clone()
        }),
        ("try number", |j| j.pages[0].r#try = 0),
        ("try number", |j| j.pages[0].r#try = 100),
        ("scan checksum", |j| j.pages[0].sha256.clear()),
        ("scan size", |j| j.pages[0].bytes = 0),
        ("scan size", |j| {
            j.pages[0].bytes = boinc::MAX_SCAN as u64 + 1
        }),
        ("follow each other", |j| j.pages[1].offset = 12),
        ("size of the scans", |j| j.scans.bytes = 24),
        ("size of the scans", |j| {
            // Five scans of the largest size each.
            let bytes = boinc::MAX_SCAN as u64;
            j.pages = (0..5)
                .map(|n| Page {
                    bytes,
                    ..page(n, n * bytes)
                })
                .collect();
            j.scans.bytes = 5 * bytes;
        }),
        ("scans checksum", |j| j.scans.sha256 = "x".into()),
        ("full digest", |j| j.engine.image = "local".into()),
        ("engine bases", |j| j.engine.bases.clear()),
        ("engine version", |j| j.engine.version = "5 5".into()),
        ("page deadline", |j| j.engine.timeout_secs = 3601),
        ("the control must be", |j| j.control.name = "first".into()),
        ("at most 8 models", |j| {
            j.models = vec![j.models[0].clone(); 9]
        }),
        ("named twice", |j| j.models.push(j.models[0].clone())),
        ("is the control", |j| j.models[0].name = "eng".into()),
        ("sent for no reading", |j| {
            j.readings.remove(1);
        }),
        ("1 to 8 variants", |j| j.variants.clear()),
        ("1 to 8 variants", |j| {
            j.variants = vec![j.variants[0].clone(); 9]
        }),
        ("first variant", |j| j.variants.swap(0, 1)),
        ("first variant", |j| {
            let mut s = Settings::production();
            s.dpi = 301;
            j.variants[0] = Variant::new(PRODUCTION, s).unwrap();
        }),
        ("checksum is not its settings'", |j| {
            j.variants[1].settings.dpi += 1
        }),
        ("another's settings", |j| {
            j.variants[1] = Variant::new("sauvola", Settings::production()).unwrap()
        }),
        ("no reading has variant", |j| {
            j.readings.pop();
        }),
        ("the first reading", |j| j.readings.swap(0, 1)),
        ("the first reading", |j| j.readings[0].name = "a".into()),
        ("1 to 9 readings", |j| j.readings.clear()),
        ("named twice", |j| j.readings[2].name = "first".into()),
        ("there twice", |j| {
            j.readings.push(reading("again", "first", PRODUCTION))
        }),
        ("that the job does not", |j| {
            j.readings[1].model = "other".into()
        }),
        ("time budget", |j| j.budget_secs = MAX_BUDGET_SECS + 1),
        ("margins", |j| j.reading_margin_secs = 1199),
        ("margins", |j| j.page_margin_secs = 14_399),
    ];
    for (says, change) in bad {
        let mut j = job();
        change(&mut j);
        let error = format!("{:#}", j.validate().unwrap_err());
        assert!(error.contains(says), "{says}: {error}");
    }
    // Eleven pages of nine readings.
    let mut j = largest();
    j.pages.push(page(99, j.scans.bytes));
    j.scans.bytes += 109;
    let error = j.validate().unwrap_err().to_string();
    assert!(error.contains("at most 90 readings"), "{error}");
}

#[test]
fn settings_outside_their_ranges_are_refused() {
    type Change = fn(&mut Settings);
    let leptonica = |tile, smooth, score| Binarisation::LeptonicaOtsu {
        tile_size_milli: tile,
        smooth_kernel_size_milli: smooth,
        score_fraction_milli: score,
    };
    let bad: [Change; 9] = [
        |s| s.psm = 1,
        |s| s.psm = 12,
        |s| s.dpi = 69,
        |s| s.dpi = 1201,
        |s| s.invert_threshold_milli = 1001,
        |s| s.hocr = false,
        |s| {
            s.binarisation = Binarisation::Sauvola {
                window_size_milli: 19,
                kfactor_milli: 340,
            }
        },
        |s| {
            s.binarisation = Binarisation::Sauvola {
                window_size_milli: 2001,
                kfactor_milli: 340,
            }
        },
        |s| {
            s.binarisation = Binarisation::Sauvola {
                window_size_milli: 330,
                kfactor_milli: 1001,
            }
        },
    ];
    for (i, change) in bad.iter().enumerate() {
        let mut s = sauvola();
        s.validate().unwrap();
        change(&mut s);
        assert!(s.validate().is_err(), "change {i}");
    }
    for (binarisation, ok) in [
        (leptonica(50, 0, 0), true),
        (leptonica(4000, 500, 500), true),
        (leptonica(49, 0, 0), false),
        (leptonica(4001, 0, 0), false),
        (leptonica(330, 501, 0), false),
        (leptonica(330, 0, 501), false),
    ] {
        let s = Settings {
            binarisation,
            ..Settings::production()
        };
        assert_eq!(s.validate().is_ok(), ok, "{s:?}");
    }
}

/// Another language makes the same sum with sorted keys and no spaces.
#[test]
fn a_variants_sum_is_that_of_its_canonical_json() {
    let canonical = r#"{"binarisation":{"sauvola":{"kfactor_milli":340,"window_size_milli":330}},"dpi":400,"hocr":true,"hocr_char_boxes":true,"invert_threshold_milli":0,"preparation":"none","psm":4,"tsv":true}"#;
    assert_eq!(sauvola().sha256().unwrap(), sha256(canonical.as_bytes()));
}

#[test]
fn a_variant_names_tesseracts_own_parameters() {
    // Production's are named too, or a model file's own would apply.
    assert_eq!(
        Settings::production().parameters(),
        [
            "tessedit_pageseg_mode=3",
            "thresholding_method=0",
            "invert_threshold=0.700",
            "tessedit_create_tsv=0",
            "tessedit_create_hocr=0",
            "hocr_char_boxes=0",
        ]
    );
    assert_eq!(
        sauvola().parameters(),
        [
            &format!("tessedit_pageseg_mode={}", sauvola().psm),
            "thresholding_method=2",
            "thresholding_window_size=0.330",
            "thresholding_kfactor=0.340",
            "invert_threshold=0.000",
            "tessedit_create_tsv=1",
            "tessedit_create_hocr=1",
            "hocr_char_boxes=1",
        ]
    );
    let s = Settings {
        binarisation: Binarisation::LeptonicaOtsu {
            tile_size_milli: 1250,
            smooth_kernel_size_milli: 5,
            score_fraction_milli: 100,
        },
        ..Settings::production()
    };
    assert_eq!(
        s.parameters(),
        [
            "tessedit_pageseg_mode=3",
            "thresholding_method=1",
            "thresholding_tile_size=1.250",
            "thresholding_smooth_kernel_size=0.005",
            "thresholding_score_fraction=0.100",
            "invert_threshold=0.700",
            "tessedit_create_tsv=0",
            "tessedit_create_hocr=0",
            "hocr_char_boxes=0",
        ]
    );
}

#[test]
fn unknown_fields_are_refused() {
    for at in [
        "",
        "/scans",
        "/pages/0",
        "/engine",
        "/control",
        "/models/0",
        "/variants/1",
        "/variants/1/settings",
        "/variants/1/settings/binarisation/sauvola",
        "/readings/0",
    ] {
        let mut v = serde_json::to_value(job()).unwrap();
        v.pointer_mut(at).unwrap()["extra"] = 1.into();
        assert!(serde_json::from_value::<Job>(v).is_err(), "{at:?}");
    }
    // No setting has a default: one that is left out is not production's by silence.
    let mut v = serde_json::to_value(job()).unwrap();
    let settings = v.pointer_mut("/variants/1/settings").unwrap();
    settings.as_object_mut().unwrap().remove("psm");
    assert!(serde_json::from_value::<Job>(v).is_err());
    let mut v = serde_json::to_value(job()).unwrap();
    let settings = v.pointer_mut("/variants/1/settings").unwrap();
    settings["preparation"] = "flat90".into();
    assert!(serde_json::from_value::<Job>(v.clone()).is_err());
    let settings = v.pointer_mut("/variants/1/settings").unwrap();
    settings.as_object_mut().unwrap().remove("preparation");
    assert!(serde_json::from_value::<Job>(v).is_err());
}

#[test]
fn neither_trial_format_reads_the_others() {
    let bundle = job().to_file().unwrap();
    assert!(serde_json::from_slice::<crate::trial::Job>(&bundle).is_err());
    let (r, ..) = result(&job());
    let bytes = serde_json::to_vec(&r).unwrap();
    assert!(serde_json::from_slice::<crate::trial::Result>(&bytes).is_err());
}

#[cfg(feature = "pipeline")]
#[test]
fn a_trial_bundle_is_no_production_job_or_result() {
    let bundle = job().to_file().unwrap();
    assert!(serde_json::from_slice::<boinc::Job>(&bundle).is_err());
    assert!(serde_json::from_slice::<boinc::bundle::Bundle>(&bundle).is_err());
    let (r, ..) = result(&job());
    let bytes = serde_json::to_vec(&r).unwrap();
    assert!(serde_json::from_slice::<boinc::ResultManifest>(&bytes).is_err());
    assert!(serde_json::from_slice::<boinc::bundle::Results>(&bytes).is_err());
}

fn push(all: &mut Vec<u8>, bytes: &[u8]) -> Packed {
    let (mut packed, gz) = Packed::pack(bytes).unwrap();
    packed.gzip = Span::push(all, &gz);
    packed
}

fn prepared() -> Prepared {
    Prepared {
        sha256: "f".repeat(64),
        seconds: 0.1 + 0.2,
    }
}

fn measures() -> Measures {
    Measures {
        capital: Some(33.5),
        letters: u64::MAX,
        paper: 0.1 + 0.2,
        unevenness: 0.1 + 0.2,
        ink_share: 0.1 + 0.2,
        contrast: -0.1 - 0.2,
        stroke: 0.1 + 0.2,
    }
}

/// The first page is read, except that `first` failed. The second was not.
fn result(job: &Job) -> (Result, Vec<u8>, Vec<u8>) {
    let (mut texts, mut layouts) = (vec![], vec![]);
    let readings = job
        .readings
        .iter()
        .map(|r| {
            let (model_sha256, variant) = job.of(r).unwrap();
            let s = &variant.settings;
            Reading {
                name: r.name.clone(),
                model: r.model.clone(),
                model_sha256: model_sha256.into(),
                variant: r.variant.clone(),
                variant_sha256: variant.sha256.clone(),
                outcome: if r.name == "first" {
                    Outcome::Failed {
                        class: FailureClass::Exit,
                        code: Some(1),
                        signal: None,
                        detail: Some("bad model".into()),
                    }
                } else {
                    Outcome::Ok {
                        text: Span::push(&mut texts, r.name.as_bytes()),
                        layout: push(&mut layouts, b"<alto/>"),
                        tsv: s.tsv.then(|| push(&mut layouts, b"level")),
                        hocr: s.hocr.then(|| push(&mut layouts, b"<html/>")),
                    }
                },
                seconds: Some(1.5),
                cpu_seconds: Some(1.25),
                peak_rss_kib: None,
                preparation: None,
            }
        })
        .collect();
    let states = [
        (PageState::Read, readings),
        (
            PageState::NotRead {
                reason: Reason::Budget,
            },
            vec![],
        ),
    ];
    let r = Result {
        v: VERSION,
        kind: KIND.into(),
        job_sha256: job.identity().unwrap(),
        engine_version: "5.5.0".into(),
        engine_base: job.engine.bases[0].clone(),
        host_id: Some(4217),
        engine_seconds: 4.5,
        pages: job
            .pages
            .iter()
            .zip(states)
            .map(|(p, (state, readings))| PageResult {
                doc_id: p.doc_id.clone(),
                r#try: p.r#try,
                measures: (state == PageState::Read).then(measures),
                state,
                readings,
            })
            .collect(),
        completed_at: "2026-12-31T00:00:00Z".into(),
    };
    (r, texts, layouts)
}

#[test]
fn a_result_round_trips_and_is_checked_against_its_job() {
    let j = job();
    let (r, texts, layouts) = result(&j);
    let sizes = (texts.len() as u64, layouts.len() as u64);
    assert_eq!(r.check(&j).unwrap(), sizes);
    r.check_bytes(&texts, &layouts).unwrap();
    let back: Result = serde_json::from_slice(&serde_json::to_vec(&r).unwrap()).unwrap();
    assert_eq!(back, r);

    type Change = fn(&mut Result);
    let bad: [(&str, Change); 25] = [
        ("version", |r| r.kind = "trial".into()),
        ("another job", |r| r.job_sha256 = "0".repeat(64)),
        ("engine version", |r| r.engine_version = "5.4.0".into()),
        ("Tesseract image", |r| r.engine_base.push('0')),
        ("engine time", |r| r.engine_seconds = f64::NAN),
        ("not the job's in order", |r| r.pages.swap(0, 1)),
        ("not the job's in order", |r| {
            r.pages.pop();
        }),
        ("not the job's in order", |r| r.pages[1].r#try = 2),
        ("those of its state", |r| {
            r.pages[0].readings.pop();
        }),
        ("those of its state", |r| {
            r.pages[0].state = PageState::NotRead {
                reason: Reason::Memory,
            }
        }),
        ("that of the page's state", |r| {
            r.pages[0].state = PageState::ControlFailed;
            r.pages[0].readings.truncate(1);
        }),
        ("that of the page's state", |r| {
            r.pages[0].readings[0].outcome = Outcome::NotRead {
                reason: Reason::CutOff,
            }
        }),
        ("not the job's in order", |r| r.pages[0].readings.swap(1, 2)),
        ("not the job's in order", |r| {
            r.pages[0].readings[2].variant_sha256 = "0".repeat(64)
        }),
        ("the variant's", |r| {
            if let Outcome::Ok { tsv, .. } = &mut r.pages[0].readings[2].outcome {
                *tsv = None;
            }
        }),
        ("texts do not follow", |r| {
            if let Outcome::Ok { text, .. } = &mut r.pages[0].readings[2].outcome {
                text.offset += 1;
            }
        }),
        ("layouts do not follow", |r| {
            if let Outcome::Ok { layout, .. } = &mut r.pages[0].readings[2].outcome {
                layout.gzip.offset += 1;
            }
        }),
        ("over its size limit", |r| {
            if let Outcome::Ok { layout, .. } = &mut r.pages[0].readings[0].outcome {
                layout.bytes = MAX_ALTO as u64 + 1;
            }
        }),
        ("text over size limit", |r| {
            if let Outcome::Ok { text, .. } = &mut r.pages[0].readings[0].outcome {
                text.length = MAX_TEXT as u64 + 1;
            }
        }),
        ("must be null", |r| {
            r.pages[0].readings[0].seconds = Some(0.0)
        }),
        ("unasked preparation", |r| {
            r.pages[0].readings[2].preparation = Some(prepared())
        }),
        ("out of its range", |r| {
            r.pages[0].measures.as_mut().unwrap().ink_share = 1.1
        }),
        ("out of its range", |r| {
            r.pages[0].measures.as_mut().unwrap().capital = Some(f64::NAN)
        }),
        ("out of its range", |r| {
            r.pages[0].measures.as_mut().unwrap().stroke = f64::INFINITY
        }),
        ("bad scan has no measures", |r| {
            r.pages[1].measures = Some(measures());
            r.pages[1].state = PageState::BadScan {
                detail: "cut".into(),
            };
        }),
    ];
    for (says, change) in bad {
        let mut r = r.clone();
        change(&mut r);
        let error = format!("{:#}", r.check(&j).unwrap_err());
        assert!(error.contains(says), "{says}: {error}");
    }
    let mut unasked = j.clone();
    unasked.measure_pages = false;
    let mut other = r.clone();
    other.job_sha256 = unasked.identity().unwrap();
    let error = format!("{:#}", other.check(&unasked).unwrap_err());
    assert!(error.contains("did not ask"), "{error}");
    let mut more = texts.clone();
    more.push(b'x');
    assert!(r.check_bytes(&more, &layouts).is_err());
    let mut other = layouts.clone();
    other[30] ^= 1;
    assert!(r.check_bytes(&texts, &other).is_err());
}

#[test]
fn a_preparation_changes_the_sum_and_is_no_parameter_of_tesseract() {
    let all = [
        (Preparation::None, "none"),
        (Preparation::Flat80, "flat80"),
        (Preparation::Wolf, "wolf"),
        (Preparation::Clahewolf, "clahewolf"),
        (Preparation::Bilateral, "bilateral"),
    ];
    let mut sums = BTreeSet::new();
    for (preparation, name) in all {
        let s = Settings {
            preparation,
            ..Settings::production()
        };
        s.validate().unwrap();
        assert_eq!(s.parameters(), Settings::production().parameters());
        assert_eq!(serde_json::to_value(&s).unwrap()["preparation"], name);
        assert!(sums.insert(s.sha256().unwrap()));
    }
}

#[test]
fn a_prepared_reading_says_what_was_read() {
    let mut j = job();
    let wolf = Settings {
        preparation: Preparation::Wolf,
        ..Settings::production()
    };
    j.variants[1] = Variant::new("sauvola", wolf).unwrap();
    let (mut r, ..) = result(&j);
    let error = r.check(&j).unwrap_err();
    assert!(format!("{error:#}").contains("without the variant's preparation"));
    r.pages[0].readings[2].preparation = Some(prepared());
    r.check(&j).unwrap();
    for (sha256, seconds) in [("x".into(), 1.0), ("f".repeat(64), f64::NAN)] {
        let mut r = r.clone();
        r.pages[0].readings[2].preparation = Some(Prepared { sha256, seconds });
        assert!(r.check(&j).is_err());
    }
    // One that could not be prepared was not read.
    let last = &mut r.pages[0].readings[2];
    last.preparation = None;
    last.outcome = Outcome::NotRead {
        reason: Reason::Undecoded,
    };
    r.check(&j).unwrap();
}

/// The sum of a picture of three by two pixels, made in another language.
#[test]
fn a_forms_sum_covers_its_shape() {
    let pixels = [0, 1, 2, 253, 254, 255];
    assert_eq!(
        Prepared::sum(3, 2, &pixels),
        "75f692c307183f014bd12bbe1ae4e43d30e1f2bccb41ea9a4903d52b558f4db0"
    );
    assert_ne!(Prepared::sum(2, 3, &pixels), Prepared::sum(3, 2, &pixels));
}

/// A gzip can hold far more than it says.
#[test]
fn an_output_never_unpacks_past_what_it_says_or_the_limit() {
    let mut all = vec![];
    let whole = push(&mut all, &vec![b'a'; 1 << 20]);
    assert_eq!(whole.unpack(&all).unwrap().len(), 1 << 20);
    for bytes in [10, MAX_ALTO as u64 + 1] {
        let lies = Packed {
            bytes,
            ..whole.clone()
        };
        assert!(lies.unpack(&all).is_err());
    }
}

/// 90 readings that all failed but the controls, each with the longest detail.
#[test]
fn the_largest_result_fits_its_file() {
    let j = largest();
    let mut all = vec![];
    let pages: Vec<_> = j
        .pages
        .iter()
        .map(|p| PageResult {
            doc_id: p.doc_id.clone(),
            r#try: MAX_TRY,
            state: PageState::Read,
            measures: Some(measures()),
            readings: j
                .readings
                .iter()
                .map(|r| Reading {
                    name: r.name.clone(),
                    model: r.model.clone(),
                    model_sha256: "0".repeat(64),
                    variant: r.variant.clone(),
                    variant_sha256: "0".repeat(64),
                    outcome: if r.name == CONTROL {
                        Outcome::Ok {
                            text: Span::push(&mut vec![], b"a"),
                            layout: push(&mut all, b"a"),
                            tsv: None,
                            hocr: None,
                        }
                    } else {
                        Outcome::Failed {
                            class: FailureClass::Timeout,
                            code: Some(i32::MIN),
                            signal: Some(i32::MIN),
                            // The most bytes that a character has in UTF-8.
                            detail: Some("\u{1f4f0}".repeat(MAX_DETAIL_CHARS)),
                        }
                    },
                    seconds: Some(0.1 + 0.2),
                    cpu_seconds: Some(0.1 + 0.2),
                    peak_rss_kib: Some(u64::MAX),
                    preparation: Some(prepared()),
                })
                .collect(),
        })
        .collect();
    let (r, ..) = result(&job());
    let r = Result { pages, ..r };
    let bytes = serde_json::to_vec_pretty(&r).unwrap();
    assert!(bytes.len() <= MAX_RESULT, "{}", bytes.len());
}
