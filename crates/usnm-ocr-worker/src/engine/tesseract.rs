//! Tesseract discovery, profile tags and per-page OCR execution.

use std::collections::{BTreeMap, BTreeSet};
use std::path::Path;
use std::time::Duration;

use anyhow::Context;
use async_trait::async_trait;
use usnm_core::ocr_engine::{Digest, Fields, OcrEngineTag, TagError};

use super::page_clock::{Over, PageClock};
use super::{
    check_image_ref, column_cut, image_digest, invalid_output, models_digest, models_from_lock,
    read_output, route_with_catalog, tail, Engine, EngineError, EngineOutput, Exited, ReadFailed,
    ReadInfo, RouteFor, Runner, Sandbox, CONTRACT, MAX_ALTO, MAX_TEXT, MODELS_LOCK, ROUTE,
    ROUTE_VERSION,
};

#[derive(Debug, Clone)]
pub struct Tesseract {
    pub(super) catalog: usnm_ocr_route::Catalog,
    pub(super) runner: Runner,
    /// Under the engine runtime.
    pub(super) sandbox: Option<Sandbox>,
    pub(super) version: String,
    pub(super) installed: BTreeSet<String>,
    pub(super) psm: u8,
    pub(super) dpi: u32,
    pub(super) threads: u32,
    pub(super) timeout: Duration,
    /// As [`TesseractOptions::wall_limit`].
    pub(super) wall_limit: Option<Duration>,
    /// Reads each page as column strips (`column_cut`), off by default.
    pub(super) column_cut: bool,
}

fn tesseract_id(version: &str) -> String {
    format!(
        "tesseract-{}",
        version.split('.').take(2).collect::<Vec<_>>().join(".")
    )
}

/// `tesseract 5.5.1` → `5.5.1`, from `tesseract --version`'s first line
/// (stdout in 5.x, stderr in older releases).
pub(super) fn parse_version(out: &str) -> Option<String> {
    let line = out
        .lines()
        .find(|l| l.trim_start().starts_with("tesseract "))?;
    let v = line.trim().strip_prefix("tesseract ")?.trim();
    let v = v.strip_prefix('v').unwrap_or(v);
    (!v.is_empty()
        && v.chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '-')))
    .then(|| v.to_owned())
}

/// The model names in `tesseract --list-langs` output.
pub(super) fn parse_langs(out: &str) -> BTreeSet<String> {
    out.lines()
        .skip_while(|l| !l.starts_with("List of available languages"))
        .skip(1)
        .map(str::trim)
        .filter(|l| !l.is_empty() && !l.contains(' '))
        .map(str::to_owned)
        .collect()
}

/// What Tesseract read on one line crop.
#[derive(Debug, Clone, PartialEq)]
pub struct LineReading {
    /// The words, joined by single spaces; empty when it found none.
    pub text: String,
    /// The words' mean confidence, 0 to 1.
    pub conf: Option<f64>,
    /// Each word with its box in the crop and its own confidence, in reading order. Words with
    /// no text are left out, as in `text`.
    pub words: Vec<WordReading>,
}

/// One word of a [`LineReading`] (#1666).
#[derive(Debug, Clone, PartialEq)]
pub struct WordReading {
    pub text: String,
    /// The word's confidence, 0 to 1; none when Tesseract gave none.
    pub conf: Option<f64>,
    /// `[left, top, right, bottom]` in pixels of the crop it was read from.
    pub rect: [u32; 4],
}

/// Each image's words from Tesseract's TSV of a multi-image run: rows of level 5 are words,
/// and `page_num` counts the images from 1.
pub(crate) fn parse_line_tsv(tsv: &str, images: usize) -> anyhow::Result<Vec<LineReading>> {
    let mut words: Vec<Vec<WordReading>> = vec![Vec::new(); images];
    let mut lines = tsv.lines();
    let header = lines.next().unwrap_or_default();
    anyhow::ensure!(
        header.starts_with("level\tpage_num\t") && header.ends_with("\tconf\ttext"),
        "not Tesseract's TSV"
    );
    for row in lines {
        let fields: Vec<&str> = row.split('\t').collect();
        anyhow::ensure!(fields.len() == 12, "TSV row has {} fields", fields.len());
        if fields[0] != "5" {
            continue;
        }
        let page: usize = fields[1].parse().context("TSV page_num")?;
        anyhow::ensure!(
            (1..=images).contains(&page),
            "TSV page {page} of {images} crops"
        );
        let text = fields[11].trim();
        if text.is_empty() {
            continue;
        }
        let conf: f64 = fields[10].parse().context("TSV conf")?;
        let conf = (conf >= 0.0).then(|| (conf / 100.0).clamp(0.0, 1.0));
        let num = |i: usize| -> anyhow::Result<u32> {
            Ok(fields[i]
                .parse::<i64>()
                .context("TSV box")?
                .clamp(0, i64::from(u32::MAX)) as u32)
        };
        let (left, top) = (num(6)?, num(7)?);
        let (right, bottom) = (left.saturating_add(num(8)?), top.saturating_add(num(9)?));
        words[page - 1].push(WordReading {
            text: text.to_owned(),
            conf,
            rect: [left, top, right, bottom],
        });
    }
    Ok(words
        .into_iter()
        .map(|w| {
            let confs: Vec<f64> = w.iter().filter_map(|x| x.conf).collect();
            LineReading {
                text: w
                    .iter()
                    .map(|x| x.text.as_str())
                    .collect::<Vec<_>>()
                    .join(" "),
                conf: (!confs.is_empty()).then(|| confs.iter().sum::<f64>() / confs.len() as f64),
                words: w,
            }
        })
        .collect())
}

#[derive(Debug, Clone)]
pub struct TesseractOptions {
    pub runner: Runner,
    /// Page segmentation mode (3: automatic, no orientation detection).
    pub psm: u8,
    /// Resolution to assume: IIIF JPEGs carry none, and Tesseract guesses 70.
    pub dpi: u32,
    /// OpenMP threads per page (`OMP_THREAD_LIMIT`): 1 when pages run in parallel.
    pub threads: u32,
    /// The limit on one page, by the system's clock unless `wall_limit` is set.
    pub timeout: Duration,
    /// For a worker that is paused together with its engine, such as a BOINC container: `timeout`
    /// then counts only the time the worker runs, and this limits the page by the system's clock.
    pub wall_limit: Option<Duration>,
}

impl Default for TesseractOptions {
    fn default() -> Self {
        Self {
            runner: Runner::Host("tesseract".into()),
            psm: 3,
            dpi: 300,
            threads: 1,
            timeout: Duration::from_secs(600),
            wall_limit: None,
        }
    }
}

/// `cmd`'s output, as `Command::output` gives it. With `host`, the engine runs beside the worker
/// that started it, and on Linux it is marked as the first process to kill when memory runs out
/// (#2732): the kernel would otherwise pick the largest one, which can be the worker, and a
/// container whose main process is killed can't say why it ended.
async fn output_killed_first(
    cmd: &mut tokio::process::Command,
    host: bool,
) -> std::io::Result<std::process::Output> {
    let child = cmd
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()?;
    #[cfg(target_os = "linux")]
    if let (true, Some(pid)) = (host, child.id()) {
        // Best effort: raising the score needs no privilege, but `/proc` may be read-only.
        let _ = std::fs::write(format!("/proc/{pid}/oom_score_adj"), "1000");
    }
    #[cfg(not(target_os = "linux"))]
    let _ = host;
    child.wait_with_output().await
}

/// The failure of a read whose time ended.
fn timed_out(over: Over) -> EngineError {
    ReadFailed::error("timeout", "engine_timeout", over.to_string()).into()
}

async fn run(runner: &Runner, args: &[&str]) -> anyhow::Result<String> {
    let (mut cmd, mut guard) = runner.command(1, None, None);
    let out = cmd
        .args(args)
        .kill_on_drop(true)
        .output()
        .await
        .with_context(|| format!("running tesseract ({})", runner.describe()))?;
    let oom = match guard.as_mut() {
        Some(g) => g.finish().await,
        None => false,
    };
    if !out.status.success() {
        let exited = Exited {
            status: out.status,
            stderr: tail(&String::from_utf8_lossy(&out.stderr), 400),
        };
        return Err(anyhow::Error::new(exited).context(format!(
            "tesseract {args:?} ({}) failed{}",
            runner.describe(),
            if oom { ", killed for memory" } else { "" },
        )));
    }
    Ok(format!(
        "{}\n{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    ))
}

impl Tesseract {
    /// Find Tesseract's version and installed models (once, at startup).
    pub async fn detect(opts: TesseractOptions) -> anyhow::Result<Self> {
        Self::detect_with_catalog(opts, usnm_ocr_route::ENGINES.clone()).await
    }

    pub async fn detect_with_catalog(
        opts: TesseractOptions,
        catalog: usnm_ocr_route::Catalog,
    ) -> anyhow::Result<Self> {
        usnm_ocr_route::check_tesseract_psm(u64::from(opts.psm))?;
        let mut sandbox = None;
        if let Runner::Podman {
            image,
            podman,
            remote,
        } = &opts.runner
        {
            check_image_ref(image)?;
            if let Some(r) = remote {
                sandbox = Some(Sandbox::detect(podman, r, image).await?);
            }
        }
        let version = parse_version(&run(&opts.runner, &["--version"]).await?)
            .context("can't read `tesseract --version`")?;
        let installed = parse_langs(&run(&opts.runner, &["--list-langs"]).await?);
        let engine_id = tesseract_id(&version);
        catalog
            .engine(&engine_id)
            .context("Tesseract is not in the engine catalog")?;
        Ok(Self {
            catalog,
            runner: opts.runner,
            sandbox,
            version,
            installed,
            psm: opts.psm,
            dpi: opts.dpi,
            threads: opts.threads.max(1),
            timeout: opts.timeout,
            wall_limit: opts.wall_limit,
            column_cut: false,
        })
    }

    /// Reads each page as column strips cut at its gutters, merged back into
    /// one page (`column_cut`); off, a page is read whole as before.
    pub fn with_column_cut(self, on: bool) -> Self {
        Self {
            column_cut: on,
            ..self
        }
    }

    fn route(&self, language: &str) -> Option<String> {
        route_with_catalog(
            &self.catalog,
            &tesseract_id(&self.version),
            language,
            &self.installed,
            RouteFor::Page,
        )
    }

    /// The profile a line job for `language` reads with (#1621), a lines-only one included.
    pub fn line_profile(&self, language: &str) -> Option<String> {
        route_with_catalog(
            &self.catalog,
            &tesseract_id(&self.version),
            language,
            &self.installed,
            RouteFor::Lines,
        )
    }

    /// Reads `crops`, image files in `work` holding one printed line each, with the line
    /// profile for `language`, in one Tesseract run over a list of them (Tesseract reads a
    /// text file of image paths as a multi-page input). Each crop's reading is its words
    /// joined by spaces, with their mean confidence (0 to 1); a crop with no words reads as
    /// empty. Runs the host binary only: a line job is a BOINC job.
    pub async fn read_lines(
        &self,
        crops: &[std::path::PathBuf],
        language: &str,
        work: &Path,
    ) -> Result<Vec<LineReading>, EngineError> {
        let models = self
            .line_profile(language)
            .ok_or_else(|| EngineError::Unsupported(language.to_owned()))?;
        if self.sandbox.is_some() || !matches!(self.runner, Runner::Host(_)) {
            return Err(anyhow::anyhow!("line reads run the host's Tesseract").into());
        }
        let mut list = String::new();
        for crop in crops {
            let name = match crop.parent() {
                Some(p) if p == work => crop.file_name().and_then(|n| n.to_str()),
                _ => None,
            }
            .context("a line crop must be a UTF-8 file name in the scratch directory")?;
            if name.contains(['\n', '\r']) {
                return Err(anyhow::anyhow!("line crop name holds a line break").into());
            }
            list.push_str(name);
            list.push('\n');
        }
        std::fs::write(work.join("lines.txt"), list).context("writing the line list")?;
        let (mut cmd, _guard) = self.runner.command(self.threads, Some(work), None);
        let child = cmd
            .args(["lines.txt", "lines"])
            .args(["-l", models.as_str(), "--psm", &self.psm.to_string()])
            .args(["--dpi", &self.dpi.to_string()])
            // A variable, not the `tsv` config file: the native build ships `txt` and `alto`
            // only.
            .args(["-c", "tessedit_create_tsv=1"])
            .kill_on_drop(true);
        let child = output_killed_first(child, matches!(self.runner, Runner::Host(_)));
        let out = self
            .page_clock()
            .within(child)
            .await
            .map_err(timed_out)?
            .context("running tesseract")?;
        if !out.status.success() {
            let err = String::from_utf8_lossy(&out.stderr);
            return Err(anyhow::Error::new(Exited {
                status: out.status,
                stderr: tail(&err, 400),
            })
            .into());
        }
        let tsv = read_output(&work.join("lines.tsv"), MAX_TEXT).with_context(|| {
            format!(
                "tesseract wrote no line TSV; it said: {}",
                tail(&String::from_utf8_lossy(&out.stderr), 400)
            )
        })?;
        let tsv = String::from_utf8(tsv)
            .map_err(|_| invalid_output("tesseract's TSV isn't UTF-8".into()))?;
        parse_line_tsv(&tsv, crops.len()).map_err(|e| invalid_output(format!("{e:#}")).into())
    }

    pub fn version(&self) -> &str {
        &self.version
    }

    pub fn installed(&self) -> &BTreeSet<String> {
        &self.installed
    }

    pub fn runner(&self) -> &Runner {
        &self.runner
    }

    /// The `ocr_engine` value for a language, if it has a model here.
    pub fn engine_for(&self, language: &str) -> Option<String> {
        let profile = self.route(language)?;
        self.tag(&profile).ok().map(|t| t.to_string())
    }

    /// The `ocr_engine` tag for a read with `profile` (13 §13.8.1); an
    /// error when Tesseract's version or a model name doesn't fit the
    /// tag's character sets.
    pub fn tag(&self, profile: &str) -> Result<OcrEngineTag, TagError> {
        let (image, models) = match &self.runner {
            Runner::Podman { image, .. } => (
                image
                    .rsplit_once("sha256:")
                    .and_then(|(_, h)| Digest::short(h).ok())
                    .unwrap_or(Digest::Local),
                models_digest(MODELS_LOCK, profile).unwrap_or(Digest::Local),
            ),
            // A host binary reads whatever models the host has.
            Runner::Host(_) => (Digest::Local, Digest::Local),
        };
        OcrEngineTag::new(Fields {
            family: "tesseract",
            version: &self.version,
            profile,
            image,
            models,
            route: ROUTE,
            route_version: ROUTE_VERSION,
            contract: CONTRACT,
        })
    }
}

#[async_trait]
impl Engine for Tesseract {
    fn source(&self) -> &str {
        "usnm-tesseract"
    }

    fn can_read(&self, language: &str) -> bool {
        self.route(language).is_some()
    }

    fn routes(&self) -> BTreeMap<String, String> {
        let Ok(engine) = self.catalog.engine(&tesseract_id(&self.version)) else {
            return BTreeMap::new();
        };
        let mut routes = BTreeMap::new();
        for profile in &engine.profile {
            for language in &profile.languages {
                if self.route(language).as_deref() == Some(profile.id.as_str()) {
                    routes.insert(language.clone(), profile.id.clone());
                }
            }
        }
        routes
    }

    fn models(&self) -> Vec<String> {
        self.installed.iter().cloned().collect()
    }

    fn dpi(&self) -> u32 {
        self.dpi
    }

    fn execution_config(&self) -> serde_json::Value {
        let (runtime, limits) = match &self.runner {
            Runner::Host(_) => ("host", None),
            Runner::Podman { remote, .. } => ("podman", remote.as_ref().map(|r| r.limits)),
        };
        let mut config = serde_json::json!({
            "runtime": runtime,
            "limits": limits,
            "dpi": self.dpi,
            "psm": self.psm,
            "threads": self.threads,
            "page_timeout_seconds": self.timeout.as_secs_f64(),
        });
        // Only when on, so a default run's config is as before.
        if self.column_cut {
            config["column_cut"] = true.into();
        }
        config
    }

    fn describe(&self, language: &str) -> Option<(String, ReadInfo)> {
        let profile = self.route(language)?;
        let tag = self.tag(&profile).ok()?.to_string();
        Some((tag, self.read_info(&profile)))
    }

    async fn ocr(
        &self,
        image: &Path,
        language: &str,
        work: &Path,
    ) -> Result<EngineOutput, EngineError> {
        let models = self
            .route(language)
            .ok_or_else(|| EngineError::Unsupported(language.to_owned()))?;
        // Under the engine runtime, the page gets a slot on the shared
        // scratch tmpfs instead of `work`, which the engine account's
        // containers can't reach; the scan is copied in.
        match &self.sandbox {
            Some(sb) => {
                // The worker's own scratch, before Tesseract starts: no
                // engine read to report (13 §13.8.3).
                let (dir, level) = sb.page_dir().await.map_err(|e| {
                    anyhow::Error::new(crate::worker::ScratchError(format!(
                        "the page's scratch slot: {e:#}"
                    )))
                })?;
                let out = self
                    .read(image, language, &models, &dir.path, level.as_deref())
                    .await;
                sb.release(dir).await;
                out
            }
            None => self.read(image, language, &models, work, None).await,
        }
    }
}

/// Whether the column cut reads a page in `language` (ISO 639-3) as strips:
/// only when it reads left to right, by the same test as
/// `usnm_alto::split_columns`. The strips are put back left to right, which
/// would reverse the columns of a right-to-left page (Hebrew, Yiddish).
fn cuts(language: &str) -> bool {
    usnm_alto::default_dir(language, None) == usnm_alto::Dir::Ltr
}

impl Tesseract {
    /// Reads `image` in `language` with `models` in `work`, whole or as
    /// column strips. With the column cut on, a page that doesn't read left
    /// to right is read whole, its options recording `right to left`.
    async fn read(
        &self,
        image: &Path,
        language: &str,
        models: &str,
        work: &Path,
        level: Option<&str>,
    ) -> Result<EngineOutput, EngineError> {
        if !self.column_cut {
            self.read_page(image, models, work, level).await
        } else if cuts(language) {
            self.read_page_cut(image, models, work, level).await
        } else {
            let out = self.read_page(image, models, work, level).await?;
            Ok(cut_options(out, "right to left", None))
        }
    }

    /// Reads `image` with `models` in `work`, labelled `level` under the
    /// engine runtime.
    async fn read_page(
        &self,
        image: &Path,
        models: &str,
        work: &Path,
        level: Option<&str>,
    ) -> Result<EngineOutput, EngineError> {
        self.read_page_by(image, models, work, level, None).await
    }

    /// [`Self::read_page`] on `clock` when given: the copy of the scan
    /// and Tesseract's run share what's left of it. Without one, Tesseract
    /// gets the whole page timeout, as before the column cut.
    async fn read_page_by(
        &self,
        image: &Path,
        models: &str,
        work: &Path,
        level: Option<&str>,
        clock: Option<&PageClock>,
    ) -> Result<EngineOutput, EngineError> {
        // Tesseract runs in `work`, on paths relative to it, so the same
        // arguments serve the host binary and a container with `work` as
        // /work. A scan from elsewhere is copied in first.
        let input = match image.parent() {
            Some(p) if p == work => image.to_owned(),
            _ => {
                let ext = image.extension().and_then(|e| e.to_str()).unwrap_or("img");
                let copy = work.join(format!("input.{ext}"));
                let copied = tokio::fs::copy(image, &copy);
                let copied = match clock {
                    Some(c) => c.within(copied).await.map_err(timed_out)?,
                    None => copied.await,
                };
                copied.map_err(|e| {
                    anyhow::Error::new(crate::worker::ScratchError(format!(
                        "copying the scan into the scratch directory: {e}"
                    )))
                })?;
                copy
            }
        };
        let input_name = input
            .file_name()
            .and_then(|n| n.to_str())
            .context("scan file name isn't UTF-8")?
            .to_owned();
        let whole;
        let clock = match clock {
            Some(c) => c,
            None => {
                whole = self.page_clock();
                &whole
            }
        };
        let (text, alto) = self
            .run_page(&input_name, "page", models, work, level, clock)
            .await?;
        self.output(models, text, alto)
    }

    /// The time one page may take, starting now.
    fn page_clock(&self) -> PageClock {
        PageClock::new(self.timeout, self.wall_limit)
    }

    /// Runs Tesseract on `input` in `work`, which writes `<base>.txt` and
    /// `<base>.xml` there, within what's left on `clock`.
    async fn run_page(
        &self,
        input: &str,
        base: &str,
        models: &str,
        work: &Path,
        level: Option<&str>,
        clock: &PageClock,
    ) -> Result<(String, Vec<u8>), EngineError> {
        let (mut cmd, mut guard) = self.runner.command(self.threads, Some(work), level);
        // `txt` and `alto` are Tesseract's config files for the two outputs
        // (page.txt, page.xml), written in one pass.
        let child = cmd
            .args([input, base])
            .args(["-l", models, "--psm", &self.psm.to_string()])
            .args(["--dpi", &self.dpi.to_string()])
            .args(["txt", "alto"])
            .kill_on_drop(true);
        let child = output_killed_first(child, matches!(self.runner, Runner::Host(_)));
        let out = clock
            .within(child)
            .await
            .map_err(timed_out)?
            .context("running tesseract")?;
        let oom = match guard.as_mut() {
            Some(g) => g.finish().await,
            None => false,
        };
        if oom {
            let limit = match &self.runner {
                Runner::Podman {
                    remote: Some(r), ..
                } => format!(" ({} MiB)", r.limits.memory_mib),
                _ => String::new(),
            };
            return Err(ReadFailed::error(
                "failed",
                "engine_oom",
                format!("tesseract ran out of memory{limit}"),
            )
            .into());
        }
        if !out.status.success() {
            let err = String::from_utf8_lossy(&out.stderr);
            return Err(anyhow::Error::new(Exited {
                status: out.status,
                stderr: tail(&err, 400),
            })
            .into());
        }
        // What Tesseract said, for a run that exits 0 but writes nothing.
        let said = || {
            let files: Vec<String> = std::fs::read_dir(work)
                .map(|d| {
                    d.filter_map(|e| e.ok())
                        .map(|e| e.file_name().to_string_lossy().into_owned())
                        .collect()
                })
                .unwrap_or_default();
            format!(
                "scratch holds {files:?}; tesseract said: {}",
                tail(&String::from_utf8_lossy(&out.stderr), 400)
            )
        };
        // The engine wrote these, so they're read as untrusted (13 §13.4.7):
        // regular files only, no symlinks, size-capped.
        let base = work.join(base);
        let text = read_output(&base.with_extension("txt"), MAX_TEXT)
            .with_context(|| format!("tesseract wrote no usable text ({})", said()))?;
        let text = String::from_utf8(text)
            .map_err(|_| invalid_output("tesseract's text isn't UTF-8".into()))?;
        let alto = read_output(&base.with_extension("xml"), MAX_ALTO)
            .with_context(|| format!("tesseract wrote no usable ALTO ({})", said()))?;
        Ok((text, alto))
    }

    /// The page's output from Tesseract's text and ALTO for it.
    fn output(
        &self,
        models: &str,
        text: String,
        alto: Vec<u8>,
    ) -> Result<EngineOutput, EngineError> {
        Ok(EngineOutput {
            text,
            alto,
            page: None,
            layout_from: "ALTO",
            engine: self
                .tag(models)
                .with_context(|| {
                    format!(
                        "no ocr_engine tag for tesseract {} with {models}",
                        self.version
                    )
                })?
                .to_string(),
            read: self.read_info(models),
        })
    }

    /// Reads `image` as column strips ([`column_cut`]): each strip a page of
    /// its own with the same arguments, the strips' ALTO merged into one
    /// page. The page timeout holds for the whole read: decoding, cutting,
    /// writing the strips and reading them, or reading the page whole when
    /// it falls back. A page with one strip, or a scan the worker can't
    /// decode, is read whole. The read's options record the cut positions (or
    /// `none`) and the page's slope, or `not decoded`. The strips' text and ALTO together are held
    /// to the limits of one page's (`MAX_TEXT`, `MAX_ALTO`).
    async fn read_page_cut(
        &self,
        image: &Path,
        models: &str,
        work: &Path,
        level: Option<&str>,
    ) -> Result<EngineOutput, EngineError> {
        let clock = self.page_clock();
        let bytes = clock
            .within(tokio::fs::read(image))
            .await
            .map_err(timed_out)?
            .map_err(|e| {
                anyhow::Error::new(crate::worker::ScratchError(format!(
                    "reading the scan for the column cut: {e}"
                )))
            })?;
        // On a timeout the blocking task is left to finish on its own: it
        // only decodes into memory, which it frees when it ends.
        let cut = clock
            .within(tokio::task::spawn_blocking(move || {
                column_cut::decode_gray(&bytes).map(|g| {
                    let cut = column_cut::cut(&g);
                    (g, cut)
                })
            }))
            .await
            .map_err(timed_out)?
            .context("the column cut's task")?;
        let (gray, cut) = match cut {
            Ok((g, c)) if c.strips.len() > 1 => (g, std::sync::Arc::new(c)),
            Ok((_, c)) => {
                let out = self
                    .read_page_by(image, models, work, level, Some(&clock))
                    .await?;
                return Ok(cut_options(out, &c.describe(), Some(c.slope)));
            }
            Err(e) => {
                tracing::warn!(
                    image = %image.display(),
                    "column cut: can't decode the scan, reading it whole: {e:#}"
                );
                let out = self
                    .read_page_by(image, models, work, level, Some(&clock))
                    .await?;
                return Ok(cut_options(out, "not decoded", None));
            }
        };
        let gray = std::sync::Arc::new(gray);
        let mut texts = Vec::with_capacity(cut.strips.len());
        let mut altos = Vec::with_capacity(cut.strips.len());
        let (mut text_bytes, mut alto_bytes) = (0u64, 0u64);
        for k in 0..cut.strips.len() {
            let base = format!("strip-{k}");
            let name = format!("{base}.png");
            let path = work.join(&name);
            let (g, c) = (gray.clone(), cut.clone());
            // Encoded in memory, so a task left running after a timeout
            // writes nothing into the scratch directory.
            let (x0, png) = clock
                .within(tokio::task::spawn_blocking(move || {
                    let mut png = std::io::Cursor::new(Vec::new());
                    let (x0, strip) = c.crop(&g, k);
                    strip
                        .write_to(&mut png, image::ImageFormat::Png)
                        .map(|()| (x0, png.into_inner()))
                }))
                .await
                .map_err(timed_out)?
                .context("the column cut's task")?
                .context("encoding a column strip")?;
            if let Err(e) = write_new(&path, &png).await {
                let _ = tokio::fs::remove_file(&path).await;
                return Err(e);
            }
            let read = self
                .run_page(&name, &base, models, work, level, &clock)
                .await;
            let _ = tokio::fs::remove_file(&path).await;
            let (text, alto) = read?;
            text_bytes += text.len() as u64;
            alto_bytes += alto.len() as u64;
            if text_bytes > MAX_TEXT {
                return Err(invalid_output(format!(
                    "the column strips' text is over {MAX_TEXT} bytes"
                ))
                .into());
            }
            if alto_bytes > MAX_ALTO {
                return Err(invalid_output(format!(
                    "the column strips' ALTO is over {MAX_ALTO} bytes"
                ))
                .into());
            }
            texts.push(text);
            altos.push((x0, alto));
        }
        let limits = usnm_alto::Limits {
            max_bytes: MAX_ALTO as usize,
            ..usnm_alto::Limits::default()
        };
        let alto = column_cut::merge_alto(&altos, gray.width(), &limits)
            .map_err(|e| invalid_output(format!("merging the column strips' ALTO: {e:#}")))?;
        drop(altos);
        let text = column_cut::merge_text(&texts);
        if text.len() as u64 > MAX_TEXT {
            return Err(invalid_output(format!(
                "the column strips' text is over {MAX_TEXT} bytes"
            ))
            .into());
        }
        let out = self.output(models, text, alto)?;
        Ok(cut_options(out, &cut.describe(), Some(cut.slope)))
    }

    /// The runs record's engine fields for a read with `profile`: the
    /// worker runs Tesseract itself, a container (or a process) per page.
    pub fn read_info(&self, profile: &str) -> ReadInfo {
        let (image_ref, models) = match &self.runner {
            Runner::Podman { image, .. } => (image.clone(), models_from_lock(MODELS_LOCK, profile)),
            Runner::Host(_) => ("local".to_owned(), None),
        };
        let (models_digest, models_json) =
            models.unwrap_or_else(|| ("local".to_owned(), "{}".to_owned()));
        let minor: Vec<&str> = self.version.split('.').take(2).collect();
        ReadInfo {
            engine_id: format!("tesseract-{}", minor.join(".")),
            image_digest: image_digest(&image_ref),
            image_ref,
            models_digest,
            models_json,
            options_json: serde_json::json!({ "dpi": self.dpi, "psm": self.psm }).to_string(),
            ..ReadInfo::local("tesseract")
        }
    }
}

/// Writes `bytes` to a new file at `path`. The engine can write to the
/// scratch directory, so the file must not be there yet: an exclusive create
/// (`O_CREAT | O_EXCL`) fails on any name already present, a symlink
/// included, instead of following it.
async fn write_new(path: &Path, bytes: &[u8]) -> Result<(), EngineError> {
    use tokio::io::AsyncWriteExt;
    let open = tokio::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(path)
        .await;
    let mut file = match open {
        Ok(f) => f,
        Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {
            return Err(invalid_output(format!(
                "{} is already in the scratch directory",
                path.display()
            ))
            .into())
        }
        Err(e) => {
            return Err(anyhow::Error::new(crate::worker::ScratchError(format!(
                "creating a column strip in the scratch directory: {e}"
            )))
            .into())
        }
    };
    let written = async {
        file.write_all(bytes).await?;
        file.flush().await
    }
    .await;
    written.map_err(|e| {
        anyhow::Error::new(crate::worker::ScratchError(format!(
            "writing a column strip into the scratch directory: {e}"
        )))
        .into()
    })
}

/// `out` with the column cut (`cut`) in its read's options, and the page's
/// slope when the page was looked at for cuts.
fn cut_options(mut out: EngineOutput, cut: &str, slope: Option<f64>) -> EngineOutput {
    let mut options: serde_json::Map<String, serde_json::Value> =
        serde_json::from_str(&out.read.options_json).unwrap_or_default();
    options.insert("column_cut".into(), cut.into());
    if let Some(slope) = slope {
        options.insert("column_cut_slope".into(), slope.into());
    }
    out.read.options_json = serde_json::Value::Object(options).to_string();
    out
}

#[cfg(test)]
mod line_tests {
    use super::*;

    const HEADER: &str =
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext";

    #[test]
    fn line_tsv_gives_each_crop_its_words() {
        let tsv = format!(
            "{HEADER}\n\
             1\t1\t0\t0\t0\t0\t0\t0\t100\t30\t-1\t\n\
             5\t1\t1\t1\t1\t1\t2\t2\t40\t20\t90.0\tᏣᎳᎩ\n\
             5\t1\t1\t1\t1\t2\t50\t2\t40\t20\t70.0\tᎦᏬᏂᎯᏍᏗ\n\
             1\t2\t0\t0\t0\t0\t0\t0\t100\t30\t-1\t\n\
             1\t3\t0\t0\t0\t0\t0\t0\t100\t30\t-1\t\n\
             5\t3\t1\t1\t1\t1\t2\t2\t40\t20\t-1\t \n\
             5\t3\t1\t1\t1\t2\t2\t2\t40\t20\t50\tᎠ\n"
        );
        let got = parse_line_tsv(&tsv, 3).unwrap();
        assert_eq!(got[0].text, "ᏣᎳᎩ ᎦᏬᏂᎯᏍᏗ");
        assert!((got[0].conf.unwrap() - 0.8).abs() < 1e-9);
        assert_eq!(
            got[1],
            LineReading {
                text: String::new(),
                conf: None,
                words: Vec::new()
            }
        );
        assert_eq!(
            got[0].words,
            vec![
                WordReading {
                    text: "ᏣᎳᎩ".into(),
                    conf: Some(0.9),
                    rect: [2, 2, 42, 22]
                },
                WordReading {
                    text: "ᎦᏬᏂᎯᏍᏗ".into(),
                    conf: Some(0.7),
                    rect: [50, 2, 90, 22]
                }
            ]
        );
        assert_eq!(got[2].text, "Ꭰ");
        assert_eq!(got[2].conf, Some(0.5));
        assert!(parse_line_tsv(&tsv, 2).is_err());
        assert!(parse_line_tsv("not a tsv", 1).is_err());
        assert!(parse_line_tsv(&format!("{HEADER}\n5\t1\t1"), 1).is_err());
        assert_eq!(parse_line_tsv(HEADER, 2).unwrap().len(), 2);
    }

    /// Right-to-left languages are never cut, as `split_columns` never
    /// repairs them; left-to-right ones are.
    #[test]
    fn only_left_to_right_pages_are_cut() {
        for rtl in ["heb", "yid"] {
            assert!(!cuts(rtl), "{rtl}");
            assert_ne!(usnm_alto::default_dir(rtl, None), usnm_alto::Dir::Ltr);
        }
        for ltr in ["eng", "deu", "chr", "haw"] {
            assert!(cuts(ltr), "{ltr}");
        }
    }

    /// A strip is written to a new file only: a name the engine already put
    /// in scratch, a symlink to a file outside it included, is refused and
    /// the file it points to is left as it was.
    #[cfg(unix)]
    #[tokio::test]
    async fn a_strip_is_never_written_through_a_planted_name() {
        let dir = tempfile::tempdir().unwrap();
        let outside = tempfile::tempdir().unwrap();
        let target = outside.path().join("keep.txt");
        std::fs::write(&target, b"keep").unwrap();
        let link = dir.path().join("strip-1.png");
        std::os::unix::fs::symlink(&target, &link).unwrap();
        assert!(write_new(&link, b"png").await.is_err());
        assert_eq!(std::fs::read(&target).unwrap(), b"keep");
        let dangling = dir.path().join("strip-2.png");
        std::os::unix::fs::symlink(outside.path().join("new.txt"), &dangling).unwrap();
        assert!(write_new(&dangling, b"png").await.is_err());
        assert!(!outside.path().join("new.txt").exists());
        let fresh = dir.path().join("strip-0.png");
        write_new(&fresh, b"png").await.unwrap();
        assert_eq!(std::fs::read(&fresh).unwrap(), b"png");
    }

    /// The host's Tesseract, when it has one with `eng`: a list of crops is read in one run,
    /// each crop's words under its own index, and a blank crop reads as empty or as noise.
    #[tokio::test]
    async fn reads_a_list_of_line_crops_with_the_host_tesseract() {
        let Ok(t) = Tesseract::detect(TesseractOptions {
            psm: 13,
            ..TesseractOptions::default()
        })
        .await
        else {
            eprintln!("no host Tesseract; skipped");
            return;
        };
        if !t.installed().contains("eng") {
            eprintln!("no eng model; skipped");
            return;
        }
        let dir = tempfile::tempdir().unwrap();
        let mut crops = Vec::new();
        for (i, black) in [true, false].into_iter().enumerate() {
            // A thick bar reads as something or nothing; what matters is the shape of the result.
            let img = image::GrayImage::from_fn(300, 60, |x, y| {
                image::Luma([
                    if black && (20..280).contains(&x) && (25..35).contains(&y) {
                        0
                    } else {
                        255
                    },
                ])
            });
            let path = dir.path().join(format!("line-{i:04}.png"));
            img.save(&path).unwrap();
            crops.push(path);
        }
        assert_eq!(t.line_profile("eng").as_deref(), Some("eng"));
        let got = t.read_lines(&crops, "eng", dir.path()).await.unwrap();
        assert_eq!(got.len(), 2);
        if !t.installed().contains("chr_phoenix") {
            assert!(t.read_lines(&crops, "chr", dir.path()).await.is_err());
        }
    }

    /// A stand-in `tesseract` that answers `--version` and `--list-langs`, and for a line run
    /// does what the file `mode` next to it says: `ok` writes a TSV, `fail` exits non-zero,
    /// `nothing` exits 0 with no output file, `garbage` writes a file that is not a TSV, `hang` does not return for 30 s. It
    /// keeps the arguments it was given in `args.txt` in its working directory.
    #[cfg(unix)]
    async fn fake_tesseract(dir: &Path, mode: &str) -> Tesseract {
        use std::os::unix::fs::PermissionsExt as _;
        let bin = dir.join("tesseract");
        std::fs::write(
            &bin,
            r#"#!/bin/sh
case "$1" in
  --version) echo "tesseract 5.5.0"; exit 0 ;;
  --list-langs) echo 'List of available languages in "/x" (1):'; echo eng; exit 0 ;;
esac
echo "$@" > args.txt
case "$(cat "$(dirname "$0")/mode")" in
  ok)
    printf 'level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n' > lines.tsv
    printf '5\t1\t1\t1\t1\t1\t10\t5\t40\t20\t90\tHello\n' >> lines.tsv
    printf '5\t1\t1\t1\t1\t2\t60\t5\t40\t20\t70\tworld\n' >> lines.tsv
    printf '5\t2\t1\t1\t1\t1\t0\t0\t10\t10\t-1\t \n' >> lines.tsv ;;
  fail) echo 'Error in pixReadMem' >&2; exit 3 ;;
  nothing) ;;
  garbage) echo 'this is not a TSV' > lines.tsv ;;
  hang) exec sleep 30 ;;
  score) sleep 1; cat /proc/$$/oom_score_adj >&2; exit 3 ;;
esac
"#,
        )
        .unwrap();
        std::fs::set_permissions(&bin, std::fs::Permissions::from_mode(0o755)).unwrap();
        std::fs::write(dir.join("mode"), mode).unwrap();
        // A process another test starts can hold the script open for writing for a moment.
        while let Err(e) = std::process::Command::new(&bin).arg("--version").output() {
            assert_eq!(e.kind(), std::io::ErrorKind::ExecutableFileBusy, "{e}");
            std::thread::sleep(std::time::Duration::from_millis(5));
        }
        Tesseract::detect(TesseractOptions {
            runner: Runner::Host(bin),
            psm: 13,
            ..TesseractOptions::default()
        })
        .await
        .unwrap()
    }

    /// A SIGKILL while the engine is looked up is still a signal, so the unit can be retried.
    #[cfg(unix)]
    #[tokio::test]
    async fn an_engine_killed_while_it_is_detected_keeps_its_signal() {
        let runner = Runner::Host("/bin/sh".into());
        let error = run(&runner, &["-c", "echo last words >&2; kill -9 $$"])
            .await
            .unwrap_err();
        let failure = crate::engine::EngineFailure::from_error(&error).unwrap();
        assert_eq!(
            (failure.class.as_str(), failure.signal),
            ("signal", Some(9))
        );
        assert_eq!(failure.stderr_tail.as_deref(), Some("last words"));
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn line_crops_are_listed_in_order_and_read_back_by_image_number() {
        let bin = tempfile::tempdir().unwrap();
        let t = fake_tesseract(bin.path(), "ok").await;
        let work = tempfile::tempdir().unwrap();
        let crops = vec![
            work.path().join("line-0000.png"),
            work.path().join("line-0001.png"),
        ];
        let got = t.read_lines(&crops, "eng", work.path()).await.unwrap();
        assert_eq!(
            std::fs::read_to_string(work.path().join("lines.txt")).unwrap(),
            "line-0000.png\nline-0001.png\n"
        );
        let args = std::fs::read_to_string(work.path().join("args.txt")).unwrap();
        assert_eq!(
            args.trim(),
            "lines.txt lines -l eng --psm 13 --dpi 300 -c tessedit_create_tsv=1"
        );
        assert_eq!(got.len(), 2);
        assert_eq!(got[0].text, "Hello world");
        assert!((got[0].conf.unwrap() - 0.8).abs() < 1e-9);
        assert_eq!(got[0].words[1].rect, [60, 5, 100, 25]);
        // A crop that read as a blank word is empty, not missing.
        assert_eq!((got[1].text.as_str(), got[1].conf), ("", None));
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn a_line_run_that_goes_wrong_is_an_error_naming_what_happened() {
        let bin = tempfile::tempdir().unwrap();
        let t = fake_tesseract(bin.path(), "fail").await;
        let work = tempfile::tempdir().unwrap();
        let crops = vec![work.path().join("line-0000.png")];
        let e = format!(
            "{:#}",
            t.read_lines(&crops, "eng", work.path()).await.unwrap_err()
        );
        assert!(e.contains("pixReadMem"), "{e}");
        for (mode, want) in [
            ("nothing", "wrote no line TSV"),
            ("garbage", "not Tesseract's TSV"),
        ] {
            std::fs::write(bin.path().join("mode"), mode).unwrap();
            let e = format!(
                "{:#}",
                t.read_lines(&crops, "eng", work.path()).await.unwrap_err()
            );
            assert!(e.contains(want), "{mode}: {e}");
        }
    }

    #[cfg(target_os = "linux")]
    #[tokio::test]
    async fn the_engine_is_the_first_to_be_killed_when_memory_runs_out() {
        let bin = tempfile::tempdir().unwrap();
        let t = fake_tesseract(bin.path(), "score").await;
        let work = tempfile::tempdir().unwrap();
        let crops = vec![work.path().join("line-0000.png")];
        let lines = t.read_lines(&crops, "eng", work.path()).await.unwrap_err();
        assert!(lines.to_string().ends_with(": 1000\n"), "{lines}");
        let page = t
            .run_page("page", "page", "eng", work.path(), None, &t.page_clock())
            .await
            .unwrap_err();
        assert!(page.to_string().ends_with(": 1000\n"), "{page}");
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn a_line_run_that_outlasts_the_timeout_is_a_timeout_failure() {
        let bin = tempfile::tempdir().unwrap();
        let mut t = fake_tesseract(bin.path(), "hang").await;
        // Set after `detect`, whose own runs of the stand-in return at once.
        t.timeout = Duration::from_millis(200);
        let work = tempfile::tempdir().unwrap();
        let crops = vec![work.path().join("line-0000.png")];
        let started = std::time::Instant::now();
        let e = format!(
            "{:#}",
            t.read_lines(&crops, "eng", work.path()).await.unwrap_err()
        );
        assert!(e.contains("tesseract took over 200ms"), "{e}");
        // It did not wait for the stand-in to finish.
        assert!(
            started.elapsed() < Duration::from_secs(25),
            "{:?}",
            started.elapsed()
        );
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn a_page_past_the_outer_limit_is_stopped_and_not_called_slow() {
        let bin = tempfile::tempdir().unwrap();
        let mut t = fake_tesseract(bin.path(), "hang").await;
        t.timeout = Duration::from_secs(600);
        t.wall_limit = Some(Duration::from_millis(200));
        let work = tempfile::tempdir().unwrap();
        let started = std::time::Instant::now();
        let e = t
            .run_page("page", "page", "eng", work.path(), None, &t.page_clock())
            .await
            .unwrap_err()
            .to_string();
        assert!(e.contains("unfinished after 200ms"), "{e}");
        assert!(!e.contains("tesseract took over"), "{e}");
        assert!(
            started.elapsed() < Duration::from_secs(25),
            "{:?}",
            started.elapsed()
        );
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn only_files_in_the_scratch_directory_are_read_as_line_crops() {
        let bin = tempfile::tempdir().unwrap();
        let t = fake_tesseract(bin.path(), "ok").await;
        let work = tempfile::tempdir().unwrap();
        let elsewhere = tempfile::tempdir().unwrap();
        let outside = vec![elsewhere.path().join("line-0000.png")];
        let e = t
            .read_lines(&outside, "eng", work.path())
            .await
            .unwrap_err();
        assert!(format!("{e:#}").contains("scratch directory"), "{e:#}");
        // A name with a line break would split the list into two files.
        let broken = vec![work.path().join("a\nb.png")];
        let e = t.read_lines(&broken, "eng", work.path()).await.unwrap_err();
        assert!(format!("{e:#}").contains("line break"), "{e:#}");
        // Nothing was run for either.
        assert!(!work.path().join("lines.txt").exists());
        // A language with no line profile here is refused before anything runs.
        let crops = vec![work.path().join("line-0000.png")];
        let e = t.read_lines(&crops, "chr", work.path()).await.unwrap_err();
        assert!(matches!(e, EngineError::Unsupported(_)), "{e:#}");
    }
}
