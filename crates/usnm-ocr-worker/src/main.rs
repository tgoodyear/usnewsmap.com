//! `usnm-ocr-worker`: see the crate's README.

use std::net::SocketAddr;
use std::path::PathBuf;
use std::sync::{Arc, LazyLock};
use std::time::{Duration, Instant};

use anyhow::{bail, Context};
use clap::{Parser, Subcommand, ValueEnum};
use tokio::sync::watch;
use usnm_ocr_worker::cache::CachedScans;
use usnm_ocr_worker::contract::{ContractEngine, ContractOptions, Launch};
use usnm_ocr_worker::engine::{Engine, Limits, Remote, Runner, Tesseract, TesseractOptions};
use usnm_ocr_worker::fetcher;
use usnm_ocr_worker::loc::global::NotStarted;
use usnm_ocr_worker::loc::{ImageSize, LocClient, LocConfig, STORAGE_SERVICE_ROOT};
use usnm_ocr_worker::message::{OcrMessage, Reason};
use usnm_ocr_worker::prefetch;
use usnm_ocr_worker::publish;
use usnm_ocr_worker::queue::{self, BULK, PRIORITY};
use usnm_ocr_worker::status::{self, About, Tracker};
use usnm_ocr_worker::telemetry::{self, Metrics};
use usnm_ocr_worker::worker::{check_node_id, Config, ScanSource, Worker};

/// `--version`: the crate version and the commit CI built it from
/// (`USNM_GIT_SHA` at build time), or `unknown commit` for a local build.
static VERSION: LazyLock<String> = LazyLock::new(|| {
    format!(
        "{} ({})",
        env!("CARGO_PKG_VERSION"),
        option_env!("USNM_GIT_SHA")
            .filter(|s| !s.is_empty())
            .map_or_else(|| "unknown commit".to_owned(), |s| format!("commit {s}"))
    )
});

#[derive(Parser)]
#[command(
    version = VERSION.as_str(),
    about = "Re-OCR damaged newspaper pages from a work queue (#296)"
)]
struct Cli {
    #[command(subcommand)]
    command: Command,
}

#[derive(Clone, Copy, ValueEnum)]
enum EngineName {
    /// Tesseract, one process or container per page.
    Tesseract,
    /// An adapter behind the engine contract (ADR-0016), in long-lived
    /// instances: --engine-image through --podman-url, or --engine-command
    /// on this host for development.
    Contract,
}

#[derive(clap::Args)]
struct EngineArgs {
    /// Engine catalog; defaults to the catalog embedded at build time.
    #[arg(long, env = "USNM_OCR_ENGINES")]
    engines: Option<PathBuf>,
    /// OCR engine.
    #[arg(long, value_enum, default_value = "tesseract")]
    engine: EngineName,
    /// The Tesseract binary, when Tesseract is installed on the host.
    #[arg(long, default_value = "tesseract", conflicts_with = "tesseract_image")]
    tesseract_bin: PathBuf,
    /// Run Tesseract from this container image with podman, one container
    /// per page: `sha256:<image id>` or `<name>@sha256:<digest>`, never a
    /// tag.
    #[arg(long, env = "USNM_OCR_TESSERACT_IMAGE")]
    tesseract_image: Option<String>,
    /// The podman binary, for --tesseract-image.
    #[arg(long, default_value = "podman")]
    podman_bin: PathBuf,
    /// The engine runtime's Podman API socket (`podman --remote --url`,
    /// ADR-0016), instead of the worker's own user's podman. Needs
    /// --scratch-dir.
    #[arg(long, env = "USNM_OCR_PODMAN_URL")]
    podman_url: Option<String>,
    /// With --podman-url: the size-capped tmpfs that pages' scratch
    /// directories go in, which the engine account's containers can mount.
    #[arg(long, env = "USNM_OCR_SCRATCH_DIR")]
    scratch_dir: Option<PathBuf>,
    /// With --podman-url: the engine container's memory limit, with no
    /// swap.
    #[arg(long, env = "USNM_OCR_ENGINE_MEMORY_MIB", default_value_t = Limits::default().memory_mib, value_parser = clap::value_parser!(u32).range(64..))]
    engine_memory_mib: u32,
    /// With --podman-url: CPUs for the engine container.
    #[arg(long, env = "USNM_OCR_ENGINE_CPUS", default_value_t = Limits::default().cpus, value_parser = clap::value_parser!(u32).range(1..))]
    engine_cpus: u32,
    /// With --podman-url: the engine container's process limit.
    #[arg(long, env = "USNM_OCR_ENGINE_PIDS", default_value_t = Limits::default().pids, value_parser = clap::value_parser!(u32).range(8..))]
    engine_pids: u32,
    /// Tesseract page segmentation mode (3: automatic, no orientation detection).
    #[arg(long, default_value_t = 3)]
    psm: u8,
    /// Resolution Tesseract assumes for the scan (IIIF JPEGs carry none).
    #[arg(long, default_value_t = 300)]
    dpi: u32,
    /// OpenMP threads per page (1 when pages run in parallel).
    #[arg(long, default_value_t = 1)]
    threads_per_page: u32,
    /// Give up on a page after this long.
    #[arg(long, env = "USNM_OCR_PAGE_TIMEOUT_SECS", default_value_t = 600)]
    page_timeout_secs: u64,
    /// With --engine tesseract: cut each page into column strips at its
    /// gutters, read each strip, and merge them into one page. Off by default.
    #[arg(long)]
    column_cut: bool,
    /// With --engine contract: the adapter's image, `<name>@sha256:<digest>`
    /// or `sha256:<id>`, run through --podman-url with --scratch-dir.
    #[arg(long, env = "USNM_OCR_ENGINE_IMAGE", conflicts_with = "engine_command")]
    engine_image: Option<String>,
    /// With --engine contract, for development only: the adapter as a
    /// program on this host, with its scratch in --scratch-dir (or the
    /// system's temporary directory). It runs with the worker's rights.
    #[arg(long)]
    engine_command: Option<PathBuf>,
    /// With --engine-command: a flag for the adapter, as `--name=value`
    /// (repeat for more).
    #[arg(long = "engine-command-flag", allow_hyphen_values = true)]
    engine_command_flags: Vec<String>,
    /// With --engine contract: instances of the engine, and so its pages
    /// at once.
    #[arg(long, env = "USNM_OCR_ENGINE_INSTANCES", default_value_t = 1, value_parser = clap::value_parser!(u32).range(1..=16))]
    engine_instances: u32,
    /// With --engine contract: time from an instance's start to its hello.
    #[arg(long, env = "USNM_OCR_ENGINE_START_TIMEOUT_SECS", default_value_t = 60)]
    engine_start_timeout_secs: u64,
    /// With --engine contract: pages an instance reads before it is
    /// replaced.
    #[arg(long, env = "USNM_OCR_ENGINE_MAX_JOBS", default_value_t = 500, value_parser = clap::value_parser!(u32).range(1..))]
    engine_max_jobs: u32,
}

impl EngineArgs {
    /// The contract engine's options, for `--engine contract`.
    fn contract_options(&self, node: &str) -> anyhow::Result<ContractOptions> {
        let launch = match (
            self.engine_image.as_deref().filter(|s| !s.is_empty()),
            &self.engine_command,
        ) {
            (Some(image), _) => Launch::Podman {
                podman: self.podman_bin.clone(),
                remote: Remote {
                    url: self
                        .podman_url
                        .clone()
                        .filter(|s| !s.is_empty())
                        .context("--engine-image needs --podman-url")?,
                    scratch: self
                        .scratch_dir
                        .clone()
                        .filter(|p| !p.as_os_str().is_empty())
                        .context("--engine-image needs --scratch-dir")?,
                    limits: Limits {
                        memory_mib: self.engine_memory_mib,
                        cpus: self.engine_cpus,
                        pids: self.engine_pids,
                    },
                },
                image: image.to_owned(),
            },
            (None, Some(program)) => Launch::Local {
                program: program.clone(),
                args: self.engine_command_flags.clone(),
                scratch: self.scratch_dir.clone().unwrap_or_else(std::env::temp_dir),
            },
            (None, None) => {
                bail!("--engine contract needs --engine-image or --engine-command")
            }
        };
        Ok(ContractOptions {
            launch,
            instances: self.engine_instances as usize,
            threads: self.threads_per_page,
            start_timeout: Duration::from_secs(self.engine_start_timeout_secs),
            page_timeout: Duration::from_secs(self.page_timeout_secs),
            max_jobs: self.engine_max_jobs,
            dpi: self.dpi,
            node: node.to_owned(),
        })
    }

    async fn engine(&self, node: &str) -> anyhow::Result<Arc<dyn Engine>> {
        let catalog = match &self.engines {
            Some(path) => usnm_ocr_route::Catalog::load(path)?,
            None => usnm_ocr_route::ENGINES.clone(),
        };
        match self.engine {
            EngineName::Contract => {
                anyhow::ensure!(!self.column_cut, "--column-cut needs --engine tesseract");
                let e = ContractEngine::start_with_catalog(self.contract_options(node)?, catalog)
                    .await?;
                Ok(Arc::new(e))
            }
            EngineName::Tesseract => {
                let runner = match self.tesseract_image.as_deref().filter(|s| !s.is_empty()) {
                    Some(image) => {
                        let remote = match self.podman_url.as_deref().filter(|s| !s.is_empty()) {
                            Some(url) => Some(Remote {
                                url: url.to_owned(),
                                scratch: self
                                    .scratch_dir
                                    .clone()
                                    .filter(|p| !p.as_os_str().is_empty())
                                    .context("--podman-url needs --scratch-dir")?,
                                limits: Limits {
                                    memory_mib: self.engine_memory_mib,
                                    cpus: self.engine_cpus,
                                    pids: self.engine_pids,
                                },
                            }),
                            None => None,
                        };
                        Runner::Podman {
                            podman: self.podman_bin.clone(),
                            remote,
                            image: image.to_owned(),
                        }
                    }
                    None => Runner::Host(self.tesseract_bin.clone()),
                };
                let t = Tesseract::detect_with_catalog(
                    TesseractOptions {
                        runner,
                        psm: self.psm,
                        dpi: self.dpi,
                        threads: self.threads_per_page,
                        timeout: Duration::from_secs(self.page_timeout_secs),
                        wall_limit: None,
                    },
                    catalog,
                )
                .await?
                .with_column_cut(self.column_cut);
                tracing::info!(
                    version = t.version(),
                    runner = ?t.runner(),
                    models = ?t.installed(),
                    "tesseract found"
                );
                Ok(Arc::new(t))
            }
        }
    }
}

#[derive(Subcommand)]
enum Command {
    /// Serve LoC reads to other machines through the host's shared LoC
    /// budget, with a cache (#2140). `GET /loc?url=<loc.gov URL>[&wait=s]`.
    LocProxy {
        /// The shared budget state file every LoC client on the host uses.
        #[arg(long, env = "USNM_LOC_GLOBAL_PACER")]
        loc_global_pacer: PathBuf,
        /// Where answers are kept. 404 and 410 expire after 7 days.
        #[arg(long, env = "USNM_LOC_PROXY_CACHE")]
        cache: PathBuf,
        /// Client address ranges allowed, comma-separated CIDRs.
        #[arg(
            long,
            env = "USNM_LOC_PROXY_ALLOW",
            value_delimiter = ',',
            required = true
        )]
        allow_net: Vec<usnm_ocr_worker::loc_proxy::Net>,
        #[arg(long, env = "USNM_LOC_PROXY_LISTEN", default_value = "0.0.0.0:8790")]
        listen: SocketAddr,
        /// The longest a caller is held waiting for a slot; callers ask for
        /// less with `wait=`.
        #[arg(long, default_value_t = 900)]
        max_wait_secs: u64,
        #[arg(long, default_value_t = 512 * 1024 * 1024)]
        max_bytes: usize,
    },
    /// Validate production route licences without starting an engine.
    Routes {
        #[command(subcommand)]
        command: RoutesCommand,
    },
    /// Take pages from the queues and OCR them until stopped.
    Run {
        /// `https://<account>.queue.core.windows.net`, or a directory.
        #[arg(long, env = "USNM_OCR_QUEUE_URL")]
        queue_url: String,
        /// `https://<account>.blob.core.windows.net/<container>`, or a directory.
        #[arg(long, env = "USNM_OCR_OUT_URL")]
        out_url: String,
        /// This node's name, in part names and logs.
        #[arg(long, env = "USNM_OCR_NODE_ID")]
        node_id: String,
        /// Pages in flight at once.
        #[arg(long, env = "USNM_OCR_CONCURRENCY", default_value_t = 1)]
        concurrency: usize,
        /// Stop once both queues are empty.
        #[arg(long)]
        once: bool,
        /// Gap between loc.gov API requests, shared by all pages on this
        /// node (5 s: www.loc.gov's `Crawl-Delay`). With several nodes,
        /// multiply by their number.
        #[arg(long, env = "USNM_OCR_API_GAP_MS", default_value_t = 5000)]
        api_gap_ms: u64,
        /// Gap between image requests to LoC's IIIF server.
        #[arg(long, env = "USNM_OCR_TILE_GAP_MS", default_value_t = 1000)]
        tile_gap_ms: u64,
        /// The scan server on the storage host (`http://<host>:8380`): a page's scan
        /// is read from there when it checks out against its sidecar, else
        /// fetched from LoC. Unset: no cache.
        #[arg(long, env = "USNM_OCR_SCAN_CACHE_URL")]
        scan_cache_url: Option<String>,
        /// How long a taken message stays hidden. It isn't renewed, so it
        /// must cover the slowest page; a page not done by 80% of it is
        /// abandoned without output.
        #[arg(long, env = "USNM_OCR_VISIBILITY_SECS", default_value_t = 1800, value_parser = clap::value_parser!(u64).range(60..=604_800))]
        visibility_secs: u64,
        /// How long in-flight pages may take after SIGTERM before they are
        /// abandoned (they reappear when their visibility runs out).
        #[arg(long, default_value_t = 60)]
        shutdown_grace_secs: u64,
        /// On planned stops, stop taking pages and give in-flight pages
        /// their configured page timeout before abandoning them.
        #[arg(long, env = "USNM_OCR_DRAIN_ON_STOP")]
        drain_on_stop: bool,
        /// Also publish the scan server's fetched list for this prefetch
        /// manifest version to `ocr-out/fetched/` every
        /// --publish-every-secs, for the seeder (12 Step 11). Needs
        /// --scan-cache-url. Set on one node.
        #[arg(long, env = "USNM_OCR_PUBLISH_FETCHED")]
        publish_fetched: Option<String>,
        /// The scan server's directory (holding keep/ and buffer/). When
        /// set, pages whose scan file is gone are left out of the list.
        #[arg(long, env = "USNM_OCR_SCANS_ROOT")]
        scans_root: Option<std::path::PathBuf>,
        #[arg(long, env = "USNM_OCR_PUBLISH_EVERY_SECS", default_value_t = 1800, value_parser = clap::value_parser!(u64).range(60..))]
        publish_every_secs: u64,
        /// Serve this worker's status to the LAN dashboard here
        /// (`0.0.0.0:8381`): `GET /status` and `GET /journal`. Unset: none.
        #[arg(long, env = "USNM_OCR_STATUS_LISTEN")]
        status_listen: Option<SocketAddr>,
        /// The only hosts the status is served to (the dashboard's), as
        /// names or addresses, comma-separated. Names are resolved each
        /// time the server starts.
        #[arg(long, env = "USNM_OCR_STATUS_ALLOW", value_delimiter = ',')]
        status_allow: Vec<String>,
        /// The journal of finished pages (doc_id, language, engine tag,
        /// times, outcome; no text), appended to across restarts.
        #[arg(long, env = "USNM_OCR_STATUS_JOURNAL")]
        status_journal: Option<PathBuf>,
        /// Durable local page/engine execution JSON (no OCR text); unset disables capture.
        #[arg(long, env = "USNM_OCR_RUN_METADATA_DIR")]
        run_metadata_dir: Option<PathBuf>,
        #[command(flatten)]
        engine: Box<EngineArgs>,
    },
    /// Publish the fetched list once (12 Step 11): read
    /// `<scan server>/index/full.jsonl`, or with --scans-db the scan
    /// inventory's held scans, and write the pages to
    /// `ocr-out/fetched/<manifest>/<node>.<stamp>.parquet`.
    PublishFetched {
        /// The scan server, `http://<host>:8380`. Needed unless --scans-db
        /// is set; not asked when it is.
        #[arg(long, env = "USNM_OCR_SCAN_CACHE_URL")]
        scan_cache_url: Option<String>,
        /// The scan inventory's database (#2351), a `postgres://` location
        /// as `USNM_FETCH_DB` takes it, for the read-only `fetch_publisher`
        /// role. When set, the list is the inventory's held scans instead of
        /// the scan server's index.
        #[arg(long, env = "USNM_OCR_SCANS_DB")]
        scans_db: Option<String>,
        /// `https://<account>.blob.core.windows.net/ocr-out`, or a directory.
        #[arg(long, env = "USNM_OCR_OUT_URL")]
        out_url: String,
        /// This node's name, in the list's path.
        #[arg(long, env = "USNM_OCR_NODE_ID")]
        node_id: String,
        /// The prefetch manifest's index version (`pages-v20261010-2`).
        #[arg(long, env = "USNM_OCR_PUBLISH_FETCHED")]
        manifest: String,
        /// The scan server's directory (holding keep/ and buffer/). When
        /// set, pages whose scan file is gone are left out of the list.
        #[arg(long, env = "USNM_OCR_SCANS_ROOT")]
        scans_root: Option<std::path::PathBuf>,
    },
    /// Check that the scan inventory has the scans on disk (#2351): compare
    /// `<scan server>/index/full.jsonl`, less the scans no longer on disk,
    /// with the inventory's held scans. Prints one JSON object. Exits 2 when
    /// more than --max-behind scans are missing from the inventory, and 1 if
    /// the check itself failed. Only reads.
    CheckScansDb {
        /// The scan server, `http://<host>:8380`.
        #[arg(long, env = "USNM_OCR_SCAN_CACHE_URL")]
        scan_cache_url: String,
        /// The scan inventory's database, as publish-fetched takes it. Its
        /// own variable: USNM_OCR_SCANS_DB also switches the published list.
        #[arg(long, env = "USNM_OCR_CHECK_SCANS_DB")]
        scans_db: String,
        /// The scan server's directory (holding keep/ and buffer/).
        #[arg(long, env = "USNM_OCR_SCANS_ROOT")]
        scans_root: PathBuf,
        /// How many scans may be missing. A few always can be: a scan is
        /// recorded just after it is written.
        #[arg(long, env = "USNM_OCR_MAX_BEHIND", default_value_t = 100)]
        max_behind: usize,
    },
    /// Fetch the scans a prefetch manifest lists onto local disk (#368),
    /// with the worker's LoC client and pacing: each page's original JP2
    /// through its batch directory (bag manifest and issue METS, kept on
    /// disk, md5 checked), and only for a page that route can't place, the
    /// item API and the IIIF JPEG. Until done, stopped,
    /// `--max-total-bytes` is reached or 20 pages from 3 titles fail in a
    /// row. Resumable: scans already there and matching their sidecar are
    /// skipped. An issue whose item loc.gov can't serve while it serves
    /// others is skipped for a cool-off and asked again after it (#414).
    Prefetch {
        /// The manifest (`manifest.parquet` from `usnm-ingest
        /// ocr-prefetch-manifest`).
        #[arg(long, env = "USNM_PREFETCH_MANIFEST")]
        manifest: PathBuf,
        /// Where the scans go: `<out>/<keep|buffer>/<batch>/<lccn>/<date>/<ed>/<seq>.<ext>`.
        #[arg(long, env = "USNM_PREFETCH_OUT")]
        out: PathBuf,
        /// The keep set's resolution: `full`, or `scaled:<1-99>` (IIIF `pct:<n>`).
        #[arg(long, env = "USNM_PREFETCH_RESOLUTION", default_value = "full")]
        resolution: ImageSize,
        /// The buffer set's resolution.
        #[arg(long, env = "USNM_PREFETCH_BUFFER_RESOLUTION", default_value = "full")]
        buffer_resolution: ImageSize,
        /// `keep` (non-English pages and the worst English batches, kept
        /// for good), `buffer` (the rest of English, emptied by the
        /// workers) or `both` (keep first).
        #[arg(long, env = "USNM_PREFETCH_SETS", value_enum, default_value = "both")]
        sets: PrefetchSets,
        /// Wait while the buffer set's scans on disk reach this many bytes.
        #[arg(
            long,
            env = "USNM_PREFETCH_BUFFER_CAP",
            default_value_t = 1_000_000_000_000
        )]
        buffer_cap: u64,
        /// Only the first N pages (after --sample and the order).
        #[arg(long)]
        limit: Option<usize>,
        /// About N pages, stratified by language and decade.
        #[arg(long)]
        sample: Option<usize>,
        /// `priority` (German before the 1920s, the worst English batches,
        /// Czech, Serbian, Russian, the rest) or `issue` (the manifest's).
        #[arg(
            long,
            env = "USNM_PREFETCH_ORDER",
            value_enum,
            default_value = "priority"
        )]
        order: PrefetchOrder,
        /// Stop starting pages once this run's scans on disk add up to this.
        #[arg(long, env = "USNM_PREFETCH_MAX_TOTAL_BYTES")]
        max_total_bytes: Option<u64>,
        /// Pages in flight at once; they share the pacers.
        #[arg(long, env = "USNM_PREFETCH_CONCURRENCY", default_value_t = 4)]
        concurrency: usize,
        /// The lock that keeps it to one fetching process (default
        /// `<out>/.prefetch.lock`).
        #[arg(long, env = "USNM_PREFETCH_LOCK")]
        lock_file: Option<PathBuf>,
        /// A status write and progress line every N pages.
        #[arg(long, default_value_t = 100)]
        progress_every: u64,
        /// Stop after this many pages fail in a row...
        #[arg(long, env = "USNM_PREFETCH_MAX_FAILURES", default_value_t = 20)]
        max_failures_in_a_row: u32,
        /// ...from at least this many titles (1: any pages).
        #[arg(long, env = "USNM_PREFETCH_STOP_MIN_TITLES", default_value_t = 3)]
        stop_min_titles: usize,
        /// How long an issue whose item loc.gov can't serve is skipped.
        #[arg(
            long,
            env = "USNM_PREFETCH_ITEM_COOLOFF_SECS",
            default_value_t = 86_400
        )]
        item_cooloff_secs: u64,
        /// Cool-offs before such an issue is taken as permanent.
        #[arg(long, env = "USNM_PREFETCH_ITEM_MAX_COOLOFFS", default_value_t = 3)]
        item_max_cooloffs: u32,
        /// Gap between loc.gov API requests (5 s: www.loc.gov's
        /// `Crawl-Delay`). Only pages the batch route can't place use the API.
        #[arg(long, env = "USNM_OCR_API_GAP_MS", default_value_t = 5000)]
        api_gap_ms: u64,
        /// Gap between image requests to LoC's IIIF server.
        #[arg(long, env = "USNM_OCR_TILE_GAP_MS", default_value_t = 1000)]
        tile_gap_ms: u64,
        /// Gap between requests to LoC's storage service (batch manifests,
        /// issue METS, JP2s).
        #[arg(long, env = "USNM_OCR_STORAGE_GAP_MS", default_value_t = 1000)]
        storage_gap_ms: u64,
        /// Give the storage service a pacer of its own. Without it, storage
        /// and image requests share one, at the longer of the two gaps, and
        /// a hold on either holds both (LoC publishes a limit for each but
        /// doesn't say whether they're counted together).
        #[arg(long, env = "USNM_OCR_STORAGE_OWN_BUDGET")]
        storage_own_budget: bool,
        /// Where batch manifests and issue METS are kept, so each is
        /// fetched once.
        #[arg(
            long,
            env = "USNM_PREFETCH_BATCH_CACHE",
            default_value = "/tank/ocr/manifests/batches"
        )]
        batch_cache: PathBuf,
        /// The host's global LoC budget (#962): a state file every LoC client
        /// on the host shares, 20 requests a minute in all, 12 for 24 hours
        /// after LoC pushes back. Without it, only this process's own gaps apply.
        #[arg(long, env = "USNM_LOC_GLOBAL_PACER")]
        loc_global_pacer: Option<PathBuf>,
        /// Copies of LoC's JP2s to ask before LoC, comma-separated: the
        /// state partners `nbu`, `pst`, `oru` and `scu` (each for its own
        /// batches) and `wayback`. Only bytes matching the bag's md5 are
        /// taken. None by default.
        #[arg(long, env = "USNM_PREFETCH_MIRRORS", value_delimiter = ',')]
        mirrors: Vec<String>,
        /// Between requests to one state partner.
        #[arg(long, env = "USNM_PREFETCH_PARTNER_GAP_MS", default_value_t = 5000)]
        partner_gap_ms: u64,
        /// Between requests to the Wayback Machine.
        #[arg(long, env = "USNM_PREFETCH_WAYBACK_GAP_MS", default_value_t = 5000)]
        wayback_gap_ms: u64,
        /// LoC's own S3 bucket of NDNP batches
        /// (`https://ndnp-batches.s3.amazonaws.com/`), asked before
        /// tile.loc.gov for the bag manifest, the issue METS and the JP2 of
        /// each batch it holds (1,074 of 3,010 batches, 38.1% of pages, on 24
        /// October 2026), each checked as LoC's are. A manifest from it is
        /// kept under the LoC URL the batch's name gives, marked as a guess
        /// until LoC confirms it. One request at a time unless
        /// `--loc-bucket-concurrency` says more, outside the host's LoC budget; anything it can't serve goes to LoC. Only an
        /// amazonaws.com host. Empty: off (the default).
        #[arg(long, env = "USNM_PREFETCH_LOC_BUCKET")]
        loc_bucket: Option<String>,
        /// From the end of one request to LoC's bucket to the start of the
        /// next; at least 500.
        #[arg(long, env = "USNM_PREFETCH_LOC_BUCKET_GAP_MS", default_value_t = 2000)]
        loc_bucket_gap_ms: u64,
        /// Requests to LoC's bucket at once, 1 to 16. Above 1, the gap runs
        /// from one request's start to the next's.
        #[arg(
            long,
            env = "USNM_PREFETCH_LOC_BUCKET_CONCURRENCY",
            default_value_t = 1
        )]
        loc_bucket_concurrency: usize,
        /// Requests to LoC's own servers in flight at once, whatever
        /// `--concurrency` is (1 to 16; LoC's bucket isn't counted).
        #[arg(long, env = "USNM_PREFETCH_LOC_IN_FLIGHT", default_value_t = 4,
              value_parser = clap::value_parser!(u16).range(1..=16))]
        loc_in_flight: u16,
        /// Only pages of these awardees' batches, comma-separated (the
        /// batch name's first part, e.g. `nbu`); all by default.
        #[arg(long, env = "USNM_PREFETCH_AWARDEES", value_delimiter = ',')]
        awardees: Vec<String>,
        /// Manifest directory-name prefixes, comma-separated (e.g.
        /// `queue-quality-`): a manifest in a directory whose name starts
        /// with one takes pages' JP2s only from LoC's bucket or the
        /// mirrors. A page neither has is deferred (`deferred_needs_loc` in
        /// the status), not fetched from LoC, not a failure, and left for a
        /// later run. Batch manifests and METS still come from LoC when
        /// the bucket can't serve them. None by default.
        #[arg(long, env = "USNM_PREFETCH_NO_LOC_PREFIXES", value_delimiter = ',')]
        no_loc_prefixes: Vec<String>,
        /// Hand JP2s that only LoC has to the fetch queue (#1413): the
        /// absolute directory the queue's fetcher puts them in, one of its
        /// `--dest-roots` or under one, which this run can also read and
        /// delete from. With it, a page the batch places whose JP2 neither
        /// LoC's bucket nor a mirror has is not asked of LoC's storage
        /// service: a job line is appended to `--queue-jobs-file` and the
        /// page is left for a later run (`queued_for_fetch` in the
        /// status), which takes the staged JP2 when it matches the bag's
        /// md5. Off by default.
        #[arg(
            long,
            env = "USNM_PREFETCH_QUEUE_STAGE_DIR",
            requires = "queue_jobs_file"
        )]
        queue_stage_dir: Option<PathBuf>,
        /// The file the fetch queue's job lines are appended to, for
        /// `fetch add --urls-file`. Adding the same line twice changes
        /// nothing in the queue.
        #[arg(
            long,
            env = "USNM_PREFETCH_QUEUE_JOBS_FILE",
            requires = "queue_stage_dir"
        )]
        queue_jobs_file: Option<PathBuf>,
        /// The scan inventory's database (#2351), a `postgres://` location as
        /// `USNM_FETCH_DB` takes it, for the `fetch_service` role. When set, a
        /// page is asked for only if the inventory says so, and each scan is
        /// recorded in it; a database that can't be reached stops the run.
        /// Full-size scans only. Unset: off (the default).
        #[arg(long, env = "USNM_PREFETCH_INVENTORY_DB")]
        inventory_db: Option<String>,
        /// The inventory's name for the store whose root is `--out`.
        #[arg(
            long,
            env = "USNM_PREFETCH_INVENTORY_STORE",
            default_value = "ocr-scans"
        )]
        inventory_store: String,
    },
    /// Chronicling America's bulk OCR archives (ALTO with word confidence),
    /// one at a time, inside the host's global LoC budget (#962).
    BulkOcr {
        /// Where the archives go.
        #[arg(long, env = "USNM_BULK_OUT")]
        out: PathBuf,
        /// The host's global LoC budget (required: bulk never runs outside it).
        #[arg(long, env = "USNM_LOC_GLOBAL_PACER")]
        loc_global_pacer: PathBuf,
        /// LoC's datasets table.
        #[arg(long, default_value = usnm_ocr_worker::bulk::LIST_URL)]
        list_url: String,
        /// Seconds between archive requests (LoC: 10 bulk requests in 10 minutes).
        #[arg(long, env = "USNM_BULK_GAP_SECS", default_value_t = 60)]
        gap_secs: u64,
        /// Stop starting archives after this many hours (LoC may stop programs
        /// that run past 24).
        #[arg(long, env = "USNM_BULK_MAX_HOURS", default_value_t = 20.0)]
        max_hours: f64,
        /// Keep at least this many GB free on the output's filesystem.
        #[arg(long, env = "USNM_BULK_MIN_FREE_GB", default_value_t = 200)]
        min_free_gb: u64,
        /// At most this many archives this run.
        #[arg(long)]
        limit: Option<usize>,
        /// A directory of host policies (one `<name>.toml` each), instead of the built-in ones.
        #[arg(long, env = "USNM_FETCH_POLICIES")]
        policies: Option<PathBuf>,
        /// A mirror to prefer: an archive's URL is this plus its name.
        #[arg(long, env = "USNM_BULK_MIRROR_URL", requires_all = ["mirror_manifest", "state"])]
        mirror_url: Option<String>,
        /// The mirror's manifest, naming each archive and its sha256.
        #[arg(long, env = "USNM_BULK_MIRROR_MANIFEST", requires = "mirror_url")]
        mirror_manifest: Option<PathBuf>,
        /// Take archives only from the mirror, and ask LoC nothing.
        #[arg(long, env = "USNM_BULK_MIRROR_ONLY", requires = "mirror_url")]
        mirror_only: bool,
        /// Keeps resumable `.part` files and the held-back and failure lists.
        #[arg(long, env = "USNM_BULK_STATE")]
        state: Option<PathBuf>,
        /// Transfers at once, within each host's own limit.
        #[arg(long, env = "USNM_BULK_WORKERS", default_value_t = 1)]
        workers: usize,
        /// Lowers the mirror's byte cap.
        #[arg(long, env = "USNM_BULK_RATE_BYTES_PER_SEC")]
        rate_bytes_per_sec: Option<u64>,
    },
    /// Georgia Historic Newspapers (#1193), as a dry run: which public-domain issues of titles
    /// we lack to take, written to `titles.tsv`, `issues.tsv` and `summary.json`. Enqueues
    /// nothing.
    GhnCatalog {
        /// GHN's IIIF documents: `newspapers.json` and `lccn/<lccn>.json`.
        #[arg(long, env = "USNM_GHN_CACHE")]
        cache: PathBuf,
        /// Our published `batches.json`, for the titles we have.
        #[arg(long)]
        ours: PathBuf,
        /// Where the lists go.
        #[arg(long)]
        out: PathBuf,
        /// The last publication date taken (at most 1930-12-31).
        #[arg(long)]
        through: Option<chrono::NaiveDate>,
        /// DLG's rights statements: TSV of LCCN, date and statement URI. Only NoC-US issues
        /// are selected; without it every issue is listed as `unchecked`.
        #[arg(long)]
        rights: Option<PathBuf>,
        /// Ask GHN for the documents not in the cache, through the `ghn` policy.
        #[arg(long, requires = "pacer")]
        fetch_metadata: bool,
        /// GHN's budget, shared by every process that asks GHN anything; one run holds it at
        /// a time.
        #[arg(long, env = "USNM_GHN_PACER")]
        pacer: Option<PathBuf>,
        /// A directory of host policies (one `<name>.toml` each), instead of the built-in ones.
        #[arg(long, env = "USNM_FETCH_POLICIES")]
        policies: Option<PathBuf>,
        /// At most this many title documents asked for this run.
        #[arg(long)]
        max_titles: Option<usize>,
    },
    /// Georgia Historic Newspapers' page images for `ghn-catalog`'s issues (#1193): each
    /// issue's IIIF manifest and full-size JPEGs, through the `ghn` policy, each page with a
    /// sidecar of its `ghn:` id, provenance and SHA-256. Enqueues no OCR.
    GhnFetch {
        /// `ghn-catalog`'s `issues.tsv`.
        #[arg(long)]
        issues: PathBuf,
        /// Where manifests and pages go.
        #[arg(long, env = "USNM_GHN_OUT")]
        out: PathBuf,
        /// GHN's budget, shared by every process that asks GHN anything; one run holds it at
        /// a time.
        #[arg(long, env = "USNM_GHN_PACER")]
        pacer: PathBuf,
        /// A directory of host policies (one `<name>.toml` each), instead of the built-in ones.
        #[arg(long, env = "USNM_FETCH_POLICIES")]
        policies: Option<PathBuf>,
        /// At most this many issues started this run.
        #[arg(long)]
        limit: Option<usize>,
        /// Stop starting files after this many hours; more than 23 is taken as 23.
        #[arg(long, env = "USNM_GHN_MAX_HOURS", default_value_t = 20.0)]
        max_hours: f64,
        /// Keep at least this many GB free on the output's filesystem.
        #[arg(long, env = "USNM_GHN_MIN_FREE_GB", default_value_t = 50)]
        min_free_gb: u64,
        /// Take issues whose rights statement wasn't checked (a sample, before DLG's rights
        /// filter is in place).
        #[arg(long)]
        unchecked_rights: bool,
    },
    /// The fetch queue in PostgreSQL (#1413): add jobs, work through them for one pass, and
    /// report how the queue stands. No other command uses it yet.
    Fetch {
        #[command(subcommand)]
        command: FetchCommand,
    },
    /// LoC's own text of pages a bulk OCR archive lacks, a page at a time from loc.gov's item
    /// API, inside the host's global LoC budget (#1419).
    LocText {
        #[command(subcommand)]
        command: LocTextCommand,
    },
    /// LoC's word confidence per page from the bulk OCR archives (#962): one Parquet file
    /// per archive, skipping archives already read. Reads only.
    LocAltoStats {
        /// The archives (`bulk-ocr`'s output).
        #[arg(long, env = "USNM_LOC_ALTO_ARCHIVES")]
        archives: PathBuf,
        /// Where the Parquet files go.
        #[arg(long, env = "USNM_LOC_ALTO_OUT")]
        out: PathBuf,
        /// The `wc_below` share counts words under this confidence.
        #[arg(long, env = "USNM_LOC_ALTO_THRESHOLD", default_value_t = 0.5)]
        threshold: f64,
        /// At most this many archives this run.
        #[arg(long)]
        limit: Option<usize>,
    },
    /// Every word of LoC's OCR from the bulk OCR archives (#1424): one Parquet file per
    /// archive, skipping archives already read. Reads only the archives.
    LocAltoWords {
        /// The archives (`bulk-ocr`'s output).
        #[arg(long, env = "USNM_LOC_WORDS_ARCHIVES")]
        archives: PathBuf,
        /// Where the Parquet files go. Not `loc-alto-stats`' directory, whose files its loader
        /// reads.
        #[arg(long, env = "USNM_LOC_WORDS_OUT")]
        out: PathBuf,
        /// Archives read at once, one thread each.
        #[arg(long, env = "USNM_LOC_WORDS_WORKERS", default_value_t = 1)]
        workers: usize,
        /// At most this many archives this run.
        #[arg(long)]
        limit: Option<usize>,
        /// Starts no archive while the output's filesystem has less than this free, in GiB.
        #[arg(long, env = "USNM_LOC_WORDS_MIN_FREE_GIB", default_value_t = 0)]
        min_free_gib: u64,
    },
    /// LoC's ALTO of every page from the bulk OCR archives (#1907), repacked so one page is
    /// read with one seek: a pack per archive, then with `--label` an index over all of them
    /// and a manifest of counts. Skips archives already packed and replaces nothing. Reads
    /// only the archives.
    LocAltoPack {
        /// The archives (`bulk-ocr`'s output).
        #[arg(long, env = "USNM_LOC_PACK_ARCHIVES")]
        archives: PathBuf,
        /// Where `packs/` and `index/` go.
        #[arg(long, env = "USNM_LOC_PACK_OUT")]
        out: PathBuf,
        /// Write `index/<label>.idx` and `index/<label>.json` once every archive has a pack.
        #[arg(long)]
        label: Option<String>,
        /// Archives read at once, one thread each.
        #[arg(long, env = "USNM_LOC_PACK_WORKERS", default_value_t = 1)]
        workers: usize,
        /// At most this many archives this run.
        #[arg(long)]
        limit: Option<usize>,
        /// Starts no archive while the output's filesystem has less than this free, in GiB.
        #[arg(long, env = "USNM_LOC_PACK_MIN_FREE_GIB", default_value_t = 0)]
        min_free_gib: u64,
        /// The zstd level, 1 to 19.
        #[arg(long, env = "USNM_LOC_PACK_LEVEL", default_value_t = usnm_ocr_worker::loc_alto_pack::DEFAULT_LEVEL)]
        level: i32,
        /// A file of doc ids, one a line: those the index lacks are counted as absent and
        /// listed in `index/<label>.absent.txt`.
        #[arg(long)]
        expect: Option<PathBuf>,
        /// Write the label's index although some archives have no pack (a trial on a few).
        #[arg(long)]
        allow_partial: bool,
    },
    /// Records in the page-text database where each page is in the packs `loc-alto-pack` wrote
    /// (#1907). Adds the packs the database lacks, each whole or not at all, and changes nothing
    /// that is there.
    LocAltoLoad {
        /// `loc-alto-pack`'s `--out`: the packs are in `<out>/packs`. Read only.
        #[arg(long, env = "USNM_LOC_PACK_OUT")]
        out: PathBuf,
        /// The database: `postgres://` for the role `page_text_loader`, with a client
        /// certificate and no password.
        #[arg(long, env = "USNM_PAGE_TEXT_DB")]
        db: String,
        /// Adds at most this many packs this run.
        #[arg(long)]
        limit: Option<usize>,
    },
    /// One page's ALTO from the packs `loc-alto-pack` wrote, to stdout: a check that the
    /// index and a pack read back. Exits non-zero if the index doesn't hold the page.
    LocAltoGet {
        /// The index, `<out>/index/<label>.idx`; its packs are in `<out>/packs`.
        #[arg(long)]
        index: PathBuf,
        /// The page, as `<lccn>_<yyyy>-<mm>-<dd>_ed-<n>_seq-<m>`.
        #[arg(long)]
        doc_id: String,
    },
    /// Which software made LoC's OCR (the engine, its version, the wrapper and the vendor),
    /// from the first page's ALTO header in each bulk OCR archive: one Parquet file, one row
    /// an archive, for `load.py locsw`. Reads only.
    LocSoftware {
        /// The archives (`bulk-ocr`'s output).
        #[arg(long, env = "USNM_LOC_SOFTWARE_ARCHIVES")]
        archives: PathBuf,
        /// The Parquet file to write (replaced whole). Not in `loc-alto-stats`' directory
        /// itself, whose loader reads every `<batch>_verNN.parquet` there.
        #[arg(long, env = "USNM_LOC_SOFTWARE_OUT")]
        out: PathBuf,
        /// Archives read at once, one thread each.
        #[arg(long, env = "USNM_LOC_SOFTWARE_WORKERS", default_value_t = 2)]
        workers: usize,
        /// At most this many archives (the first, by name).
        #[arg(long)]
        limit: Option<usize>,
    },
    /// The host's global LoC budget: print it, or reset it to the normal rate
    /// after LoC pushed back (an operator's decision).
    LocPacer {
        #[arg(long, env = "USNM_LOC_GLOBAL_PACER")]
        file: PathBuf,
        #[arg(long)]
        reset: bool,
    },
    /// Serve the prefetched scans to the OCR nodes over HTTP (#368): GET
    /// scans and sidecars and PUT manifests (never DELETE), from the
    /// --allow hosts only. Runs in the scan-fetch container on the storage host.
    ServeScans {
        /// `/tank/ocr/scans`, holding `keep/` and `buffer/`.
        #[arg(long, env = "USNM_SCANSERVE_SCANS", default_value = "/tank/ocr/scans")]
        scans: PathBuf,
        /// `/tank/ocr/manifests`.
        #[arg(
            long,
            env = "USNM_SCANSERVE_MANIFESTS",
            default_value = "/tank/ocr/manifests"
        )]
        manifests: PathBuf,
        /// Address and port to listen on.
        #[arg(long, env = "USNM_SCANSERVE_LISTEN", default_value = "0.0.0.0:8380")]
        listen: std::net::SocketAddr,
        /// The only clients served (the OCR nodes), by host name,
        /// comma-separated. Resolved at startup, which fails if one doesn't
        /// resolve, and again every --allow-refresh-secs.
        #[arg(
            long,
            env = "USNM_SCANSERVE_ALLOW",
            value_delimiter = ',',
            required = true
        )]
        allow: Vec<String>,
        /// How often the --allow names are resolved again.
        #[arg(long, env = "USNM_SCANSERVE_ALLOW_REFRESH_SECS", default_value_t = 300)]
        allow_refresh_secs: u64,
    },
    /// Upload the keep-set scans to the scan archive (#442, ADR-0018): Cold
    /// tier, create-only, checked against each scan's sidecar. Prints a JSON
    /// report; exits non-zero if anything was wrong or failed (run it again).
    ArchiveScans {
        /// `/tank/ocr/scans`, holding `keep/`.
        #[arg(long, env = "USNM_ARCHIVE_SCANS", default_value = "/tank/ocr/scans")]
        scans: PathBuf,
        /// The archive container: `https://<account>.blob.core.windows.net/scans`.
        #[arg(long, env = "USNM_ARCHIVE_URL")]
        archive_url: String,
        /// The set to archive. Only `keep` is meant for the archive.
        #[arg(long, default_value = "keep")]
        set: String,
        /// Say what would be uploaded; write nothing.
        #[arg(long, conflicts_with = "verify")]
        dry_run: bool,
        /// Compare each blob's size, md5 and tier with the local file, by
        /// properties only (no download, so no Cold retrieval charge).
        #[arg(long)]
        verify: bool,
        /// Stop after this many scans (0: all).
        #[arg(long, default_value_t = 0)]
        limit: usize,
        /// Scans in flight.
        #[arg(long, default_value_t = 4)]
        concurrency: usize,
        /// File of the scans already archived. A scan recorded there with
        /// the same size and mtime is not read or looked up again; an
        /// upload run appends to it. Ignored by --verify.
        #[arg(long, env = "USNM_ARCHIVE_STATE")]
        state: Option<PathBuf>,
    },
    /// Project a manifest's size and fetch time from a sample's index
    /// (`index-<tag>.jsonl` from `prefetch --sample`). Prints JSON.
    PrefetchEstimate {
        /// The whole manifest to project for.
        #[arg(long)]
        manifest: PathBuf,
        /// The sample run's index file.
        #[arg(long)]
        index: PathBuf,
        #[arg(long, default_value_t = 5000)]
        api_gap_ms: u64,
        #[arg(long, default_value_t = 1000)]
        tile_gap_ms: u64,
    },
    /// Queue one page (for testing).
    Enqueue {
        #[arg(long)]
        queue_url: String,
        /// `lccn/YYYY-MM-DD/ed-N/seq-N`.
        #[arg(long)]
        page: String,
        /// The LoC batch the page is in.
        #[arg(long)]
        batch: String,
        /// `user` queues to ocr-priority, `bulk` to ocr-bulk.
        #[arg(long, value_enum)]
        priority: Priority,
        /// ISO 639-3.
        #[arg(long)]
        language: String,
        /// The page's damage score, if known.
        #[arg(long)]
        score: Option<f64>,
    },
    /// OCR one image file (for benchmarking an engine on a node).
    OcrFile {
        #[arg(long)]
        image: PathBuf,
        /// ISO 639-3.
        #[arg(long)]
        language: String,
        /// Directory for `<image stem>.txt` (normalized) and `<image stem>.xml` (ALTO).
        #[arg(long)]
        out: PathBuf,
        #[command(flatten)]
        engine: EngineArgs,
    },
    /// Stored pages' text with the column repair (#925), offline: lines the engine read across
    /// a narrow gutter are cut at it and the page is read column by column. For each stored ALTO
    /// file, writes `<stem>.txt` (normalized as the worker stores text) to `--out` and prints a
    /// JSON line of what the repair changed. Reads only the files given; the ALTO isn't
    /// rewritten and nothing is published.
    ColumnText {
        /// A stored ALTO file, or a directory of them (`*.xml`, any case).
        #[arg(long)]
        alto: PathBuf,
        /// The pages' language, ISO 639-3: their script's direction and hyphenation.
        #[arg(long)]
        language: String,
        /// The OCR engine tag the pages were read with, for the hyphenation rules.
        #[arg(long)]
        ocr_engine: String,
        /// The scans' dpi, for engine ALTO in `inch1200` or `mm10`. Stored ALTO is in pixels and
        /// needs none.
        #[arg(long)]
        dpi: Option<f64>,
        /// Directory for the texts.
        #[arg(long)]
        out: PathBuf,
    },
    /// Read a rendered line of English with the engine and fail unless it
    /// comes back: a node's check before the unit is enabled.
    CheckEngine {
        #[command(flatten)]
        engine: EngineArgs,
    },
    /// Engines behind the engine contract.
    Engines {
        #[command(subcommand)]
        command: EnginesCommand,
    },
}

/// Where `publish-fetched` reads the pages: the scan inventory when
/// `--scans-db` is set, else the scan server's index. Empty values count
/// as unset, as the environment file may leave them.
fn fetched_source(
    scan_cache_url: Option<String>,
    scans_db: Option<String>,
) -> anyhow::Result<publish::Source> {
    if let Some(db) = scans_db.filter(|d| !d.is_empty()) {
        return Ok(publish::Source::ScansDb(db));
    }
    scan_cache_url
        .filter(|u| !u.is_empty())
        .map(publish::Source::Index)
        .context("publish-fetched needs --scan-cache-url or --scans-db")
}

#[derive(Subcommand)]
enum RoutesCommand {
    /// Refuse production candidates whose code or models fail the licence
    /// gate, and profiles whose model files changed under the same profile
    /// id (`profiles.lock`, 13 §13.7.2).
    Check {
        #[arg(long, env = "USNM_OCR_ENGINES")]
        engines: Option<PathBuf>,
        #[arg(long, default_value = "ocr/routing/routes.toml")]
        routes: PathBuf,
        /// The profile lock; each engine's `models.lock` is read from its
        /// directory.
        #[arg(long, default_value = "ocr/engines/profiles.lock")]
        lock: PathBuf,
        /// Add entries for new profiles to the lock. A changed digest still
        /// fails.
        #[arg(long)]
        update_lock: bool,
    },
}

#[derive(Subcommand)]
enum EnginesCommand {
    /// Drive one instance of an engine through the contract's conformance
    /// cases (13 §13.4.8): a rendered line with its boxes, a blank page, a
    /// corrupt image, an unknown profile, a 1 s deadline, Tesseract's
    /// --dpi, stdout noise, the size caps and stdin EOF. One JSON line per
    /// case; exits non-zero if any fails. The engine is given as for `run`
    /// (`--engine contract` with `--engine-image` or `--engine-command`)
    /// until the engine lock names engines by id (#371).
    Conformance {
        /// The directory with the suite's fixtures.
        #[arg(long, default_value = "ocr/contract/fixtures")]
        fixtures: PathBuf,
        #[command(flatten)]
        engine: EngineArgs,
    },
}

/// Which queue, in which database.
#[derive(Debug, clap::Args)]
struct FetchQueue {
    /// The database: `postgres://host:port/dbname?user=...&sslcert=...&sslkey=...&sslrootcert=...`.
    #[arg(long, env = "USNM_FETCH_DB")]
    db: String,
    /// The queue's name.
    #[arg(long, env = "USNM_FETCH_QUEUE")]
    queue: String,
}

#[derive(Debug, Subcommand)]
enum FetchCommand {
    /// Add the jobs a file lists; ones the queue already has are left as they are. Prints the
    /// counts as JSON. Needs the `fetch_producer` role. Asks no outside host anything.
    Add {
        #[command(flatten)]
        at: FetchQueue,
        /// One job a line: a URL, or a JSON object with `sources` (URLs for the same bytes,
        /// in preference order) and any of `name`, `size`, `sha256`, `dest` and `priority`.
        /// Blank lines and lines starting with `#` are skipped.
        #[arg(long)]
        urls_file: PathBuf,
        /// Where a job with no `dest` goes, under its name. Absolute.
        #[arg(long)]
        dest_dir: Option<PathBuf>,
        /// The most a job with no `size` may be, in bytes.
        #[arg(long)]
        max_bytes: Option<u64>,
        /// Higher goes first.
        #[arg(long, default_value_t = 0, allow_negative_numbers = true)]
        priority: i32,
        /// Who wants these.
        #[arg(long)]
        requested_by: String,
        /// What these belong to, for progress by batch.
        #[arg(long)]
        batch: Option<String>,
        /// Failed tries before a job is left for an operator.
        #[arg(long, default_value_t = 5, value_parser = clap::value_parser!(u32).range(1..))]
        max_attempts: u32,
        /// Read the file and print what would be added, without touching the database.
        #[arg(long)]
        dry_run: bool,
    },
    /// Work through the queue for one pass, inside each host's policy and its budget in the
    /// database. Prints the pass's status as JSON. Needs the `fetch_service` role.
    Run {
        #[command(flatten)]
        at: FetchQueue,
        /// A name for the address requests leave from; budgets are kept per egress.
        #[arg(long, env = "USNM_FETCH_EGRESS")]
        egress: String,
        /// This fetcher's name, for its claims. No two running fetchers may share one.
        #[arg(long, env = "USNM_FETCH_OWNER")]
        owner: String,
        /// A directory of host policies (one `<name>.toml` each), instead of the built-in ones.
        #[arg(long, env = "USNM_FETCH_POLICIES")]
        policies: Option<PathBuf>,
        /// Where partial downloads go: an absolute path on the destinations' filesystem.
        /// Each queue gets a directory of its own under it, and no job may write in it.
        #[arg(long, env = "USNM_FETCH_PART_DIR")]
        part_dir: PathBuf,
        /// The filesystem `--min-free-gb` is measured on.
        #[arg(long, env = "USNM_FETCH_OUT")]
        out: PathBuf,
        /// A directory this fetcher may write under, as an absolute path; give it once for
        /// each. A job whose
        /// destination is under none is left exhausted, unfetched: whoever adds jobs names
        /// their destinations, and this is what keeps them inside the fetcher's own directories.
        #[arg(
            long = "dest-root",
            env = "USNM_FETCH_DEST_ROOTS",
            value_delimiter = ',',
            required = true
        )]
        dest_roots: Vec<PathBuf>,
        #[arg(long, env = "USNM_FETCH_WORKERS", default_value_t = 2)]
        workers: usize,
        /// Stop starting jobs after this many hours.
        #[arg(long, env = "USNM_FETCH_MAX_HOURS", default_value_t = 20.0)]
        max_hours: f64,
        /// Keep at least this many GB free.
        #[arg(long, env = "USNM_FETCH_MIN_FREE_GB", default_value_t = 50)]
        min_free_gb: u64,
        /// At most this many files fetched this pass.
        #[arg(long)]
        limit: Option<usize>,
        /// Stop, and refuse to start, at this many uncleared verification failures.
        #[arg(long, env = "USNM_FETCH_MAX_CHECKSUM_FAILURES")]
        max_checksum_failures: Option<u64>,
        /// A claim not renewed for this long may be taken by another fetcher.
        #[arg(long, env = "USNM_FETCH_LEASE_MINS", default_value_t = 15)]
        lease_mins: u64,
        /// How long a failed job waits before its next try.
        #[arg(long, env = "USNM_FETCH_RETRY_MINS", default_value_t = 60)]
        retry_mins: u64,
    },
    /// How the queue stands, as JSON: jobs by state and batch, and the latest pass. Reads only.
    Status {
        #[command(flatten)]
        at: FetchQueue,
    },
    /// What needs an operator, as a JSON array: a slowed budget, jobs that used up their
    /// tries, uncleared verification failures, a stalled queue. Exits 2 when there is any.
    /// Reads only.
    Alerts {
        #[command(flatten)]
        at: FetchQueue,
        /// Only this egress's budgets, instead of every egress's.
        #[arg(long, env = "USNM_FETCH_EGRESS")]
        egress: Option<String>,
        /// Work waiting this long with no status from a fetcher is a stalled queue.
        #[arg(long, env = "USNM_FETCH_STALLED_MINS", default_value_t = 360)]
        stalled_mins: u64,
    },
}

#[derive(Subcommand)]
enum LocTextCommand {
    /// Queue the batch's pages its curated counts have no page of on their title-day, planned
    /// from the batch's bag manifest. Merges with the queue there; prints the plan as JSON.
    /// Asks LoC nothing unless `--fetch-manifest` is given and the manifest is missing.
    Enqueue {
        /// The run's directory: one batch's queue, records and status.
        #[arg(long)]
        out: PathBuf,
        /// `<batch>_ver<NN>`.
        #[arg(long)]
        batch: String,
        /// Only this title's pages.
        #[arg(long)]
        lccn: Option<String>,
        /// The batch's `manifest-md5.txt`.
        #[arg(long)]
        bag_manifest: PathBuf,
        /// The batch's curated `counts.json`.
        #[arg(long)]
        counts: PathBuf,
        /// `bulk-ocr`'s copy of LoC's datasets table, for the pages LoC lists in the batch.
        #[arg(long)]
        datasets: Option<PathBuf>,
        /// Print the plan; write nothing and ask LoC nothing.
        #[arg(long)]
        dry_run: bool,
        /// Fetch the bag manifest into `--bag-manifest` when it's missing: one request,
        /// inside the global LoC budget (only then needs `--loc-global-pacer`). Never on a dry
        /// run.
        #[arg(long)]
        fetch_manifest: bool,
        /// Where the batch directories are.
        #[arg(long, default_value = usnm_ocr_worker::loc_text::BATCHES_ROOT)]
        batches_root: String,
        #[command(flatten)]
        loc: LocTextAccess,
    },
    /// Fetch the queued pages that have no record yet, an issue at a time. Prints the
    /// outcome as JSON (also `<out>/status.json`).
    Run {
        /// `enqueue`'s directory.
        #[arg(long)]
        out: PathBuf,
        /// loc.gov's API.
        #[arg(long, default_value = usnm_ocr_worker::loc_text::API_ROOT)]
        api_root: String,
        /// Stop starting pages after this many hours: more than 0, and at most 23 (LoC may stop
        /// programs that run past 24).
        #[arg(long, default_value_t = 20.0)]
        max_hours: f64,
        /// At most this many pages this run.
        #[arg(long)]
        limit: Option<usize>,
        #[command(flatten)]
        loc: LocTextAccess,
    },
}

#[derive(clap::Args)]
struct LocTextAccess {
    /// The host's global LoC budget (required to ask LoC anything).
    #[arg(long, env = "USNM_LOC_GLOBAL_PACER")]
    loc_global_pacer: Option<PathBuf>,
    /// Seconds between this process's requests; the LoC policy's gap (60 s) by default, and
    /// at least 5 (www.loc.gov's `Crawl-Delay`).
    #[arg(long)]
    gap_secs: Option<u64>,
    /// A directory of host policies (one `<name>.toml` each), instead of the built-in ones.
    #[arg(long, env = "USNM_FETCH_POLICIES")]
    policies: Option<PathBuf>,
}

impl LocTextAccess {
    fn access(self) -> anyhow::Result<usnm_ocr_worker::loc_text::LocAccess> {
        Ok(usnm_ocr_worker::loc_text::LocAccess {
            global_pacer: self
                .loc_global_pacer
                .context("--loc-global-pacer: LoC is asked only inside the global budget")?,
            policies: match self.policies {
                Some(dir) => usnm_ocr_worker::fetcher::Policies::load_dir(&dir)?,
                None => usnm_ocr_worker::fetcher::Policies::builtin(),
            },
            gap: self.gap_secs.map(Duration::from_secs),
        })
    }
}

/// The line `check-engine` renders and must read back.
const CHECK_TEXT: &str = "HELLO WORLD";

#[derive(Clone, Copy, ValueEnum)]
enum PrefetchSets {
    Keep,
    Buffer,
    Both,
}

#[derive(Clone, Copy, ValueEnum)]
enum PrefetchOrder {
    Priority,
    Issue,
}

#[derive(Clone, Copy, ValueEnum)]
enum Priority {
    User,
    Bulk,
}

/// LoC's bucket from `--loc-bucket`, `--loc-bucket-gap-ms` and
/// `--loc-bucket-concurrency`: `None` when the flag is absent or empty.
fn loc_bucket_config(
    root: Option<&str>,
    gap_ms: u64,
    lanes: usize,
) -> anyhow::Result<Option<usnm_ocr_worker::loc::bucket::BucketConfig>> {
    usnm_ocr_worker::loc::bucket::BucketConfig::with_lanes(
        root.unwrap_or_default(),
        Duration::from_millis(gap_ms),
        lanes,
    )
}

/// Turns true on SIGTERM or Ctrl-C.
fn stop_signal() -> watch::Receiver<bool> {
    let (tx, rx) = watch::channel(false);
    tokio::spawn(async move {
        #[cfg(unix)]
        {
            let mut term =
                tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
                    .expect("SIGTERM handler");
            tokio::select! {
                _ = term.recv() => {}
                _ = tokio::signal::ctrl_c() => {}
            }
        }
        #[cfg(not(unix))]
        let _ = tokio::signal::ctrl_c().await;
        tracing::info!("stop requested");
        tx.send_replace(true);
    });
    rx
}

/// `loc-alto-get`: one page's ALTO from the packs, to stdout and nothing else there.
fn loc_alto_get(index: &std::path::Path, doc_id: &str) -> anyhow::Result<()> {
    use std::io::Write;
    let packs = usnm_store::pack::packs_dir_of(index).ok_or_else(|| {
        anyhow::anyhow!(
            "--index: `{}` isn't `<out>/index/<label>.idx`",
            index.display()
        )
    })?;
    let found = usnm_store::pack::PackIndex::open(index, &packs)?.get(
        doc_id,
        usnm_ocr_worker::loc_alto_pack::MAX_PAGE_BYTES as usize,
    )?;
    let Some((_, xml)) = found else {
        anyhow::bail!("the index doesn't hold `{doc_id}`");
    };
    let mut out = std::io::stdout().lock();
    out.write_all(&xml)?;
    out.flush()?;
    Ok(())
}

#[tokio::main]
async fn main() -> std::process::ExitCode {
    let cli = Cli::parse();
    // `loc-alto-get` writes a page to stdout, which is also where the log goes, at start and
    // at shutdown. It runs with no log subscriber and no telemetry, and reports to stderr.
    if let Command::LocAltoGet { index, doc_id } = &cli.command {
        return match loc_alto_get(index, doc_id) {
            Ok(()) => std::process::ExitCode::SUCCESS,
            Err(e) => {
                eprintln!("usnm-ocr-worker loc-alto-get: {e:#}");
                std::process::ExitCode::FAILURE
            }
        };
    }
    // `run` reports as its node; with no connection string, logs only.
    let node = match &cli.command {
        Command::Run { node_id, .. } if check_node_id(node_id).is_ok() => Some(node_id.as_str()),
        _ => None,
    };
    // These commands' stdout is one JSON value, their result: the log goes to stderr.
    let log_to_stderr = matches!(
        &cli.command,
        Command::Fetch { .. } | Command::CheckScansDb { .. } | Command::LocAltoLoad { .. }
    );
    let telemetry = telemetry::init(node, log_to_stderr);
    let not_started = not_started_code(&cli.command);
    let result = command(cli).await;
    let code = match &result {
        Ok(()) => std::process::ExitCode::SUCCESS,
        // A LoC job that didn't start while the global pacer is slowed: one line, no failure.
        Err(e) if e.downcast_ref::<NotStarted>().is_some() => {
            tracing::info!("{e}");
            std::process::ExitCode::from(not_started)
        }
        // `fetch alerts` found some: its output says which.
        Err(e) if e.downcast_ref::<fetcher::command::Raised>().is_some() => {
            tracing::info!("{e}");
            std::process::ExitCode::from(2)
        }
        Err(e) if e.downcast_ref::<InventoryBehind>().is_some() => {
            tracing::error!("{e}");
            std::process::ExitCode::from(2)
        }
        Err(e) => {
            tracing::info_span!("ocr_worker_exit")
                .in_scope(|| tracing::error!(error = format!("{e:#}"), "usnm-ocr-worker failed"));
            std::process::ExitCode::FAILURE
        }
    };
    // Flush what's buffered before exit, on every path.
    telemetry.shutdown().await;
    code
}

/// `check-scans-db` found more scans missing from the inventory than allowed.
#[derive(Debug, thiserror::Error)]
#[error("the scan inventory lacks {0} scans that are on disk (allowed: {1})")]
struct InventoryBehind(usize, usize);

/// How a LoC job that didn't start while the global pacer is slowed exits.
/// `bulk-ocr`: 0, so its timer starts the next run as usual. `prefetch`: 75
/// (`EX_TEMPFAIL`), so the fetch queue can tell a run that didn't start from
/// one that finished (its status file is the last run's) and stop cleanly.
fn not_started_code(command: &Command) -> u8 {
    match command {
        Command::Prefetch { .. } => 75,
        _ => 0,
    }
}

/// The `fetch` subcommand: the queue in PostgreSQL (#1413).
async fn fetch(command: FetchCommand) -> anyhow::Result<()> {
    use fetcher::command as queue;
    let mins = |m: u64| Duration::from_secs(m.saturating_mul(60));
    match command {
        FetchCommand::Add {
            at,
            urls_file,
            dest_dir,
            max_bytes,
            priority,
            requested_by,
            batch,
            max_attempts,
            dry_run,
        } => {
            let text = tokio::fs::read_to_string(&urls_file)
                .await
                .with_context(|| urls_file.display().to_string())?;
            let jobs = queue::parse_jobs(
                &text,
                &queue::Defaults {
                    dest_dir,
                    max_bytes,
                    priority,
                    requested_by,
                    batch,
                    max_attempts,
                },
            )
            .with_context(|| urls_file.display().to_string())?;
            if dry_run {
                let listed: Vec<_> = jobs
                    .iter()
                    .map(|j| {
                        serde_json::json!({
                            "name": j.job.name,
                            "size": j.job.size,
                            "sha256": j.job.sha256,
                            "dest": j.job.dest,
                            "sources": j.job.sources,
                            "priority": j.priority,
                        })
                    })
                    .collect();
                println!("{}", serde_json::to_string(&listed)?);
                return Ok(());
            }
            let added = queue::add(&fetcher::Db::new(&at.db)?, &at.queue, &jobs).await?;
            println!("{}", serde_json::to_string(&added)?);
            Ok(())
        }
        FetchCommand::Run {
            at,
            egress,
            owner,
            policies,
            part_dir,
            out,
            dest_roots,
            workers,
            max_hours,
            min_free_gb,
            limit,
            max_checksum_failures,
            lease_mins,
            retry_mins,
        } => {
            let policies = match policies {
                Some(dir) => fetcher::Policies::load_dir(&dir)?,
                None => fetcher::Policies::builtin(),
            };
            let status = queue::pass(
                Arc::new(fetcher::Db::new(&at.db)?),
                policies,
                queue::Pass {
                    queue: at.queue,
                    egress,
                    owner,
                    claims: fetcher::QueueOptions {
                        lease: mins(lease_mins.max(1)),
                        retry_after: mins(retry_mins),
                        dest_roots,
                        ..fetcher::QueueOptions::default()
                    },
                    run: fetcher::run::RunOptions {
                        part_dir,
                        out,
                        workers: workers.max(1),
                        run_for: Duration::from_secs_f64(max_hours.clamp(0.0, 8760.0) * 3600.0),
                        min_free_bytes: min_free_gb.saturating_mul(1_000_000_000),
                        limit,
                        max_checksum_failures,
                    },
                },
                stop_signal(),
            )
            .await?;
            println!("{}", serde_json::to_string(&status)?);
            Ok(())
        }
        FetchCommand::Status { at } => {
            let status = queue::status(&fetcher::Db::new(&at.db)?, &at.queue).await?;
            println!("{}", serde_json::to_string(&status)?);
            Ok(())
        }
        FetchCommand::Alerts {
            at,
            egress,
            stalled_mins,
        } => {
            let alerts = queue::alerts(
                &fetcher::Db::new(&at.db)?,
                &queue::AlertOptions {
                    queue: at.queue,
                    egress,
                    stalled_after: mins(stalled_mins),
                },
            )
            .await?;
            println!("{}", serde_json::to_string(&alerts)?);
            if alerts.is_empty() {
                Ok(())
            } else {
                Err(queue::Raised(alerts.len()).into())
            }
        }
    }
}

/// `routes check`'s profile lock: one model set per profile id (#1481).
fn check_profile_lock(
    catalog: &usnm_ocr_route::Catalog,
    lock: &std::path::Path,
    update: bool,
) -> anyhow::Result<()> {
    use usnm_ocr_route::lock;
    let dir = lock.parent().unwrap_or(std::path::Path::new(""));
    let current = lock::profile_digests(catalog, &lock::read_model_locks(dir)?)?;
    let text = match std::fs::read_to_string(lock) {
        Ok(text) => text,
        Err(e) if update && e.kind() == std::io::ErrorKind::NotFound => String::new(),
        Err(e) => return Err(e).with_context(|| format!("reading {}", lock.display())),
    };
    let context = || format!("checking {}", lock.display());
    if update {
        let updated = lock::update(&text, &current).with_context(context)?;
        if updated != text {
            std::fs::write(lock, updated).with_context(|| format!("writing {}", lock.display()))?;
        }
    } else {
        lock::verify(&text, &current).with_context(context)?;
    }
    println!("{} profiles match {}", current.len(), lock.display());
    Ok(())
}

async fn command(cli: Cli) -> anyhow::Result<()> {
    match cli.command {
        Command::Routes {
            command:
                RoutesCommand::Check {
                    engines,
                    routes,
                    lock,
                    update_lock,
                },
        } => {
            let catalog = match engines {
                Some(path) => usnm_ocr_route::Catalog::load(&path)?,
                None => usnm_ocr_route::ENGINES.clone(),
            };
            catalog.check_routes(
                &std::fs::read_to_string(&routes)
                    .with_context(|| format!("reading {}", routes.display()))?,
            )?;
            println!("production route licences cleared");
            check_profile_lock(&catalog, &lock, update_lock)
        }
        Command::Run {
            queue_url,
            out_url,
            node_id,
            concurrency,
            once,
            api_gap_ms,
            tile_gap_ms,
            scan_cache_url,
            visibility_secs,
            shutdown_grace_secs,
            drain_on_stop,
            publish_fetched,
            scans_root,
            publish_every_secs,
            status_listen,
            status_allow,
            status_journal,
            run_metadata_dir,
            engine,
        } => {
            check_node_id(&node_id)?;
            let publish = match publish_fetched.filter(|m| !m.is_empty()) {
                Some(manifest) => Some(publish::Options {
                    source: publish::Source::Index(
                        scan_cache_url
                            .clone()
                            .filter(|u| !u.is_empty())
                            .context("--publish-fetched needs --scan-cache-url")?,
                    ),
                    manifest,
                    node_id: node_id.clone(),
                    scans_root: scans_root.filter(|p| !p.as_os_str().is_empty()),
                }),
                None => None,
            };
            let cfg = Config {
                node_id,
                concurrency: concurrency.max(1),
                once,
                visibility: Duration::from_secs(visibility_secs),
                shutdown_grace: Duration::from_secs(shutdown_grace_secs),
                drain_on_stop,
                page_timeout: Duration::from_secs(engine.page_timeout_secs),
                run_metadata_dir,
                ..Config::default()
            };
            if Duration::from_secs(engine.page_timeout_secs) >= cfg.budget() {
                let _span = tracing::info_span!("ocr_worker_start").entered();
                tracing::warn!(
                    page_timeout_secs = engine.page_timeout_secs,
                    budget_secs = cfg.budget().as_secs(),
                    "--page-timeout-secs is over 80% of --visibility-secs; slow pages will be abandoned"
                );
            }
            let scan_cache_url = scan_cache_url.filter(|u| !u.is_empty());
            let scans: Arc<dyn ScanSource> = {
                let cfg = LocConfig {
                    api_gap: Duration::from_millis(api_gap_ms),
                    tile_gap: Duration::from_millis(tile_gap_ms),
                    html_is_block: true,
                    ..LocConfig::default()
                };
                let iiif_root = cfg.iiif_root.clone();
                let loc: Arc<dyn ScanSource> = Arc::new(LocClient::new(cfg)?);
                match scan_cache_url.as_deref() {
                    Some(url) => {
                        tracing::info_span!("ocr_worker_start")
                            .in_scope(|| tracing::info!(url, "reading prefetched scans first"));
                        Arc::new(CachedScans::new(
                            url,
                            iiif_root,
                            STORAGE_SERVICE_ROOT.into(),
                            loc,
                        )?)
                    }
                    None => loc,
                }
            };
            let engine = engine.engine(&cfg.node_id).await?;
            // Every exit from here on, an error in the setup below included,
            // waits for the engine's instances to stop.
            let stopping = Arc::clone(&engine);
            let done = async {
                let tracker = Arc::new(Tracker::new(
                    About {
                        node_id: cfg.node_id.clone(),
                        version: VERSION.clone(),
                        concurrency: u32::try_from(cfg.concurrency).unwrap_or(u32::MAX),
                        engine: engine.source().to_owned(),
                        models: engine.models(),
                        routes: engine.routes(),
                        scan_cache_url: scan_cache_url.clone(),
                    },
                    status_journal.filter(|p| !p.as_os_str().is_empty()),
                    Some(scans.clone()),
                )?);
                let stop = stop_signal();
                let queue = queue::open(&queue_url)?;
                if let Some(listen) = status_listen {
                    anyhow::ensure!(
                        !status_allow.is_empty(),
                        "--status-listen needs --status-allow (the dashboard's address)"
                    );
                    // The queues' lengths and the front of the dead letters, for
                    // the dashboard: a look a minute, peeks only.
                    {
                        let (tracker, queue) = (tracker.clone(), queue.clone());
                        tokio::spawn(async move {
                            let mut every = tokio::time::interval(status::QUEUE_LOOK_EVERY);
                            every.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
                            loop {
                                every.tick().await;
                                tracker.set_queues(status::look_at_queues(queue.as_ref()).await);
                            }
                        });
                    }
                    // Supervised apart from the OCR loop, which runs whatever
                    // happens to it.
                    status::supervise(
                        listen,
                        tracker.clone(),
                        status_allow,
                        stop.clone(),
                        Metrics::global(),
                        status::RESTART_FIRST,
                    );
                }
                let worker = Arc::new(Worker {
                    queue,
                    out: usnm_store::open(&out_url)?,
                    scans,
                    engine,
                    cfg,
                    metrics: Metrics::global(),
                    tracker,
                });
                if let Some(opts) = publish {
                    tracing::info_span!("ocr_worker_start").in_scope(|| {
                        tracing::info!(
                            manifest = opts.manifest,
                            every_secs = publish_every_secs,
                            "publishing the fetched list"
                        )
                    });
                    tokio::spawn(publish::every(
                        Arc::clone(&worker.out),
                        opts,
                        Duration::from_secs(publish_every_secs),
                        stop.clone(),
                    ));
                }
                worker.run(stop).await
            }
            .await;
            stopping.shutdown().await;
            done
        }
        Command::PublishFetched {
            scan_cache_url,
            scans_db,
            out_url,
            node_id,
            manifest,
            scans_root,
        } => {
            check_node_id(&node_id)?;
            let source = fetched_source(scan_cache_url, scans_db)?;
            let out = usnm_store::open(&out_url)?;
            let p = publish::publish(
                out.as_ref(),
                &publish::Options {
                    source,
                    manifest,
                    node_id,
                    scans_root: scans_root.filter(|p| !p.as_os_str().is_empty()),
                },
            )
            .await?;
            println!(
                "{}",
                serde_json::json!({"path": p.path, "source": p.source, "lines": p.lines, "pages": p.pages, "skipped": p.skipped, "missing": p.missing})
            );
            Ok(())
        }
        Command::CheckScansDb {
            scan_cache_url,
            scans_db,
            scans_root,
            max_behind,
        } => {
            let b = publish::behind::check(&scan_cache_url, &scans_root, &scans_db).await?;
            println!("{}", serde_json::to_string(&b)?);
            if b.behind > max_behind {
                return Err(InventoryBehind(b.behind, max_behind).into());
            }
            Ok(())
        }
        Command::Prefetch {
            manifest,
            out,
            resolution,
            buffer_resolution,
            sets,
            buffer_cap,
            limit,
            sample,
            order,
            max_total_bytes,
            concurrency,
            lock_file,
            progress_every,
            max_failures_in_a_row,
            stop_min_titles,
            item_cooloff_secs,
            item_max_cooloffs,
            api_gap_ms,
            tile_gap_ms,
            storage_gap_ms,
            storage_own_budget,
            batch_cache,
            loc_global_pacer,
            mirrors,
            partner_gap_ms,
            wayback_gap_ms,
            loc_bucket,
            loc_bucket_gap_ms,
            loc_bucket_concurrency,
            loc_in_flight,
            awardees,
            no_loc_prefixes,
            queue_stage_dir,
            queue_jobs_file,
            inventory_db,
            inventory_store,
        } => {
            let mirrors = {
                let cfg = usnm_ocr_worker::loc::mirror::MirrorConfig {
                    partner_gap: Duration::from_millis(partner_gap_ms),
                    wayback_gap: Duration::from_millis(wayback_gap_ms),
                    ..usnm_ocr_worker::loc::mirror::MirrorConfig::named(&mirrors)?
                };
                if cfg.is_empty() {
                    None
                } else {
                    Some(Arc::new(usnm_ocr_worker::loc::mirror::Mirrors::new(cfg)?))
                }
            };
            let bucket = loc_bucket_config(
                loc_bucket.as_deref(),
                loc_bucket_gap_ms,
                loc_bucket_concurrency,
            )?;
            let loc = Arc::new(LocClient::new(LocConfig {
                global_pacer: loc_global_pacer,
                bucket,
                api_gap: Duration::from_millis(api_gap_ms),
                tile_gap: Duration::from_millis(tile_gap_ms),
                storage_gap: Duration::from_millis(storage_gap_ms),
                storage_own_budget,
                batch_cache: Some(batch_cache),
                html_is_block: true,
                max_in_flight: usize::from(loc_in_flight),
                ..LocConfig::default()
            })?);
            let opts = prefetch::Options {
                manifest,
                out,
                size: resolution,
                buffer_size: buffer_resolution,
                sets: match sets {
                    PrefetchSets::Keep => prefetch::Sets::Keep,
                    PrefetchSets::Buffer => prefetch::Sets::Buffer,
                    PrefetchSets::Both => prefetch::Sets::Both,
                },
                buffer_cap,
                limit,
                sample,
                concurrency: concurrency.max(1),
                progress_every,
                order: match order {
                    PrefetchOrder::Priority => prefetch::Order::Priority,
                    PrefetchOrder::Issue => prefetch::Order::Issue,
                },
                max_total_bytes,
                lock_file,
                max_failures_in_a_row: max_failures_in_a_row.max(1),
                stop_min_titles,
                item_cooloff: Duration::from_secs(item_cooloff_secs),
                item_max_cooloffs,
                mirrors,
                awardees: awardees
                    .into_iter()
                    .map(|a| a.trim().to_owned())
                    .filter(|a| !a.is_empty())
                    .collect(),
                no_loc_prefixes: no_loc_prefixes
                    .into_iter()
                    .map(|a| a.trim().to_owned())
                    .filter(|a| !a.is_empty())
                    .collect(),
                queue: queue_stage_dir
                    .zip(queue_jobs_file)
                    .map(|(stage, jobs)| prefetch::QueueHandoff { stage, jobs }),
                inventory: inventory_db
                    .filter(|l| !l.trim().is_empty())
                    .map(|l| prefetch::Inventory::new(l.trim(), &inventory_store))
                    .transpose()?
                    .map(Arc::new),
            };
            let status = prefetch::run(opts, loc, stop_signal()).await?;
            println!("{}", serde_json::to_string(&status)?);
            Ok(())
        }
        Command::BulkOcr {
            out,
            loc_global_pacer,
            list_url,
            gap_secs,
            max_hours,
            min_free_gb,
            limit,
            policies,
            mirror_url,
            mirror_manifest,
            mirror_only,
            state,
            workers,
            rate_bytes_per_sec,
        } => {
            let policies = match policies {
                Some(dir) => usnm_ocr_worker::fetcher::Policies::load_dir(&dir)?,
                None => usnm_ocr_worker::fetcher::Policies::builtin(),
            };
            let mirror = mirror_url.map(|base_url| usnm_ocr_worker::bulk::Mirror {
                base_url,
                manifest: mirror_manifest.unwrap_or_default(),
                only: mirror_only,
            });
            let status = usnm_ocr_worker::bulk::run(
                usnm_ocr_worker::bulk::Options {
                    out,
                    list_url,
                    gap: Duration::from_secs(gap_secs.max(60)),
                    max_hours: max_hours.clamp(0.0, 23.0),
                    min_free_bytes: min_free_gb.saturating_mul(1_000_000_000),
                    limit,
                    global_pacer: loc_global_pacer,
                    policies,
                    mirror,
                    state,
                    workers,
                    rate_bytes_per_sec,
                },
                stop_signal(),
            )
            .await?;
            println!("{}", serde_json::to_string(&status)?);
            Ok(())
        }
        Command::GhnCatalog {
            cache,
            ours,
            out,
            through,
            rights,
            fetch_metadata,
            pacer,
            policies,
            max_titles,
        } => {
            use usnm_ocr_worker::ghn;
            let fetch = match (fetch_metadata, pacer) {
                (true, Some(pacer)) => Some(ghn::catalog::Fetch {
                    pacer,
                    policies: match policies {
                        Some(dir) => usnm_ocr_worker::fetcher::Policies::load_dir(&dir)?,
                        None => usnm_ocr_worker::fetcher::Policies::builtin(),
                    },
                    max_titles,
                }),
                _ => None,
            };
            let summary = ghn::catalog::run(
                ghn::catalog::Options {
                    cache,
                    ours,
                    out,
                    through: through.unwrap_or_else(ghn::latest),
                    rights,
                    hosts: ghn::Hosts::ghn(),
                    fetch,
                },
                stop_signal(),
            )
            .await?;
            println!("{}", serde_json::to_string(&summary)?);
            Ok(())
        }
        Command::GhnFetch {
            issues,
            out,
            pacer,
            policies,
            limit,
            max_hours,
            min_free_gb,
            unchecked_rights,
        } => {
            use usnm_ocr_worker::ghn;
            let policies = match policies {
                Some(dir) => usnm_ocr_worker::fetcher::Policies::load_dir(&dir)?,
                None => usnm_ocr_worker::fetcher::Policies::builtin(),
            };
            let status = ghn::fetch::run(
                ghn::fetch::Options {
                    issues,
                    out,
                    pacer,
                    policies,
                    hosts: ghn::Hosts::ghn(),
                    max_hours: max_hours.clamp(0.0, 23.0),
                    min_free_bytes: min_free_gb.saturating_mul(1_000_000_000),
                    limit,
                    unchecked_rights,
                },
                stop_signal(),
            )
            .await?;
            println!("{}", serde_json::to_string(&status)?);
            Ok(())
        }
        Command::Fetch { command } => fetch(command).await,
        Command::LocText {
            command:
                LocTextCommand::Enqueue {
                    out,
                    batch,
                    lccn,
                    bag_manifest,
                    counts,
                    datasets,
                    dry_run,
                    fetch_manifest,
                    batches_root,
                    loc,
                },
        } => {
            // LoC's budget is needed only for a fetch: not on a dry run, nor for a manifest
            // that's there.
            let missing = fetch_manifest
                && !dry_run
                && !tokio::fs::try_exists(&bag_manifest)
                    .await
                    .with_context(|| bag_manifest.display().to_string())?;
            let fetch_manifest = if missing {
                Some((batches_root, loc.access()?))
            } else {
                None
            };
            let plan = usnm_ocr_worker::loc_text::enqueue(
                usnm_ocr_worker::loc_text::EnqueueOptions {
                    out,
                    batch,
                    lccn,
                    bag_manifest,
                    counts,
                    datasets,
                    dry_run,
                    fetch_manifest,
                },
                stop_signal(),
            )
            .await?;
            println!("{}", serde_json::to_string(&plan)?);
            Ok(())
        }
        Command::LocText {
            command:
                LocTextCommand::Run {
                    out,
                    api_root,
                    max_hours,
                    limit,
                    loc,
                },
        } => {
            let status = usnm_ocr_worker::loc_text::run(
                usnm_ocr_worker::loc_text::RunOptions {
                    out,
                    api_root,
                    loc: loc.access()?,
                    max_hours,
                    limit,
                },
                stop_signal(),
            )
            .await?;
            println!("{}", serde_json::to_string(&status)?);
            Ok(())
        }
        Command::LocAltoStats {
            archives,
            out,
            threshold,
            limit,
        } => {
            anyhow::ensure!((0.0..=1.0).contains(&threshold), "--threshold: 0 to 1");
            let s = tokio::task::spawn_blocking(move || {
                usnm_ocr_worker::loc_alto::run(&usnm_ocr_worker::loc_alto::Options {
                    archives,
                    out,
                    threshold,
                    limit,
                })
            })
            .await??;
            println!("{}", serde_json::to_string(&s)?);
            Ok(())
        }
        Command::LocAltoWords {
            archives,
            out,
            workers,
            limit,
            min_free_gib,
        } => {
            let s = tokio::task::spawn_blocking(move || {
                usnm_ocr_worker::loc_alto_words::run(&usnm_ocr_worker::loc_alto_words::Options {
                    archives,
                    out,
                    workers,
                    limit,
                    min_free_bytes: min_free_gib.saturating_mul(1 << 30),
                })
            })
            .await??;
            println!("{}", serde_json::to_string(&s)?);
            anyhow::ensure!(s.failed == 0, "{} archives failed", s.failed);
            anyhow::ensure!(!s.stopped_low_disk, "stopped: too little disk free");
            Ok(())
        }
        Command::LocAltoPack {
            archives,
            out,
            label,
            workers,
            limit,
            min_free_gib,
            level,
            expect,
            allow_partial,
        } => {
            let s = tokio::task::spawn_blocking(move || {
                usnm_ocr_worker::loc_alto_pack::run(&usnm_ocr_worker::loc_alto_pack::Options {
                    archives,
                    out,
                    label,
                    workers,
                    limit,
                    min_free_bytes: min_free_gib.saturating_mul(1 << 30),
                    level,
                    expect,
                    allow_partial,
                })
            })
            .await??;
            println!("{}", serde_json::to_string(&s)?);
            anyhow::ensure!(s.failed == 0, "{} archives failed", s.failed);
            anyhow::ensure!(!s.stopped_low_disk, "stopped: too little disk free");
            Ok(())
        }
        Command::LocAltoLoad { out, db, limit } => {
            let opts = usnm_ocr_worker::loc_alto_load::Options { out, db, limit };
            let s = usnm_ocr_worker::loc_alto_load::run(&opts).await?;
            println!("{}", serde_json::to_string(&s)?);
            anyhow::ensure!(s.failed == 0, "{} packs failed", s.failed);
            anyhow::ensure!(s.missing == 0, "{} loaded packs aren't there", s.missing);
            Ok(())
        }
        // `main` answers this one before the log is set up.
        Command::LocAltoGet { index, doc_id } => loc_alto_get(&index, &doc_id),
        Command::LocSoftware {
            archives,
            out,
            workers,
            limit,
        } => {
            let s = tokio::task::spawn_blocking(move || {
                usnm_ocr_worker::loc_software::run(&usnm_ocr_worker::loc_software::Options {
                    archives,
                    out,
                    workers,
                    limit,
                })
            })
            .await??;
            println!("{}", serde_json::to_string(&s)?);
            anyhow::ensure!(s.failed == 0, "{} archives failed", s.failed);
            Ok(())
        }
        Command::LocPacer { file, reset } => {
            let g = usnm_ocr_worker::loc::global::GlobalPacer::new(file);
            if reset {
                g.reset()?;
            }
            println!("{}", serde_json::to_string(&g.state()?)?);
            Ok(())
        }
        Command::LocProxy {
            loc_global_pacer,
            cache,
            allow_net,
            listen,
            max_wait_secs,
            max_bytes,
        } => {
            let opts = usnm_ocr_worker::loc_proxy::ProxyOptions {
                pacer: std::sync::Arc::new(usnm_ocr_worker::loc::global::GlobalPacer::new(
                    loc_global_pacer,
                )),
                cache,
                allow: allow_net,
                max_wait: Duration::from_secs(max_wait_secs),
                max_bytes,
                client: usnm_ocr_worker::loc_proxy::ProxyOptions::client()?,
                allow_http: false,
            };
            usnm_ocr_worker::loc_proxy::serve(listen, opts).await
        }
        Command::ServeScans {
            scans,
            manifests,
            listen,
            allow,
            allow_refresh_secs,
        } => {
            let allow = usnm_ocr_worker::serve::AllowList::resolve(&allow).await?;
            usnm_ocr_worker::serve::serve(
                listen,
                usnm_ocr_worker::serve::ServeOptions {
                    scans,
                    manifests,
                    allow: Arc::new(allow),
                },
                std::time::Duration::from_secs(allow_refresh_secs),
                stop_signal(),
            )
            .await
        }
        Command::ArchiveScans {
            scans,
            archive_url,
            set,
            dry_run,
            verify,
            limit,
            concurrency,
            state,
        } => {
            let mode = if verify {
                usnm_ocr_worker::archive::Mode::Verify
            } else if dry_run {
                usnm_ocr_worker::archive::Mode::DryRun
            } else {
                usnm_ocr_worker::archive::Mode::Upload
            };
            let report = usnm_ocr_worker::archive::run(
                usnm_ocr_worker::archive::Options {
                    scans,
                    set,
                    container_url: archive_url,
                    mode,
                    limit,
                    concurrency,
                    state,
                },
                usnm_store::credential::from_env(),
            )
            .await?;
            println!("{}", serde_json::to_string(&report)?);
            if report.clean() {
                Ok(())
            } else {
                anyhow::bail!("the archive run found problems; see the report")
            }
        }
        Command::PrefetchEstimate {
            manifest,
            index,
            api_gap_ms,
            tile_gap_ms,
        } => {
            let rows = usnm_ocr_contract::prefetch::decode(bytes::Bytes::from(
                std::fs::read(&manifest)
                    .with_context(|| format!("reading {}", manifest.display()))?,
            ))?;
            let index = prefetch::read_index(
                &std::fs::read_to_string(&index)
                    .with_context(|| format!("reading {}", index.display()))?,
            )?;
            let e = prefetch::estimate(
                &rows,
                &index,
                Duration::from_millis(api_gap_ms),
                Duration::from_millis(tile_gap_ms),
            )?;
            println!("{}", serde_json::to_string_pretty(&e)?);
            Ok(())
        }
        Command::Enqueue {
            queue_url,
            page,
            batch,
            priority,
            language,
            score,
        } => {
            let (reason, queue_name) = match priority {
                Priority::User => (Reason::User, PRIORITY),
                Priority::Bulk => (Reason::Bulk, BULK),
            };
            let msg = OcrMessage {
                v: 1,
                page,
                batch,
                language,
                reason,
                score,
                queued_at: chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Secs, true),
            };
            msg.validate()?;
            queue::open(&queue_url)?
                .send(queue_name, &msg.encode())
                .await?;
            tracing::info!(page = %msg.page, queue = queue_name, "queued");
            Ok(())
        }
        Command::OcrFile {
            image,
            language,
            out,
            engine,
        } => {
            let engine = engine.engine("local").await?;
            // Instances stop before the command returns, whatever it returns.
            let done = async {
                let stem = image
                    .file_stem()
                    .and_then(|s| s.to_str())
                    .context("--image has no file name")?
                    .to_owned();
                std::fs::create_dir_all(&out)?;
                let work = tempfile::tempdir()?;
                let t0 = Instant::now();
                let mut result = engine.ocr(&image, &language, work.path()).await?;
                let secs = t0.elapsed().as_secs_f64();
                // The same stored ALTO and text the worker uploads.
                let sha = usnm_ocr_worker::prefetch::sha256(&std::fs::read(&image)?);
                let url = image.display().to_string();
                let stored = usnm_ocr_worker::stored::from_output(
                    &mut result,
                    &language,
                    engine.dpi(),
                    &usnm_ocr_worker::stored::Source {
                        url: &url,
                        sha256: &sha,
                        md5: None,
                        run_id: None,
                        damage_before: None,
                    },
                    &usnm_ocr_worker::stored::worker_version(),
                    chrono::Utc::now(),
                )?;
                let text = stored.text;
                std::fs::write(out.join(format!("{stem}.txt")), &text)?;
                std::fs::write(out.join(format!("{stem}.xml")), &stored.alto)?;
                let status = usnm_core::text::text_status(&text);
                println!(
                    "{}",
                    serde_json::json!({
                        "image": image.display().to_string(),
                        "language": language,
                        "engine": result.engine,
                        "secs": (secs * 1000.0).round() / 1000.0,
                        "chars": text.chars().count(),
                        "status": usnm_overlay::status_str(status),
                    })
                );
                Ok::<(), anyhow::Error>(())
            }
            .await;
            engine.shutdown().await;
            done
        }
        Command::ColumnText {
            alto,
            language,
            ocr_engine,
            dpi,
            out,
        } => {
            let files = if alto.is_dir() {
                let mut files: Vec<PathBuf> = std::fs::read_dir(&alto)
                    .and_then(|d| d.map(|e| e.map(|e| e.path())).collect())
                    .with_context(|| format!("listing {}", alto.display()))?;
                files.retain(|p| {
                    p.is_file()
                        && p.extension()
                            .and_then(|e| e.to_str())
                            .is_some_and(|e| e.eq_ignore_ascii_case("xml"))
                });
                files.sort();
                files
            } else {
                vec![alto]
            };
            std::fs::create_dir_all(&out).with_context(|| format!("creating {}", out.display()))?;
            let opts = usnm_alto::ParseOptions {
                dpi,
                ..usnm_alto::ParseOptions::default()
            };
            for file in files {
                let stem = file.file_stem().and_then(|s| s.to_str()).with_context(|| {
                    format!("{}: no file name, or one that isn't UTF-8", file.display())
                })?;
                let bytes =
                    std::fs::read(&file).with_context(|| format!("reading {}", file.display()))?;
                let page = usnm_alto::parse(&bytes, &opts)
                    .with_context(|| format!("parsing {}", file.display()))?;
                let (text, repair) =
                    usnm_ocr_worker::stored::column_text(&page, &ocr_engine, &language);
                let txt = out.join(format!("{stem}.txt"));
                std::fs::write(&txt, &text)
                    .with_context(|| format!("writing {}", txt.display()))?;
                let repair = repair.unwrap_or_default();
                println!(
                    "{}",
                    serde_json::json!({
                        "alto": file.display().to_string(),
                        "text": txt.display().to_string(),
                        "changed": repair.lines_split > 0,
                        "gutters": repair.gutters,
                        "lines_split": repair.lines_split,
                        "blocks_split": repair.blocks_split,
                    })
                );
            }
            Ok(())
        }
        Command::Engines {
            command: EnginesCommand::Conformance { fixtures, engine },
        } => {
            if !matches!(engine.engine, EngineName::Contract) {
                bail!("conformance runs an engine behind the contract: give --engine contract");
            }
            let report = usnm_ocr_worker::contract::conformance::run(
                engine.contract_options("local")?,
                &fixtures,
            )
            .await?;
            for case in &report.cases {
                println!("{}", serde_json::to_string(case)?);
            }
            let failed: Vec<_> = report
                .cases
                .iter()
                .filter(|c| c.outcome == usnm_ocr_worker::contract::conformance::Outcome::Fail)
                .map(|c| c.case)
                .collect();
            println!(
                "{}",
                serde_json::json!({"engine": report.engine, "passed": report.passed(), "failed": failed})
            );
            if !report.passed() {
                bail!(
                    "{} failed conformance: {}",
                    report.engine,
                    failed.join(", ")
                );
            }
            Ok(())
        }
        Command::CheckEngine { engine } => {
            let engine = engine.engine("local").await?;
            // Instances stop before the command returns, whatever it returns.
            let done = async {
                let work = tempfile::tempdir()?;
                let image = work.path().join("check.pgm");
                std::fs::write(&image, usnm_ocr_worker::testimg::text_image(CHECK_TEXT))?;
                let t0 = Instant::now();
                let mut result = engine.ocr(&image, "eng", work.path()).await?;
                // Through the stored ALTO, as the worker stores a page.
                let stored = usnm_ocr_worker::stored::from_output(
                    &mut result,
                    "eng",
                    engine.dpi(),
                    &usnm_ocr_worker::stored::Source {
                        url: "check.pgm",
                        sha256: "",
                        md5: None,
                        run_id: None,
                        damage_before: None,
                    },
                    &usnm_ocr_worker::stored::worker_version(),
                    chrono::Utc::now(),
                )
                .context("the engine's ALTO doesn't convert to the stored ALTO")?;
                let text = stored.text;
                anyhow::ensure!(
                    text.contains(CHECK_TEXT),
                    "the engine read {text:?}, not {CHECK_TEXT:?}"
                );
                println!(
                    "{}",
                    serde_json::json!({
                        "engine": result.engine,
                        "secs": (t0.elapsed().as_secs_f64() * 1000.0).round() / 1000.0,
                        "read": text.trim(),
                    })
                );
                Ok::<(), anyhow::Error>(())
            }
            .await;
            engine.shutdown().await;
            done
        }
    }
}

#[cfg(test)]
mod cli_tests {
    use super::*;

    /// Held by every test here that sets the environment: parsing reads
    /// all of the flags' variables, and tests run in parallel.
    static ENV: std::sync::Mutex<()> = std::sync::Mutex::new(());

    fn env_lock() -> std::sync::MutexGuard<'static, ()> {
        ENV.lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
    }

    #[test]
    fn fetch_commands_parse_with_their_defaults() {
        let _env = env_lock();
        let parse = |args: &[&str]| {
            let all = ["usnm-ocr-worker", "fetch"].iter().chain(args);
            match Cli::try_parse_from(all).map(|c| c.command) {
                Ok(Command::Fetch { command }) => Ok(command),
                Ok(_) => panic!("not the fetch command"),
                Err(e) => Err(e.to_string()),
            }
        };
        let at = ["--db", "postgres://db.example/q", "--queue", "q"];
        let with = |first: &[&'static str]| [first, &at[..]].concat();
        match parse(&with(&["alerts"])).unwrap() {
            FetchCommand::Alerts {
                at,
                egress,
                stalled_mins,
            } => {
                assert_eq!((at.queue.as_str(), egress), ("q", None));
                assert_eq!(stalled_mins, 360);
            }
            _ => panic!("not alerts"),
        }
        assert!(matches!(
            parse(&with(&["status"])).unwrap(),
            FetchCommand::Status { .. }
        ));
        // Who asked is never assumed, and a job gets at least one try.
        let add = with(&["add", "--urls-file", "jobs.txt"]);
        assert!(parse(&add).unwrap_err().contains("--requested-by"));
        let add = [&add[..], &["--requested-by", "me"]].concat();
        assert!(matches!(
            parse(&add).unwrap(),
            FetchCommand::Add {
                max_attempts: 5,
                priority: 0,
                dry_run: false,
                ..
            }
        ));
        assert!(parse(&[&add[..], &["--max-attempts", "0"]].concat()).is_err());
        // A pass names its egress and itself.
        let run = with(&["run", "--part-dir", "/p", "--out", "/o"]);
        assert!(parse(&run).is_err());
        let run = [&run[..], &["--egress", "home", "--owner", "one"]].concat();
        // Where it may write is never assumed either.
        assert!(parse(&run).unwrap_err().contains("--dest-root"));
        let run = [&run[..], &["--dest-root", "/o/a", "--dest-root", "/o/b"]].concat();
        assert!(matches!(
            parse(&run).unwrap(),
            FetchCommand::Run {
                workers: 2,
                lease_mins: 15,
                retry_mins: 60,
                limit: None,
                ..
            }
        ));
    }

    #[test]
    fn publish_fetched_reads_the_scans_db_when_named() {
        let _env = env_lock();
        const NAMES: [&str; 2] = ["USNM_OCR_SCAN_CACHE_URL", "USNM_OCR_SCANS_DB"];
        struct Restore(Vec<(&'static str, Option<std::ffi::OsString>)>);
        impl Drop for Restore {
            fn drop(&mut self) {
                for (name, value) in self.0.drain(..) {
                    match value {
                        Some(v) => std::env::set_var(name, v),
                        None => std::env::remove_var(name),
                    }
                }
            }
        }
        let _restore = Restore(NAMES.map(|n| (n, std::env::var_os(n))).to_vec());
        for n in NAMES {
            std::env::remove_var(n);
        }
        let source = |extra: &[&str]| {
            let args = [
                "usnm-ocr-worker",
                "publish-fetched",
                "--out-url",
                "o",
                "--node-id",
                "node",
                "--manifest",
                "pages-v20261010-2",
            ];
            match Cli::try_parse_from(args.iter().chain(extra))
                .unwrap()
                .command
            {
                Command::PublishFetched {
                    scan_cache_url,
                    scans_db,
                    ..
                } => fetched_source(scan_cache_url, scans_db),
                _ => panic!("expected publish-fetched"),
            }
        };
        let server = "http://scans.example:8380";
        let db = "postgres://db.example:5432/usnm_fetch?user=fetch_publisher";
        // Neither: an error, not a guess.
        assert!(source(&[]).is_err());
        assert!(source(&["--scan-cache-url", "", "--scans-db", ""]).is_err());
        // The index, as before.
        assert_eq!(
            source(&["--scan-cache-url", server]).unwrap(),
            publish::Source::Index(server.into())
        );
        // The inventory wins when named, and an empty one is unset.
        assert_eq!(
            source(&["--scan-cache-url", server, "--scans-db", db]).unwrap(),
            publish::Source::ScansDb(db.into())
        );
        assert_eq!(
            source(&["--scans-db", db]).unwrap(),
            publish::Source::ScansDb(db.into())
        );
        assert_eq!(
            source(&["--scan-cache-url", server, "--scans-db", ""]).unwrap(),
            publish::Source::Index(server.into())
        );
        // From the environment, as a unit sets it.
        std::env::set_var(NAMES[0], server);
        assert_eq!(source(&[]).unwrap(), publish::Source::Index(server.into()));
        std::env::set_var(NAMES[1], db);
        let s = source(&[]).unwrap();
        assert_eq!(s, publish::Source::ScansDb(db.into()));
        assert_eq!(s.name(), "scans-db");
        // The location stays out of debug output.
        assert!(!format!("{s:?}").contains("db.example"));
        std::env::set_var(NAMES[1], "");
        assert_eq!(source(&[]).unwrap().name(), "index");
    }

    #[test]
    fn run_metadata_flag_and_environment_are_opt_in() {
        let _env = env_lock();
        const NAME: &str = "USNM_OCR_RUN_METADATA_DIR";
        struct Restore(Option<std::ffi::OsString>);
        impl Drop for Restore {
            fn drop(&mut self) {
                match self.0.take() {
                    Some(value) => std::env::set_var(NAME, value),
                    None => std::env::remove_var(NAME),
                }
            }
        }
        let _restore = Restore(std::env::var_os(NAME));
        std::env::remove_var(NAME);
        let args = [
            "usnm-ocr-worker",
            "run",
            "--queue-url",
            "queue",
            "--out-url",
            "output",
            "--node-id",
            "node",
        ];
        let path = |cli: Cli| match cli.command {
            Command::Run {
                run_metadata_dir, ..
            } => run_metadata_dir,
            _ => panic!("expected run"),
        };
        assert!(path(Cli::try_parse_from(args).unwrap()).is_none());
        std::env::set_var(NAME, "environment-metadata");
        assert_eq!(
            path(Cli::try_parse_from(args).unwrap()),
            Some(PathBuf::from("environment-metadata"))
        );
        assert_eq!(
            path(
                Cli::try_parse_from(
                    args.into_iter()
                        .chain(["--run-metadata-dir", "flag-metadata"])
                )
                .unwrap()
            ),
            Some(PathBuf::from("flag-metadata"))
        );
    }

    #[test]
    fn drain_on_stop_can_be_enabled_through_environment() {
        let _env = env_lock();
        struct RestoreEnv(Option<std::ffi::OsString>);

        impl Drop for RestoreEnv {
            fn drop(&mut self) {
                match self.0.take() {
                    Some(value) => std::env::set_var("USNM_OCR_DRAIN_ON_STOP", value),
                    None => std::env::remove_var("USNM_OCR_DRAIN_ON_STOP"),
                }
            }
        }

        let _restore = RestoreEnv(std::env::var_os("USNM_OCR_DRAIN_ON_STOP"));
        std::env::set_var("USNM_OCR_DRAIN_ON_STOP", "true");
        let cli = Cli::try_parse_from([
            "usnm-ocr-worker",
            "run",
            "--queue-url",
            "https://example.queue.core.windows.net",
            "--out-url",
            "https://example.blob.core.windows.net/ocr-out",
            "--node-id",
            "node",
        ])
        .expect("parse environment-backed drain setting");
        match cli.command {
            Command::Run { drain_on_stop, .. } => assert!(drain_on_stop),
            _ => panic!("expected run command"),
        }
    }

    #[test]
    fn locs_bucket_is_off_unless_named_and_never_under_a_second_apart() {
        let _env = env_lock();
        const NAMES: [&str; 2] = [
            "USNM_PREFETCH_LOC_BUCKET",
            "USNM_PREFETCH_LOC_BUCKET_GAP_MS",
        ];
        struct Restore(Vec<(&'static str, Option<std::ffi::OsString>)>);
        impl Drop for Restore {
            fn drop(&mut self) {
                for (name, value) in self.0.drain(..) {
                    match value {
                        Some(v) => std::env::set_var(name, v),
                        None => std::env::remove_var(name),
                    }
                }
            }
        }
        let _restore = Restore(NAMES.map(|n| (n, std::env::var_os(n))).to_vec());
        for n in NAMES {
            std::env::remove_var(n);
        }
        let bucket = |extra: &[&str]| {
            let args = [
                "usnm-ocr-worker",
                "prefetch",
                "--manifest",
                "m",
                "--out",
                "o",
            ];
            let cli = Cli::try_parse_from(args.iter().chain(extra)).unwrap();
            match cli.command {
                Command::Prefetch {
                    loc_bucket,
                    loc_bucket_gap_ms,
                    loc_bucket_concurrency,
                    ..
                } => loc_bucket_config(
                    loc_bucket.as_deref(),
                    loc_bucket_gap_ms,
                    loc_bucket_concurrency,
                ),
                _ => panic!("expected prefetch"),
            }
        };
        // Off by default, and when empty.
        assert!(bucket(&[]).unwrap().is_none());
        assert!(bucket(&["--loc-bucket", ""]).unwrap().is_none());
        // The flag, 2 s apart unless told otherwise.
        let root = usnm_ocr_worker::loc::bucket::ROOT;
        let b = bucket(&["--loc-bucket", root]).unwrap().unwrap();
        assert_eq!((b.root.as_str(), b.gap), (root, Duration::from_secs(2)));
        let b = bucket(&["--loc-bucket", root, "--loc-bucket-gap-ms", "9000"])
            .unwrap()
            .unwrap();
        assert_eq!(b.gap, Duration::from_secs(9));
        assert!(bucket(&["--loc-bucket", root, "--loc-bucket-gap-ms", "0"]).is_err());
        assert!(bucket(&["--loc-bucket", "https://tile.loc.gov/"]).is_err());
        // One request at a time unless told otherwise, at most 16.
        assert_eq!(bucket(&["--loc-bucket", root]).unwrap().unwrap().lanes, 1);
        let b = bucket(&["--loc-bucket", root, "--loc-bucket-concurrency", "8"])
            .unwrap()
            .unwrap();
        assert_eq!(b.lanes, 8);
        assert!(bucket(&["--loc-bucket", root, "--loc-bucket-concurrency", "0"]).is_err());
        assert!(bucket(&["--loc-bucket", root, "--loc-bucket-concurrency", "17"]).is_err());
        // The environment, as the unit sets it.
        std::env::set_var(NAMES[0], root);
        std::env::set_var(NAMES[1], "7000");
        let b = bucket(&[]).unwrap().unwrap();
        assert_eq!((b.root.as_str(), b.gap), (root, Duration::from_secs(7)));
        std::env::set_var(NAMES[1], "500");
        assert_eq!(
            bucket(&[]).unwrap().unwrap().gap,
            Duration::from_millis(500)
        );
        std::env::set_var(NAMES[1], "499");
        assert!(bucket(&[]).is_err());
        std::env::set_var(NAMES[0], "");
        assert!(bucket(&[]).unwrap().is_none(), "empty: off");
    }
}
