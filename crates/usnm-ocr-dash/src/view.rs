//! What the page and `/api/*.json` show, worked out from the state.

use std::collections::{BTreeMap, HashSet};

use chrono::{DateTime, Duration, Utc};
use serde::Serialize;
use usnm_ocr_contract::status::{Completion, Dataset, InFlight, Outcomes, Pool, QueueStats};

use crate::fetch::{
    BulkStatus, FailureLine, Fetch, FetchStatus, PacerState, PublishStatus, QueuedManifest, Tally,
    Watched, GROUPS,
};
use crate::hosts::Hosts;
use crate::nodes::Nodes;
use crate::sset::{SsetStatus, Ssets};

/// Settings that shape the view.
#[derive(Debug, Clone, Default)]
pub struct Settings {
    pub feed_health_path: Option<std::path::PathBuf>,
    /// The language table (`scripts/corpus/language_reads.py`), read-only.
    pub languages_path: Option<std::path::PathBuf>,
    /// Guests whose names start with this are shown.
    pub guest_prefix: String,
    /// Rows in each "what's next" list and each node's latest pages.
    pub next_n: usize,
    /// The Azure workbook for the nodes, for what only Azure has.
    pub workbook_url: Option<String>,
    /// Seconds between the page's refreshes.
    pub refresh_secs: u64,
}

#[derive(Debug, Serialize)]
pub struct View {
    pub feed: crate::feed::FeedView,
    pub pipeline: crate::pipeline::PipelineView,
    pub throughput: crate::throughput::ThroughputView,
    pub boinc_week: crate::boinc_week::WeekView,
    pub languages: crate::languages::LanguagesView,
    pub generated_at: DateTime<Utc>,
    pub refresh_secs: u64,
    /// While the dashboard's first read of the fetcher's files after a
    /// start is under way, how far it has got; null once it is over.
    pub warming: Option<crate::fetch::Warming>,
    pub hosts: Vec<HostView>,
    pub fetch: FetchView,
    pub nodes: Vec<NodeView>,
    pub serial_set: Vec<SsetView>,
    pub next: NextView,
    pub ocred: OcredView,
    pub azure: AzureView,
    /// Redacted for the public listener ([`crate::public::redact`]).
    #[serde(skip)]
    pub public: bool,
}

#[derive(Debug, Serialize)]
pub struct HostView {
    pub name: String,
    pub received: Option<DateTime<Utc>>,
    pub collected_at: Option<DateTime<Utc>>,
    pub age_secs: Option<i64>,
    pub error: Option<String>,
    pub cpu_pct: f64,
    pub cpus: u32,
    pub load: Vec<f64>,
    pub mem_used: u64,
    pub mem_total: u64,
    pub uptime_secs: u64,
    pub pools: Vec<Pool>,
    pub datasets: Vec<Dataset>,
    pub guests: Vec<GuestView>,
}

#[derive(Debug, Serialize)]
pub struct GuestView {
    pub vmid: u32,
    pub kind: String,
    pub name: String,
    pub status: String,
    /// Of the guest's CPUs.
    pub cpu_pct: f64,
    pub cpus: f64,
    pub mem: u64,
    pub maxmem: u64,
    pub uptime_secs: u64,
}

#[derive(Debug, Serialize)]
pub struct Rate {
    pub pages: u64,
    pub bytes: u64,
    pub pages_per_hour: f64,
    pub mb_per_s: f64,
}

#[derive(Debug, Serialize)]
pub struct SetView {
    pub name: &'static str,
    pub total: u64,
    pub fetched: u64,
    pub bytes: u64,
}

#[derive(Debug, Serialize)]
pub struct GroupView {
    pub n: u8,
    pub name: &'static str,
    pub total: u64,
    pub fetched: u64,
    pub bytes: u64,
    pub current: bool,
    /// Until the fetch finishes this group, at the last hour's rate.
    pub eta_secs: Option<u64>,
}

/// The fetch queue, summed over its manifests.
#[derive(Debug, Default, Serialize)]
pub struct QueueSummary {
    pub manifests: usize,
    pub queued: usize,
    pub fetching: usize,
    pub cooling: usize,
    pub fetched: usize,
    /// Pages in all of them, and of those in the index.
    pub pages: u64,
    pub pages_fetched: u64,
    /// Pages not yet fetched in manifests the queue will run (queued,
    /// fetching or cooling).
    pub pages_left: u64,
}

/// A JSON file the dashboard reads, if it is configured.
#[derive(Debug, Serialize)]
pub struct FileView<T> {
    pub configured: bool,
    pub value: Option<T>,
    pub error: Option<String>,
    pub modified: Option<DateTime<Utc>>,
}

impl<T: Clone> FileView<T> {
    fn of(w: &Watched<T>) -> Self {
        FileView {
            configured: w.path.is_some(),
            value: w.value.clone(),
            error: w.error.clone(),
            modified: w.modified,
        }
    }
}

#[derive(Debug, Serialize)]
pub struct FetchView {
    /// The fetcher's current (or last) run: one manifest.
    pub status: Option<FetchStatus>,
    pub status_error: Option<String>,
    /// What the fetcher is doing: `running`, `idle` (status done and the
    /// queue empty), `queued` (manifests waiting, no fresh status), or
    /// `unknown`.
    pub activity: &'static str,
    /// The plan shown by set and group, and whether it is pinned.
    pub plan: Option<String>,
    pub plan_pinned: bool,
    pub plan_error: Option<String>,
    /// Every page fetched, by any run, from the index.
    pub total: Tally,
    pub index_error: Option<String>,
    pub queue: Vec<QueuedManifest>,
    pub queue_summary: QueueSummary,
    pub queue_configured: bool,
    pub queue_error: Option<String>,
    pub bulk: FileView<BulkStatus>,
    pub pacer: FileView<PacerState>,
    pub publish: FileView<PublishStatus>,
    pub sets: Vec<SetView>,
    pub groups: Vec<GroupView>,
    pub last_hour: Rate,
    pub last_day: Rate,
    pub holds_last_hour: usize,
    pub holds_last_day: usize,
    /// Holds come from the fetcher's counter, or from watching its status.
    pub holds_counted: bool,
    pub failures_last_hour: usize,
    pub failures_last_day: usize,
    pub dead_pages: usize,
    /// Pages skipped while loc.gov can't serve their issue's item, in a
    /// manifest the queue will run again.
    pub cooling_pages: usize,
    /// The same, in no such manifest: asked for again only if queued again.
    pub cooling_unqueued: usize,
    pub recent_failures: Vec<FailureLine>,
    pub keep_eta_secs: Option<u64>,
}

#[derive(Debug, Serialize)]
pub struct NodeView {
    pub name: String,
    pub url: String,
    pub ok: bool,
    pub last_ok: Option<DateTime<Utc>>,
    pub error: Option<String>,
    pub node_id: String,
    pub version: String,
    pub engine: String,
    pub engine_version: String,
    pub models: Vec<String>,
    pub routes: BTreeMap<String, String>,
    pub concurrency: u32,
    pub scan_cache_url: Option<String>,
    pub loc_hold_secs: Option<u64>,
    pub in_flight: Vec<InFlight>,
    pub last_hour: Outcomes,
    pub last_day: Outcomes,
    pub pages_per_min: f64,
    /// Pages done in the last hour.
    pub pages_per_hour: u64,
    /// `working`, `idle` (nothing in flight, no page for [`IDLE_AFTER`]),
    /// `no status`, or `retired` (no answer for [`RETIRED_AFTER`]). Without
    /// a fresh status its rates and pages in flight are left empty.
    pub state: &'static str,
    pub started_at: Option<DateTime<Utc>>,
    /// By the worker's own clock.
    pub uptime_secs: Option<u64>,
    /// When the latest page finished OK.
    pub last_page_at: Option<DateTime<Utc>>,
}

/// A worker with nothing in flight and no page done for this long is idle.
pub const IDLE_AFTER: Duration = Duration::minutes(10);
/// A worker that hasn't answered for this long is shown as retired: OCR
/// runs through BOINC now (#1053), so a direct worker isn't expected back.
pub const RETIRED_AFTER: Duration = Duration::days(1);
/// A fetcher status older than this isn't the fetcher's current activity.
pub const FETCH_FRESH_SECS: i64 = 900;
/// A Serial Set status older than this is marked stale (it is pushed every
/// ten minutes).
pub const SSET_FRESH: Duration = Duration::minutes(25);

#[derive(Debug, Clone, Serialize)]
pub struct SsetView {
    pub name: String,
    pub received: DateTime<Utc>,
    pub age_secs: i64,
    pub stale: bool,
    /// `finished`, `running`, or systemd's word for the unit; `unknown`
    /// once the status is stale.
    pub state: String,
    pub status: SsetStatus,
    /// Curated, empty and incomplete volumes.
    pub done: u64,
}

#[derive(Debug, Serialize)]
pub struct NextRow {
    pub doc_id: String,
    pub lang: String,
    /// The queued manifest it is in.
    pub manifest: String,
}

#[derive(Debug, Serialize)]
pub struct NextView {
    /// Pages of the queued manifests not yet fetched, in the queue's order.
    pub to_fetch: Vec<NextRow>,
    pub seed_plan: Option<BTreeMap<String, String>>,
}

#[derive(Debug, Serialize)]
pub struct NodeLatest {
    pub node: String,
    pub rows: Vec<Completion>,
}

#[derive(Debug, Serialize)]
pub struct OcredView {
    /// Pages in the journals copied here from the direct queue workers,
    /// configured or retired (#1053), and the newest page's time.
    pub pages: u64,
    pub journals: Vec<String>,
    pub last_at: Option<DateTime<Utc>>,
    pub by_language: Vec<(String, u64)>,
    pub by_engine: Vec<(String, u64)>,
    pub latest: Vec<NodeLatest>,
    pub workbook_url: Option<String>,
}

#[derive(Debug, Serialize)]
pub struct AzureView {
    /// The queues as the node that looked last saw them, its dead letters
    /// joined with the other nodes' (by message id).
    pub queues: Option<QueueStats>,
    /// The node whose counts these are.
    pub queues_from: Option<String>,
    /// The look is older than [`QUEUES_FRESH`].
    pub queues_stale: bool,
    pub queues_error: Option<String>,
    pub queues_metrics_only: bool,
    pub queues_note: &'static str,
    pub imports: &'static str,
    pub workbook_url: Option<String>,
}

/// A node counts for the queues only if it answered this recently.
pub const NODE_FRESH: Duration = Duration::minutes(3);
/// A look at the queues older than this is marked stale.
pub const QUEUES_FRESH: Duration = Duration::minutes(5);

/// The fetcher's status says what it is doing now. A plan that can't be
/// read doesn't change that: the plan is only what the sets are counted
/// against.
pub fn fetch_status_fresh(v: &View) -> bool {
    v.fetch.status_error.is_none() && status_fresh(v.fetch.status.as_ref(), v.generated_at)
}

fn status_fresh(s: Option<&FetchStatus>, now: DateTime<Utc>) -> bool {
    s.is_some_and(|s| {
        DateTime::parse_from_rfc3339(&s.updated_at).is_ok_and(|at| {
            (0..=FETCH_FRESH_SECS).contains(&(now - at.with_timezone(&Utc)).num_seconds())
        })
    })
}

pub fn node_status_fresh(n: &NodeView, now: DateTime<Utc>) -> bool {
    n.ok && n.last_ok.is_some_and(|at| now - at <= NODE_FRESH)
}

/// Where the queues come from (12 §12.2.5).
pub const QUEUES_NOTE: &str = "Queue lengths came from the direct queue workers' status ports, and those workers \
are retired (#1053): this panel shows a count only while a configured worker still reports one. The OCR queues are \
now on-prem (PostgreSQL and pgmq, ADR-0025); configure the read-only dash_reader metrics source to observe them.";

/// The freshest look at the queues among the nodes, with every node's
/// dead letters joined.
pub fn merge_queues(nodes: &Nodes, now: DateTime<Utc>) -> (Option<QueueStats>, Option<String>) {
    let mut looks: Vec<(&str, &QueueStats)> = nodes
        .nodes
        .iter()
        // Only nodes answering now, so an offline node's old dead
        // letters don't linger.
        .filter(|n| n.error.is_none() && n.last_ok.is_some_and(|t| now - t <= NODE_FRESH))
        .filter_map(|n| Some((n.name.as_str(), n.status.as_ref()?.queues.as_ref()?)))
        .collect();
    looks.sort_by_key(|(_, q)| std::cmp::Reverse(q.checked_at));
    let Some((from, first)) = looks.first() else {
        return (None, None);
    };
    let mut q = (*first).clone();
    let mut seen: HashSet<String> = q
        .dead_letters
        .iter()
        .map(|d| d.message_id.clone())
        .collect();
    for (_, other) in &looks[1..] {
        for d in &other.dead_letters {
            if d.message_id.is_empty() || seen.insert(d.message_id.clone()) {
                q.dead_letters.push(d.clone());
            }
        }
    }
    // Oldest first, across nodes.
    q.dead_letters.sort_by(|a, b| a.at.cmp(&b.at));
    (Some(q), Some((*from).to_owned()))
}

/// Why imports aren't shown.
pub const IMPORTS_NOTE: &str =
    "ocr-sync's import counts are in the step throughput panel. The damage of our text against \
LoC's is in the curated store, which nothing on the LAN can read without a new grant.";

fn rate(t: Tally, secs: f64) -> Rate {
    Rate {
        pages: t.pages,
        bytes: t.bytes,
        pages_per_hour: (t.pages as f64 * 3600.0 / secs * 10.0).round() / 10.0,
        mb_per_s: (t.bytes as f64 / secs / 1e6 * 100.0).round() / 100.0,
    }
}

fn fetch_view(f: &mut Fetch, now: DateTime<Utc>) -> FetchView {
    let hour = rate(f.since(now - Duration::hours(1)), 3600.0);
    let day = rate(f.since(now - Duration::days(1)), 86400.0);
    let per_hour = if hour.pages > 0 {
        hour.pages_per_hour
    } else {
        day.pages_per_hour
    };
    let eta = |left: u64| (per_hour > 0.0).then_some((left as f64 / per_hour * 3600.0) as u64);
    let current = f.current_group();
    let mut groups = Vec::new();
    let mut sets = Vec::new();
    let mut keep_eta = None;
    if let Some(plan) = &f.plan {
        let mut left_so_far = 0;
        for (i, name) in GROUPS.iter().enumerate() {
            let total = plan.group_pages[i];
            let t = f.groups[i];
            let left = total.saturating_sub(t.pages);
            left_so_far += left;
            groups.push(GroupView {
                n: i as u8,
                name,
                total,
                fetched: t.pages,
                bytes: t.bytes,
                current: current == Some(i as u8),
                eta_secs: if left == 0 { None } else { eta(left_so_far) },
            });
        }
        keep_eta = eta(left_so_far);
        let kept: Tally = f.groups.iter().fold(Tally::default(), |a, t| Tally {
            pages: a.pages + t.pages,
            bytes: a.bytes + t.bytes,
        });
        sets.push(SetView {
            name: "keep",
            total: plan.keep.len() as u64,
            fetched: kept.pages,
            bytes: kept.bytes,
        });
        sets.push(SetView {
            name: "buffer",
            total: plan.buffer_pages,
            fetched: f.buffer.pages,
            bytes: f.buffer.bytes,
        });
    }
    let queue = f.queue(now);
    let mut qs = QueueSummary {
        manifests: queue.len(),
        ..QueueSummary::default()
    };
    for m in &queue {
        match m.state {
            "queued" => qs.queued += 1,
            "fetching" => qs.fetching += 1,
            "cooling" => qs.cooling += 1,
            _ => qs.fetched += 1,
        }
        qs.pages += m.pages;
        qs.pages_fetched += m.fetched;
        if m.state != "fetched" {
            qs.pages_left += m.pages.saturating_sub(m.fetched);
        }
    }
    let fresh = f.status_error.is_none() && status_fresh(f.status.as_ref(), now);
    let state = f.status.as_ref().map(|s| s.state.as_str());
    // Until the first poll is over the totals are short, as with a manifest
    // that can't be read.
    let queue_error = f.queue_error.clone().or_else(|| f.warming_note());
    let activity = if fresh && state != Some("done") {
        "running"
    } else if f.manifests.is_none() || queue_error.is_some() {
        if fresh {
            "idle"
        } else {
            "unknown"
        }
    } else if qs.queued + qs.fetching > 0 {
        "queued"
    } else if state.is_some_and(|s| s == "done") || f.status.is_none() {
        // The queue sleeps without rewriting the status, so a done status
        // goes on being the latest one while there's nothing to fetch.
        "idle"
    } else {
        "unknown"
    };
    let (cooling_pages, cooling_unqueued) = f.cooling_pages();
    FetchView {
        status: f.status.clone(),
        status_error: f.status_error.clone(),
        activity,
        plan: f.plan.as_ref().map(|p| p.path.display().to_string()),
        plan_pinned: f.manifest.is_some(),
        plan_error: f.plan_error.clone(),
        total: f.total,
        index_error: f.index_error.clone(),
        queue,
        queue_summary: qs,
        queue_configured: f.manifests.is_some(),
        queue_error,
        bulk: FileView::of(&f.bulk),
        pacer: FileView::of(&f.pacer),
        publish: FileView::of(&f.publish),
        sets,
        groups,
        last_hour: hour,
        last_day: day,
        holds_last_hour: f.holds_since(now - Duration::hours(1)),
        holds_last_day: f.holds_since(now - Duration::days(1)),
        holds_counted: f.status.as_ref().is_some_and(|s| s.loc_holds.is_some()),
        failures_last_hour: f.failures_since(now - Duration::hours(1)),
        failures_last_day: f.failures_since(now - Duration::days(1)),
        dead_pages: f.dead.len(),
        cooling_pages,
        cooling_unqueued,
        recent_failures: f
            .failures
            .iter()
            .rev()
            .take(15)
            .map(|e| FailureLine {
                recovered_at: f.fetched_after(&e.doc_id, e.at),
                ..e.clone()
            })
            .collect(),
        keep_eta_secs: keep_eta,
    }
}

fn host_views(h: &Hosts, s: &Settings, now: DateTime<Utc>) -> Vec<HostView> {
    h.by_name
        .iter()
        .map(|(name, host)| {
            let st = host.stats.clone().unwrap_or_default();
            HostView {
                name: name.clone(),
                received: host.received,
                collected_at: host.stats.as_ref().map(|st| st.collected_at),
                // From when the host collected them, so a stopped timer
                // shows even while its last file is read again and again.
                age_secs: host
                    .stats
                    .as_ref()
                    .map(|st| (now - st.collected_at).num_seconds()),
                error: host.error.clone(),
                cpu_pct: (st.node.cpu * 1000.0).round() / 10.0,
                cpus: st.node.cpuinfo.cpus,
                load: st
                    .node
                    .loadavg
                    .iter()
                    .filter_map(|l| l.parse().ok())
                    .collect(),
                mem_used: st.node.memory.used,
                mem_total: st.node.memory.total,
                uptime_secs: st.node.uptime,
                pools: st.pools.clone(),
                datasets: st.datasets.clone(),
                guests: st
                    .resources
                    .iter()
                    .filter(|g| g.node == st.host && g.name.starts_with(&s.guest_prefix))
                    .map(|g| GuestView {
                        vmid: g.vmid,
                        kind: g.kind.clone(),
                        name: g.name.clone(),
                        status: g.status.clone(),
                        cpu_pct: (g.cpu * 1000.0).round() / 10.0,
                        cpus: g.maxcpu,
                        mem: g.mem,
                        maxmem: g.maxmem,
                        uptime_secs: g.uptime,
                    })
                    .collect(),
            }
        })
        .collect()
}

/// The whole view.
pub fn build(
    fetch: &mut Fetch,
    nodes: &Nodes,
    hosts: &Hosts,
    ssets: &Ssets,
    seed_plan: Option<BTreeMap<String, String>>,
    s: &Settings,
    now: DateTime<Utc>,
) -> View {
    let fv = fetch_view(fetch, now);
    let to_fetch: Vec<NextRow> = fetch
        .next_queued(s.next_n)
        .into_iter()
        .map(|(manifest, doc_id, lang)| NextRow {
            doc_id,
            lang,
            manifest,
        })
        .collect();
    let mut by_language: BTreeMap<&str, u64> = BTreeMap::new();
    let mut by_engine: BTreeMap<&str, u64> = BTreeMap::new();
    for o in nodes.ocred.values() {
        *by_language
            .entry(&nodes.names[o.language as usize])
            .or_default() += 1;
        *by_engine
            .entry(&nodes.names[o.engine as usize])
            .or_default() += 1;
    }
    let sorted = |m: BTreeMap<&str, u64>| {
        let mut v: Vec<(String, u64)> = m.into_iter().map(|(k, n)| (k.to_owned(), n)).collect();
        v.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.cmp(&b.0)));
        v
    };
    // Each node's latest pages: from its status while it answers (failures
    // too), else the pages OCRed copied here.
    let latest = nodes
        .nodes
        .iter()
        .map(|n| NodeLatest {
            node: n.name.clone(),
            rows: match &n.status {
                Some(st) => st.recent.iter().take(s.next_n).cloned().collect(),
                None => n.latest.iter().rev().take(s.next_n).cloned().collect(),
            },
        })
        .collect();
    let node_views = nodes
        .nodes
        .iter()
        .map(|n| {
            let ok = n.error.is_none() && n.status.is_some();
            let fresh = ok && n.last_ok.is_some_and(|at| now - at <= NODE_FRESH);
            // An old status's counters and pages in flight aren't current:
            // only its identity is shown.
            let mut st = n.status.clone().unwrap_or_default();
            if !fresh {
                st.in_flight.clear();
                st.last_hour = Outcomes::default();
                st.last_day = Outcomes::default();
                st.recent.clear();
            }
            let retired = n.last_ok.is_none_or(|at| now - at > RETIRED_AFTER);
            // The status's recent list is bounded and starts empty after a
            // restart; the pages copied here (`latest`) outlast both.
            let last_page_at = st
                .recent
                .iter()
                .chain(n.latest.iter())
                .filter(|c| c.outcome == "done")
                .map(|c| c.finished_at)
                .max();
            let busy =
                !st.in_flight.is_empty() || last_page_at.is_some_and(|t| st.now - t <= IDLE_AFTER);
            NodeView {
                name: n.name.clone(),
                url: n.url.clone(),
                ok,
                state: match (fresh, busy) {
                    (false, _) if retired => "retired",
                    (false, _) => "no status",
                    (true, true) => "working",
                    (true, false) => "idle",
                },
                started_at: n.status.as_ref().map(|s| s.started_at),
                uptime_secs: n
                    .status
                    .as_ref()
                    .map(|s| (s.now - s.started_at).num_seconds().max(0) as u64),
                last_page_at,
                pages_per_hour: st.last_hour.done,
                last_ok: n.last_ok,
                error: n.error.clone(),
                node_id: st.node_id,
                version: st.version,
                engine: st.engine,
                engine_version: st.engine_version,
                models: st.models,
                routes: st.routes,
                concurrency: st.concurrency,
                scan_cache_url: st.scan_cache_url,
                loc_hold_secs: st.loc_hold_secs,
                in_flight: st.in_flight,
                pages_per_min: (st.last_hour.done as f64 / 60.0 * 100.0).round() / 100.0,
                last_hour: st.last_hour,
                last_day: st.last_day,
            }
        })
        .collect();
    let queues = merge_queues(nodes, now);
    View {
        feed: crate::feed::FeedView::default(),
        pipeline: crate::pipeline::PipelineView::default(),
        throughput: crate::throughput::ThroughputView::default(),
        boinc_week: crate::boinc_week::WeekView::default(),
        languages: crate::languages::LanguagesView::default(),
        generated_at: now,
        refresh_secs: s.refresh_secs,
        warming: fetch.warming.clone(),
        hosts: host_views(hosts, s, now),
        fetch: fv,
        nodes: node_views,
        serial_set: ssets
            .by_name
            .iter()
            .map(|(name, s)| {
                let st = &s.status;
                let stale = now - s.received > SSET_FRESH;
                SsetView {
                    name: name.clone(),
                    received: s.received,
                    age_secs: (now - s.received).num_seconds(),
                    stale,
                    state: if st.finished {
                        "finished".to_owned()
                    } else if stale {
                        // Its node may be gone: what it last said isn't
                        // what it is doing.
                        "unknown".to_owned()
                    } else if st.active == "active" {
                        "running".to_owned()
                    } else {
                        st.active.clone()
                    },
                    done: st.curated + st.empty + st.incomplete,
                    status: st.clone(),
                }
            })
            .collect(),
        next: NextView {
            to_fetch,
            seed_plan,
        },
        ocred: OcredView {
            pages: nodes.ocred.len() as u64,
            journals: nodes.journals.clone(),
            last_at: nodes.last_at,
            by_language: sorted(by_language),
            by_engine: sorted(by_engine),
            latest,
            workbook_url: s.workbook_url.clone(),
        },
        azure: AzureView {
            queues_stale: queues
                .0
                .as_ref()
                .is_some_and(|q| now - q.checked_at > QUEUES_FRESH),
            queues: queues.0,
            queues_from: queues.1,
            queues_error: None,
            queues_metrics_only: false,
            queues_note: QUEUES_NOTE,
            imports: IMPORTS_NOTE,
            workbook_url: s.workbook_url.clone(),
        },
        public: false,
    }
}

/// A seed plan file: a flat JSON object, shown as it is (keys up to 64
/// characters, values up to 200).
pub fn read_seed_plan(bytes: &[u8]) -> anyhow::Result<BTreeMap<String, String>> {
    anyhow::ensure!(bytes.len() <= 64 * 1024, "the seed plan is over 64 KB");
    let v: serde_json::Map<String, serde_json::Value> = serde_json::from_slice(bytes)?;
    Ok(v.into_iter()
        .take(100)
        .map(|(k, v)| {
            let v = match v {
                serde_json::Value::String(s) => s,
                other => other.to_string(),
            };
            (k.chars().take(64).collect(), v.chars().take(200).collect())
        })
        .collect())
}

#[cfg(test)]
mod tests {
    use super::*;
    use usnm_ocr_contract::status::HostStats;

    #[test]
    fn a_failure_shows_when_its_page_was_fetched_after_it() {
        let dir = tempfile::tempdir().unwrap();
        let failure = |id: &str| {
            format!(
                "{{\"doc_id\":\"{id}\",\"kind\":\"transient\",\"error\":\"e\",\"at\":\"2026-11-03T14:18:07Z\"}}\n"
            )
        };
        std::fs::write(
            dir.path().join("failures-full.jsonl"),
            failure("a") + &failure("b") + &failure("c"),
        )
        .unwrap();
        // `a` again after it failed, `b` only before, `c` never.
        std::fs::write(
            dir.path().join("index-full.jsonl"),
            "{\"doc_id\":\"b\",\"fetched_at\":\"2026-11-03T14:00:00Z\",\"bytes\":1}\n\
             {\"doc_id\":\"a\",\"fetched_at\":\"2026-11-03T14:22:02Z\",\"bytes\":1}\n",
        )
        .unwrap();
        let now = "2026-11-03T15:00:00Z".parse::<DateTime<Utc>>().unwrap();
        let mut f = Fetch::new(dir.path().to_owned(), None);
        f.poll(now);
        let recovered: Vec<_> = fetch_view(&mut f, now)
            .recent_failures
            .into_iter()
            .map(|l| (l.doc_id, l.recovered_at.map(|t| t.to_rfc3339())))
            .collect();
        assert_eq!(
            recovered,
            [
                ("c".to_owned(), None),
                ("b".to_owned(), None),
                ("a".to_owned(), Some("2026-11-03T14:22:02+00:00".to_owned())),
            ]
        );
    }

    #[test]
    fn a_host_is_as_old_as_its_stats_not_the_last_read() {
        let now = Utc::now();
        let mut h = Hosts::new(Vec::new());
        h.put(
            HostStats {
                host: "pve-big".into(),
                collected_at: now - Duration::hours(2),
                ..HostStats::default()
            },
            now,
        );
        let v = host_views(&h, &Settings::default(), now);
        assert_eq!(v[0].age_secs, Some(7200));
    }

    #[test]
    fn the_freshest_look_at_the_queues_with_every_nodes_dead_letters() {
        use usnm_ocr_contract::status::{DeadLetterView, WorkerStatus};
        let dir = tempfile::tempdir().unwrap();
        let mut n = Nodes::open(
            dir.path().to_owned(),
            &[
                ("n1".to_owned(), "http://n1.example:8381".to_owned()),
                ("n2".to_owned(), "http://n2.example:8381".to_owned()),
            ],
        )
        .unwrap();
        assert_eq!(merge_queues(&n, Utc::now()), (None, None));
        let dl = |id: &str| DeadLetterView {
            message_id: id.into(),
            at: format!("2026-10-11T23:00:0{}Z", id.len()),
            ..DeadLetterView::default()
        };
        let now = Utc::now();
        let look = |at, counts: u64, ids: &[&str]| WorkerStatus {
            queues: Some(QueueStats {
                checked_at: at,
                counts: [("ocr-bulk".to_owned(), counts)].into(),
                dead_letters: ids.iter().map(|i| dl(i)).collect(),
                error: None,
            }),
            ..WorkerStatus::default()
        };
        n.nodes[0].status = Some(look(now - Duration::minutes(5), 10, &["a", "b"]));
        n.nodes[1].status = Some(look(now, 7, &["b", "c"]));
        n.nodes[0].last_ok = Some(now);
        n.nodes[1].last_ok = Some(now);
        let (q, from) = merge_queues(&n, now);
        let q = q.unwrap();
        assert_eq!(from.as_deref(), Some("n2"));
        assert_eq!(q.counts["ocr-bulk"], 7);
        let ids: Vec<&str> = q
            .dead_letters
            .iter()
            .map(|d| d.message_id.as_str())
            .collect();
        assert_eq!(ids.len(), 3);
        // A node whose last poll failed doesn't count.
        n.nodes[1].error = Some("HTTP 503".into());
        let (q, from) = merge_queues(&n, now);
        assert_eq!(from.as_deref(), Some("n1"));
        assert_eq!(q.unwrap().counts["ocr-bulk"], 10);
        // Nor one that hasn't answered within the window.
        n.nodes[0].last_ok = Some(now - Duration::minutes(10));
        assert_eq!(merge_queues(&n, now), (None, None));
    }
}
