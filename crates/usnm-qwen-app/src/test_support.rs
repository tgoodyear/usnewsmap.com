//! Fixtures the modules' tests share: a synthetic page, fake weights and a staged unit.
use crate::{locks::EMBEDDED_LLAMA_LOCK, JOB_FILE};
use std::path::Path;
use usnm_ocr_contract::{
    boinc::sha256,
    quality::Input,
    qwen::{Crop, Engine, Job, Model, PROMPT_VERSION, PROMPT_VERSION_XIAOMI, VERSION},
};
use usnm_ocr_quality::slot::PAGE_FILE;

pub(crate) fn synthetic_jpeg(w: u32, h: u32) -> Vec<u8> {
    let img = image::GrayImage::from_pixel(w, h, image::Luma([220]));
    let mut out = std::io::Cursor::new(Vec::new());
    image::DynamicImage::ImageLuma8(img)
        .write_to(&mut out, image::ImageFormat::Jpeg)
        .unwrap();
    out.into_inner()
}

pub(crate) const FAKE_GGUF: &[u8] = b"fake-gguf-weights";
pub(crate) const FAKE_MMPROJ: &[u8] = b"fake-mmproj-weights";

pub(crate) fn test_weights_lock_bytes() -> Vec<u8> {
    let gguf_sum = sha256(FAKE_GGUF);
    let mmproj_sum = sha256(FAKE_MMPROJ);
    format!(
        "# synthetic weights.lock for unit tests\n\
         Qwen3VL-8B-Instruct-Q4_K_M.gguf https://example.invalid/8b.gguf {gguf_sum}\n\
         mmproj-Qwen3VL-8B-Instruct-Q8_0.gguf https://example.invalid/8b.mmproj {mmproj_sum}\n\
         Qwen3-VL-2B-Instruct-Q8_0.gguf https://example.invalid/2b.gguf {gguf_sum}\n\
         mmproj-Qwen3-VL-2B-Instruct-Q8_0.gguf https://example.invalid/2b.mmproj {mmproj_sum}\n\
         xiaomi-ocr-0-q8_0.gguf https://example.invalid/x08.gguf {gguf_sum}\n\
         mmproj-xiaomi-ocr-0-f16.gguf https://example.invalid/x08.mmproj {mmproj_sum}\n"
    )
    .into_bytes()
}

pub(crate) fn xiaomi_model() -> Model {
    Model {
        file: "xiaomi-ocr-0-q8_0.gguf".into(),
        min_gpu_mb: 2000,
        mmproj: "mmproj-xiaomi-ocr-0-f16.gguf".into(),
        name: "xiaomi-ocr-0-q8".into(),
    }
}

/// A unit pinned to Xiaomi-OCR-0 at request version 5, its engine listing that model alone.
pub(crate) fn write_xiaomi_unit(dir: &Path) -> Job {
    write_unit(
        dir,
        vec![xiaomi_model()],
        PROMPT_VERSION_XIAOMI,
        Some("xiaomi-ocr-0-q8"),
    )
}

pub(crate) fn write_qwen_unit(dir: &Path) -> Job {
    write_unit(dir, qwen_models(), PROMPT_VERSION, None)
}

pub(crate) fn qwen_models() -> Vec<Model> {
    vec![
        Model {
            file: "Qwen3VL-8B-Instruct-Q4_K_M.gguf".into(),
            min_gpu_mb: 7000,
            mmproj: "mmproj-Qwen3VL-8B-Instruct-Q8_0.gguf".into(),
            name: "qwen3-vl-8b-q4km".into(),
        },
        Model {
            file: "Qwen3-VL-2B-Instruct-Q8_0.gguf".into(),
            min_gpu_mb: 0,
            mmproj: "mmproj-Qwen3-VL-2B-Instruct-Q8_0.gguf".into(),
            name: "qwen3-vl-2b-q8".into(),
        },
    ]
}

pub(crate) fn write_unit(
    dir: &Path,
    models: Vec<Model>,
    prompt_version: u32,
    pin: Option<&str>,
) -> Job {
    std::fs::create_dir_all(dir).unwrap();
    let page = synthetic_jpeg(200, 200);
    let weights_lock = test_weights_lock_bytes();
    std::fs::write(dir.join("weights.lock"), &weights_lock).unwrap();
    let mut job = Job {
        v: VERSION,
        id: String::new(),
        cpu_timeout_secs: 600,
        crops: vec![
            Crop {
                rect: [10, 10, 100, 60],
                id: "c01".into(),
                loc_text: "first crop".into(),
                stratum: "wc-low/top".into(),
            },
            Crop {
                rect: [10, 80, 100, 140],
                id: "c02".into(),
                loc_text: "second crop".into(),
                stratum: "wc-high/bottom".into(),
            },
        ],
        doc_id: "sn85055101_1917-04-03_ed-1_seq-3".into(),
        engine: Engine {
            image: format!("sha256:{}", "a".repeat(64)),
            llama: format!("sha256:{}", sha256(EMBEDDED_LLAMA_LOCK)),
            models,
            weights: format!("sha256:{}", sha256(&weights_lock)),
        },
        gpu_timeout_secs: 300,
        group: "serbian".into(),
        input: Input::of(&page, "local:page.jpg"),
        language: "srp".into(),
        max_tokens_per_1000px2: 4,
        pages: vec![],
        prompt_version,
        model: pin.map(str::to_owned),
        page_mode: None,
        precut: None,
    };
    job.id = job.identity().unwrap();
    std::fs::write(dir.join(PAGE_FILE), &page).unwrap();
    std::fs::write(dir.join(JOB_FILE), serde_json::to_vec_pretty(&job).unwrap()).unwrap();
    job
}

/// A pre-cut unit of 32 pages with `per_page` crops each, as `qwen benchmark-stage
/// --crops-per-page` makes one. Every crop is 40 by 24 pixels, but crop `wide` is 41 wide.
#[cfg(unix)]
pub(crate) fn write_precut_unit(dir: &Path, per_page: usize, wide: usize) -> Job {
    use usnm_ocr_contract::{
        boinc::sha256,
        quality::BundleSlice,
        qwen::{BundlePage, Precut, Snippet},
    };
    let mut job = write_qwen_unit(dir);
    let (usual, odd) = (synthetic_jpeg(40, 24), synthetic_jpeg(41, 24));
    let (mut blob, mut snippets) = (Vec::new(), Vec::new());
    job.crops.clear();
    for p in 0..32 {
        let doc_id = format!("sample-synthetic-public_public-{p:03}");
        let start = blob.len();
        let mut crops = Vec::new();
        for c in 0..per_page {
            let (file, w) = if p * per_page + c == wide {
                (&odd, 41)
            } else {
                (&usual, 40)
            };
            snippets.push(Snippet {
                bytes: file.len() as u64,
                offset: blob.len() as u64,
                sha256: sha256(file),
            });
            blob.extend_from_slice(file);
            crops.push(Crop {
                rect: [0, 0, w, 24],
                id: format!("c{c:02}"),
                loc_text: "some text".into(),
                stratum: "benchmark".into(),
            });
        }
        job.crops.extend(crops.iter().map(|c| Crop {
            id: format!("{doc_id}:{}", c.id),
            ..c.clone()
        }));
        job.pages.push(BundlePage {
            crops,
            doc_id,
            group: job.group.clone(),
            input: BundleSlice {
                bytes: (blob.len() - start) as u64,
                offset: start as u64,
                sha256: sha256(&blob[start..]),
                source: "local:page".into(),
            },
            language: job.language.clone(),
        });
    }
    job.doc_id = job.pages[0].doc_id.clone();
    job.input = Input::of(&blob, "local:bundle");
    let job = job
        .with_precut(Precut {
            input: Input::of(&blob, "local:precut"),
            snippets,
        })
        .unwrap();
    job.validate().unwrap();
    std::fs::write(dir.join(PAGE_FILE), &blob).unwrap();
    std::fs::write(dir.join(JOB_FILE), serde_json::to_vec_pretty(&job).unwrap()).unwrap();
    job
}

/// A page-mode unit pinned to Xiaomi-OCR-0: `regions` regions of one page, each its own crop,
/// with `slots` forced when given. Longer regions have longer LoC text.
#[cfg(unix)]
pub(crate) fn write_page_unit(dir: &Path, regions: usize, slots: Option<u32>) -> Job {
    use usnm_ocr_contract::qwen::{PageMode, Region};
    let mut job = write_xiaomi_unit(dir);
    job.crops = (0..regions)
        .map(|i| {
            let y = 5 + 15 * i as u32;
            Crop {
                rect: [10, y, 190, y + 12],
                id: format!("r{i:03}"),
                loc_text: "word ".repeat(i + 1),
                stratum: "region".into(),
            }
        })
        .collect();
    job.page_mode = Some(PageMode {
        regions: (0..regions)
            .map(|i| Region {
                id: format!("r{i:03}"),
                block: format!("P1_TB{i:05}"),
                lines: vec![format!("P1_TL{i:05}")],
            })
            .collect(),
        slots,
    });
    job.id = job.identity().unwrap();
    std::fs::write(dir.join(JOB_FILE), serde_json::to_vec_pretty(&job).unwrap()).unwrap();
    job
}
