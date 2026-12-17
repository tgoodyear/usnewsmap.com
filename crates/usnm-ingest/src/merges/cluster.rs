//! Sealing an index on a writer cluster the release doesn't run.
//!
//! With `USNM_WRITER_CLUSTER_URL` set, the release writes through a Quickwit
//! cluster that is already running (several indexers, one metastore), and
//! never starts or restarts a Quickwit process. So neither [`super::seal`]'s
//! source toggling (it follows one node's output) nor
//! [`super::seal_restarting`]'s restart applies. The seal here only waits:
//!
//! 1. until no indexer the release is told about runs or queues a merge, and
//!    the published split list hasn't changed, for a quiet period;
//! 2. then checks that the splits hold exactly the documents sent.
//!
//! A node's merge gauges cover only that node, so the release reads them
//! from every node in `USNM_WRITER_CLUSTER_NODES` (the cluster URL alone
//! when unset). An indexer it isn't told about is covered only by the quiet
//! period, which must then be longer than the cluster's longest merge.
//!
//! No final merges are forced (ingest v1's take a writer restart), so an
//! index can keep more small splits than the merge policy's ceiling. What
//! the release does about that is `USNM_WRITER_CLUSTER_MAX_SPLITS`.

use std::collections::BTreeMap;
use std::path::Path;
use std::time::Duration;

use anyhow::{bail, Context};

use crate::state::MergeProgress;

use super::layout::check;
use super::node::Gauges;
use super::watch::{immature, log_wait};
use super::{max_splits, Burndown, IndexLayout, MergeWait, Node, Settle, Split, LOG_EVERY};

/// The cluster's REST URL; set, it turns the mode on.
pub const URL_VAR: &str = "USNM_WRITER_CLUSTER_URL";
/// The REST URLs of the cluster's indexers, separated by commas.
pub const NODES_VAR: &str = "USNM_WRITER_CLUSTER_NODES";
/// How long nothing may merge or change before an index counts as merged.
pub const QUIET_VAR: &str = "USNM_WRITER_CLUSTER_QUIET_SECS";
/// What to do about the split count: [`SplitLimit`].
pub const SPLITS_VAR: &str = "USNM_WRITER_CLUSTER_MAX_SPLITS";

/// 10 minutes.
pub const DEFAULT_QUIET_SECS: u64 = 600;

/// What the seal does about the number of splits merging left.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum SplitLimit {
    /// `report` (the default): log the counts, and warn when they are over
    /// the merge policy's ceiling.
    #[default]
    Report,
    /// `policy`: fail over the merge policy's ceiling, as a release that
    /// runs its own writer does.
    Policy,
    /// A number: fail when a partition (a decade) has more splits.
    PerPartition(u64),
}

impl SplitLimit {
    pub fn parse(value: Option<&str>) -> anyhow::Result<Self> {
        match value.map(str::trim) {
            None | Some("") | Some("report") => Ok(Self::Report),
            Some("policy") => Ok(Self::Policy),
            Some(n) => match n.parse::<u64>() {
                Ok(n) if n > 0 => Ok(Self::PerPartition(n)),
                _ => bail!(
                    "{SPLITS_VAR} must be `report`, `policy` or a number of splits per partition \
                     (at least 1), not `{n}`"
                ),
            },
        }
    }
}

/// A writer cluster the release writes through and does not run.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ClusterWriter {
    /// The REST URL every request but the merge gauges goes to.
    pub url: String,
    /// The nodes whose merge gauges say whether the cluster is merging.
    pub nodes: Vec<String>,
    pub quiet: Duration,
    pub limit: SplitLimit,
}

/// `value` as a node's REST URL (`http://indexer-1:7280`), without a
/// trailing slash. No path, query or credentials: requests add their own
/// paths, and the URL is logged.
fn rest_url(var: &str, value: &str) -> anyhow::Result<String> {
    let value = value.trim();
    let bad = || format!("{var} must be http://host:port, not `{value}`");
    let url = reqwest::Url::parse(value).with_context(bad)?;
    let plain = matches!(url.scheme(), "http" | "https")
        && url.host_str().is_some_and(|h| !h.is_empty())
        && url.path() == "/"
        && url.query().is_none()
        && url.fragment().is_none()
        && url.username().is_empty()
        && url.password().is_none();
    if !plain {
        bail!("{}", bad());
    }
    Ok(value.trim_end_matches('/').to_owned())
}

impl ClusterWriter {
    /// `url` is the command's `--writer-cluster-url` (or `USNM_WRITER_CLUSTER_URL`);
    /// the rest comes from the environment. `None` when `url` is.
    pub fn from_env(url: Option<&str>) -> anyhow::Result<Option<Self>> {
        let get = |k: &str| std::env::var(k).ok();
        Self::from_lookup(
            url.map(str::to_owned),
            get(NODES_VAR),
            get(QUIET_VAR),
            get(SPLITS_VAR),
        )
    }

    pub fn from_lookup(
        url: Option<String>,
        nodes: Option<String>,
        quiet: Option<String>,
        limit: Option<String>,
    ) -> anyhow::Result<Option<Self>> {
        let set = |v: &Option<String>| v.as_deref().is_some_and(|v| !v.trim().is_empty());
        if !set(&url) {
            for (var, value) in [
                (NODES_VAR, &nodes),
                (QUIET_VAR, &quiet),
                (SPLITS_VAR, &limit),
            ] {
                if set(value) {
                    bail!("{var} is set without {URL_VAR}: it only applies to a writer cluster");
                }
            }
            return Ok(None);
        }
        let url = rest_url(URL_VAR, url.as_deref().unwrap_or_default())?;
        let mut listed = Vec::new();
        for n in nodes.as_deref().unwrap_or_default().split(',') {
            if n.trim().is_empty() {
                continue;
            }
            let n = rest_url(NODES_VAR, n)?;
            if !listed.contains(&n) {
                listed.push(n);
            }
        }
        if listed.is_empty() {
            listed.push(url.clone());
        }
        let quiet = match quiet.as_deref().map(str::trim) {
            None | Some("") => DEFAULT_QUIET_SECS,
            Some(v) => match v.parse::<u64>() {
                Ok(n) if n > 0 => n,
                _ => bail!("{QUIET_VAR} must be a number of seconds, at least 1, not `{v}`"),
            },
        };
        Ok(Some(Self {
            url,
            nodes: listed,
            quiet: Duration::from_secs(quiet),
            limit: SplitLimit::parse(limit.as_deref())?,
        }))
    }

    /// One "writer cluster" line, before anything is sent.
    pub fn log(&self) {
        tracing::info!(
            url = %self.url,
            nodes = ?self.nodes,
            quiet_secs = self.quiet.as_secs(),
            max_splits = ?self.limit,
            "writer cluster: this release starts and restarts no Quickwit process"
        );
    }
}

/// The merge gauges of every node in `nodes`, added up.
async fn gauges(http: &reqwest::Client, nodes: &[String]) -> anyhow::Result<Gauges> {
    let mut sum = Gauges::default();
    let add = |a: Option<u64>, b: Option<u64>| match (a, b) {
        (None, None) => None,
        (a, b) => Some(a.unwrap_or(0) + b.unwrap_or(0)),
    };
    for base in nodes {
        let g = Node { http, base }
            .gauges()
            .await
            .with_context(|| format!("reading the merge gauges of {base}"))?;
        sum.running += g.running;
        sum.queued += g.queued;
        sum.pending_bytes = add(sum.pending_bytes, g.pending_bytes);
        sum.merged_bytes = add(sum.merged_bytes, g.merged_bytes);
    }
    Ok(sum)
}

/// Wait until `index_id`'s merges have settled on the cluster and check the
/// result (see the module docs). `node` is the cluster's REST URL;
/// `expected`, `split_target` and `work_dir` are [`super::seal`]'s. Nothing
/// counts as sealed after `wait.timeout`. A node that doesn't answer a poll
/// counts as still merging: the wait goes on and names it if it runs out.
pub async fn seal_cluster(
    node: &Node<'_>,
    cluster: &ClusterWriter,
    index_id: &str,
    expected: u64,
    split_target: u64,
    wait: &MergeWait,
    work_dir: Option<&Path>,
) -> anyhow::Result<IndexLayout> {
    let settling = settled(node, cluster, index_id, wait, work_dir);
    let splits = match tokio::time::timeout(wait.timeout + wait.poll, settling).await {
        Ok(result) => result?,
        Err(_) => bail!(
            "merges into `{index_id}` did not settle on the writer cluster within {} s (a \
             request to it was still waiting); not publishing",
            wait.timeout.as_secs()
        ),
    };
    check_cluster(index_id, expected, split_target, &splits, cluster.limit)
}

/// Poll until no listed node merges and `index_id`'s published splits have
/// stayed the same for the quiet period; its splits then.
async fn settled(
    node: &Node<'_>,
    cluster: &ClusterWriter,
    index_id: &str,
    wait: &MergeWait,
    work_dir: Option<&Path>,
) -> anyhow::Result<Vec<Split>> {
    let start = tokio::time::Instant::now();
    let deadline = start + wait.timeout;
    let poll = wait.poll.max(Duration::from_millis(1));
    let needed = cluster.quiet.as_millis().div_ceil(poll.as_millis());
    let needed = u32::try_from(needed).unwrap_or(u32::MAX);
    let mut settle = Settle::new(needed);
    let mut last_log: Option<tokio::time::Instant> = None;
    let mut burndown = Burndown::default();
    loop {
        let read = async {
            let g = gauges(node.http, &cluster.nodes).await?;
            let splits = node.splits(index_id).await?;
            anyhow::Ok((g, splits))
        };
        // What this poll saw, for the error if the wait runs out.
        let seen = match read.await {
            Ok((g, splits)) => {
                burndown.observe(
                    tokio::time::Instant::now(),
                    immature(&splits).1,
                    g.merged_bytes,
                );
                let ids: Vec<String> = splits.iter().map(|s| s.id.clone()).collect();
                let done = settle.observe(g.running == 0 && g.queued == 0, &ids);
                wait.report.merges(MergeProgress {
                    step: "settle".to_owned(),
                    splits: splits.len() as u64,
                    merges_running: g.running,
                    merges_queued: g.queued,
                });
                if last_log.is_none_or(|t| t.elapsed() >= LOG_EVERY) {
                    last_log = Some(tokio::time::Instant::now());
                    log_wait(
                        index_id,
                        "settle",
                        start.elapsed(),
                        &g,
                        &splits,
                        &burndown,
                        work_dir,
                    );
                }
                if done {
                    tracing::info!(
                        index = index_id,
                        splits = splits.len(),
                        quiet_secs = cluster.quiet.as_secs(),
                        nodes = cluster.nodes.len(),
                        "merges settled on the writer cluster"
                    );
                    return Ok(splits);
                }
                format!(
                    "{} splits, {} merges running, {} queued",
                    splits.len(),
                    g.running,
                    g.queued
                )
            }
            Err(e) => {
                // Not this release's node to restart: wait for it to answer.
                tracing::warn!(
                    index = index_id,
                    error = %format!("{e:#}"),
                    "the writer cluster did not answer a merge poll; waiting"
                );
                settle = Settle::new(needed);
                format!("the last poll failed: {e:#}")
            }
        };
        if tokio::time::Instant::now() + poll > deadline {
            bail!(
                "merges into `{index_id}` did not settle on the writer cluster within {} s \
                 ({seen}); not publishing. The release restarts no cluster node: check the \
                 indexers, then finish the release (release-finish)",
                wait.timeout.as_secs()
            );
        }
        tokio::time::sleep(poll).await;
    }
}

/// The merged index holds every document; its split counts are logged for
/// each partition, and held to `limit`.
fn check_cluster(
    index_id: &str,
    expected: u64,
    split_target: u64,
    splits: &[Split],
    limit: SplitLimit,
) -> anyhow::Result<IndexLayout> {
    let layout = IndexLayout::of(index_id, splits);
    if layout.docs != expected {
        bail!(
            "after merging, `{index_id}` holds {} documents in {} splits, expected {expected}",
            layout.docs,
            layout.splits
        );
    }
    // Per partition: (splits, documents).
    let mut partitions: BTreeMap<u64, (u64, u64)> = BTreeMap::new();
    for s in splits {
        let p = partitions.entry(s.partition_id).or_default();
        p.0 += 1;
        p.1 += s.docs;
    }
    let ceiling: u64 = partitions
        .values()
        .map(|&(_, docs)| max_splits(docs, split_target))
        .sum();
    let most = partitions.values().map(|p| p.0).max().unwrap_or(0);
    tracing::info!(
        index = index_id,
        splits = layout.splits,
        docs = layout.docs,
        partitions = partitions.len(),
        most_in_a_partition = most,
        policy_ceiling = ceiling,
        splits_by_decade = ?layout.splits_by_decade,
        max_splits = ?limit,
        "writer cluster: splits after merging"
    );
    match limit {
        SplitLimit::Policy => return check(index_id, expected, split_target, splits),
        SplitLimit::Report if layout.splits > ceiling => tracing::warn!(
            index = index_id,
            splits = layout.splits,
            policy_ceiling = ceiling,
            "more splits than the merge policy leaves after its final merges, which a writer \
             cluster doesn't run; publishing anyway ({SPLITS_VAR}=report)"
        ),
        SplitLimit::Report => {}
        SplitLimit::PerPartition(n) => {
            let over: Vec<String> = partitions
                .iter()
                .filter(|(_, p)| p.0 > n)
                .map(|(id, p)| format!("{id}: {}", p.0))
                .collect();
            if !over.is_empty() {
                bail!(
                    "merging left `{index_id}` with more than {n} splits in {} of {} partitions \
                     ({}{}); {SPLITS_VAR} allows {n}. Not publishing",
                    over.len(),
                    partitions.len(),
                    over.iter().take(8).cloned().collect::<Vec<_>>().join(", "),
                    if over.len() > 8 { ", ..." } else { "" }
                );
            }
        }
    }
    Ok(layout)
}

#[cfg(test)]
mod tests {
    use std::sync::atomic::{AtomicU32, Ordering};
    use std::sync::{Arc, Mutex};

    use super::*;

    fn lookup(
        url: Option<&str>,
        nodes: Option<&str>,
        quiet: Option<&str>,
        limit: Option<&str>,
    ) -> anyhow::Result<Option<ClusterWriter>> {
        let s = |v: Option<&str>| v.map(str::to_owned);
        ClusterWriter::from_lookup(s(url), s(nodes), s(quiet), s(limit))
    }

    #[test]
    fn the_mode_is_off_unless_the_url_is_set() {
        assert_eq!(lookup(None, None, None, None).unwrap(), None);
        assert_eq!(lookup(Some(" "), Some(""), None, None).unwrap(), None);
        // A cluster setting without the URL is a mistake, not a default.
        for (n, q, l) in [
            (Some("http://indexer-1:7280"), None, None),
            (None, Some("60"), None),
            (None, None, Some("policy")),
        ] {
            let err = lookup(None, n, q, l).unwrap_err().to_string();
            assert!(err.contains(URL_VAR), "{err}");
        }
    }

    #[test]
    fn settings_come_from_the_environment() {
        let c = lookup(Some("http://indexer-1:7280/"), None, None, None)
            .unwrap()
            .unwrap();
        assert_eq!(c.url, "http://indexer-1:7280");
        assert_eq!(c.nodes, ["http://indexer-1:7280"]);
        assert_eq!(c.quiet, Duration::from_secs(DEFAULT_QUIET_SECS));
        assert_eq!(c.limit, SplitLimit::Report);

        let c = lookup(
            Some("https://indexer-1:7280"),
            Some("http://indexer-1:7280, http://indexer-2:7280/,,http://indexer-1:7280"),
            Some("90"),
            Some("12"),
        )
        .unwrap()
        .unwrap();
        assert_eq!(c.nodes, ["http://indexer-1:7280", "http://indexer-2:7280"]);
        assert_eq!(c.quiet, Duration::from_secs(90));
        assert_eq!(c.limit, SplitLimit::PerPartition(12));
        assert_eq!(
            SplitLimit::parse(Some("policy")).unwrap(),
            SplitLimit::Policy
        );
        assert_eq!(
            SplitLimit::parse(Some("report")).unwrap(),
            SplitLimit::Report
        );
    }

    #[test]
    fn bad_settings_are_refused() {
        for bad in [
            "indexer-1:7280",
            "ftp://indexer-1:7280",
            "http://",
            "http://indexer-1:7280/api/v1",
            "http://indexer-1:7280?x=1",
            "http://user:secret@indexer-1:7280",
        ] {
            let err = lookup(Some(bad), None, None, None).unwrap_err().to_string();
            assert!(err.contains(URL_VAR), "{bad}: {err}");
            let err = lookup(Some("http://indexer-1:7280"), Some(bad), None, None)
                .unwrap_err()
                .to_string();
            assert!(err.contains(NODES_VAR), "{bad}: {err}");
        }
        for bad in ["0", "-1", "10m", "x"] {
            let err = lookup(Some("http://indexer-1:7280"), None, Some(bad), None)
                .unwrap_err()
                .to_string();
            assert!(err.contains(QUIET_VAR), "{bad}: {err}");
        }
        for bad in ["0", "-1", "none", "1.5"] {
            let err = lookup(Some("http://indexer-1:7280"), None, None, Some(bad))
                .unwrap_err()
                .to_string();
            assert!(err.contains(SPLITS_VAR), "{bad}: {err}");
        }
    }

    /// One split listing: `(id, partition, documents)` for each split.
    type Listing = Vec<(&'static str, u64, u64)>;

    /// One node of a fake cluster: its merge gauges by poll, and the splits
    /// the metastore lists by poll of the first node.
    #[derive(Default)]
    struct Fake {
        polls: AtomicU32,
        /// Merges running at each `/metrics` poll; the last repeats.
        running: Mutex<Vec<u64>>,
        /// The split list at each poll; the last repeats.
        splits: Mutex<Vec<Listing>>,
        /// `/metrics` answers 500 for this many polls.
        failing: AtomicU32,
        /// Requests other than the two reads.
        others: AtomicU32,
    }

    fn at<T: Clone + Default>(v: &Mutex<Vec<T>>, poll: u32) -> T {
        let v = v.lock().unwrap();
        v.get(poll as usize)
            .or(v.last())
            .cloned()
            .unwrap_or_default()
    }

    async fn fake_node(fake: Arc<Fake>) -> String {
        use axum::extract::State;
        use axum::http::StatusCode;
        use axum::routing::get;
        async fn metrics(State(f): State<Arc<Fake>>) -> (StatusCode, String) {
            let poll = f.polls.fetch_add(1, Ordering::SeqCst);
            if poll < f.failing.load(Ordering::SeqCst) {
                return (StatusCode::INTERNAL_SERVER_ERROR, String::new());
            }
            (
                StatusCode::OK,
                format!(
                    "quickwit_indexing_ongoing_merge_operations {}\n\
                     quickwit_indexing_pending_merge_operations 0\n",
                    at(&f.running, poll)
                ),
            )
        }
        async fn splits(State(f): State<Arc<Fake>>) -> axum::Json<serde_json::Value> {
            let poll = f.polls.load(Ordering::SeqCst).saturating_sub(1);
            let list: Vec<serde_json::Value> = at(&f.splits, poll)
                .into_iter()
                .map(|(id, docs, partition)| {
                    serde_json::json!({
                        "split_id": id, "num_docs": docs, "partition_id": partition,
                        "footer_offsets": {"start": 90, "end": 100},
                    })
                })
                .collect();
            axum::Json(serde_json::json!({"splits": list}))
        }
        async fn other(State(f): State<Arc<Fake>>) -> StatusCode {
            f.others.fetch_add(1, Ordering::SeqCst);
            StatusCode::NOT_FOUND
        }
        let app = axum::Router::new()
            .route("/metrics", get(metrics))
            .route("/api/v1/indexes/idx/splits", get(splits))
            .fallback(other)
            .with_state(fake);
        let l = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = l.local_addr().unwrap();
        tokio::spawn(async move { axum::serve(l, app).await.unwrap() });
        format!("http://{addr}")
    }

    fn quick(timeout_ms: u64) -> MergeWait {
        MergeWait {
            poll: Duration::from_millis(10),
            timeout: Duration::from_millis(timeout_ms),
            ..MergeWait::default()
        }
    }

    fn cluster(url: &str, nodes: &[&str], limit: SplitLimit) -> ClusterWriter {
        ClusterWriter {
            url: url.to_owned(),
            nodes: nodes.iter().map(|n| n.to_string()).collect(),
            quiet: Duration::from_millis(40),
            limit,
        }
    }

    async fn seal(
        url: &str,
        c: &ClusterWriter,
        expected: u64,
        wait: &MergeWait,
    ) -> anyhow::Result<IndexLayout> {
        let http = reqwest::Client::new();
        let node = Node {
            http: &http,
            base: url,
        };
        seal_cluster(&node, c, "idx", expected, 1000, wait, None).await
    }

    /// The seal waits for the other indexer's merge, then for the quiet
    /// period after the split list last changed, and asks the cluster for
    /// nothing but its gauges and splits.
    #[tokio::test]
    async fn waits_for_every_node_and_the_quiet_period() {
        let first = Arc::new(Fake::default());
        *first.splits.lock().unwrap() = vec![
            vec![("a", 400, 1), ("b", 600, 1)],
            vec![("a", 400, 1), ("b", 600, 1)],
            vec![("a", 400, 1), ("b", 600, 1)],
            vec![("m", 1000, 1)],
        ];
        let second = Arc::new(Fake::default());
        // The merge runs on the node the release doesn't send requests to.
        *second.running.lock().unwrap() = vec![1, 1, 1, 0];
        let url = fake_node(Arc::clone(&first)).await;
        let other = fake_node(Arc::clone(&second)).await;
        let c = cluster(&url, &[&url, &other], SplitLimit::Policy);
        let layout = seal(&url, &c, 1000, &quick(5_000)).await.unwrap();
        assert_eq!((layout.splits, layout.docs), (1, 1000));
        // Three polls merging, one that sees the new split, four quiet ones.
        assert!(first.polls.load(Ordering::SeqCst) >= 8);
        assert!(second.polls.load(Ordering::SeqCst) >= 8);
        assert_eq!(first.others.load(Ordering::SeqCst), 0);
        assert_eq!(second.others.load(Ordering::SeqCst), 0);
    }

    /// A node that never stops merging fails the release at the timeout,
    /// with nothing restarted.
    #[tokio::test]
    async fn a_cluster_that_never_settles_fails_at_the_timeout() {
        let fake = Arc::new(Fake::default());
        *fake.running.lock().unwrap() = vec![2];
        *fake.splits.lock().unwrap() = vec![vec![("a", 1000, 1)]];
        let url = fake_node(Arc::clone(&fake)).await;
        let c = cluster(&url, &[&url], SplitLimit::Report);
        let err = seal(&url, &c, 1000, &quick(150)).await.unwrap_err();
        let err = format!("{err:#}");
        assert!(
            err.contains("did not settle on the writer cluster"),
            "{err}"
        );
        assert!(err.contains("2 merges running"), "{err}");
        assert!(err.contains("restarts no cluster node"), "{err}");
        assert_eq!(fake.others.load(Ordering::SeqCst), 0);
    }

    /// A node that doesn't answer for a while is waited for, and the quiet
    /// period starts again once it does.
    #[tokio::test]
    async fn a_node_that_fails_a_poll_is_waited_for() {
        let fake = Arc::new(Fake::default());
        fake.failing.store(3, Ordering::SeqCst);
        *fake.splits.lock().unwrap() = vec![vec![("a", 1000, 1)]];
        let url = fake_node(Arc::clone(&fake)).await;
        let c = cluster(&url, &[&url], SplitLimit::Report);
        let layout = seal(&url, &c, 1000, &quick(5_000)).await.unwrap();
        assert_eq!(layout.docs, 1000);
        assert!(fake.polls.load(Ordering::SeqCst) >= 3 + 5);

        // One that never answers fails the wait and says why.
        let down = Arc::new(Fake::default());
        down.failing.store(u32::MAX, Ordering::SeqCst);
        let url = fake_node(Arc::clone(&down)).await;
        let c = cluster(&url, &[&url], SplitLimit::Report);
        let err = seal(&url, &c, 1000, &quick(100)).await.unwrap_err();
        let err = format!("{err:#}");
        assert!(err.contains("the last poll failed"), "{err}");
        assert!(err.contains("merge gauges"), "{err}");
    }

    /// The exact count holds whatever the split limit is.
    #[tokio::test]
    async fn a_settled_index_must_hold_every_document() {
        let fake = Arc::new(Fake::default());
        *fake.splits.lock().unwrap() = vec![vec![("a", 999, 1)]];
        let url = fake_node(Arc::clone(&fake)).await;
        let c = cluster(&url, &[&url], SplitLimit::Report);
        let err = seal(&url, &c, 1000, &quick(5_000)).await.unwrap_err();
        let err = err.to_string();
        assert!(err.contains("holds 999 documents"), "{err}");
        assert!(err.contains("expected 1000"), "{err}");
    }

    fn many(partition: u64, n: u64) -> Vec<Split> {
        (0..n)
            .map(|i| Split {
                id: format!("p{partition}-{i:03}"),
                docs: 10,
                bytes: 100,
                footer_bytes: Some(10),
                partition_id: partition,
                decades: vec![1800 + 10 * partition as u16],
                immature: true,
            })
            .collect()
    }

    #[test]
    fn the_split_limit_is_report_only_unless_asked() {
        // What the policy leaves in a decade this small.
        let each = max_splits(0, 30_000);
        // One decade well over it, one under.
        let n = 2 * each + 1;
        let mut splits = many(1, n);
        splits.extend(many(2, 1));
        let docs = 10 * (n + 1);
        let layout = check_cluster("idx", docs, 30_000, &splits, SplitLimit::Report).unwrap();
        assert_eq!(layout.splits, n + 1);
        assert_eq!(
            layout.splits_by_decade,
            BTreeMap::from([(1810, n), (1820, 1)])
        );

        // `policy` is the check of a release that runs its own writer.
        let err = check_cluster("idx", docs, 30_000, &splits, SplitLimit::Policy)
            .unwrap_err()
            .to_string();
        assert!(err.contains(&format!("at most {}", 2 * each)), "{err}");
        assert!(check_cluster("idx", 10, 30_000, &many(2, 1), SplitLimit::Policy).is_ok());

        // A number is per partition.
        assert!(check_cluster("idx", docs, 30_000, &splits, SplitLimit::PerPartition(n)).is_ok());
        let err = check_cluster(
            "idx",
            docs,
            30_000,
            &splits,
            SplitLimit::PerPartition(n - 1),
        )
        .unwrap_err()
        .to_string();
        let want = format!("more than {} splits in 1 of 2 partitions (1: {n})", n - 1);
        assert!(err.contains(&want), "{err}");

        // The count is checked first, whatever the limit.
        for limit in [
            SplitLimit::Report,
            SplitLimit::Policy,
            SplitLimit::PerPartition(n),
        ] {
            let err = check_cluster("idx", docs + 1, 30_000, &splits, limit)
                .unwrap_err()
                .to_string();
            assert!(err.contains(&format!("expected {}", docs + 1)), "{err}");
        }
    }
}
