//! The Quickwit ingest client: creating an index on the writer node, posting its
//! documents and checking the node took them all (08 §8.4.1).

use std::collections::BTreeSet;
use std::sync::atomic::AtomicU32;
use std::sync::Arc;
use std::time::Duration;

use anyhow::{bail, Context};
use async_trait::async_trait;
use serde_json::Value;

use usnm_core::text_layout::TextLayout;

use super::{
    main_template, Decades, IndexSink, MainLayout, QuickwitNode, SinkStats, TitleFieldsByLccn,
    WriterProcess, WriterTuning,
};
use crate::catalog::PeriodCuts;
use crate::merges::{self, IndexLayout, MergeWait, NodeEvents};

/// Titles a `title_fields` search can tell apart: more than LoC has.
const TITLE_BUCKETS: u64 = 50_000;

/// A `title_fields` search's answer, by LCCN.
fn title_fields_of(v: &Value) -> anyhow::Result<TitleFieldsByLccn> {
    let buckets = v["aggregations"]["titles"]["buckets"]
        .as_array()
        .context("the search answered no title buckets")?;
    anyhow::ensure!(
        (buckets.len() as u64) < TITLE_BUCKETS,
        "the index has {TITLE_BUCKETS} titles or more: too many to check"
    );
    let keys = |b: &Value, name: &str| -> BTreeSet<String> {
        b[name]["buckets"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|k| match &k["key"] {
                Value::String(s) if !s.is_empty() => Some(s.clone()),
                _ => None,
            })
            .collect()
    };
    let mut out = TitleFieldsByLccn::new();
    for b in buckets {
        let lccn = b["key"].as_str().context("a title bucket without a key")?;
        let shards = b["shards"]["buckets"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|k| k["key"].as_f64().map(|n| n as u64))
            .collect();
        let ordinal = |name: &str| {
            b[name]["value"]
                .as_f64()
                .map(|n| (n as u64) >> 32)
                .with_context(|| format!("{lccn} has no {name} sort_key"))
        };
        out.insert(
            lccn.to_owned(),
            crate::finish::TitleFields {
                places: keys(b, "places"),
                shards,
                states: keys(b, "states"),
                by_period: std::collections::BTreeMap::new(),
                languages: keys(b, "languages"),
                ordinals: (ordinal("first")?, ordinal("last")?),
            },
        );
    }
    Ok(out)
}

/// Whether a finish on a writer cluster has a Kafka checkpoint to wait for
/// in the index it took up, given the index's `sources`: not when the
/// stopped release had deleted the source already (its topic may be left).
fn checkpoint_to_wait_for(sources: &[String]) -> bool {
    sources.iter().any(|s| s == "kafka")
}

/// The range aggregation of `day` that cuts a title's days into its periods
/// at `cuts` (`crate::catalog::Title::period_cuts`): one range from the start
/// to the first cut, one between each two cuts, one from the last cut on.
fn period_ranges(cuts: &[u32]) -> Value {
    let mut ranges = vec![serde_json::json!({"to": cuts[0]})];
    ranges.extend(
        cuts.windows(2)
            .map(|w| serde_json::json!({"from": w[0], "to": w[1]})),
    );
    ranges.push(serde_json::json!({"from": cuts[cuts.len() - 1]}));
    Value::Array(ranges)
}

/// A by-period search's answer: the title's documents in each place, by
/// period. A range is told by its start (none for the first, else a cut), not
/// by its position or key. Each place's counts must add up to its documents,
/// so an answer that doesn't carry the ranges isn't taken for no documents.
fn period_docs_of(
    v: &Value,
    lccn: &str,
    cuts: &[u32],
) -> anyhow::Result<std::collections::BTreeMap<String, Vec<u64>>> {
    let places = v["aggregations"]["places"]["buckets"]
        .as_array()
        .with_context(|| format!("the search answered no place buckets for {lccn}"))?;
    let mut out = std::collections::BTreeMap::new();
    for p in places {
        let Some(place) = p["key"].as_str().filter(|k| !k.is_empty()) else {
            continue;
        };
        let ranges = p["periods"]["buckets"]
            .as_array()
            .with_context(|| format!("the search answered no periods for {lccn} in {place}"))?;
        let mut counts = vec![0u64; cuts.len() + 1];
        for r in ranges {
            let i = match r["from"].as_f64().filter(|f| f.is_finite() && *f >= 0.0) {
                None => 0,
                Some(from) => cuts
                    .iter()
                    .position(|&c| f64::from(c) == from)
                    .map(|i| i + 1)
                    .with_context(|| {
                        format!("{lccn} in {place}: a range from {from}, not a cut")
                    })?,
            };
            counts[i] = r["doc_count"]
                .as_u64()
                .with_context(|| format!("{lccn} in {place}: a range without `doc_count`"))?;
        }
        let docs = p["doc_count"]
            .as_u64()
            .with_context(|| format!("{lccn} has no `doc_count` in {place}"))?;
        anyhow::ensure!(
            counts.iter().sum::<u64>() == docs,
            "{lccn} has {docs} documents in {place}; its periods hold {counts:?}"
        );
        out.insert(place.to_owned(), counts);
    }
    Ok(out)
}

/// What a writer node that doesn't see itself as a searcher yet answers a
/// search with (Quickwit 0.9.1), just after it starts.
const NO_SEARCHER: &str = "there are no available searcher nodes in the cluster";

/// Documents per ingest request, bounded well under Quickwit's 10 MiB body limit.
const CHUNK_BYTES: usize = 8 * 1024 * 1024;

/// How long one ingest request keeps retrying while the node pushes back
/// (503 "no shards available" once the shard's rate limit is spent, or 429).
/// No attempt starts after this window, but one already in flight runs to the
/// client's 300 s timeout: cutting it short could abandon documents the node
/// has already taken, and resending them would duplicate them.
const INGEST_RETRY_FOR: Duration = Duration::from_secs(600);

/// Which of Quickwit's ingest APIs the release writes through
/// (`USNM_WRITER_INGEST`, #283).
///
/// Ingest v2 (the default) delivers at least once. Its router gives each
/// persist to the ingester 6 s and then sends the whole request again, up
/// to 5 times, but a persist that timed out isn't cancelled: it waits for
/// the ingester's lock and appends its documents anyway. When the lock was
/// held for longer (26 s, once in a 57-hour full rebuild), the node answered
/// 200 and kept two to four copies of a request's pages: 121 extra
/// documents in 23.7 million, which the exact count caught.
///
/// Ingest v1 (`?use_legacy_ingest=true`) appends a request to the node's
/// queue once, before it answers. It answers 429 when the queue is full and
/// 404 before the index's queue exists, both before it appends anything;
/// those requests are sent again, and nothing else is. Its source can't be
/// closed, so the release runs its final merges by restarting the writer
/// (`merges::seal_restarting`). It needs a writer node the release runs.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum IngestApi {
    #[default]
    V2,
    V1,
}

impl IngestApi {
    pub const VAR: &'static str = "USNM_WRITER_INGEST";

    /// `v2` (or unset or empty) or `v1`.
    pub fn parse(value: Option<&str>) -> anyhow::Result<Self> {
        match value.map(str::trim) {
            None | Some("") | Some("v2") => Ok(Self::V2),
            Some("v1") => Ok(Self::V1),
            Some(other) => bail!("{} must be `v1` or `v2`, not `{other}`", Self::VAR),
        }
    }

    pub fn from_env() -> anyhow::Result<Self> {
        Self::parse(std::env::var(Self::VAR).ok().as_deref())
    }

    pub fn name(self) -> &'static str {
        match self {
            Self::V2 => "v2",
            Self::V1 => "v1",
        }
    }

    /// Kafka (`crate::kafka`) only with v1: the restart-based final merges
    /// (`merges::seal_restarting`) are v1's; v2's `merges::seal` would wait
    /// for `_ingest-source`, which a Kafka build never uses.
    pub fn check_kafka(self, kafka: bool) -> anyhow::Result<()> {
        if kafka && self != Self::V1 {
            bail!(
                "USNM_WRITER_KAFKA needs {}=v1, not `{}`",
                Self::VAR,
                self.name()
            );
        }
        Ok(())
    }

    /// Whether a request answered `status` was certainly not appended, so
    /// sending it again can't duplicate anything.
    fn retry(self, status: reqwest::StatusCode) -> bool {
        use reqwest::StatusCode as S;
        match self {
            // At least once: `finish` checks the count, so a duplicate
            // fails the release rather than go unnoticed.
            Self::V2 => status == S::SERVICE_UNAVAILABLE || status == S::TOO_MANY_REQUESTS,
            Self::V1 => status == S::TOO_MANY_REQUESTS || status == S::NOT_FOUND,
        }
    }
}

/// An index whose pages go through Kafka, and its topic.
#[derive(Debug, Clone, PartialEq, Eq)]
struct KafkaIndex {
    id: String,
    topic: String,
}

impl KafkaIndex {
    /// `id`'s, given its metadata: the topic is named after the index's uid,
    /// so a finish finds the name again after the source is gone.
    fn new(id: &str, metadata: &Value) -> anyhow::Result<Self> {
        let uid = metadata["index_uid"]
            .as_str()
            .filter(|uid| {
                uid.strip_prefix(id)
                    .and_then(|rest| rest.strip_prefix(':'))
                    .is_some_and(|ulid| !ulid.is_empty())
            })
            .with_context(|| {
                format!("the metadata of `{id}` has no index_uid to name its Kafka topic after")
            })?;
        Ok(Self {
            id: id.to_owned(),
            topic: crate::kafka::Kafka::topic(uid),
        })
    }
}

/// Ingests into a Quickwit node that runs the indexer (the sole metastore writer).
pub struct QuickwitSink {
    base: String,
    index_root: String,
    http: reqwest::Client,
    index: Option<String>,
    buf: Vec<u8>,
    /// First pause after pushback; doubles up to 8 s.
    retry_initial: Duration,
    retry_for: Duration,
    stats: Arc<SinkStats>,
    /// How `finish` waits for the new index's merges.
    merge_wait: MergeWait,
    /// The new index's split target when it isn't the template's (a main
    /// index with `MainLayout::split_docs`), for the merge checks.
    split_docs: Option<u64>,
    /// The writer node's output, when this release runs the node.
    events: Option<Arc<NodeEvents>>,
    /// The writer node's process, when this release runs the node: ingest
    /// v1 restarts it for the final merges.
    process: Option<Arc<WriterProcess>>,
    ingest: IngestApi,
    /// The broker a partitioned main index's pages go through (`crate::kafka`).
    kafka: Option<crate::kafka::Kafka>,
    /// The index with a Kafka topic and source, when it is the current one.
    kafka_index: Option<KafkaIndex>,
    /// When the writer node this release runs started, in seconds since the
    /// epoch: splits staged before it are a stopped writer's.
    node_started: Option<i64>,
    /// The current index is a stopped release's, taken up by `attach`: its
    /// Kafka source and topic may be gone already.
    resumed: bool,
    /// While a finish replays its build, the lines that say how the
    /// writer's merges go; `finish` stops it.
    replay_watch: Option<merges::MergeWatch>,
    /// The writer is a cluster this release doesn't run
    /// (`USNM_WRITER_CLUSTER_URL`): nothing is started or restarted, and
    /// `finish` waits for the cluster's merges (`merges::seal_cluster`).
    cluster: Option<merges::ClusterWriter>,
}

/// Posts ingest requests to one index on the writer node: the request,
/// v1/v2's retries, and the check that the node took every document.
#[derive(Clone)]
pub struct Poster {
    http: reqwest::Client,
    base: String,
    id: String,
    ingest: IngestApi,
    retry_initial: Duration,
    retry_for: Duration,
    stats: Arc<SinkStats>,
    events: Option<Arc<NodeEvents>>,
}

impl Poster {
    async fn post(&self, commit: &str, body: bytes::Bytes) -> anyhow::Result<()> {
        if let Some(e) = &self.events {
            e.check()?;
        }
        let id = self.id.as_str();
        let url = match self.ingest {
            IngestApi::V2 => format!("{}/api/v1/{id}/ingest?commit={commit}", self.base),
            IngestApi::V1 => format!(
                "{}/api/v1/{id}/ingest?commit={commit}&use_legacy_ingest=true",
                self.base
            ),
        };
        let deadline = tokio::time::Instant::now() + self.retry_for;
        let mut pause = self.retry_initial;
        let mut attempt = 1u32;
        let (status, text) = loop {
            let sent = self
                .http
                .post(&url)
                .header("content-type", "application/json")
                .body(body.clone())
                .send()
                .await
                .map_err(anyhow::Error::from);
            // A request with no answer (a timeout, a dropped connection) may
            // have been taken: it is never sent again.
            let resp = merges::explained(self.events.as_deref(), sent).await?;
            let status = resp.status();
            let text = resp.text().await.unwrap_or_default();
            // The whole request is sent again.
            if !self.ingest.retry(status) || tokio::time::Instant::now() + pause > deadline {
                break (status, text);
            }
            tracing::warn!(
                index = id,
                status = status.as_u16(),
                attempt,
                pause_ms = pause.as_millis() as u64,
                error = %text.chars().take(200).collect::<String>(),
                "Quickwit pushed back; retrying"
            );
            self.stats.retried(status.as_u16());
            tokio::time::sleep(pause).await;
            pause = (pause * 2).min(Duration::from_secs(8));
            attempt += 1;
        };
        if !status.is_success() {
            bail!(
                "ingest into `{id}` returned {status}: {}",
                text.chars().take(300).collect::<String>()
            );
        }
        let v: Value = serde_json::from_str(&text).context("ingest response")?;
        let docs = body.iter().filter(|&&b| b == b'\n').count() as u64;
        // v1 doesn't count rejected documents (it drops them as it indexes);
        // the final count catches them.
        let accepted = match self.ingest {
            IngestApi::V2 => v["num_rejected_docs"].as_u64() == Some(0),
            IngestApi::V1 => v["num_docs_for_processing"].as_u64() == Some(docs),
        };
        if !accepted {
            bail!(
                "ingest into `{id}` did not take all {docs} documents: {}",
                text.chars().take(500).collect::<String>()
            );
        }
        self.stats.sent(docs, body.len() as u64);
        Ok(())
    }
}

/// JSON lines to one index: in v1 requests of at most [`CHUNK_BYTES`], one
/// at a time, or to its Kafka topic (`crate::kafka`):
/// [`QuickwitSink::line_sender`].
pub enum LineSender {
    Http { poster: Poster, buf: Vec<u8> },
    Kafka(Box<crate::kafka::Producer>),
}

impl LineSender {
    pub async fn add_line(&mut self, line: &[u8]) -> anyhow::Result<()> {
        let (poster, buf) = match self {
            Self::Kafka(p) => return p.add_line(line).await,
            Self::Http { poster, buf } => (poster, buf),
        };
        if line.len() + 1 > CHUNK_BYTES {
            bail!(
                "a document is {} bytes, over the {CHUNK_BYTES}-byte ingest request limit",
                line.len() + 1
            );
        }
        if buf.len() + line.len() + 1 > CHUNK_BYTES {
            let body = bytes::Bytes::from(std::mem::take(buf));
            poster.post("auto", body).await?;
        }
        buf.extend_from_slice(line);
        buf.push(b'\n');
        Ok(())
    }

    /// The writer lock's flag, for Kafka's watch to stop on.
    pub fn set_lease_lost(&mut self, lost: Option<Arc<std::sync::atomic::AtomicBool>>) {
        if let Self::Kafka(p) = self {
            p.set_lease_lost(lost);
        }
    }

    /// A decade file's last line went in: Kafka moves to the next partition.
    pub async fn end_file(&mut self) -> anyhow::Result<()> {
        match self {
            Self::Kafka(p) => p.end_file().await,
            Self::Http { .. } => Ok(()),
        }
    }

    /// The lines not sent yet. Over HTTP, never none once a line was added (a
    /// request goes only when the next line wouldn't fit): the release gives
    /// them back to the sink, whose `finish` sends them with the forced
    /// commit, as when the pages went out in line. Kafka sends its last
    /// records, waits until the index holds them all (`Producer::drain`, so
    /// a stall at the end gets the watch's restart too), and returns none.
    pub async fn into_unsent(self) -> anyhow::Result<Vec<u8>> {
        match self {
            Self::Kafka(mut p) => {
                p.drain().await?;
                Ok(Vec::new())
            }
            Self::Http { buf, .. } => Ok(buf),
        }
    }
}

/// The settings every sink's client has.
fn http_client() -> reqwest::ClientBuilder {
    reqwest::Client::builder().timeout(Duration::from_secs(300))
}

/// The error of a finish whose index still has a Kafka source, on brokers
/// that don't have its topic.
fn no_topic(index_id: &str, topic: &str) -> anyhow::Error {
    anyhow::anyhow!(
        "`{index_id}` still has its Kafka source, but the brokers in USNM_WRITER_KAFKA have no \
         topic {topic}: a release deletes the source first, so check that the setting is the one \
         the release ran with. Nothing was deleted"
    )
}

impl QuickwitSink {
    /// Search `index_id` with `body`; the answer, or why there is none.
    async fn search(&self, index_id: &str, body: &Value) -> anyhow::Result<Value> {
        let resp = self
            .http
            .post(format!("{}/api/v1/{index_id}/search", self.base))
            .json(body)
            .send()
            .await;
        let resp = merges::explained(self.events.as_deref(), resp.map_err(Into::into)).await?;
        let status = resp.status();
        let text = resp.text().await.unwrap_or_default();
        if !status.is_success() {
            bail!(
                "reading the titles of `{index_id}` returned {status}: {}",
                text.chars().take(500).collect::<String>()
            );
        }
        serde_json::from_str(&text).context("search response")
    }

    /// `index_root` is where new indexes live (`azure://qw-index` or `file:///…`).
    pub fn new(base_url: &str, index_root: &str) -> anyhow::Result<Self> {
        Ok(Self {
            base: base_url.trim_end_matches('/').to_owned(),
            index_root: index_root.trim_end_matches('/').to_owned(),
            http: http_client().build()?,
            index: None,
            buf: Vec::new(),
            retry_initial: Duration::from_millis(500),
            retry_for: INGEST_RETRY_FOR,
            stats: Arc::default(),
            merge_wait: MergeWait::default(),
            split_docs: None,
            events: None,
            process: None,
            ingest: IngestApi::default(),
            kafka: None,
            kafka_index: None,
            node_started: None,
            resumed: false,
            replay_watch: None,
            cluster: None,
        })
    }

    /// Write through `cluster`, a Quickwit cluster this release doesn't run
    /// (its URL is this sink's): nothing starts or restarts a node, and
    /// `finish` waits for the cluster instead. `work_dir` is this release's
    /// own (its spill files), whose free disk progress reports. Requests go
    /// to the nodes themselves: through no proxy the environment names, and
    /// to no other address a node redirects to.
    pub fn cluster(
        mut self,
        cluster: merges::ClusterWriter,
        work_dir: &std::path::Path,
    ) -> anyhow::Result<Self> {
        self.http = http_client()
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .build()?;
        self.stats = Arc::new(SinkStats {
            work_dir: Some(work_dir.to_owned()),
            ..SinkStats::default()
        });
        self.cluster = Some(cluster);
        Ok(self)
    }

    /// Report the free disk of `node`'s work directory and its memory in
    /// release progress, and stop the release if its output reports a full
    /// disk or a failed merge. Call before sending anything.
    pub fn watching(mut self, node: &QuickwitNode) -> Self {
        self.stats = Arc::new(SinkStats {
            work_dir: Some(node.work_dir.clone()),
            node_pid: AtomicU32::new(node.pid().unwrap_or(0)),
            ..SinkStats::default()
        });
        self.events = Some(node.events.clone());
        self.process = Some(node.process.clone());
        self.node_started = Some(node.started);
        self
    }

    /// Send a partitioned main index's pages through `kafka`
    /// (`crate::kafka`); the rest stays on the ingest API.
    pub fn kafka(mut self, kafka: Option<crate::kafka::Kafka>) -> Self {
        self.kafka = kafka;
        self
    }

    /// Write through `api` (`IngestApi::from_env` in a release).
    pub fn ingest(mut self, api: IngestApi) -> Self {
        self.ingest = api;
        self
    }

    /// How long `finish` may wait for merges, and how it polls.
    pub fn merges(mut self, wait: MergeWait) -> Self {
        self.merge_wait = wait;
        self
    }

    fn node(&self) -> merges::Node<'_> {
        merges::Node {
            http: &self.http,
            base: &self.base,
        }
    }

    async fn send(&mut self, commit: &str) -> anyhow::Result<()> {
        if self.buf.is_empty() && commit != "force" {
            return Ok(());
        }
        let body = bytes::Bytes::from(std::mem::take(&mut self.buf));
        self.poster()?.post(commit, body).await
    }

    /// What posting a request to this sink's index needs, owned.
    fn poster(&self) -> anyhow::Result<Poster> {
        Ok(Poster {
            http: self.http.clone(),
            base: self.base.clone(),
            id: self.index.clone().context("no index created")?,
            ingest: self.ingest,
            retry_initial: self.retry_initial,
            retry_for: self.retry_for,
            stats: Arc::clone(&self.stats),
            events: self.events.clone(),
        })
    }

    /// An owned sender of JSON lines to this sink's index, for
    /// `crate::decade_order` to send a decade's file while the release
    /// reads on: to the index's Kafka topic when it has one, otherwise the
    /// same requests `add_line` would post, one at a time.
    pub async fn line_sender(&self) -> anyhow::Result<LineSender> {
        if let (Some(k), Some(KafkaIndex { id, topic })) = (&self.kafka, &self.kafka_index) {
            if self.index.as_ref() == Some(id) {
                // The writer node this release runs can be restarted for a
                // stalled source; one it doesn't run can't.
                let restart = self.process.as_ref().map(|p| {
                    Arc::new(ProcessRestart {
                        process: Arc::clone(p),
                        stats: Arc::clone(&self.stats),
                    }) as Arc<dyn merges::Restart>
                });
                let mut watch =
                    crate::kafka::Watch::new(self.http.clone(), &self.base, id, restart)?;
                if self.cluster.is_some() {
                    watch = watch.external();
                }
                return Ok(LineSender::Kafka(Box::new(
                    k.producer(topic, Arc::clone(&self.stats), Some(watch))
                        .await?,
                )));
            }
        }
        Ok(LineSender::Http {
            poster: self.poster()?,
            buf: Vec::new(),
        })
    }

    async fn add_source(&self, index_id: &str, yaml: &str) -> anyhow::Result<()> {
        let resp = self
            .http
            .post(format!("{}/api/v1/indexes/{index_id}/sources", self.base))
            .header("content-type", "application/yaml")
            .body(yaml.to_owned())
            .send()
            .await?;
        if !resp.status().is_success() {
            let status = resp.status();
            bail!(
                "adding a source to `{index_id}` returned {status}: {}",
                resp.text()
                    .await
                    .unwrap_or_default()
                    .chars()
                    .take(300)
                    .collect::<String>()
            );
        }
        Ok(())
    }

    async fn delete_source(&self, index_id: &str, source_id: &str) -> anyhow::Result<()> {
        let resp = self
            .http
            .delete(format!(
                "{}/api/v1/indexes/{index_id}/sources/{source_id}",
                self.base
            ))
            .send()
            .await?;
        if !resp.status().is_success() {
            let status = resp.status();
            bail!(
                "deleting source `{source_id}` of `{index_id}` returned {status}: {}",
                resp.text()
                    .await
                    .unwrap_or_default()
                    .chars()
                    .take(300)
                    .collect::<String>()
            );
        }
        Ok(())
    }

    /// Delete `id`'s Kafka source and its topic, once the index holds every
    /// record. A stopped release's may be gone already (`attach`): its topic
    /// is then deleted only if that release noted these brokers, since
    /// another Kafka cluster can hold a topic of the same name.
    async fn delete_kafka(&mut self, KafkaIndex { id, topic }: &KafkaIndex) -> anyhow::Result<()> {
        let left = !self.resumed || checkpoint_to_wait_for(&self.node().sources(id).await?);
        let known = match (&self.kafka, &self.stats.work_dir) {
            (Some(k), Some(dir)) if left => {
                k.record_topic(dir, topic)?;
                true
            }
            (Some(k), Some(dir)) => k.recorded_topic(dir, topic),
            _ => left,
        };
        if left {
            self.delete_source(id, "kafka").await?;
        }
        self.kafka_index = None;
        if !known {
            tracing::warn!(
                index = id,
                topic,
                "the Kafka source is gone, and this work directory has no note that it read from \
                 the brokers in USNM_WRITER_KAFKA: leaving its topic. Every record is in the \
                 index, so delete the topic by hand if it is still there"
            );
            return Ok(());
        }
        if let Some(k) = &self.kafka {
            if self.cluster.is_some() {
                // Between two bounded merge waits, so bounded too.
                k.delete_topic_bounded(topic, self.resumed).await?;
            } else if self.resumed {
                k.delete_topic_if_exists(topic).await?;
            } else {
                k.delete_topic(topic).await?;
            }
        }
        Ok(())
    }

    async fn count(&self, id: &str) -> anyhow::Result<u64> {
        let counted = self.count_once(id).await;
        merges::explained(self.events.as_deref(), counted).await
    }

    async fn count_once(&self, id: &str) -> anyhow::Result<u64> {
        let v: Value = self
            .http
            .get(format!(
                "{}/api/v1/{id}/search?query=*&max_hits=0",
                self.base
            ))
            .send()
            .await?
            .error_for_status()?
            .json()
            .await?;
        v["num_hits"]
            .as_u64()
            .context("search response has no num_hits")
    }
}

#[async_trait]
impl IndexSink for QuickwitSink {
    async fn line_sender(&mut self) -> anyhow::Result<Option<LineSender>> {
        QuickwitSink::line_sender(self).await.map(Some)
    }

    async fn create(&mut self, index_id: &str, layout: MainLayout) -> anyhow::Result<()> {
        // The main index takes this run's writer tuning and layout; the
        // Japanese index (about 11k pages) keeps its template's.
        let tuning = WriterTuning::from_env()?;
        if tuning != WriterTuning::default() {
            tracing::info!(heap = %tuning.heap, commit_timeout_secs = tuning.commit_timeout_secs, queue = %tuning.queue, "writer tuning");
        }
        if layout.decades.on() {
            tracing::info!(index = index_id, layout = ?layout.decades, "decade layout");
        }
        if layout.text != TextLayout::Separate {
            tracing::info!(
                index = index_id,
                text_layout = layout.text.version(),
                "one searched text field"
            );
        }
        if let Some(docs) = layout.split_docs {
            tracing::info!(index = index_id, split_docs = docs, "split target");
        }
        let template = main_template(&tuning, layout)?;
        self.create_with(index_id, &template).await?;
        self.split_docs = layout.split_docs;
        // A partitioned base's decade files go through Kafka (`crate::kafka`).
        // Only a partitioned base sends decade files (`crate::decade_order`); a
        // delta tagged by decade goes in line, through v1.
        if let (Some(k), Decades::Partitioned) = (self.kafka.clone(), layout.decades) {
            self.ingest.check_kafka(true)?;
            let read = self.node().index_metadata(index_id).await;
            let metadata = merges::explained(self.events.as_deref(), read).await?;
            let kafka_index = KafkaIndex::new(index_id, &metadata)?;
            k.create_topic(&kafka_index.topic).await?;
            self.add_source(index_id, &k.source_yaml(&kafka_index.topic))
                .await?;
            self.kafka_index = Some(kafka_index);
            tracing::info!(index = index_id, pipelines = k.partitions, "Kafka source");
        }
        Ok(())
    }

    async fn create_with(&mut self, index_id: &str, template: &str) -> anyhow::Result<()> {
        let config = template
            .replace("${INDEX_ID}", index_id)
            .replace("${INDEX_URI}", &format!("{}/{index_id}", self.index_root));
        let sent = self
            .http
            .post(format!("{}/api/v1/indexes", self.base))
            .header("content-type", "application/yaml")
            .body(config)
            .send()
            .await
            .map_err(anyhow::Error::from);
        let resp = merges::explained(self.events.as_deref(), sent).await?;
        if !resp.status().is_success() {
            let status = resp.status();
            let text = resp.text().await.unwrap_or_default();
            bail!(
                "creating index `{index_id}` returned {status}: {}",
                text.chars().take(300).collect::<String>()
            );
        }
        self.index = Some(index_id.to_owned());
        self.split_docs = None;
        self.resumed = false;
        Ok(())
    }

    async fn add(&mut self, doc: &Value) -> anyhow::Result<()> {
        self.add_line(&serde_json::to_vec(doc)?).await
    }

    async fn add_line(&mut self, line: &[u8]) -> anyhow::Result<()> {
        if line.len() + 1 > CHUNK_BYTES {
            let doc_id = serde_json::from_slice::<Value>(line)
                .ok()
                .and_then(|d| d["doc_id"].as_str().map(str::to_owned));
            bail!(
                "document `{}` is {} bytes, over the {CHUNK_BYTES}-byte ingest request limit",
                doc_id.as_deref().unwrap_or("?"),
                line.len() + 1
            );
        }
        // Send first if this document would push the request over the limit.
        if self.buf.len() + line.len() + 1 > CHUNK_BYTES {
            self.send("auto").await?;
        }
        self.buf.extend_from_slice(line);
        self.buf.push(b'\n');
        Ok(())
    }

    /// Commit, confirm the count, then wait for the index's merges and
    /// close it (`merges::seal`): nothing is published half merged.
    async fn finish(&mut self, expected: u64) -> anyhow::Result<()> {
        // The merge wait logs its own lines from here.
        self.replay_watch = None;
        // A forced commit publishes everything still buffered in the node.
        // `add` always leaves its document in the buffer, so an empty one
        // means none was added (a batch with no text): there is nothing to
        // commit, and the node rejects an empty request (411).
        if !self.buf.is_empty() {
            self.send("force").await?;
        }
        let id = self.index.clone().context("no index created")?;
        let kafka_index = self.kafka_index.clone().filter(|k| k.id == id);
        let via_kafka = kafka_index.is_some();
        // A finish on a writer cluster: first the source's checkpoint at the
        // last record of every partition. A release's producer waited for
        // that already (`Producer::drain`), so a release asks Kafka nothing
        // here: a broker that is gone by now would fail it before the line
        // that lets a finish take it up. Nor does a finish whose stopped
        // release deleted the source and not yet its topic: a deleted source
        // has no checkpoint to move, and it went only after every record was
        // indexed.
        let source_left = match (via_kafka, &self.cluster) {
            (true, Some(_)) if self.resumed => {
                let sources = self.node().sources(&id).await?;
                let left = checkpoint_to_wait_for(&sources);
                if !left {
                    tracing::info!(
                        index = %id,
                        "no Kafka source: the stopped release deleted it, with every record \
                         indexed; only its topic is left to delete"
                    );
                }
                left
            }
            _ => false,
        };
        if let (true, Some(k), Some(KafkaIndex { topic, .. })) =
            (source_left, &self.kafka, &kafka_index)
        {
            match k.ends(topic).await? {
                Some((earliest, ends)) => {
                    tracing::info!(
                        index = %id,
                        records = ends.iter().sum::<i64>(),
                        "writer cluster: waiting for the Kafka source to reach every \
                         partition's end"
                    );
                    crate::kafka::Watch::new(self.http.clone(), &self.base, &id, None)?
                        .external()
                        .reach(&ends, &earliest)
                        .await?;
                }
                // The source is still there, and a release deletes it
                // before its topic: these aren't the brokers it reads from.
                None => return Err(no_topic(&id, topic)),
            }
        }
        // Kafka's backlog can take a while to index, and its pipelines' last
        // splits wait for their commit timeout (the forced commit is v1's
        // only): wait while the count grows, for the longer of 20 minutes
        // and the commit timeout plus 10 without progress. Otherwise 4 minutes.
        let patience = if via_kafka {
            let commit = u64::from(WriterTuning::from_env()?.commit_timeout_secs);
            (1200u64.max(commit + 600) / 2) as u32
        } else {
            120
        };
        let mut last = 0;
        let mut still = 0;
        while still < patience {
            let n = self.count(&id).await?;
            if n >= expected {
                last = n;
                break;
            }
            still = if n > last { 0 } else { still + 1 };
            last = n;
            tokio::time::sleep(Duration::from_secs(2)).await;
        }
        if last != expected {
            bail!("index `{id}` holds {last} documents, expected {expected}");
        }

        let split_target = self
            .split_docs
            .unwrap_or_else(merges::template_split_target);
        let layout = match (self.cluster.clone(), self.ingest) {
            // Both ingest APIs: nothing here closes a source or restarts a
            // node, so the wait is the same.
            (Some(cluster), _) => {
                let cluster = &cluster;
                // Deleting the Kafka source stops its pipelines, which can
                // start merges of their own. So the source goes after a
                // first wait (its splits merge while it is there: Quickwit
                // merges by source), and the wait that seals comes after it.
                if let Some(kafka_index) = &kafka_index {
                    merges::settle_cluster(
                        &self.node(),
                        cluster,
                        &id,
                        &self.merge_wait,
                        self.stats.work_dir.as_deref(),
                    )
                    .await?;
                    self.delete_kafka(kafka_index).await?;
                }
                merges::seal_cluster(
                    &self.node(),
                    cluster,
                    &id,
                    expected,
                    split_target,
                    &self.merge_wait,
                    self.stats.work_dir.as_deref(),
                )
                .await?
            }
            (None, IngestApi::V2) => {
                merges::seal(
                    &self.node(),
                    &id,
                    expected,
                    split_target,
                    self.events.as_deref(),
                    &self.merge_wait,
                    self.stats.work_dir.as_deref(),
                )
                .await?
            }
            (None, IngestApi::V1) => {
                let (Some(process), Some(events)) = (&self.process, &self.events) else {
                    bail!(
                        "{}=v1 runs the final merges by restarting the writer: it needs a writer \
                         the release runs (--quickwit-bin)",
                        IngestApi::VAR
                    );
                };
                let writer = Restarting {
                    process,
                    stats: &self.stats,
                };
                merges::seal_restarting(
                    &self.node(),
                    &writer,
                    &id,
                    expected,
                    split_target,
                    events,
                    &self.merge_wait,
                    self.stats.work_dir.as_deref(),
                )
                .await?
            }
        };
        // The Kafka source stays through the final merges, so its splits
        // get the final merge factor too (Quickwit merges by source); then
        // it and its topic go: every record is in the index. A writer
        // cluster's went before its last wait, above.
        if let (Some(kafka_index), None) = (&kafka_index, &self.cluster) {
            self.delete_kafka(kafka_index).await?;
        }
        tracing::info!(
            index = %id,
            splits = layout.splits,
            "merged; the index is closed to further writes"
        );
        Ok(())
    }

    /// The stopped release's index, as `create` would have left it: its
    /// split target, and its Kafka source and topic when the release sent
    /// through Kafka. Before anything is counted or merged, its merge
    /// policy is the template's again if the release stopped with the final
    /// merges' in place, and the splits a stopped writer left staged are
    /// marked for deletion: they hold no document the published splits
    /// don't, and `publish-staged` refuses an index that has any.
    async fn attach(&mut self, index_id: &str, layout: MainLayout) -> anyhow::Result<()> {
        // A writer cluster keeps running between a release and its finish,
        // so no staged split is known to be a stopped writer's: none is
        // marked for deletion.
        let started = match (&self.cluster, self.node_started) {
            (Some(_), _) => None,
            (None, Some(started)) => Some(started),
            (None, None) => bail!(
                "taking up `{index_id}` needs a writer node this command runs (--quickwit-bin): \
                 the splits staged before it started are the stopped writer's"
            ),
        };
        let node = self.node();
        let events = self.events.as_deref();
        let metadata = merges::explained(events, node.index_metadata(index_id).await)
            .await
            .with_context(|| format!("`{index_id}` isn't in the writer's metastore"))?;
        // Every check of the Kafka settings comes before the first change to
        // the index: a finish that has them wrong leaves it as it was.
        let sources = merges::source_ids(&metadata);
        // Only a partitioned base sends through Kafka (`create`).
        let kafka = self
            .kafka
            .as_ref()
            .filter(|_| layout.decades == Decades::Partitioned);
        if sources.iter().any(|s| s == "kafka") && kafka.is_none() {
            bail!(
                "`{index_id}` has a Kafka source: set USNM_WRITER_KAFKA (and its partitions) as the \
                 release had them, so the writer runs the source's pipelines and merges its splits"
            );
        }
        let kafka_index = match kafka {
            Some(k) => {
                self.ingest.check_kafka(true)?;
                let kafka_index = KafkaIndex::new(index_id, &metadata)?;
                let source = metadata["sources"]
                    .as_array()
                    .and_then(|s| s.iter().find(|s| s["source_id"] == "kafka"));
                if let Some(source) = source {
                    k.check_source(index_id, &kafka_index.topic, source)?;
                    // `finish` reads the ends again for its wait: the source
                    // is still catching up until then.
                    if self.cluster.is_some() && k.ends(&kafka_index.topic).await?.is_none() {
                        return Err(no_topic(index_id, &kafka_index.topic));
                    }
                }
                Some(kafka_index)
            }
            None => None,
        };
        if let Some(fixed) = merges::template_merge_factor(&metadata["index_config"])? {
            tracing::warn!(
                index = index_id,
                "the stopped release left the final merges' merge factor in the index's config; \
                 putting the template's back"
            );
            merges::explained(events, node.update_index(index_id, &fixed).await).await?;
        }
        let staged = match started {
            Some(started) => {
                merges::explained(events, node.staged_splits_before(index_id, started).await)
                    .await?
            }
            None => Vec::new(),
        };
        if !staged.is_empty() {
            tracing::warn!(
                index = index_id,
                splits = staged.len(),
                first = ?staged.iter().take(10).collect::<Vec<_>>(),
                "marking the splits a stopped writer left staged for deletion"
            );
            merges::explained(events, node.mark_for_deletion(index_id, &staged).await).await?;
        }
        if kafka_index.is_some() {
            self.kafka_index = kafka_index;
        }
        self.index = Some(index_id.to_owned());
        self.split_docs = layout.split_docs;
        self.resumed = true;
        self.replay_watch = Some(merges::MergeWatch::start(
            self.http.clone(),
            self.base.clone(),
            index_id.to_owned(),
            "replay",
            self.stats.work_dir.clone(),
        ));
        tracing::info!(
            index = index_id,
            sources = ?sources,
            split_docs = layout.split_docs,
            "took up the stopped release's index"
        );
        Ok(())
    }

    async fn has_index(&mut self, index_id: &str) -> anyhow::Result<bool> {
        let node = self.node();
        merges::explained(self.events.as_deref(), node.has_index(index_id).await).await
    }

    /// A writer just started takes a moment to see itself as a searcher;
    /// until then it answers searches with an error that says so.
    async fn published_docs(&mut self, index_id: &str) -> anyhow::Result<u64> {
        let until = tokio::time::Instant::now() + Duration::from_secs(60);
        let text = loop {
            let resp = self
                .http
                .get(format!(
                    "{}/api/v1/{index_id}/search?query=*&max_hits=0",
                    self.base
                ))
                .send()
                .await;
            let resp = merges::explained(self.events.as_deref(), resp.map_err(Into::into)).await?;
            let status = resp.status();
            let text = resp.text().await.unwrap_or_default();
            if status.is_success() {
                break text;
            }
            if !text.contains(NO_SEARCHER) || tokio::time::Instant::now() >= until {
                bail!(
                    "counting `{index_id}` returned {status}: {}",
                    text.chars().take(500).collect::<String>()
                );
            }
            tokio::time::sleep(Duration::from_secs(1)).await;
        };
        let v: Value = serde_json::from_str(&text).context("search response")?;
        v["num_hits"]
            .as_u64()
            .context("search response has no num_hits")
    }

    /// From the published splits, when each holds one decade (a partitioned
    /// index's do).
    async fn decade_docs(
        &mut self,
        index_id: &str,
    ) -> anyhow::Result<Option<std::collections::BTreeMap<u16, u64>>> {
        let node = self.node();
        let splits = merges::explained(self.events.as_deref(), node.splits(index_id).await).await?;
        if splits
            .iter()
            .any(|s| s.partition_id == 0 || s.decades.len() != 1)
        {
            return Ok(None);
        }
        let mut by = std::collections::BTreeMap::new();
        for s in &splits {
            *by.entry(s.decades[0]).or_default() += s.docs;
        }
        Ok(Some(by))
    }

    /// One search of the published splits: each title's terms and its
    /// documents' lowest and highest `sort_key`. Then, for each title in
    /// `cuts` that has documents, one search of its documents by place and
    /// period: a range of `day` for each period, so every document is
    /// counted in the period its date falls in.
    async fn title_fields(
        &mut self,
        index_id: &str,
        cuts: &PeriodCuts,
    ) -> anyhow::Result<Option<TitleFieldsByLccn>> {
        let terms = |field: &str| serde_json::json!({"terms": {"field": field, "size": 64}});
        let body = serde_json::json!({
            "query": "*",
            "max_hits": 0,
            "aggs": {"titles": {
                "terms": {"field": "lccn", "size": TITLE_BUCKETS},
                "aggs": {
                    "places": terms("place_id"),
                    "shards": terms("place_shard"),
                    "states": terms("state"),
                    "languages": terms("language"),
                    "first": {"min": {"field": "sort_key"}},
                    "last": {"max": {"field": "sort_key"}},
                },
            }},
        });
        let mut out = title_fields_of(&self.search(index_id, &body).await?)?;
        for (lccn, cuts) in cuts {
            let Some(fields) = out.get_mut(lccn) else {
                continue;
            };
            anyhow::ensure!(
                !cuts.is_empty() && lccn.bytes().all(|b| b.is_ascii_alphanumeric()),
                "can't count the documents of `{lccn}` by period"
            );
            let mut places = terms("place_id");
            places["aggs"] = serde_json::json!({
                "periods": {"range": {"field": "day", "ranges": period_ranges(cuts)}},
            });
            let body = serde_json::json!({
                "query": format!("lccn:IN [{lccn}]"),
                "max_hits": 0,
                "aggs": {"places": places},
            });
            fields.by_period = period_docs_of(&self.search(index_id, &body).await?, lccn, cuts)?;
        }
        Ok(Some(out))
    }

    fn backend(&self) -> &'static str {
        "quickwit"
    }

    async fn engine(&mut self) -> Option<String> {
        let v: Value = self
            .http
            .get(format!("{}/api/v1/version", self.base))
            .send()
            .await
            .ok()?
            .error_for_status()
            .ok()?
            .json()
            .await
            .ok()?;
        let version = v["build"]["version"].as_str()?;
        Some(match v["build"]["commit_short_hash"].as_str() {
            Some(c) if !c.is_empty() => format!("Quickwit {version} ({c})"),
            _ => format!("Quickwit {version}"),
        })
    }

    async fn layout(&mut self, index_ids: &[String]) -> anyhow::Result<Vec<IndexLayout>> {
        let node = self.node();
        let mut out = Vec::new();
        for id in index_ids {
            let splits = merges::explained(self.events.as_deref(), node.splits(id).await).await?;
            out.push(IndexLayout::of(id, &splits));
        }
        Ok(out)
    }

    fn stats(&self) -> Arc<SinkStats> {
        self.stats.clone()
    }
}

/// The sink's writer, restarted for ingest v1's final merges: the progress
/// line follows the new process's memory.
struct Restarting<'a> {
    process: &'a WriterProcess,
    stats: &'a SinkStats,
}

#[async_trait]
impl merges::Restart for Restarting<'_> {
    async fn restart(&self) -> anyhow::Result<()> {
        let restarted = self.process.restart().await;
        self.stats.set_node_pid(self.process.pid());
        restarted
    }
}

/// The sink's writer, owned, for a Kafka source that stalled
/// (`crate::kafka::Watch`): the progress line follows the new process.
struct ProcessRestart {
    process: Arc<WriterProcess>,
    stats: Arc<SinkStats>,
}

#[async_trait]
impl merges::Restart for ProcessRestart {
    async fn restart(&self) -> anyhow::Result<()> {
        let restarted = self.process.restart().await;
        self.stats.set_node_pid(self.process.pid());
        restarted
    }
}

/// A node restarted directly (the tests of `merges::seal_restarting`).
#[async_trait]
impl merges::Restart for QuickwitNode {
    async fn restart(&self) -> anyhow::Result<()> {
        self.process.restart().await
    }
}

#[cfg(test)]
mod tests {
    use std::collections::VecDeque;
    use std::sync::{Arc, Mutex};

    use super::*;
    use crate::sink::add_title_fields;

    #[tokio::test]
    async fn requests_stay_under_the_ingest_limit() {
        let mut s = QuickwitSink::new("http://127.0.0.1:9", "file:///tmp/x").unwrap();
        s.index = Some("i".into());
        // Documents that fit are buffered without sending.
        let doc = serde_json::json!({"doc_id": "a", "text": "x".repeat(1000)});
        s.add(&doc).await.unwrap();
        assert!(s.buf.len() < CHUNK_BYTES);
        // One document over the limit is refused, not sent.
        let big = serde_json::json!({"doc_id": "big", "text": "x".repeat(CHUNK_BYTES)});
        let err = s.add(&big).await.unwrap_err().to_string();
        assert!(err.contains("`big`"), "{err}");
    }

    #[tokio::test]
    async fn engine_is_the_nodes_version() {
        let app = axum::Router::new().route(
            "/api/v1/version",
            axum::routing::get(|| async {
                axum::Json(serde_json::json!({
                    "build": {"version": "0.9.1", "commit_short_hash": "abc1234"}
                }))
            }),
        );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let mut s = QuickwitSink::new(&format!("http://{addr}"), "file:///tmp/x").unwrap();
        assert_eq!(
            s.engine().await.as_deref(),
            Some("Quickwit 0.9.1 (abc1234)")
        );
        // Nothing listening: unknown, not an error.
        let mut gone = QuickwitSink::new("http://127.0.0.1:9", "file:///tmp/x").unwrap();
        assert_eq!(gone.engine().await, None);
    }

    /// A fake ingest endpoint that answers with `statuses` in turn (then 200)
    /// and records every body it receives.
    async fn fake_node(statuses: Vec<u16>) -> (QuickwitSink, Arc<Mutex<Vec<Vec<u8>>>>) {
        use axum::http::StatusCode;
        let seen: Arc<Mutex<Vec<Vec<u8>>>> = Arc::default();
        let queue = Arc::new(Mutex::new(std::collections::VecDeque::from(statuses)));
        let app = axum::Router::new().route(
            "/api/v1/{id}/ingest",
            axum::routing::post({
                let seen = seen.clone();
                move |body: axum::body::Bytes| async move {
                    seen.lock().unwrap().push(body.to_vec());
                    match queue.lock().unwrap().pop_front() {
                        Some(code) => (
                            StatusCode::from_u16(code).unwrap(),
                            r#"{"message":"ingest service is unavailable (no shards available)"}"#,
                        ),
                        None => (StatusCode::OK, r#"{"num_rejected_docs":0}"#),
                    }
                }
            }),
        );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let mut s = QuickwitSink::new(&format!("http://{addr}"), "file:///tmp/x").unwrap();
        s.index = Some("i".into());
        s.retry_initial = Duration::from_millis(1);
        s.retry_for = Duration::from_secs(5);
        (s, seen)
    }

    #[tokio::test]
    async fn ingest_retries_while_the_node_pushes_back() {
        let (mut s, seen) = fake_node(vec![503, 429, 503]).await;
        s.buf = b"{\"doc_id\":\"a\"}\n".to_vec();
        s.send("auto").await.unwrap();
        let seen = seen.lock().unwrap();
        assert_eq!(seen.len(), 4);
        assert!(seen.iter().all(|b| b == b"{\"doc_id\":\"a\"}\n"));
        // Progress counts what was accepted, and the retries by status.
        let stats = s.stats();
        assert_eq!((stats.docs_sent(), stats.bytes_sent()), (1, 15));
        assert_eq!((stats.retries_429(), stats.retries_503()), (1, 2));
    }

    #[tokio::test]
    async fn ingest_gives_up_after_the_retry_window() {
        let (mut s, _) = fake_node(vec![503; 1000]).await;
        s.retry_for = Duration::from_millis(50);
        s.buf = b"{}\n".to_vec();
        let err = s.send("auto").await.unwrap_err().to_string();
        assert!(err.contains("503"), "{err}");
    }

    #[tokio::test]
    async fn other_ingest_errors_are_not_retried() {
        let (mut s, seen) = fake_node(vec![400]).await;
        s.buf = b"{}\n".to_vec();
        let err = s.send("auto").await.unwrap_err().to_string();
        assert!(err.contains("400"), "{err}");
        assert_eq!(seen.lock().unwrap().len(), 1);
    }

    #[test]
    fn reads_what_each_titles_documents_carry() {
        // As Quickwit 0.9.1 answers `title_fields`' search.
        let v = serde_json::json!({"num_hits": 3, "aggregations": {"titles": {"buckets": [{
            "key": "sn1", "doc_count": 3,
            "places": {"buckets": [{"key": "P1", "doc_count": 3}]},
            "shards": {"buckets": [{"key": 3.0, "doc_count": 3}]},
            "states": {"buckets": [{"key": "IL", "doc_count": 3}]},
            "languages": {"buckets": [{"key": "eng", "doc_count": 3}, {"key": "", "doc_count": 1}]},
            "first": {"value": ((7u64 << 32) | (1 << 16) | 1) as f64},
            "last": {"value": ((7u64 << 32) | (1 << 16) | 12) as f64},
        }]}}});
        let got = title_fields_of(&v).unwrap();
        assert_eq!(
            got["sn1"],
            crate::finish::TitleFields {
                places: BTreeSet::from(["P1".to_owned()]),
                shards: BTreeSet::from([3]),
                states: BTreeSet::from(["IL".to_owned()]),
                languages: BTreeSet::from(["eng".to_owned()]),
                ordinals: (7, 7),
                ..Default::default()
            }
        );
        // A document's own fields fold the same way.
        let mut by = TitleFieldsByLccn::new();
        for seq in [1u64, 12] {
            add_title_fields(
                &mut by,
                &serde_json::json!({
                    "doc_id": "d", "lccn": "sn1", "place_id": "P1", "place_shard": 3,
                    "state": "IL", "language": ["eng", ""], "sort_key": (7u64 << 32) | (1 << 16) | seq,
                }),
                &PeriodCuts::new(),
            )
            .unwrap();
        }
        assert_eq!(by, got);
        assert!(title_fields_of(&serde_json::json!({"num_hits": 0})).is_err());
    }

    /// A title that left P1 for P2 on day 100 and came back on day 200.
    const CUTS: [u32; 2] = [100, 200];

    #[test]
    fn the_search_by_period_has_a_range_for_each_period() {
        assert_eq!(
            period_ranges(&CUTS),
            serde_json::json!([{"to": 100}, {"from": 100, "to": 200}, {"from": 200}])
        );
        assert_eq!(
            period_ranges(&CUTS[..1]),
            serde_json::json!([{"to": 100}, {"from": 100}])
        );
    }

    #[test]
    fn reads_a_titles_documents_by_place_and_period() {
        // As Quickwit 0.9.1 answers a range aggregation: the first range
        // has no `from`, the last no `to`, and empty ranges are listed. A
        // real node's answer has this shape (the pipeline test
        // `a_release_whose_merge_wait_ran_out_is_finished_on_a_real_writer`).
        let answer = |p1: Value, p2: Value| {
            serde_json::json!({"num_hits": 5, "aggregations": {"places": {"buckets": [
                {"key": "P1", "doc_count": 3, "periods": {"buckets": p1}},
                {"key": "P2", "doc_count": 2, "periods": {"buckets": p2}},
            ]}}})
        };
        let v = answer(
            serde_json::json!([
                {"key": "*-100", "to": 100.0, "doc_count": 1},
                {"key": "100-200", "from": 100.0, "to": 200.0, "doc_count": 0},
                {"key": "200-*", "from": 200.0, "doc_count": 2},
            ]),
            serde_json::json!([
                {"key": "*-100", "to": 100.0, "doc_count": 0},
                {"key": "100-200", "from": 100.0, "to": 200.0, "doc_count": 2},
                {"key": "200-*", "from": 200.0, "doc_count": 0},
            ]),
        );
        let got = period_docs_of(&v, "sn1", &CUTS).unwrap();
        assert_eq!(got["P1"], [1, 0, 2]);
        assert_eq!(got["P2"], [0, 2, 0]);
        // The same as the documents' own fold counts them.
        let mut by = TitleFieldsByLccn::new();
        let cuts = PeriodCuts::from([("sn1".to_owned(), CUTS.to_vec())]);
        for (place, day) in [
            ("P1", 40),
            ("P2", 100),
            ("P2", 150),
            ("P1", 200),
            ("P1", 300),
        ] {
            add_title_fields(
                &mut by,
                &serde_json::json!({
                    "doc_id": "d", "lccn": "sn1", "place_id": place, "place_shard": 3,
                    "state": "IL", "sort_key": 7u64 << 32, "day": day,
                }),
                &cuts,
            )
            .unwrap();
        }
        assert_eq!(by["sn1"].by_period, got);
        // A range that is listed out of order, or left out, is told by its start.
        let v = answer(
            serde_json::json!([
                {"key": "200-*", "from": 200.0, "doc_count": 2},
                {"key": "*-100", "to": 100.0, "doc_count": 1},
            ]),
            serde_json::json!([{"key": "100-200", "from": 100.0, "to": 200.0, "doc_count": 2}]),
        );
        assert_eq!(period_docs_of(&v, "sn1", &CUTS).unwrap()["P1"], [1, 0, 2]);
        // An answer without the ranges, or that doesn't add up to the
        // place's documents, is an error, not a place with no documents.
        let none = serde_json::json!({"num_hits": 5, "aggregations": {"places": {"buckets": [
            {"key": "P1", "doc_count": 3},
        ]}}});
        assert!(period_docs_of(&none, "sn1", &CUTS).is_err());
        let short = answer(
            serde_json::json!([{"key": "*-100", "to": 100.0, "doc_count": 1}]),
            serde_json::json!([]),
        );
        assert!(period_docs_of(&short, "sn1", &CUTS).is_err());
        // A range from a day that isn't one of the cuts.
        let other = answer(
            serde_json::json!([{"key": "150-*", "from": 150.0, "doc_count": 3}]),
            serde_json::json!([]),
        );
        let err = period_docs_of(&other, "sn1", &CUTS)
            .unwrap_err()
            .to_string();
        assert!(err.contains("not a cut"), "{err}");
        assert!(period_docs_of(&serde_json::json!({}), "sn1", &CUTS).is_err());
    }

    #[test]
    fn the_ingest_api_is_v2_unless_set_to_v1() {
        assert_eq!(IngestApi::parse(None).unwrap(), IngestApi::V2);
        assert_eq!(IngestApi::parse(Some("")).unwrap(), IngestApi::V2);
        assert_eq!(IngestApi::parse(Some("v2")).unwrap(), IngestApi::V2);
        assert_eq!(IngestApi::parse(Some(" v1 ")).unwrap(), IngestApi::V1);
        let err = IngestApi::parse(Some("legacy")).unwrap_err().to_string();
        assert!(err.contains("USNM_WRITER_INGEST"), "{err}");
        for api in [IngestApi::V1, IngestApi::V2] {
            assert_eq!(IngestApi::parse(Some(api.name())).unwrap(), api);
        }
        IngestApi::V1.check_kafka(true).unwrap();
        IngestApi::V2.check_kafka(false).unwrap();
        let err = IngestApi::V2.check_kafka(true).unwrap_err().to_string();
        assert!(err.contains("USNM_WRITER_INGEST=v1"), "{err}");
    }

    /// What a fake writer does with one ingest request.
    #[derive(Debug, Clone, Copy)]
    enum Answer {
        /// Answers with this status without taking the documents.
        Refuse(u16),
        /// Takes the documents, then answers with this status: what an
        /// ingest v2 router does when one of its persists times out and
        /// another one (or the client's resend) succeeds.
        TakeThen(u16),
        /// Takes the documents twice and answers 200: the router's own
        /// persist retry, with the timed-out persist still appending
        /// (the #283 rebuild).
        TakeTwice,
        /// Takes the documents and answers 200 after the client gave up.
        TakeThenStall,
        /// Takes the documents and answers 200 after a second.
        TakeAfterASecond,
    }

    /// The fake writer's index: the query string of every ingest request
    /// and the documents it holds.
    #[derive(Default)]
    struct FakeIndex {
        requests: Vec<String>,
        docs: Vec<Vec<u8>>,
    }

    /// A fake writer node that answers ingest requests with `answers` in
    /// turn (then takes them and answers 200), as `api` would, and counts
    /// the documents it holds for searches.
    async fn fake_writer(
        api: IngestApi,
        answers: Vec<Answer>,
    ) -> (QuickwitSink, Arc<Mutex<FakeIndex>>) {
        use axum::extract::{RawQuery, State};
        use axum::http::StatusCode;
        type Shared = (
            Arc<Mutex<FakeIndex>>,
            Arc<Mutex<VecDeque<Answer>>>,
            IngestApi,
        );
        async fn ingest(
            State((index, answers, api)): State<Shared>,
            RawQuery(query): RawQuery,
            body: axum::body::Bytes,
        ) -> (StatusCode, String) {
            let lines: Vec<Vec<u8>> = body
                .split(|&b| b == b'\n')
                .filter(|l| !l.is_empty())
                .map(<[u8]>::to_vec)
                .collect();
            let answer = answers.lock().unwrap().pop_front();
            let take = |times: usize| {
                let mut i = index.lock().unwrap();
                for _ in 0..times {
                    i.docs.extend(lines.iter().cloned());
                }
            };
            index
                .lock()
                .unwrap()
                .requests
                .push(query.unwrap_or_default());
            let ok = match api {
                IngestApi::V2 => format!(
                    r#"{{"num_docs_for_processing":{n},"num_ingested_docs":{n},"num_rejected_docs":0}}"#,
                    n = lines.len()
                ),
                IngestApi::V1 => format!(r#"{{"num_docs_for_processing":{}}}"#, lines.len()),
            };
            let status = |code: u16| StatusCode::from_u16(code).unwrap();
            let error = r#"{"message":"ingest failed"}"#.to_owned();
            match answer {
                Some(Answer::Refuse(code)) => (status(code), error),
                Some(Answer::TakeThen(code)) => {
                    take(1);
                    (status(code), error)
                }
                Some(Answer::TakeTwice) => {
                    take(2);
                    (StatusCode::OK, ok)
                }
                Some(Answer::TakeThenStall) => {
                    take(1);
                    tokio::time::sleep(Duration::from_secs(5)).await;
                    (StatusCode::OK, ok)
                }
                Some(Answer::TakeAfterASecond) => {
                    tokio::time::sleep(Duration::from_secs(1)).await;
                    take(1);
                    (StatusCode::OK, ok)
                }
                None => {
                    take(1);
                    (StatusCode::OK, ok)
                }
            }
        }
        async fn search(State((index, _, _)): State<Shared>) -> String {
            format!(r#"{{"num_hits":{}}}"#, index.lock().unwrap().docs.len())
        }
        let index: Arc<Mutex<FakeIndex>> = Arc::default();
        let shared: Shared = (
            index.clone(),
            Arc::new(Mutex::new(VecDeque::from(answers))),
            api,
        );
        let app = axum::Router::new()
            .route("/api/v1/{id}/ingest", axum::routing::post(ingest))
            .route("/api/v1/{id}/search", axum::routing::get(search))
            // Room for the release's 8 MiB requests (axum's default is 2 MB).
            .layer(axum::extract::DefaultBodyLimit::max(2 * CHUNK_BYTES))
            .with_state(shared);
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let mut s = QuickwitSink::new(&format!("http://{addr}"), "file:///tmp/x")
            .unwrap()
            .ingest(api);
        s.index = Some("i".into());
        s.retry_initial = Duration::from_millis(1);
        s.retry_for = Duration::from_secs(5);
        s.http = reqwest::Client::builder()
            .timeout(Duration::from_millis(500))
            .build()
            .unwrap();
        (s, index)
    }

    /// Pages of about 1 MB with a decade, so the background sender posts
    /// several automatic requests.
    fn big_docs(n: u32) -> Vec<Value> {
        (0..n)
            .map(|i| {
                serde_json::json!({"doc_id": format!("p{i}"), "decade": 1850 + 10 * (i % 3), "pad": "x".repeat(1_000_000)})
            })
            .collect()
    }

    /// A decade's full file goes out in the background in the order the
    /// in-line path sends it, every page once, the forced commit last.
    #[tokio::test]
    async fn decades_sent_in_the_background_keep_their_order() {
        use crate::decade_order::DecadeOrder;
        let docs = big_docs(40);
        // In line: the order the release sent before.
        let (mut inline, inline_index) = fake_writer(IngestApi::V1, vec![]).await;
        inline.http = reqwest::Client::new();
        let dir = tempfile::tempdir().unwrap();
        let mut order = DecadeOrder::new(dir.path(), 3, None, None).unwrap();
        for d in &docs {
            order.add(&mut inline, d).await.unwrap();
        }
        order.finish(&mut inline).await.unwrap();
        inline.send("force").await.unwrap();
        // In the background.
        let (mut s, index) = fake_writer(IngestApi::V1, vec![]).await;
        s.http = reqwest::Client::new();
        let dir = tempfile::tempdir().unwrap();
        let sender = IndexSink::line_sender(&mut s).await.unwrap();
        assert!(sender.is_some());
        let mut order = DecadeOrder::new(dir.path(), 3, sender, None).unwrap();
        for d in &docs {
            order.add(&mut s, d).await.unwrap();
        }
        let stats = order.finish(&mut s).await.unwrap();
        assert_eq!((stats.docs, stats.runs), (40, 15));
        assert!(stats.peak_bytes > 0);
        // The last pages are back in the sink, for `finish`'s forced commit.
        assert!(!s.buf.is_empty());
        let before_force = index.lock().unwrap().requests.len();
        assert!(before_force >= 3, "{before_force} automatic requests");
        s.send("force").await.unwrap();
        let i = index.lock().unwrap();
        let want = inline_index.lock().unwrap();
        assert_eq!(i.docs.len(), 40);
        assert_eq!(i.docs, want.docs);
        assert!(i.requests[..before_force]
            .iter()
            .all(|r| r == "commit=auto&use_legacy_ingest=true"));
        assert_eq!(
            i.requests.last().map(String::as_str),
            Some("commit=force&use_legacy_ingest=true")
        );
        assert_eq!(s.stats().docs_sent(), 40);
    }

    /// The background sender's failure stops the release.
    #[tokio::test]
    async fn a_failed_background_send_fails_the_release() {
        use crate::decade_order::DecadeOrder;
        let (mut s, _) = fake_writer(IngestApi::V1, vec![Answer::Refuse(500)]).await;
        s.http = reqwest::Client::new();
        let dir = tempfile::tempdir().unwrap();
        let mut order = DecadeOrder::new(
            dir.path(),
            2,
            IndexSink::line_sender(&mut s).await.unwrap(),
            None,
        )
        .unwrap();
        let mut err = None;
        for d in &big_docs(40) {
            if let Err(e) = order.add(&mut s, d).await {
                err = Some(e);
                break;
            }
        }
        let err = match err {
            Some(e) => e,
            None => order.finish(&mut s).await.unwrap_err(),
        };
        assert!(format!("{err:#}").contains("returned 500"), "{err:#}");
    }

    /// A lost writer lock stops the background sender at its next line,
    /// even while the release itself is busy elsewhere.
    #[tokio::test]
    async fn a_lost_lease_stops_the_background_sender() {
        use crate::decade_order::DecadeOrder;
        let (mut s, index) = fake_writer(IngestApi::V1, vec![Answer::TakeAfterASecond; 40]).await;
        s.http = reqwest::Client::new();
        let dir = tempfile::tempdir().unwrap();
        let lost = Arc::new(std::sync::atomic::AtomicBool::new(false));
        let mut order = DecadeOrder::new(
            dir.path(),
            2,
            IndexSink::line_sender(&mut s).await.unwrap(),
            Some(Arc::clone(&lost)),
        )
        .unwrap();
        for d in &big_docs(20) {
            order.add(&mut s, d).await.unwrap();
        }
        lost.store(true, std::sync::atomic::Ordering::SeqCst);
        let err = order.finish(&mut s).await.unwrap_err();
        assert!(
            format!("{err:#}").contains("writer lock could not be renewed"),
            "{err:#}"
        );
        let seen = index.lock().unwrap().requests.len();
        tokio::time::sleep(Duration::from_millis(1500)).await;
        assert_eq!(index.lock().unwrap().requests.len(), seen);
    }

    /// A release that gives up while the sender waits on the writer (its
    /// lock lost) stops the sender: nothing is posted after that.
    #[tokio::test]
    async fn a_cancelled_finish_stops_the_sender() {
        use crate::decade_order::DecadeOrder;
        let (mut s, index) = fake_writer(IngestApi::V1, vec![Answer::TakeAfterASecond; 40]).await;
        s.http = reqwest::Client::new();
        let dir = tempfile::tempdir().unwrap();
        let mut order = DecadeOrder::new(
            dir.path(),
            2,
            IndexSink::line_sender(&mut s).await.unwrap(),
            None,
        )
        .unwrap();
        for d in &big_docs(30) {
            order.add(&mut s, d).await.unwrap();
        }
        let cancelled =
            tokio::time::timeout(Duration::from_millis(300), order.finish(&mut s)).await;
        assert!(cancelled.is_err(), "finish should still be waiting");
        let seen = index.lock().unwrap().requests.len();
        drop(order);
        tokio::time::sleep(Duration::from_millis(2500)).await;
        let after = index.lock().unwrap().requests.len();
        assert_eq!(
            after, seen,
            "the sender kept posting after the release gave up"
        );
    }

    /// Two pages, one request.
    const TWO: &[u8] = b"{\"doc_id\":\"a\"}\n{\"doc_id\":\"b\"}\n";

    /// The #283 symptom: every request was answered 200 once and counted
    /// once, but the writer kept extra copies. Only the count sees them.
    #[tokio::test]
    async fn v2_duplicates_that_the_writer_accepted_once_fail_the_count() {
        let (mut s, index) = fake_writer(IngestApi::V2, vec![Answer::TakeTwice]).await;
        s.buf = TWO.to_vec();
        s.send("auto").await.unwrap();
        assert_eq!(s.stats().docs_sent(), 2);
        assert_eq!(index.lock().unwrap().docs.len(), 4);
        let err = s.finish(2).await.unwrap_err().to_string();
        assert!(err.contains("holds 4 documents, expected 2"), "{err}");
    }

    /// v2 resends a request the node answered 503 after it took it: at
    /// least once, and the count fails the release.
    #[tokio::test]
    async fn v2_resends_a_request_it_cannot_tell_was_taken() {
        let (mut s, index) = fake_writer(IngestApi::V2, vec![Answer::TakeThen(503)]).await;
        s.buf = TWO.to_vec();
        s.send("auto").await.unwrap();
        {
            let i = index.lock().unwrap();
            assert_eq!((i.requests.len(), i.docs.len()), (2, 4));
        }
        let err = s.finish(2).await.unwrap_err().to_string();
        assert!(err.contains("holds 4 documents, expected 2"), "{err}");
    }

    #[tokio::test]
    async fn v1_sends_through_the_legacy_ingest_api() {
        let (mut s, index) = fake_writer(IngestApi::V1, vec![]).await;
        s.buf = TWO.to_vec();
        s.send("auto").await.unwrap();
        let i = index.lock().unwrap();
        assert_eq!(i.requests, ["commit=auto&use_legacy_ingest=true"]);
        assert_eq!(i.docs.len(), 2);
        assert_eq!(s.stats().docs_sent(), 2);
    }

    /// 429 (queue full) and 404 (no queue yet) come before v1 appends
    /// anything: those are sent again, and the index holds each page once.
    #[tokio::test]
    async fn v1_retries_only_what_was_not_taken() {
        let (mut s, index) = fake_writer(
            IngestApi::V1,
            vec![
                Answer::Refuse(404),
                Answer::Refuse(429),
                Answer::Refuse(429),
            ],
        )
        .await;
        s.buf = TWO.to_vec();
        s.send("auto").await.unwrap();
        assert_eq!(index.lock().unwrap().requests.len(), 4);
        assert_eq!(index.lock().unwrap().docs.len(), 2);
        let stats = s.stats();
        assert_eq!((stats.docs_sent(), stats.retries_429()), (2, 2));
        assert_eq!(stats.retries_503(), 0);
    }

    /// Any other answer, and no answer at all, may come after v1 took the
    /// request: it is never sent again, and the release stops.
    #[tokio::test]
    async fn v1_never_resends_a_request_that_may_have_been_taken() {
        for answer in [
            Answer::TakeThen(503),
            Answer::TakeThen(500),
            Answer::TakeThen(408),
            Answer::TakeThenStall,
        ] {
            let (mut s, index) = fake_writer(IngestApi::V1, vec![answer]).await;
            s.buf = TWO.to_vec();
            let err = s.send("auto").await.unwrap_err();
            let i = index.lock().unwrap();
            assert_eq!(i.requests.len(), 1, "{answer:?}: {err:#}");
            assert_eq!(i.docs.len(), 2, "{answer:?}");
            assert_eq!(s.stats().docs_sent(), 0, "{answer:?}");
        }
        // A v2 writer that times out is not resent either.
        let (mut s, index) = fake_writer(IngestApi::V2, vec![Answer::TakeThenStall]).await;
        s.buf = TWO.to_vec();
        assert!(s.send("auto").await.is_err());
        assert_eq!(index.lock().unwrap().requests.len(), 1);
    }

    /// v1 must say it took every page of the request.
    #[tokio::test]
    async fn v1_checks_the_documents_it_took() {
        let (mut s, _) = fake_writer(IngestApi::V1, vec![]).await;
        s.buf = TWO.to_vec();
        s.buf.extend_from_slice(b"\n");
        // Three newlines, two documents: the node counts two.
        let err = s.send("auto").await.unwrap_err().to_string();
        assert!(err.contains("did not take all 3 documents"), "{err}");
    }

    /// v1's final merges restart the writer: without one there is nothing
    /// to restart, and the release stops before it publishes.
    #[tokio::test]
    async fn v1_needs_a_writer_it_can_restart() {
        let (mut s, _) = fake_writer(IngestApi::V1, vec![]).await;
        s.buf = TWO.to_vec();
        let err = s.finish(2).await.unwrap_err().to_string();
        assert!(err.contains("--quickwit-bin"), "{err}");
    }

    /// A finish that takes up an index whose Kafka source the stopped
    /// release deleted has no checkpoint to wait for: only the topic is left.
    #[test]
    fn a_deleted_kafka_source_has_no_checkpoint_to_wait_for() {
        let sources = |s: &[&str]| s.iter().map(|s| s.to_string()).collect::<Vec<_>>();
        assert!(checkpoint_to_wait_for(&sources(&[
            "_ingest-api-source",
            "kafka"
        ])));
        assert!(!checkpoint_to_wait_for(&sources(&["_ingest-api-source"])));
        assert!(!checkpoint_to_wait_for(&[]));
    }

    /// On a writer cluster, v1 seals with no writer to restart: the sink
    /// commits, counts, and waits for the cluster's merges, and asks the
    /// cluster for nothing else (no source toggled, no merge policy changed).
    #[tokio::test]
    async fn a_writer_cluster_seals_v1_without_a_restart() {
        use axum::extract::State;
        use axum::routing::{get, post};
        #[derive(Default)]
        struct Cluster {
            docs: u64,
            others: Vec<String>,
        }
        type Shared = Arc<Mutex<Cluster>>;
        async fn ingest(State(c): State<Shared>, body: axum::body::Bytes) -> String {
            let n = body
                .split(|&b| b == b'\n')
                .filter(|l| !l.is_empty())
                .count();
            c.lock().unwrap().docs += n as u64;
            format!(r#"{{"num_docs_for_processing":{n}}}"#)
        }
        async fn search(State(c): State<Shared>) -> String {
            format!(r#"{{"num_hits":{}}}"#, c.lock().unwrap().docs)
        }
        async fn splits(State(c): State<Shared>) -> axum::Json<Value> {
            axum::Json(serde_json::json!({"splits": [{
                "split_id": "a", "num_docs": c.lock().unwrap().docs,
                "footer_offsets": {"start": 90, "end": 100},
            }]}))
        }
        async fn other(State(c): State<Shared>, req: axum::extract::Request) -> StatusCode {
            c.lock()
                .unwrap()
                .others
                .push(format!("{} {}", req.method(), req.uri()));
            StatusCode::NOT_FOUND
        }
        use axum::http::StatusCode;
        let cluster: Shared = Arc::default();
        let app = axum::Router::new()
            .route("/api/v1/{id}/ingest", post(ingest))
            .route("/api/v1/{id}/search", get(search).post(search))
            .route("/api/v1/indexes/{id}/splits", get(splits))
            .route("/metrics", get(|| async { "quickwit_build_info 1\n" }))
            .fallback(other)
            .with_state(cluster.clone());
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });

        let dir = tempfile::tempdir().unwrap();
        let writer = merges::ClusterWriter {
            url: url.clone(),
            nodes: vec![url.clone()],
            quiet: Duration::from_millis(30),
            limit: merges::SplitLimit::Policy,
        };
        let mut s = QuickwitSink::new(&url, "file:///tmp/x")
            .unwrap()
            .cluster(writer, dir.path())
            .unwrap()
            .ingest(IngestApi::V1)
            .merges(MergeWait {
                poll: Duration::from_millis(10),
                timeout: Duration::from_secs(10),
                ..MergeWait::default()
            });
        assert_eq!(s.stats.work_dir.as_deref(), Some(dir.path()));
        s.index = Some("i".into());
        s.buf = TWO.to_vec();
        s.finish(2).await.unwrap();
        assert_eq!(cluster.lock().unwrap().others, Vec::<String>::new());
    }

    /// A writer cluster's node whose index has `source` as its Kafka source,
    /// or none, with the sink of a finish that took the index up, and the
    /// changes the node was asked for. The index has the final merges'
    /// merge factor and a staged split, as a stopped release leaves it.
    async fn resumed_on_kafka(
        source: Option<Value>,
        dir: &std::path::Path,
    ) -> (QuickwitSink, Arc<Mutex<Vec<String>>>) {
        use axum::extract::Request;
        use axum::routing::get;
        let changes: Arc<Mutex<Vec<String>>> = Arc::default();
        let seen = Arc::clone(&changes);
        let metadata = serde_json::json!({
            "index_uid": "i:01A",
            "index_config": {"index_id": "i", "indexing_settings": {"merge_policy": {"type": "stable_log", "merge_factor": 2}}},
            "sources": source.into_iter().collect::<Vec<_>>(),
        });
        let change = move |req: Request| {
            let seen = Arc::clone(&seen);
            async move {
                seen.lock()
                    .unwrap()
                    .push(format!("{} {}", req.method(), req.uri()));
            }
        };
        let app = axum::Router::new()
            .route(
                "/api/v1/indexes/{id}",
                get(move || async move { axum::Json(metadata) }).fallback(change.clone()),
            )
            .route(
                "/api/v1/indexes/{id}/splits",
                get(|| async {
                    axum::Json(serde_json::json!({"splits": [{
                        "split_id": "stopped", "split_state": "Staged", "create_timestamp": 1,
                    }]}))
                }),
            )
            .fallback(change);
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let writer = merges::ClusterWriter {
            url: url.clone(),
            nodes: vec![url.clone()],
            quiet: Duration::from_millis(30),
            limit: merges::SplitLimit::Policy,
        };
        let mut s = QuickwitSink::new(&url, "file:///tmp/x")
            .unwrap()
            .cluster(writer, dir)
            .unwrap()
            .ingest(IngestApi::V1);
        s.kafka = Some(crate::kafka::Kafka {
            // Nothing listens there: deleting a topic can't succeed.
            bootstrap: "127.0.0.1:1".into(),
            partitions: 2,
        });
        s.resumed = true;
        (s, changes)
    }

    fn kafka_source(brokers: &str) -> Value {
        serde_json::json!({
            "source_id": "kafka", "num_pipelines": 2, "source_type": "kafka",
            "params": {"topic": "usnm-i-01A", "client_params": {"bootstrap.servers": brokers}},
        })
    }

    fn kafka_index() -> KafkaIndex {
        KafkaIndex {
            id: "i".into(),
            topic: "usnm-i-01A".into(),
        }
    }

    fn partitioned() -> MainLayout {
        MainLayout {
            decades: Decades::Partitioned,
            ..MainLayout::default()
        }
    }

    /// Two runs' indexes with one id have different topics, and metadata
    /// with no uid of the index names none.
    #[test]
    fn a_topic_is_one_index_s_own() {
        let of = |uid: Value| KafkaIndex::new("i", &serde_json::json!({ "index_uid": uid }));
        assert_eq!(of("i:01A".into()).unwrap(), kafka_index());
        assert_ne!(
            of("i:01A".into()).unwrap().topic,
            of("i:01B".into()).unwrap().topic
        );
        for bad in [Value::Null, "i".into(), "i:".into(), "j:01A".into()] {
            assert!(of(bad.clone()).is_err(), "{bad}");
        }
    }

    /// With the source gone and no note of these brokers, a finish leaves
    /// the topic. A note another run left for its index of the same id
    /// doesn't count.
    #[tokio::test]
    async fn a_topic_with_no_note_of_its_brokers_is_left() {
        let dir = tempfile::tempdir().unwrap();
        let (mut s, changes) = resumed_on_kafka(None, dir.path()).await;
        let kafka = s.kafka.clone().unwrap();
        kafka.record_topic(dir.path(), "usnm-i-01B").unwrap();
        s.delete_kafka(&kafka_index()).await.unwrap();
        assert_eq!(*changes.lock().unwrap(), Vec::<String>::new());
        // With the note, it goes to the brokers, which don't answer here.
        kafka.record_topic(dir.path(), "usnm-i-01A").unwrap();
        let tried =
            tokio::time::timeout(Duration::from_millis(500), s.delete_kafka(&kafka_index())).await;
        assert!(!matches!(tried, Ok(Ok(()))));
    }

    /// The brokers are noted before the source goes, for the finish after a
    /// topic that couldn't be deleted.
    #[tokio::test]
    async fn a_deleted_source_leaves_a_note_of_its_brokers() {
        let dir = tempfile::tempdir().unwrap();
        let (mut s, changes) =
            resumed_on_kafka(Some(kafka_source("127.0.0.1:1")), dir.path()).await;
        let tried =
            tokio::time::timeout(Duration::from_secs(2), s.delete_kafka(&kafka_index())).await;
        assert!(!matches!(tried, Ok(Ok(()))));
        assert_eq!(
            *changes.lock().unwrap(),
            ["DELETE /api/v1/indexes/i/sources/kafka"]
        );
        let kafka = s.kafka.as_ref().unwrap();
        assert!(kafka.recorded_topic(dir.path(), "usnm-i-01A"));
    }

    /// A finish set to other brokers than the source reads from is refused
    /// before it changes anything, on a cluster and with a writer of its
    /// own, which would mark the staged split for deletion.
    #[tokio::test]
    async fn a_source_on_other_brokers_is_not_taken_up() {
        let dir = tempfile::tempdir().unwrap();
        for own_writer in [false, true] {
            let sink = |brokers: &str| {
                let source = kafka_source(brokers);
                let dir = dir.path();
                async move {
                    let (mut s, changes) = resumed_on_kafka(Some(source), dir).await;
                    if own_writer {
                        s.cluster = None;
                        s.node_started = Some(1_000);
                    }
                    (s, changes)
                }
            };
            let (mut s, changes) = sink("other:9092").await;
            let err = s.attach("i", partitioned()).await.unwrap_err().to_string();
            assert!(err.contains("other brokers"), "{err}");
            assert_eq!(*changes.lock().unwrap(), Vec::<String>::new());

            let (mut s, changes) = sink("127.0.0.1:1").await;
            if !own_writer {
                // On a cluster the topic is looked up first too, and these
                // brokers don't answer.
                let tried =
                    tokio::time::timeout(Duration::from_secs(1), s.attach("i", partitioned()))
                        .await;
                assert!(!matches!(tried, Ok(Ok(()))));
                assert_eq!(*changes.lock().unwrap(), Vec::<String>::new());
                continue;
            }
            s.attach("i", partitioned()).await.unwrap();
            assert_eq!(s.kafka_index, Some(kafka_index()));
            assert_eq!(
                *changes.lock().unwrap(),
                [
                    "PUT /api/v1/indexes/i",
                    "PUT /api/v1/indexes/i/splits/mark-for-deletion"
                ]
            );
        }
    }

    /// A finish on a cluster whose source is gone has no topic to look up,
    /// and leaves the staged splits.
    #[tokio::test]
    async fn a_cluster_finish_with_no_source_is_taken_up() {
        let dir = tempfile::tempdir().unwrap();
        let (mut s, changes) = resumed_on_kafka(None, dir.path()).await;
        s.attach("i", partitioned()).await.unwrap();
        assert_eq!(s.kafka_index, Some(kafka_index()));
        assert_eq!(*changes.lock().unwrap(), ["PUT /api/v1/indexes/i"]);
    }

    /// A writer cluster's node that redirects is an error, not a way to
    /// another address.
    #[tokio::test]
    async fn a_cluster_request_follows_no_redirect() {
        let dir = tempfile::tempdir().unwrap();
        let (s, changes) = resumed_on_kafka(None, dir.path()).await;
        let to = format!("{}/elsewhere", s.base);
        let app = axum::Router::new().fallback(move || {
            let to = to.clone();
            async move { axum::response::Redirect::temporary(&to) }
        });
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let resp = s.http.get(&url).send().await.unwrap();
        assert_eq!(resp.status(), 307);
        assert_eq!(*changes.lock().unwrap(), Vec::<String>::new());
    }
}
