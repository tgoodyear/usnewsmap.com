//! A plan's limits, from the files the Python tick reads: its configuration (JSON), its flags and
//! its state. The worker refuses a plan with a setting it does not follow.

use std::collections::{BTreeMap, BTreeSet};
use std::path::PathBuf;

use anyhow::{bail, ensure, Context};
use serde::Deserialize;
use serde_json::Value;
use sha2::{Digest, Sha256};

/// Kept out of the plan's digest, as the tick has it (`UNALLOCATED`).
const UNALLOCATED: [&str; 13] = [
    "gold_onboarding",
    "native_hosts",
    "native_spot_check",
    "spot_check",
    "pages_per_host_max",
    "page_deadline_secs",
    "scan_stage",
    "scan_in_place",
    "retire_settled",
    "reread_list",
    "reread_pages",
    "unit_pages_now",
    "earlier_workers",
];
/// Settings for work only the tick knows how to refill.
const TICK_ONLY: [&str; 5] = [
    "native_hosts",
    "cohort",
    "cohorts",
    "reread_list",
    "reread_list_sha256",
];
/// The tick's most journals, unless `--max-journals` says otherwise, and the most it takes.
const DEFAULT_MAX_JOURNALS: i64 = 10_000;
const MAX_JOURNALS_CEILING: i64 = 500_000;
/// The feeder's slots: every app's work stays under it unless `--global-hard-cap` raises it.
const FEEDER_SLOTS: i64 = 4096;
const MAX_GLOBAL_PENDING: i64 = 300_000;
const DEFAULT_MAX_GLOBAL_PENDING: i64 = 1000;
const MAX_TICK_PAGES: i64 = 10_000;
/// The longest a host step waits for the step lock.
const MAX_STEP_LOCK_WAIT_SECS: u64 = 1200;
/// New hosts that one gold run takes units for, unless its scope says otherwise.
const GOLD_MAX_HOSTS: i64 = 10;

/// The plan's configuration, as far as a refill needs it. The tick checks the rest.
#[derive(Clone, Debug, Deserialize)]
pub struct Controller {
    schema_version: u32,
    source: Option<String>,
    pub plan: String,
    pub env: String,
    pub account: String,
    pub image: String,
    pub manifest: String,
    pub scans_root: String,
    pub manifests_root: String,
    #[serde(default = "ocr_app")]
    pub app: String,
    batch_size: i64,
    max_pending: i64,
    pages_per_host: i64,
    low_watermark: Option<i64>,
    high_watermark: Option<i64>,
    max_global_pending: Option<i64>,
    pub page_deadline_secs: Option<i64>,
    pub push_command: Vec<String>,
    pub step_command: Vec<String>,
    pub scan_stage: Option<String>,
    /// The scan directories the BOINC host reads too (#2653): a scan there is not staged.
    #[serde(default, deserialize_with = "scan_directories")]
    pub scan_in_place: Vec<String>,
    #[serde(default)]
    pub column_cut: bool,
    pub column_cut_app_version: Option<i64>,
    #[serde(default)]
    pages_per_unit: BTreeMap<String, usize>,
    #[serde(default)]
    unit_pages_now: BTreeMap<String, usize>,
    pub bundle_app_version: Option<i64>,
    /// The workers that the plan has had, the one it began with first.
    #[serde(default, deserialize_with = "present")]
    earlier_workers: Option<Vec<Worker>>,
    pub claim_queues: Vec<String>,
    pub lease_hours: i64,
    claim_languages: Option<Vec<String>>,
    server_status_url: Option<String>,
    gold_onboarding: Option<Vec<GoldScope>>,
}

/// A list that is there, an empty one too. A null is refused, as the scheduler refuses it.
fn present<'de, D: serde::Deserializer<'de>>(from: D) -> Result<Option<Vec<Worker>>, D::Error> {
    Vec::deserialize(from).map(Some)
}

/// An engine image and the version of the app that carries it.
#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Worker {
    image: String,
    bundle_app_version: i64,
}

/// One scope of the gold onboarding, which stays the tick's.
#[derive(Clone, Debug, Deserialize)]
struct GoldScope {
    max_hosts: Option<i64>,
}

fn ocr_app() -> String {
    "usnm_ocr".into()
}

/// Which of the tick's duties a worker has taken over.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Duty {
    Refill,
    Collect,
}

/// Where the tick reads BOINC's own counts.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Status {
    /// Nowhere: its limits go by the inventory alone.
    Unread,
    Url(String),
    /// A copy of the status page on the controller's disk.
    File,
}

/// The configuration and the flags together: what one refill goes by.
#[derive(Clone, Debug)]
pub struct Settings {
    pub controller: Controller,
    /// What the tick's state says the configuration was when the plan began.
    pub digest: String,
    pub status: Status,
    pub max_journals: i64,
    pub journal_high: i64,
    pub journal_low: i64,
    pub refill_cap: i64,
    explicit_low: Option<i64>,
    explicit_high: Option<i64>,
    explicit_global: Option<i64>,
    pub other_app_budget: Option<i64>,
    pub hard_cap: Option<i64>,
    pub refill_when_empty: bool,
    pub refill_under: i64,
    pub refill_first_under: Option<i64>,
    pub languages: Option<Vec<String>>,
    pub export_together: bool,
    pub skip_truncated: bool,
    pub siblings: Vec<PathBuf>,
    pub step_lock_wait_secs: Option<u64>,
    /// `--refill-worker`: the file the tick reads the worker's claims from.
    pub handover: PathBuf,
    /// `--drain`: nothing new.
    pub drain: bool,
    /// Jobs that one collect step works on at once.
    pub collect_parallel: i64,
    /// Jobs that it loads together. Without it the host's script decides.
    pub collect_group_jobs: Option<i64>,
}

/// What the tick takes for `--renew-batch`: held claims a renew step.
const RENEW_BATCH: std::ops::RangeInclusive<i64> = 100..=500;

fn whole(flags: &BTreeMap<String, Vec<String>>, name: &str) -> anyhow::Result<Option<i64>> {
    let Some(values) = flags.get(name) else {
        return Ok(None);
    };
    // The last one counts, but the tick refuses its flags over any that isn't a whole number.
    let mut value = None;
    for v in values {
        let v: i64 = v
            .parse()
            .with_context(|| format!("{name} takes a whole number"))?;
        value = Some(v);
    }
    ensure!(value.is_none_or(|v| v >= 0), "{name} is not negative");
    Ok(value
        .with_context(|| format!("{name} takes a whole number"))?
        .into())
}

/// The flags file: words between blanks, `#` comment lines, and `@` lines for the timer. An
/// unknown flag is refused: it may be a limit.
fn flags(text: &str) -> anyhow::Result<BTreeMap<String, Vec<String>>> {
    const SWITCHES: [&str; 15] = [
        "--drain",
        "--gold-refill-when-empty",
        "--backlog-refill-when-empty",
        "--batch-submit",
        "--batch-spool-out",
        "--batch-collect",
        "--dead-letter-failed",
        "--skip-truncated-scans",
        "--batch-export",
        "--export-together",
        "--rest-journals",
        "--local-lock",
        "--ssh-reads",
        "--plan-scope",
        "--collect-worker",
    ];
    const VALUED: [&str; 31] = [
        "--low-watermark",
        "--high-watermark",
        "--max-global-pending",
        "--refill-cap",
        "--backlog-refill-under",
        "--refill-first-under",
        "--collect-budget-secs",
        "--journal-high-mark",
        "--journal-low-mark",
        "--max-journals",
        "--other-app-budget",
        "--global-hard-cap",
        "--server-status-url",
        "--server-status-file",
        "--collect-parallel",
        "--collect-group-jobs",
        "--check-state-dir",
        "--archive-dir",
        "--claim-language",
        "--skip-claim-language",
        "--release-native-spot-hold",
        "--release-native-spot-page",
        "--release-container-spot-hold",
        "--note",
        "--step-lock-wait-secs",
        "--renew-batch",
        "--admission-wait-secs",
        "--admission-priority-plan",
        "--admission-lock",
        "--onprem-handoff",
        "--refill-worker",
    ];
    let mut words = text
        .lines()
        .map(str::trim)
        .filter(|line| !line.starts_with(['#', '@']))
        .flat_map(str::split_whitespace);
    let mut found: BTreeMap<String, Vec<String>> = BTreeMap::new();
    while let Some(word) = words.next() {
        let (name, given) = match word.split_once('=') {
            Some((name, value)) => (name, Some(value.to_owned())),
            None => (word, None),
        };
        let entry = found.entry(name.to_owned()).or_default();
        if VALUED.contains(&name) {
            let value = given.or_else(|| words.next().map(str::to_owned));
            entry.push(value.with_context(|| format!("{name} has no value"))?);
        } else {
            ensure!(
                SWITCHES.contains(&name) && given.is_none(),
                "the worker does not know the flag {name}"
            );
        }
    }
    Ok(found)
}

/// `json.dumps(value, sort_keys=True)`: the text the tick's digest is of.
fn python_dumps(value: &Value, out: &mut String) -> anyhow::Result<()> {
    match value {
        Value::Null => out.push_str("null"),
        Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        Value::Number(n) => {
            ensure!(!n.is_f64(), "a fraction in the configuration");
            out.push_str(&n.to_string());
        }
        Value::String(s) => python_string(s, out),
        Value::Array(items) => {
            out.push('[');
            for (i, item) in items.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                python_dumps(item, out)?;
            }
            out.push(']');
        }
        Value::Object(map) => {
            // Python sorts by code point, and so does str.
            let sorted: BTreeMap<_, _> = map.iter().collect();
            out.push('{');
            for (i, (key, item)) in sorted.into_iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                python_string(key, out);
                out.push_str(": ");
                python_dumps(item, out)?;
            }
            out.push('}');
        }
    }
    Ok(())
}

fn python_string(text: &str, out: &mut String) {
    out.push('"');
    for c in text.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            ' '..='~' => out.push(c),
            _ => {
                for unit in c.encode_utf16(&mut [0; 2]) {
                    out.push_str(&format!("\\u{unit:04x}"));
                }
            }
        }
    }
    out.push('"');
}

/// The sha256 the tick keeps in its state as `config_sha256`.
fn digest(config: &Value) -> anyhow::Result<String> {
    let mut allocation = config
        .as_object()
        .context("the configuration is not an object")?
        .clone();
    // A plan that changed its worker keeps the digest it began with.
    let began = config["earlier_workers"].get(0).and_then(Value::as_object);
    allocation.extend(began.cloned().unwrap_or_default());
    allocation.retain(|key, _| !UNALLOCATED.contains(&key.as_str()));
    // A queue plan's pages come from its claims.
    allocation.insert("pages".into(), Value::Array(vec![]));
    let mut text = String::new();
    python_dumps(&Value::Object(allocation), &mut text)?;
    Ok(hex(&Sha256::digest(text.as_bytes())))
}

pub(crate) fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// Letters and digits and what the names in a step's variables use: never a comma or a blank.
fn word(text: &str) -> bool {
    !text.is_empty()
        && text
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._-/:".contains(&b))
}

fn image_digest(text: &str) -> bool {
    text.strip_prefix("sha256:").is_some_and(|hex| {
        hex.len() == 64
            && hex
                .bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    })
}

/// `scan_in_place`, by the scheduler's rules: the host's `kept-scans` file has room for eight.
fn scan_directories<'de, D: serde::Deserializer<'de>>(from: D) -> Result<Vec<String>, D::Error> {
    let roots = Vec::<String>::deserialize(from)?;
    let good = |root: &String| {
        root.starts_with('/')
            && root
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"_./-".contains(&b))
            && !root.contains("..")
            && !root.trim_matches(['/', '.']).is_empty()
    };
    if (1..=8).contains(&roots.len()) && roots.iter().all(good) {
        return Ok(roots);
    }
    Err(serde::de::Error::custom(
        "scan_in_place is a list of 1 to 8 absolute directories",
    ))
}

impl Controller {
    /// What a handed-over page says of its push ([`crate::rules::Entry`]): the scheduler's
    /// `push_destination`, which pushes a page again if it says anything else.
    pub fn pushed_to(&self) -> Option<String> {
        if self.scan_in_place.is_empty() {
            return None;
        }
        let hash = Sha256::digest(self.scan_in_place.join("\n"));
        let hash: String = hash[..4].iter().map(|b| format!("{b:02x}")).collect();
        Some(format!("in-place:{hash}"))
    }

    fn earlier(&self) -> &[Worker] {
        self.earlier_workers.as_deref().unwrap_or_default()
    }

    /// Whether a job of the plan may have this image: its worker's, or an earlier one's.
    pub fn has_image(&self, image: Option<&str>) -> bool {
        image.is_some_and(|i| i == self.image || self.earlier().iter().any(|w| w.image == i))
    }

    /// The version that a job of this image is pinned to: the one its worker came with.
    pub fn pin(&self, image: Option<&str>) -> Option<i64> {
        let worker = self
            .earlier()
            .iter()
            .find(|w| image != Some(&self.image) && image == Some(&w.image));
        worker.map_or(self.bundle_app_version, |w| Some(w.bundle_app_version))
    }

    /// Whether the plan makes units of more than one page, all pinned to `bundle_app_version`.
    pub fn sends_bundles(&self) -> bool {
        self.pages_per_unit.values().any(|n| *n > 1)
    }
}

impl Settings {
    /// What the refill worker goes by.
    pub fn parse(plan: &str, app: &str, config: &str, flag_text: &str) -> anyhow::Result<Self> {
        Self::of(Duty::Refill, plan, app, config, flag_text)
    }

    /// What the collect worker goes by. It has no use for a refill's limits, and its plan may be
    /// one that the tick refills.
    pub fn collecting(
        plan: &str,
        app: &str,
        config: &str,
        flag_text: &str,
    ) -> anyhow::Result<Self> {
        Self::of(Duty::Collect, plan, app, config, flag_text)
    }

    fn of(
        duty: Duty,
        plan: &str,
        app: &str,
        config: &str,
        flag_text: &str,
    ) -> anyhow::Result<Self> {
        let value: Value = serde_json::from_str(config).context("in the plan's configuration")?;
        for key in TICK_ONLY {
            ensure!(
                value.get(key).is_none_or(Value::is_null),
                "a plan with {key} is the tick's only"
            );
        }
        // The spot check draws from the pages that the tick itself collected.
        ensure!(
            duty == Duty::Refill || value.get("spot_check").is_none_or(Value::is_null),
            "a plan with spot_check is collected by the tick only"
        );
        let controller: Controller =
            serde_json::from_value(value.clone()).context("in the plan's configuration")?;
        let c = &controller;
        ensure!(
            c.schema_version == 1 && c.source.as_deref() == Some("queue"),
            "the worker follows only a plan fed from the queue"
        );
        ensure!(
            c.plan == plan && c.app == app,
            "the configuration is of plan {} and app {}",
            c.plan,
            c.app
        );
        ensure!(
            c.app != "usnm_surya",
            "the worker follows container OCR only"
        );
        ensure!(
            [
                &c.env,
                &c.account,
                &c.image,
                &c.manifest,
                &c.scans_root,
                &c.manifests_root
            ]
            .into_iter()
            .all(|v| word(v))
                && !c.claim_queues.is_empty()
                && c.claim_queues.iter().all(|v| word(v))
                && !c.push_command.is_empty()
                && !c.step_command.is_empty(),
            "the plan's configuration has an empty or odd value"
        );
        ensure!(
            (1..=MAX_TICK_PAGES).contains(&c.batch_size)
                && c.max_pending >= 0
                && c.pages_per_host >= 0
                // A claim that ends within the hour is not exported.
                && (if duty == Duty::Refill { 2 } else { 1 }..=168).contains(&c.lease_hours),
            "the plan's configuration has a limit out of range"
        );
        ensure!(
            c.gold_onboarding
                .iter()
                .flatten()
                .all(|scope| scope.max_hosts.is_none_or(|n| (1..=100).contains(&n))),
            "gold_onboarding max_hosts is 1 to 100"
        );
        let units = c.pages_per_unit.values().chain(c.unit_pages_now.values());
        let largest = units.copied().max().unwrap_or(1);
        ensure!(
            c.pages_per_unit
                .values()
                .chain(c.unit_pages_now.values())
                .all(|n| (1..=32).contains(n))
                && (largest == 1 || c.bundle_app_version.is_some()),
            "pages per unit are 1 to 32, with bundle_app_version above 1"
        );
        if let Some(workers) = &c.earlier_workers {
            // The scheduler's rules: only bundles are pinned, and a version carries one image.
            let mut pins = BTreeMap::new();
            let once = workers
                .iter()
                .all(|w| pins.insert(&w.image, w.bundle_app_version).is_none());
            let now = c.bundle_app_version.unwrap_or_default();
            let same = pins.insert(&c.image, now).is_none_or(|pin| pin == now);
            let versions: BTreeSet<i64> = pins.values().copied().collect();
            ensure!(
                !workers.is_empty()
                    && pins.len() <= 8
                    && c.sends_bundles()
                    && once
                    && same
                    && versions.len() == pins.len()
                    && pins.iter().all(|(image, pin)| {
                        image_digest(image) && (1..=999_999_999).contains(pin)
                    }),
                "earlier_workers and the present worker are at most 8 images of a plan that sends \
                 bundles, each once and with its own bundle_app_version"
            );
        }
        ensure!(
            !c.column_cut || c.column_cut_app_version.is_some(),
            "column_cut needs column_cut_app_version"
        );
        ensure!(
            c.scan_in_place.is_empty() || c.scan_stage.is_some(),
            "scan_in_place needs scan_stage"
        );

        let flags = flags(flag_text)?;
        let has = |name: &str| flags.contains_key(name);
        let values = |name: &str| flags.get(name).cloned().unwrap_or_default();
        let (needed, steps): (&[&str], &[&str]) = match duty {
            Duty::Refill => (
                // The jobs that the worker gives up fail, and without --dead-letter-failed a
                // failed job stops the plan's tick.
                &[
                    "--batch-export",
                    "--batch-submit",
                    "--refill-worker",
                    "--dead-letter-failed",
                ],
                &["claim", "export"],
            ),
            Duty::Collect => (
                &["--batch-spool-out", "--batch-collect", "--collect-worker"],
                &["collect"],
            ),
        };
        for needed in needed.iter().chain(&["--ssh-reads", "--local-lock"]) {
            ensure!(has(needed), "the tick's flags have no {needed}");
        }
        for step in steps {
            ensure!(
                values("--onprem-handoff").iter().any(|v| v == *step),
                "the tick's flags have no --onprem-handoff {step}"
            );
        }
        // In the tick's own order.
        let status = if has("--server-status-file") {
            Status::File
        } else {
            values("--server-status-url")
                .pop()
                .or_else(|| c.server_status_url.clone())
                .map_or(Status::Unread, Status::Url)
        };
        let max_journals = whole(&flags, "--max-journals")?.unwrap_or(DEFAULT_MAX_JOURNALS);
        ensure!(
            (1..=MAX_JOURNALS_CEILING).contains(&max_journals),
            "--max-journals is out of range"
        );
        let journal_high = whole(&flags, "--journal-high-mark")?.unwrap_or(max_journals * 90 / 100);
        let journal_low = whole(&flags, "--journal-low-mark")?
            .unwrap_or((max_journals * 85 / 100).min(journal_high - 1));
        ensure!(
            0 < journal_low && journal_low < journal_high && journal_high <= max_journals,
            "the journal marks are out of order"
        );
        let refill_cap = whole(&flags, "--refill-cap")?.unwrap_or(c.batch_size);
        ensure!(
            (1..=MAX_TICK_PAGES).contains(&refill_cap),
            "--refill-cap is out of range"
        );
        ensure!(
            duty == Duty::Collect || refill_cap > 1,
            "--refill-cap is too small: the worker needs room for two pages, one of them for a refused job"
        );
        let explicit_global = whole(&flags, "--max-global-pending")?.or(c.max_global_pending);
        let explicit_high = whole(&flags, "--high-watermark")?.or(c.high_watermark);
        let explicit_low = whole(&flags, "--low-watermark")?.or(c.low_watermark);
        ensure!(
            explicit_low
                .is_none_or(|low| (0..=explicit_high.unwrap_or(c.max_pending)).contains(&low)),
            "the low mark is out of range"
        );
        let other_app_budget = whole(&flags, "--other-app-budget")?;
        // Without any of these the tick counts every app's work against the plan's high mark.
        ensure!(
            duty == Duty::Collect
                || status != Status::Unread
                || [explicit_low, explicit_high, explicit_global, other_app_budget]
                    .iter()
                    .any(Option::is_some),
            "a plan without --server-status-url, a mark or a global cap is refilled by the tick only"
        );
        let hard = whole(&flags, "--global-hard-cap")?;
        ensure!(
            hard.is_none() || other_app_budget.is_some(),
            "--global-hard-cap needs --other-app-budget"
        );
        let hard_cap = other_app_budget.map(|_| hard.unwrap_or(FEEDER_SLOTS));
        if let (Some(budget), Some(hard)) = (other_app_budget, hard_cap) {
            ensure!(
                (FEEDER_SLOTS..=MAX_GLOBAL_PENDING).contains(&hard)
                    && explicit_global.is_some_and(|cap| budget < cap.min(hard)),
                "--other-app-budget and the global caps don't fit together"
            );
        }
        ensure!(
            explicit_global.is_none_or(|cap| cap <= MAX_GLOBAL_PENDING),
            "--max-global-pending is out of range"
        );
        let step_lock_wait_secs = whole(&flags, "--step-lock-wait-secs")?.map(i64::unsigned_abs);
        ensure!(
            step_lock_wait_secs.is_none_or(|secs| secs <= MAX_STEP_LOCK_WAIT_SECS),
            "--step-lock-wait-secs is out of range"
        );
        // The tick's own, but a value it refuses would stop its renewals while the worker claims on.
        ensure!(
            whole(&flags, "--renew-batch")?.is_none_or(|n| RENEW_BATCH.contains(&n)),
            "--renew-batch is out of range"
        );
        let collect_parallel = whole(&flags, "--collect-parallel")?.unwrap_or(1);
        let collect_group_jobs = whole(&flags, "--collect-group-jobs")?;
        ensure!(
            (1..=8).contains(&collect_parallel)
                && collect_group_jobs.is_none_or(|jobs| (1..=100).contains(&jobs)),
            "--collect-parallel or --collect-group-jobs is out of range"
        );
        let mut siblings = Vec::new();
        for path in values("--check-state-dir") {
            let path = PathBuf::from(path);
            if !path.is_absolute() {
                bail!("--check-state-dir is not absolute");
            }
            siblings.push(path);
        }
        let skipped = values("--skip-claim-language");
        let languages = controller.claim_languages.as_ref().map(|own| {
            let mut all = own.clone();
            for more in values("--claim-language") {
                if !all.contains(&more) {
                    all.push(more);
                }
            }
            all.retain(|language| !skipped.contains(language));
            all
        });
        ensure!(
            languages
                .as_ref()
                .is_none_or(|all| !all.is_empty() && all.iter().all(|l| word(l))),
            "no language is left to claim"
        );
        ensure!(
            languages.is_some() || (skipped.is_empty() && values("--claim-language").is_empty()),
            "claim languages need claim_languages in the configuration"
        );
        Ok(Self {
            digest: digest(&value)?,
            status,
            max_journals,
            journal_high,
            journal_low,
            refill_cap,
            explicit_low,
            explicit_high,
            explicit_global,
            other_app_budget,
            hard_cap,
            refill_when_empty: has("--backlog-refill-when-empty"),
            refill_under: whole(&flags, "--backlog-refill-under")?.unwrap_or(0),
            refill_first_under: whole(&flags, "--refill-first-under")?,
            languages,
            export_together: has("--export-together"),
            skip_truncated: has("--skip-truncated-scans"),
            siblings,
            step_lock_wait_secs,
            // Empty for a plan that the tick refills: only the collect worker follows one.
            handover: values("--refill-worker").pop().unwrap_or_default().into(),
            drain: has("--drain"),
            collect_parallel,
            collect_group_jobs,
            controller,
        })
    }

    /// The most of the plan's pages in flight, for this many active computers.
    pub fn high(&self, active_hosts: i64) -> i64 {
        if active_hosts <= 0 {
            return 0;
        }
        self.explicit_high.unwrap_or_else(|| {
            self.controller
                .max_pending
                .min(active_hosts.saturating_mul(self.controller.pages_per_host))
        })
    }

    /// A refill begins at this many pages in flight or fewer, and goes on to `high`.
    pub fn low(&self, high: i64) -> i64 {
        self.explicit_low.map_or(high / 2, |low| low.min(high))
    }

    /// The most in flight for every plan together.
    pub fn global_cap(&self, high: i64) -> i64 {
        self.explicit_global.unwrap_or_else(|| {
            DEFAULT_MAX_GLOBAL_PENDING
                .max(high)
                .max(self.controller.max_pending)
        })
    }

    /// Room under the global caps that the worker leaves free for the tick's gold units. The tick
    /// issues none at a full cap, and a worker that refills all the time would keep it full.
    pub fn gold_room(&self) -> i64 {
        self.controller
            .gold_onboarding
            .iter()
            .flatten()
            .map(|scope| scope.max_hosts.unwrap_or(GOLD_MAX_HOSTS))
            .sum()
    }

    /// Pages in one unit from a queue. `unit_pages_now` goes before what the plan began with.
    pub fn unit_pages(&self, queue: &str) -> usize {
        let c = &self.controller;
        c.unit_pages_now
            .get(queue)
            .or_else(|| c.pages_per_unit.get(queue))
            .copied()
            .unwrap_or(1)
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    pub(crate) const FLAGS: &str =
        "# the plan's flags\n@kind main\n--batch-export --batch-submit\n\
        --ssh-reads --local-lock --onprem-handoff claim --onprem-handoff export\n\
        --refill-worker /var/lib/handover/plan-1.json --dead-letter-failed --max-global-pending 5000\n";

    pub(crate) fn config() -> Value {
        serde_json::json!({
            "schema_version": 1, "source": "queue", "plan": "plan-1", "env": "test",
            "account": "acct", "image": format!("sha256:{}", "a".repeat(64)),
            "manifest": "scan-manifest.jsonl", "scans_root": "/scans", "manifests_root": "/manifests",
            "batch_size": 100, "max_pending": 1000, "pages_per_host": 100,
            "push_command": ["push"], "step_command": ["step"], "scan_stage": "/stage",
            "claim_queues": ["ocr-bulk"], "lease_hours": 48,
            "pages_per_unit": {"ocr-bulk": 2}, "unit_pages_now": {"ocr-bulk": 3},
            "bundle_app_version": 7, "claim_languages": ["eng", "deu"], "note": "caf\u{e9} \u{1f600}\n",
        })
    }

    pub(crate) fn settings(config: &Value, more: &str) -> anyhow::Result<Settings> {
        Settings::parse(
            "plan-1",
            "usnm_ocr",
            &config.to_string(),
            &format!("{FLAGS}{more}"),
        )
    }

    /// A plan as the main one is set up. The names and paths are invented.
    pub(crate) fn main_config() -> Value {
        let digest = |c: &str| format!("sha256:{}", c.repeat(64));
        serde_json::json!({
            "schema_version": 1, "source": "queue", "plan": "plan-main", "env": "test",
            "account": "acct", "image": digest("a"),
            "manifest": "snapshots/1/manifest.parquet", "scans_root": "/scans",
            "manifests_root": "/manifests", "batch_size": 500, "max_pending": 1000,
            "pages_per_host": 100, "push_command": ["push"], "step_command": ["step"],
            "scan_stage": "/stage", "claim_queues": ["ocr-priority", "ocr-bulk"],
            "claim_languages": ["eng"], "lease_hours": 36, "retire_settled": "confirm",
            "pages_per_unit": {"ocr-bulk": 10, "ocr-priority": 3},
            "unit_pages_now": {"ocr-bulk": 32}, "bundle_app_version": 106,
            "gold_onboarding": [{"campaign": "campaign-1", "engine_base": digest("b"),
                "interval_minutes": 60, "language": "eng", "max_hosts": 10, "profile": "eng"}],
        })
    }

    pub(crate) const MAIN_FLAGS: &str = "--global-hard-cap 25000 --max-global-pending 24000 \
        --other-app-budget 2500 --low-watermark 90000 --high-watermark 100000 --refill-cap 6000 \
        --rest-journals --batch-submit --batch-spool-out --batch-collect --collect-parallel 8 \
        --onprem-handoff claim --onprem-handoff collect --onprem-handoff export \
        --dead-letter-failed --check-state-dir /state/one --check-state-dir /state/two \
        --check-state-dir /state/three --step-lock-wait-secs 1200 --local-lock --ssh-reads \
        --gold-refill-when-empty --backlog-refill-when-empty --claim-language yid \
        --claim-language ita --claim-language pol --claim-language spa --max-journals 150000 \
        --backlog-refill-under 12000 --batch-export --export-together --admission-wait-secs 1800 \
        --archive-dir /archive --skip-truncated-scans --collect-group-jobs 100 \
        --refill-first-under 3000 --collect-budget-secs 1200\n\
        --refill-worker /var/lib/handover/plan-main.json\n";

    pub(crate) fn main_settings(config: &Value) -> anyhow::Result<Settings> {
        Settings::parse("plan-main", "usnm_ocr", &config.to_string(), MAIN_FLAGS)
    }

    /// The collect worker's flags on a plan that the tick refills.
    pub(crate) const COLLECT_FLAGS: &str = "--batch-spool-out --batch-collect --ssh-reads \
        --local-lock --onprem-handoff collect --collect-worker\n";

    pub(crate) fn collecting(config: &Value, flags: &str) -> anyhow::Result<Settings> {
        Settings::collecting("plan-1", "usnm_ocr", &config.to_string(), flags)
    }

    #[test]
    fn a_plan_may_have_one_worker_or_both() {
        let s = collecting(&config(), COLLECT_FLAGS).unwrap();
        assert_eq!((s.collect_parallel, s.collect_group_jobs), (1, None));
        assert!(settings(&config(), "").is_ok());
        assert!(collecting(&config(), FLAGS).is_err());
        assert!(settings(&config(), COLLECT_FLAGS).is_ok());
        let main = main_config().to_string();
        let flags = format!("{MAIN_FLAGS}--collect-worker");
        let s = Settings::collecting("plan-main", "usnm_ocr", &main, &flags).unwrap();
        assert_eq!((s.collect_parallel, s.collect_group_jobs), (8, Some(100)));
        assert_eq!(s.digest, main_settings(&main_config()).unwrap().digest);
    }

    #[test]
    fn the_collect_worker_has_no_use_for_the_refills_smallest_limits() {
        let mut short = config();
        short["lease_hours"] = serde_json::json!(1);
        assert!(settings(&short, "").is_err());
        assert!(collecting(&short, COLLECT_FLAGS).is_ok());
        short["lease_hours"] = serde_json::json!(0);
        assert!(collecting(&short, COLLECT_FLAGS).is_err());
        // The tick checks the range of the last one only.
        assert!(settings(&config(), "--refill-cap -1 --refill-cap 10").is_ok());
        assert!(settings(&config(), "--refill-cap 10 --refill-cap -1").is_err());
        for (cap, collects) in [(1, true), (0, false)] {
            let flags = format!("--refill-cap {cap}");
            assert!(settings(&config(), &flags).is_err());
            let flags = format!("{COLLECT_FLAGS} {flags}");
            assert_eq!(collecting(&config(), &flags).is_ok(), collects, "{cap}");
        }
    }

    #[test]
    fn a_plan_the_collect_worker_does_not_follow_is_refused() {
        for needed in COLLECT_FLAGS
            .split(" --")
            .map(|f| f.trim_start_matches("--"))
        {
            let flags = COLLECT_FLAGS.replace(&format!("--{}", needed.trim()), "");
            assert!(collecting(&config(), &flags).is_err(), "{needed}");
        }
        for more in [
            "--collect-parallel 9",
            "--collect-group-jobs 101",
            "--new 1",
        ] {
            let flags = format!("{COLLECT_FLAGS}{more}");
            assert!(collecting(&config(), &flags).is_err(), "{more}");
        }
        for (key, value) in [
            ("spot_check", serde_json::json!({"share": 1})),
            ("native_hosts", serde_json::json!({})),
            ("source", serde_json::json!("pages")),
        ] {
            let mut config = config();
            config[key] = value;
            assert!(collecting(&config, COLLECT_FLAGS).is_err(), "{key}");
        }
    }

    /// The digest of the configuration as the tick loads it.
    fn ticks_digest(config: &Value) -> String {
        use std::io::Write;
        use std::process::{Command, Stdio};
        const LOAD: &str = "from pathlib import Path; import batch_scheduler as b; \
            print(b.digest(b.load_config(Path('/dev/stdin'))))";
        let scripts = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../boinc/scripts");
        let mut python = Command::new("python3")
            .args(["-c", LOAD])
            .env("PYTHONPATH", scripts)
            .env("PYTHONDONTWRITEBYTECODE", "1")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        let mut stdin = python.stdin.take().unwrap();
        stdin.write_all(config.to_string().as_bytes()).unwrap();
        drop(stdin);
        let out = python.wait_with_output().unwrap();
        assert!(
            out.status.success(),
            "{}",
            String::from_utf8_lossy(&out.stderr)
        );
        String::from_utf8(out.stdout).unwrap().trim().to_owned()
    }

    /// The tick loads the same configuration, and keeps the same digest of it.
    #[test]
    fn the_main_plan_is_followed() {
        let config = main_config();
        let s = main_settings(&config).unwrap();
        assert_eq!(s.digest, ticks_digest(&config));
        assert_eq!((s.high(5), s.low(100_000)), (100_000, 90_000));
        assert_eq!((s.global_cap(100_000), s.hard_cap), (24_000, Some(25_000)));
        assert_eq!((s.journal_high, s.journal_low), (135_000, 127_500));
        assert_eq!((s.refill_cap, s.step_lock_wait_secs), (6000, Some(1200)));
        assert_eq!(
            (s.unit_pages("ocr-bulk"), s.unit_pages("ocr-priority")),
            (32, 3)
        );
        assert_eq!(
            s.languages.as_ref().unwrap(),
            &["eng", "yid", "ita", "pol", "spa"]
        );
        assert_eq!(s.siblings.len(), 3);

        // Gold onboarding may come and go within the plan's life.
        for (gold, room) in [
            (Value::Null, 0),
            (serde_json::json!([]), 0),
            (
                serde_json::json!([{"language": "eng"}, {"max_hosts": 25}]),
                35,
            ),
        ] {
            let mut other = config.clone();
            other["gold_onboarding"] = gold;
            let other = main_settings(&other).unwrap();
            assert_eq!((other.gold_room(), &other.digest), (room, &s.digest));
        }
        for gold in [
            serde_json::json!({"max_hosts": 1}),
            serde_json::json!([{"max_hosts": 0}]),
            serde_json::json!([{"max_hosts": 101}]),
        ] {
            let mut other = config.clone();
            other["gold_onboarding"] = gold.clone();
            assert!(main_settings(&other).is_err(), "{gold}");
        }
    }

    #[test]
    fn the_flags_go_before_the_configuration() {
        let s = settings(&config(), "").unwrap();
        assert_eq!((s.high(0), s.high(3), s.high(99)), (0, 300, 1000));
        assert_eq!((s.global_cap(300), s.refill_cap), (5000, 100));
        assert_eq!((s.low(300), s.low(0)), (150, 0));
        let low = settings(&config(), "--low-watermark 200").unwrap();
        assert_eq!((low.low(300), low.low(100)), (200, 100));
        assert_eq!((s.journal_high, s.journal_low), (9000, 8500));
        assert_eq!(
            (s.unit_pages("ocr-bulk"), s.unit_pages("ocr-priority")),
            (3, 1)
        );
        let s = settings(
            &config(),
            "--high-watermark=2000 --refill-cap 50 --other-app-budget 100\n\
             --max-journals 120000 --skip-claim-language deu --claim-language fra --drain",
        )
        .unwrap();
        assert_eq!(
            (s.high(3), s.refill_cap, s.hard_cap),
            (2000, 50, Some(4096))
        );
        assert_eq!((s.journal_high, s.journal_low), (108_000, 102_000));
        assert_eq!(s.languages.unwrap(), ["eng", "fra"]);
        assert!(s.drain);
    }

    #[test]
    fn the_counts_come_from_where_the_tick_reads_them() {
        let url = |url: &str| Status::Url(url.into());
        for (configured, flags, expected) in [
            (None, "", Status::Unread),
            (Some("https://a"), "", url("https://a")),
            (
                Some("https://a"),
                "--server-status-url https://b",
                url("https://b"),
            ),
            (
                None,
                "--server-status-url https://b --server-status-file /c",
                Status::File,
            ),
        ] {
            let mut config = config();
            if let Some(configured) = configured {
                config["server_status_url"] = configured.into();
            }
            assert_eq!(settings(&config, flags).unwrap().status, expected);
        }
    }

    /// Without it the tick stops at a job that was given up.
    #[test]
    fn a_plan_whose_tick_keeps_failed_claims_is_refused() {
        let flags = FLAGS.replace("--dead-letter-failed", "");
        let parsed = Settings::parse("plan-1", "usnm_ocr", &config().to_string(), &flags);
        let error = format!("{:#}", parsed.unwrap_err());
        assert!(error.contains("--dead-letter-failed"), "{error}");
    }

    #[test]
    fn a_plan_the_worker_does_not_follow_is_refused() {
        let past_ceiling = format!("--max-journals {}", MAX_JOURNALS_CEILING + 1);
        let past_turn = format!("--refill-cap {}", MAX_TICK_PAGES + 1);
        for more in [
            "--new-limit 3",
            "--refill-cap",
            "--refill-cap 0",
            "--refill-cap 1",
            &past_turn,
            "--global-hard-cap 5000",
            "--other-app-budget 5000",
            "--journal-high-mark 10 --journal-low-mark 10",
            &past_ceiling,
            "--claim-language x,y",
            "--low-watermark 1001",
            "--low-watermark 6 --high-watermark 5",
            "--check-state-dir here",
            "--step-lock-wait-secs 1201",
            "--renew-batch 99",
            "--renew-batch 501",
            "--renew-batch abc",
            "--renew-batch abc --renew-batch 100",
        ] {
            assert!(settings(&config(), more).is_err(), "{more}");
        }
        for (key, value) in [
            ("source", serde_json::json!("pages")),
            ("native_hosts", serde_json::json!({})),
            ("cohort", serde_json::json!({"a": 1})),
            ("cohorts", serde_json::json!({"a": {}})),
            ("lease_hours", serde_json::json!(1)),
            ("reread_list_sha256", serde_json::json!("x")),
            ("plan", serde_json::json!("plan-2")),
            ("app", serde_json::json!("other")),
            ("bundle_app_version", Value::Null),
            ("claim_queues", serde_json::json!([])),
            ("column_cut", serde_json::json!(true)),
        ] {
            let mut config = config();
            config[key] = value;
            assert!(settings(&config, "").is_err(), "{key}");
        }
        for needed in [
            "--batch-export",
            "--local-lock",
            "--onprem-handoff claim",
            "--max-global-pending 5000",
        ] {
            let flags = FLAGS.replace(needed, "");
            assert!(
                Settings::parse("plan-1", "usnm_ocr", &config().to_string(), &flags).is_err(),
                "{needed}"
            );
        }
    }

    /// A plan that changes its worker, forward or back, stays the plan it was.
    #[test]
    fn a_changed_worker_keeps_the_plans_digest() {
        let before = main_config();
        let old = serde_json::json!({"image": before["image"], "bundle_app_version": 106});
        let new = serde_json::json!({
            "image": format!("sha256:{}", "c".repeat(64)), "bundle_app_version": 114,
        });
        let with = |now: &Value, earlier: Value| {
            let mut config = before.clone();
            config["image"] = now["image"].clone();
            config["bundle_app_version"] = now["bundle_app_version"].clone();
            config["earlier_workers"] = earlier;
            config
        };
        let forward = with(&new, serde_json::json!([old]));
        let back = with(&old, serde_json::json!([old, new]));
        for config in [&forward, &back] {
            assert_eq!(digest(config).unwrap(), digest(&before).unwrap());
            assert_eq!(ticks_digest(config), ticks_digest(&before));
            assert_eq!(digest(config).unwrap(), ticks_digest(config));
        }
        let read = |config: &Value| {
            Settings::parse("plan-main", "usnm_ocr", &config.to_string(), MAIN_FLAGS)
        };
        let c = read(&forward).unwrap().controller;
        for (worker, pin) in [(&old, 106), (&new, 114)] {
            let image = worker["image"].as_str();
            assert!(c.has_image(image));
            assert_eq!(c.pin(image), Some(pin));
        }
        assert!(!c.has_image(Some("sha256:other")) && !c.has_image(None));
        assert_eq!(
            read(&back).unwrap().controller.pin(new["image"].as_str()),
            Some(114)
        );
        let mut other_pin = new.clone();
        other_pin["bundle_app_version"] = serde_json::json!(113);
        for earlier in [
            serde_json::json!([old, old]),
            serde_json::json!([other_pin]),
            serde_json::json!([{"image": old["image"]}]),
            serde_json::json!([{"image": old["image"], "bundle_app_version": 0}]),
            serde_json::json!([{"image": old["image"], "bundle_app_version": 1_000_000_000}]),
            serde_json::json!([{"image": old["image"], "bundle_app_version": 114}]),
            serde_json::json!([{"image": "x", "bundle_app_version": 106}]),
            serde_json::json!([]),
            Value::Null,
        ] {
            assert!(read(&with(&new, earlier.clone())).is_err(), "{earlier}");
        }
        // Eight workers with the present one, so that the list for going back holds them all.
        let many = |n: i64| -> Value {
            (1..=n)
                .map(|n| serde_json::json!({"image": format!("sha256:{n:064x}"), "bundle_app_version": n}))
                .collect()
        };
        assert!(read(&with(&new, many(7))).is_ok());
        assert!(read(&with(&new, many(8))).is_err());
        // The digest doesn't cover the present worker, so it is looked at too.
        for (image, pin) in [("x", 114), (new["image"].as_str().unwrap(), 0)] {
            let now = serde_json::json!({"image": image, "bundle_app_version": pin});
            assert!(
                read(&with(&now, serde_json::json!([old]))).is_err(),
                "{now}"
            );
        }
        let mut alone = forward.clone();
        alone["pages_per_unit"] = serde_json::json!({"ocr-bulk": 1});
        assert!(read(&alone).is_err());
    }

    #[test]
    fn the_digest_is_the_ticks() {
        let config = config();
        let scripts = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../boinc/scripts");
        let out = std::process::Command::new("python3")
            .args(["-c", "import json,sys; import batch_scheduler as b; c=json.loads(sys.argv[1]); c['pages']=[]; print(b.digest(c))"])
            .arg(config.to_string())
            .env("PYTHONPATH", scripts)
            .env("PYTHONDONTWRITEBYTECODE", "1")
            .output()
            .unwrap();
        assert!(
            out.status.success(),
            "{}",
            String::from_utf8_lossy(&out.stderr)
        );
        assert_eq!(
            digest(&config).unwrap(),
            String::from_utf8(out.stdout).unwrap().trim()
        );
    }
}
