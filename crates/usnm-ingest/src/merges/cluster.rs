//! Sealing an index on a writer cluster the release doesn't run.
//!
//! With `USNM_WRITER_CLUSTER_URL` set, the release writes through a Quickwit
//! cluster that is already running (several indexers, one metastore), and
//! never starts or restarts a Quickwit process. So neither [`super::seal`]'s
//! source toggling (it follows one node's output) nor
//! [`super::seal_restarting`]'s restart applies. The seal here only waits:
//!
//! 1. until no indexer the release is told about runs or queues a merge, and
//!    the published split list hasn't changed, for a quiet period that
//!    starts at a poll that saw no merge;
//! 2. then checks that the splits hold exactly the documents sent.
//!
//! The wait logs a "release merges" line before its first poll: the index
//! passed its exact count before the seal, and `crate::finish` takes a run
//! up again only from that line.
//!
//! A node's merge gauges cover only that node, so the release reads them
//! from every node in `USNM_WRITER_CLUSTER_NODES` (the cluster URL alone
//! when unset). `scripts/onprem/release.sh` refuses a list that lacks a
//! member of the cluster. A node the release isn't told about is covered only by the quiet
//! period, which must then be longer than the cluster's longest merge.
//!
//! No final merges are forced (ingest v1's take a writer restart), so an
//! index can keep more small splits than the merge policy's ceiling. What
//! the release does about that is `USNM_WRITER_CLUSTER_MAX_SPLITS`.

use std::collections::BTreeMap;
use std::path::Path;
use std::time::Duration;

use anyhow::{bail, Context};
use tokio::time::Instant;

use crate::state::MergeProgress;

use super::layout::check;
use super::node::Gauges;
use super::watch::{immature, log_wait};
use super::{max_partitioned_splits, Burndown, IndexLayout, MergeWait, Node, Split, LOG_EVERY};

/// The cluster's REST URL; set, it turns the mode on.
pub const URL_VAR: &str = "USNM_WRITER_CLUSTER_URL";
/// The REST URLs of the cluster's nodes, separated by commas.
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
    /// A number: fail when a decade has more splits ([`by_decade`]). An
    /// index with no decades is not held to it, and is reported instead.
    PerDecade(u64),
}

impl SplitLimit {
    pub fn parse(value: Option<&str>) -> anyhow::Result<Self> {
        match value.map(str::trim) {
            None | Some("") | Some("report") => Ok(Self::Report),
            Some("policy") => Ok(Self::Policy),
            Some(n) => match n.parse::<u64>() {
                Ok(n) if n > 0 => Ok(Self::PerDecade(n)),
                _ => bail!(
                    "{SPLITS_VAR} must be `report`, `policy` or a number of splits per decade \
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
/// paths, and the URL is logged. A refused value may hold a password, so the
/// error names the setting only.
fn rest_url(var: &str, value: &str) -> anyhow::Result<String> {
    let value = value.trim();
    let bad = || format!("{var} must be http://host:port, with no path, query or credentials");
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

    /// Refuse, before anything is sent, a quiet period that a merge wait of
    /// `timeout` can never see the end of.
    pub fn check_quiet(&self, timeout: Duration) -> anyhow::Result<()> {
        if self.quiet >= timeout {
            bail!(
                "{QUIET_VAR} ({} s) must be shorter than the merge wait ({} s), or no index \
                 can count as merged",
                self.quiet.as_secs(),
                timeout.as_secs()
            );
        }
        Ok(())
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

/// The merge gauges of every node in `nodes`, added up. An answer that isn't
/// a Quickwit node's metrics is an error, not an idle node.
async fn gauges(http: &reqwest::Client, nodes: &[String]) -> anyhow::Result<Gauges> {
    let mut sum = Gauges::default();
    let add = |a: Option<u64>, b: Option<u64>| match (a, b) {
        (None, None) => None,
        (a, b) => Some(a.unwrap_or(0) + b.unwrap_or(0)),
    };
    for base in nodes {
        let g = Node { http, base }
            .checked_gauges()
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
    let splits = settle_cluster(node, cluster, index_id, wait, work_dir).await?;
    check_cluster(index_id, expected, split_target, &splits, cluster.limit)
}

/// [`seal_cluster`]'s wait without its check: `index_id`'s published splits
/// once its merges have settled. For a wait that something still follows
/// (the sink deletes a Kafka source after it, which can start merges, and
/// seals after that).
pub async fn settle_cluster(
    node: &Node<'_>,
    cluster: &ClusterWriter,
    index_id: &str,
    wait: &MergeWait,
    work_dir: Option<&Path>,
) -> anyhow::Result<Vec<Split>> {
    // Before the first poll: a wait whose every poll fails logs no progress
    // line, and the run must still be one a finish can take up.
    log_entered(index_id, cluster);
    let settling = settled(node, cluster, index_id, wait, work_dir);
    // One interval more than the wait, so that a poll under way at its end can
    // still say what it saw; `settled` lets no answer that late settle.
    match tokio::time::timeout(wait.timeout + wait.poll, settling).await {
        Ok(result) => result,
        Err(_) => bail!(
            "merges into `{index_id}` did not settle on the writer cluster within {} s (a \
             request to it was still waiting); not publishing",
            wait.timeout.as_secs()
        ),
    }
}

/// The "release merges" line that says the merge wait began
/// (`crate::finish::MERGES_LINE`), with nothing read from the cluster yet.
fn log_entered(index_id: &str, cluster: &ClusterWriter) {
    tracing::info!(
        index = index_id,
        step = "settle",
        nodes = cluster.nodes.len(),
        quiet_secs = cluster.quiet.as_secs(),
        "release merges"
    );
}

/// The quiet period, measured by the clock: it starts when a poll that saw
/// no merge was answered, and is over at a poll asked at least the period
/// later, if every poll between saw no merge and the same splits.
struct Quiet {
    period: Duration,
    /// When the first idle poll was answered, and the splits it listed.
    since: Option<(Instant, Vec<String>)>,
}

impl Quiet {
    fn new(period: Duration) -> Self {
        Self {
            period,
            since: None,
        }
    }

    /// Record a poll that was sent at `asked` and answered at `answered`;
    /// `true` once settled. One that sees a merge running or queued starts
    /// the wait over, split list included.
    fn observe(&mut self, idle: bool, ids: Vec<String>, asked: Instant, answered: Instant) -> bool {
        if !idle {
            self.since = None;
            return false;
        }
        match &self.since {
            Some((since, last)) if *last == ids => asked.duration_since(*since) >= self.period,
            _ => {
                self.since = Some((answered, ids));
                false
            }
        }
    }

    /// When to poll after `now`: one interval on, or when the quiet period
    /// ends if that is sooner.
    fn next_poll(&self, now: Instant, poll: Duration) -> Instant {
        let next = now + poll;
        match &self.since {
            Some((since, _)) => next.min(*since + self.period).max(now),
            None => next,
        }
    }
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
    let start = Instant::now();
    let deadline = start + wait.timeout;
    let poll = wait.poll.max(Duration::from_millis(1));
    let mut quiet = Quiet::new(cluster.quiet);
    let mut last_log: Option<Instant> = None;
    let mut burndown = Burndown::default();
    loop {
        let asked = Instant::now();
        let read = async {
            let g = gauges(node.http, &cluster.nodes).await?;
            let splits = node.splits(index_id).await?;
            anyhow::Ok((g, splits))
        };
        // What this poll saw, for the error if the wait runs out.
        let seen = match read.await {
            Ok((g, splits)) => {
                let answered = Instant::now();
                burndown.observe(answered, immature(&splits).1, g.merged_bytes);
                let ids: Vec<String> = splits.iter().map(|s| s.id.clone()).collect();
                let idle = g.running == 0 && g.queued == 0;
                // An answer that came after the time limit seals nothing.
                let done = quiet.observe(idle, ids, asked, answered) && answered <= deadline;
                wait.report.merges(MergeProgress {
                    step: "settle".to_owned(),
                    splits: splits.len() as u64,
                    merges_running: g.running,
                    merges_queued: g.queued,
                });
                if last_log.is_none_or(|t| t.elapsed() >= LOG_EVERY) {
                    last_log = Some(Instant::now());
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
                quiet = Quiet::new(cluster.quiet);
                format!("the last poll failed: {e:#}")
            }
        };
        let next = quiet.next_poll(Instant::now(), poll);
        if next > deadline {
            bail!(
                "merges into `{index_id}` did not settle on the writer cluster within {} s \
                 ({seen}); not publishing. The release restarts no cluster node: check the \
                 indexers, then finish the release (release-finish)",
                wait.timeout.as_secs()
            );
        }
        tokio::time::sleep_until(next).await;
    }
}

/// How many splits a search of one decade can open, for each decade.
#[derive(Debug, Default, PartialEq, Eq)]
struct ByDecade {
    /// Splits tagged with the decade (`decade:1890`). A split of a
    /// partitioned index has one tag; a tagged delta's can have several, and
    /// counts in each of them.
    tagged: BTreeMap<u16, u64>,
    /// Splits with no decade tag in an index that has tagged ones: a search
    /// of any decade can't rule them out, so they count in every decade.
    untagged: u64,
}

/// `splits` by decade tag. The partition id isn't used: only an index with
/// a partition key has one, and a tagged delta's splits are all partition 0.
fn by_decade(splits: &[Split]) -> ByDecade {
    let mut by = ByDecade::default();
    for s in splits {
        if s.decades.is_empty() {
            by.untagged += 1;
        }
        for d in &s.decades {
            *by.tagged.entry(*d).or_default() += 1;
        }
    }
    by
}

/// The merged index holds every document; its split counts are logged for
/// each decade, and held to `limit`. A number is a limit for each decade
/// ([`by_decade`]); an index none of whose splits has a decade tag (the
/// Japanese and Congress indexes) has no decade to hold to it, and gets
/// `report`'s warning over the merge policy's ceiling instead.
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
    // The merge policy's ceiling, as `layout::check` works it out: the
    // documents of each Quickwit partition.
    let mut partitions: BTreeMap<u64, u64> = BTreeMap::new();
    for s in splits {
        *partitions.entry(s.partition_id).or_default() += s.docs;
    }
    let ceiling = max_partitioned_splits(partitions.values().copied(), split_target);
    let decades = by_decade(splits);
    let most = decades.tagged.values().max().map(|n| n + decades.untagged);
    tracing::info!(
        index = index_id,
        splits = layout.splits,
        docs = layout.docs,
        decades = decades.tagged.len(),
        most_in_a_decade = most,
        splits_without_a_decade = decades.untagged,
        policy_ceiling = ceiling,
        splits_by_decade = ?decades.tagged,
        max_splits = ?limit,
        "writer cluster: splits after merging"
    );
    let warn_over_ceiling = |why: &str| {
        if layout.splits > ceiling {
            tracing::warn!(
                index = index_id,
                splits = layout.splits,
                policy_ceiling = ceiling,
                "more splits than the merge policy leaves after its final merges, which a writer \
                 cluster doesn't run; publishing anyway ({why})"
            );
        }
    };
    match limit {
        SplitLimit::Policy => return check(index_id, expected, split_target, splits),
        SplitLimit::Report => warn_over_ceiling(&format!("{SPLITS_VAR}=report")),
        SplitLimit::PerDecade(n) if decades.tagged.is_empty() => warn_over_ceiling(&format!(
            "{SPLITS_VAR}={n} is a limit for each decade, and this index has none"
        )),
        SplitLimit::PerDecade(n) => {
            let over: Vec<String> = decades
                .tagged
                .iter()
                .map(|(decade, tagged)| (decade, tagged + decades.untagged))
                .filter(|(_, count)| *count > n)
                .map(|(decade, count)| format!("{decade}: {count}"))
                .collect();
            if !over.is_empty() {
                bail!(
                    "merging left `{index_id}` with more than {n} splits in {} of {} decades \
                     ({}{}){}; {SPLITS_VAR} allows {n}. Not publishing",
                    over.len(),
                    decades.tagged.len(),
                    over.iter().take(8).cloned().collect::<Vec<_>>().join(", "),
                    if over.len() > 8 { ", ..." } else { "" },
                    match decades.untagged {
                        0 => String::new(),
                        u => format!(", counting {u} with no decade in every decade"),
                    }
                );
            }
        }
    }
    Ok(layout)
}

#[cfg(test)]
mod tests {
    #[test]
    fn the_quiet_period_must_fit_in_the_merge_wait() {
        let c = ClusterWriter::from_lookup(
            Some("http://indexer-1:7280".into()),
            None,
            Some("600".into()),
            None,
        )
        .unwrap()
        .unwrap();
        c.check_quiet(Duration::from_secs(601)).unwrap();
        for timeout in [600, 60] {
            let err = c.check_quiet(Duration::from_secs(timeout)).unwrap_err();
            assert!(err.to_string().contains(QUIET_VAR), "{err}");
        }
    }

    use std::sync::atomic::{AtomicU32, Ordering};
    use std::sync::{Arc, Mutex};

    use super::*;
    use crate::merges::max_splits;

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
        assert_eq!(c.limit, SplitLimit::PerDecade(12));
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
        /// Answer metrics with a 200 that isn't Quickwit's.
        not_quickwit: std::sync::atomic::AtomicBool,
        /// How long each `/metrics` answer after the first takes.
        slow: Mutex<Duration>,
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
            let slow = *f.slow.lock().unwrap();
            if poll > 0 && !slow.is_zero() {
                tokio::time::sleep(slow).await;
            }
            if poll < f.failing.load(Ordering::SeqCst) {
                return (StatusCode::INTERNAL_SERVER_ERROR, String::new());
            }
            if f.not_quickwit.load(Ordering::SeqCst) {
                return (StatusCode::OK, "<html>Bad gateway</html>".to_owned());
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
        // Three polls merging, one that sees the new split, then one to four
        // in the quiet period, by how late the timer wakes.
        let polls = first.polls.load(Ordering::SeqCst);
        assert!((5..=8).contains(&polls), "{polls}");
        assert_eq!(second.polls.load(Ordering::SeqCst), polls);
        assert_eq!(first.others.load(Ordering::SeqCst), 0);
        assert_eq!(second.others.load(Ordering::SeqCst), 0);
    }

    /// The quiet period starts at a poll that saw no merge, not at the last
    /// change to the split list: a merge that ran with the splits unchanged
    /// doesn't count toward it.
    #[tokio::test]
    async fn the_quiet_period_starts_at_an_idle_poll() {
        let fake = Arc::new(Fake::default());
        *fake.running.lock().unwrap() = vec![1, 1, 1, 0];
        *fake.splits.lock().unwrap() = vec![vec![("a", 1000, 1)]];
        let url = fake_node(Arc::clone(&fake)).await;
        let c = cluster(&url, &[&url], SplitLimit::Report);
        let start = Instant::now();
        seal(&url, &c, 1000, &quick(5_000)).await.unwrap();
        // Three intervals merging, 10 ms each, then the 40 ms quiet period.
        assert!(start.elapsed() >= Duration::from_millis(70));
        assert!(fake.polls.load(Ordering::SeqCst) >= 5);
    }

    #[test]
    fn a_busy_poll_starts_the_quiet_period_over() {
        let ids = |s: &[&str]| s.iter().map(|i| i.to_string()).collect::<Vec<_>>();
        let start = Instant::now();
        let at = |secs: u64| start + Duration::from_secs(secs);
        let mut q = Quiet::new(Duration::from_secs(20));
        // Each poll is answered a second after it is asked.
        let mut poll = |idle, split, secs| q.observe(idle, ids(&[split]), at(secs), at(secs + 1));
        assert!(!poll(false, "a", 0));
        assert!(!poll(true, "a", 10)); // the period starts at 11
        assert!(!poll(true, "a", 30));
        assert!(poll(true, "a", 31));
        // A merge between two idle polls, with the same splits, starts over.
        assert!(!poll(false, "a", 40));
        assert!(!poll(true, "a", 50));
        assert!(!poll(true, "a", 70));
        // So does a change to the split list.
        assert!(!poll(true, "b", 80));
        assert!(!poll(true, "b", 100));
        assert!(poll(true, "b", 101));
    }

    #[test]
    fn the_next_poll_is_no_later_than_the_end_of_the_quiet_period() {
        let start = Instant::now();
        let secs = Duration::from_secs;
        let mut q = Quiet::new(secs(55));
        assert_eq!(q.next_poll(start, secs(10)), start + secs(10));
        q.observe(true, Vec::new(), start, start);
        assert_eq!(q.next_poll(start, secs(10)), start + secs(10));
        assert_eq!(q.next_poll(start + secs(50), secs(10)), start + secs(55));
    }

    /// A quiet period that isn't a whole number of polls still ends within a
    /// wait that is longer than it.
    #[tokio::test]
    async fn an_idle_cluster_settles_when_the_quiet_period_ends() {
        let fake = Arc::new(Fake::default());
        *fake.splits.lock().unwrap() = vec![vec![("a", 1000, 1)]];
        let url = fake_node(Arc::clone(&fake)).await;
        let mut c = cluster(&url, &[&url], SplitLimit::Report);
        c.quiet = Duration::from_millis(500);
        let wait = MergeWait {
            poll: Duration::from_millis(400),
            timeout: Duration::from_millis(790),
            ..MergeWait::default()
        };
        seal(&url, &c, 1000, &wait).await.unwrap();
    }

    /// A poll sent within the time limit and answered after it seals nothing.
    #[tokio::test]
    async fn an_answer_after_the_time_limit_does_not_settle() {
        let fake = Arc::new(Fake::default());
        *fake.splits.lock().unwrap() = vec![vec![("a", 1000, 1)]];
        *fake.slow.lock().unwrap() = Duration::from_millis(200);
        let url = fake_node(Arc::clone(&fake)).await;
        let mut c = cluster(&url, &[&url], SplitLimit::Report);
        c.quiet = Duration::from_millis(100);
        let wait = MergeWait {
            poll: Duration::from_millis(200),
            timeout: Duration::from_millis(250),
            ..MergeWait::default()
        };
        let err = seal(&url, &c, 1000, &wait).await.unwrap_err().to_string();
        assert!(err.contains("did not settle"), "{err}");
    }

    /// The run's log, as the release writes it (JSON lines).
    #[derive(Clone, Default)]
    struct Log(Arc<Mutex<Vec<u8>>>);

    impl std::io::Write for Log {
        fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
            self.0.lock().unwrap().extend_from_slice(buf);
            Ok(buf.len())
        }
        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }

    /// A wait whose every poll fails still leaves the "release merges" line
    /// a finish needs to take the run up again.
    #[tokio::test]
    async fn the_merge_stage_is_logged_before_the_first_poll() {
        let log = Log::default();
        let writer = log.clone();
        let subscriber = tracing_subscriber::fmt()
            .json()
            .with_writer(move || writer.clone())
            .finish();
        let _guard = tracing::subscriber::set_default(subscriber);

        let down = Arc::new(Fake::default());
        down.failing.store(u32::MAX, Ordering::SeqCst);
        let url = fake_node(Arc::clone(&down)).await;
        let c = cluster(&url, &[&url], SplitLimit::Report);
        // Another test's thread, which has no subscriber, may have been the
        // first to reach the line and cached it as one nobody reads. Reach it
        // here and recompute, then start the log over.
        log_entered("other", &c);
        tracing::callsite::rebuild_interest_cache();
        log.0.lock().unwrap().clear();
        tracing::info!(version = "v1", index = "idx", "building index");
        let err = seal(&url, &c, 1000, &quick(60)).await.unwrap_err();
        assert!(
            format!("{err:#}").contains("the last poll failed"),
            "{err:#}"
        );

        let text = log.0.lock().unwrap().clone();
        let run = crate::finish::RunLog::parse(text.as_slice(), "release.log", "v1", "idx");
        assert!(run.unwrap().merging(), "{}", String::from_utf8_lossy(&text));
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
        assert!(fake.polls.load(Ordering::SeqCst) >= 3 + 2);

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

    /// An error page answered with a 200 isn't an idle node: its split list
    /// holds still, and the seal still doesn't pass.
    #[tokio::test]
    async fn an_answer_that_is_not_quickwits_never_counts_as_idle() {
        let fake = Arc::new(Fake::default());
        fake.not_quickwit.store(true, Ordering::SeqCst);
        *fake.splits.lock().unwrap() = vec![vec![("a", 1000, 1)]];
        let url = fake_node(Arc::clone(&fake)).await;
        let c = cluster(&url, &[&url], SplitLimit::Report);
        let err = seal(&url, &c, 1000, &quick(300)).await.unwrap_err();
        let err = format!("{err:#}");
        assert!(err.contains("no Quickwit metrics"), "{err}");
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

        // A number is per decade.
        assert!(check_cluster("idx", docs, 30_000, &splits, SplitLimit::PerDecade(n)).is_ok());
        let err = check_cluster("idx", docs, 30_000, &splits, SplitLimit::PerDecade(n - 1))
            .unwrap_err()
            .to_string();
        let want = format!("more than {} splits in 1 of 2 decades (1810: {n})", n - 1);
        assert!(err.contains(&want), "{err}");

        // The count is checked first, whatever the limit.
        for limit in [
            SplitLimit::Report,
            SplitLimit::Policy,
            SplitLimit::PerDecade(n),
        ] {
            let err = check_cluster("idx", docs + 1, 30_000, &splits, limit)
                .unwrap_err()
                .to_string();
            assert!(err.contains(&format!("expected {}", docs + 1)), "{err}");
        }
    }

    /// A split of a tagged delta: no partition key, so partition 0.
    fn tagged(id: &str, decades: &[u16]) -> Split {
        Split {
            id: id.to_owned(),
            docs: 10,
            bytes: 100,
            footer_bytes: Some(10),
            partition_id: 0,
            decades: decades.to_vec(),
            immature: true,
        }
    }

    #[test]
    fn a_number_limits_each_decade_by_its_tag() {
        // A tagged delta: six splits of six decades, all in partition 0.
        let delta: Vec<Split> = (0..6u16)
            .map(|i| tagged(&format!("d{i}"), &[1850 + 10 * i]))
            .collect();
        assert!(check_cluster("idx", 60, 30_000, &delta, SplitLimit::PerDecade(5)).is_ok());
        assert!(check_cluster("idx", 60, 30_000, &delta, SplitLimit::PerDecade(1)).is_ok());

        // A split with several decades counts in each of them.
        let mut wide = delta.clone();
        wide.push(tagged("w", &[1850, 1860]));
        assert_eq!(
            by_decade(&wide).tagged,
            BTreeMap::from([
                (1850, 2),
                (1860, 2),
                (1870, 1),
                (1880, 1),
                (1890, 1),
                (1900, 1)
            ])
        );
        assert!(check_cluster("idx", 70, 30_000, &wide, SplitLimit::PerDecade(2)).is_ok());
        let err = check_cluster("idx", 70, 30_000, &wide, SplitLimit::PerDecade(1))
            .unwrap_err()
            .to_string();
        assert!(
            err.contains("more than 1 splits in 2 of 6 decades (1850: 2, 1860: 2);"),
            "{err}"
        );

        // One with none, beside tagged ones, counts in every decade.
        let mut mixed = delta.clone();
        mixed.push(tagged("u", &[]));
        assert_eq!(by_decade(&mixed).untagged, 1);
        assert!(check_cluster("idx", 70, 30_000, &mixed, SplitLimit::PerDecade(2)).is_ok());
        let err = check_cluster("idx", 70, 30_000, &mixed, SplitLimit::PerDecade(1))
            .unwrap_err()
            .to_string();
        assert!(err.contains("in 6 of 6 decades"), "{err}");
        assert!(
            err.contains("counting 1 with no decade in every decade"),
            "{err}"
        );
    }

    /// The Japanese and Congress indexes have no decade tags: a number has
    /// no decade to apply to, so they are reported, as with `report`.
    #[test]
    fn an_index_without_decades_is_not_held_to_a_number() {
        let plain: Vec<Split> = (0..40).map(|i| tagged(&format!("j{i}"), &[])).collect();
        assert_eq!(
            by_decade(&plain),
            ByDecade {
                tagged: BTreeMap::new(),
                untagged: 40
            }
        );
        let layout = check_cluster("ja", 400, 30_000, &plain, SplitLimit::PerDecade(1)).unwrap();
        assert_eq!(layout.splits, 40);
        // `policy` still holds it to the merge policy's ceiling.
        assert!(check_cluster("ja", 400, 30_000, &plain, SplitLimit::Policy).is_err());
    }
}
