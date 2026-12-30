//! The pipeline diagrams (#296): one SVG per data set, drawn by hand in
//! `src/diagrams/*.svg` and embedded here. They are static; only the state
//! of each step (the bar on a box, its state word and a live line in a few
//! boxes) comes from the [`View`], through the `@@cls:<step>@@`,
//! `@@lbl:<step>@@` and `@@txt:<step>@@` markers in the files.
//!
//! The SVG files are repo content and trusted. Every live value that goes
//! into one passes through [`esc`].

use std::collections::BTreeMap;

use crate::html::{esc, int};
use crate::view::View;

/// One data set's diagram, with the four questions it answers.
pub struct Diagram {
    pub id: &'static str,
    pub heading: &'static str,
    pub svg: &'static str,
    /// Source, needs OCR, where it is stored, what makes it searchable.
    pub answers: [(&'static str, &'static str); 4],
}

pub const LEGEND: &str = include_str!("diagrams/legend.svg");

pub const DIAGRAMS: [Diagram; 6] = [
    Diagram {
        id: "loc-kept",
        heading: "LoC pages whose OCR text is kept",
        svg: include_str!("diagrams/loc-kept.svg"),
        answers: [
            (
                "Comes from",
                "Chronicling America batches on loc.gov, each read once, paced. The Azure ingest job \
                 is gone; new batches come in again with the first on-prem release (#955).",
            ),
            (
                "Needs OCR",
                "No: LoC's own text is searched. Pages the damage pass scores above 0.25 are the exception \
                 and follow the next two diagrams.",
            ),
            (
                "Stored",
                "curated/ (Parquet) in the Azure data lake. The full rebuild (#283) was built on-prem in \
                 the build container and published to a separate index storage account in Azure, which \
                 the API reads through the searcher. This diagram covers the original-text path, not \
                 scan caching.",
            ),
            (
                "Searchable when",
                "Once a release has published the batch. No further step.",
            ),
        ],
    },
    Diagram {
        id: "loc-keep",
        heading: "LoC keep set, read again through BOINC",
        svg: include_str!("diagrams/loc-keep.svg"),
        answers: [
            (
                "Comes from",
                "The batch's JP2 for each page, from LoC's S3 bucket ndnp-batches first (public batches \
                 only, about 38% of the pages, md5-checked, one request at a time), then the state-partner \
                 Chronicling America mirrors (nbu, pst, oru, scu) and the Wayback Machine, then LoC's \
                 storage service, and last the loc.gov item API and IIIF JPEG. The scan fetcher \
                 (usnm-loc-fetch) works through the queued manifests, queue-ocr-* (hourly) and then \
                 queue-quality-*; the keep plan is nearly done. The keep set is every page not detected \
                 as English, plus the worst English batches.",
            ),
            (
                "Needs OCR",
                "Yes. ocr-sync's hourly seed puts the named plan's pages in ocr_bulk, and the API puts \
                 pages users find in ocr_priority. The claim takes priority first, and only pages on the \
                 fetched list; the BOINC usnm_ocr app bundles them into workunits, volunteers read them \
                 and the results are collected on-prem. The direct queue workers are retired (#1053).",
            ),
            (
                "Stored",
                "Home: manifests/ and keep/ on the scan store (scans are kept for good); scans are sent \
                 on-prem to the BOINC server. Azure: ocr-out, the exchange container (deleted after 30 \
                 days), then curated/ocr-local/.",
            ),
            (
                "Searchable when",
                "ocr-sync (on-prem, hourly) has imported the output and a release indexes that batch with \
                 USNM_OCR_LOCAL enabled, selecting our text where the quality rule prefers it. Updating \
                 previously published batches requires a full rebuild. Until then LoC's text stays \
                 searchable.",
            ),
        ],
    },
    Diagram {
        id: "loc-buffer",
        heading: "LoC buffer set: queued and quality-pass pages",
        svg: include_str!("diagrams/loc-buffer.svg"),
        answers: [
            (
                "Comes from",
                "The same sources and manifests as the keep set. The fetcher files queued pages outside \
                 the keep set, and the quality pass's pages, under buffer/.",
            ),
            (
                "Needs OCR",
                "The queued pages, yes: the same seed, queues and BOINC app as the keep set. The quality \
                 pass's pages go to BOINC's usnm_quality app instead (the last diagram).",
            ),
            (
                "Stored",
                "Home: buffer/ on the scan store, read after keep/. OCR's buffer scans are kept; \
                 quality-pass scans are deleted after their chunk ships. Azure as for the keep set.",
            ),
            (
                "Searchable when",
                "As for the keep set: ocr-sync, then an enabled release indexing that batch; \
                 a full rebuild is needed for previously published batches.",
            ),
        ],
    },
    Diagram {
        id: "serial-set",
        heading: "Serial Set from GovInfo",
        svg: include_str!("diagrams/serial-set.svg"),
        answers: [
            (
                "Comes from",
                "GovInfo's sitemaps, MODS and PDFs, public and without a key. usnm-sset fetched one \
                 request at a time, paced. It ran on an OCR node that is now retired, and no host \
                 runs it now: it is stopped.",
            ),
            (
                "Needs OCR",
                "No. pdftotext reads the text layer of each PDF. The OCR queues and engines are not used.",
            ),
            (
                "Stored",
                "Home: a raw store of MODS and page texts on the host that ran it (the PDFs are deleted \
                 after reading). Azure: curated/congress/serialset/.",
            ),
            (
                "Searchable when",
                "A release run with --congress (USNM_CONGRESS, off by default) builds the Congress index. \
                 It does not wait for the #283 rebuild.",
            ),
        ],
    },
    Diagram {
        id: "volunteer",
        heading: "Volunteer compute and experiments",
        svg: include_str!("diagrams/volunteer.svg"),
        answers: [
            ("Comes from", "Explicitly staged campaign inputs, including originals or crops. \
                Local OCR is not a prerequisite for volunteer full-page OCR."),
            ("Needs OCR", "Depends on the campaign: OCR, quality comparisons, reference checks \
                and training are distinct workloads. Assignment does not prove active computation."),
            ("Stored", "Campaign inputs and outputs are on the on-prem BOINC server. The R2 relay \
                bucket was deleted on 22 Oct (ADR-0024). The public scheduler feed does not verify \
                execution results."),
            ("Searchable when", "Only after the relevant validation, acceptance, import and publication \
                gates. Scheduler counts do not establish those outcomes; campaign results are not \
                connected to this dashboard."),
        ],
    },
    Diagram {
        id: "quality-bulk",
        heading: "Quality pass and LoC bulk OCR archives",
        svg: include_str!("diagrams/quality-bulk.svg"),
        answers: [
            (
                "Comes from",
                "Quality pass: queue-quality-* manifests, built every 2 h, fetched like the OCR scans. \
                 Bulk: LoC's bulk OCR archives (ALTO with word confidence), downloaded by usnm-loc-bulk \
                 one at a time through the LoC pacer.",
            ),
            (
                "Needs OCR",
                "The quality pass runs comparisons in BOINC's usnm_quality app. The bulk archives need \
                 none: usnm-loc-alto-stats only parses LoC's ALTO.",
            ),
            (
                "Stored",
                "Home: quality results in the usnm_quality database; the archives and their Parquet \
                 tables on the scan store's pool, loaded hourly into quality.loc_alto. The LoC and \
                 American Stories text agreement run is a separate lane, loaded into \
                 quality.text_compare.",
            ),
            (
                "Searchable when",
                "Neither lane changes the search index. loc_wc_mean feeds the OCR ranking and the image \
                 pass's order.",
            ),
        ],
    },
];

/// A step's state: the CSS token for its bar and the word shown.
#[derive(Debug, Clone, PartialEq)]
pub struct StepState {
    pub class: &'static str,
    pub label: &'static str,
    /// A live line some boxes show; empty for the rest.
    pub text: String,
    pub rate: Option<String>,
    pub rate_scope: &'static str,
}

impl StepState {
    fn new(class: &'static str) -> StepState {
        let label = match class {
            "done" => "done",
            "running" => "running",
            "waiting" => "waiting",
            "not-built" => "not built",
            "failed" => "failed",
            _ => "not tracked here",
        };
        StepState {
            class,
            label,
            text: String::new(),
            rate: None,
            rate_scope: "No independent throughput counter is connected for this step.",
        }
    }
    fn status_line(&self) -> String {
        if self.class == "running" || matches!(self.label, "queued" | "assigned") {
            format!(
                "{}; {}",
                self.label,
                self.rate.as_deref().unwrap_or("rate unknown")
            )
        } else {
            self.label.into()
        }
    }
    fn with(class: &'static str, text: String) -> StepState {
        StepState {
            text,
            ..StepState::new(class)
        }
    }
}

/// The state of every step the dashboard can say something about. A step
/// not in the map is drawn as "not tracked here": the dashboard is on the
/// LAN and reads nothing in Azure (12 §12.2.5).
pub fn steps(v: &View) -> BTreeMap<&'static str, StepState> {
    let mut m = BTreeMap::new();

    // Nothing in Azure is read here, so the ingest, the release, the
    // published index, the rebuild and the index with our text are left
    // out and draw as "not tracked here".
    // Pages users find go first in each hourly queue-ocr manifest (#1082),
    // which the fetch queue shows; nothing here says how many there are.

    // The plan or a queued manifest is on the scan store, so the damage
    // pass that fed it and the copy that put it there are done.
    let plan = (v.fetch.plan_error.is_none() && !v.fetch.sets.is_empty())
        || v.fetch.queue.iter().any(|m| m.error.is_none());
    let manifest = StepState::new(if plan { "done" } else { "waiting" });
    m.insert("manifest", manifest.clone());
    m.insert("pull", manifest);
    if plan {
        m.insert("damage", StepState::new("done"));
    }

    // The fetcher takes the keep set first, then the buffer set, so the
    // run's state belongs to the first set that isn't complete; a set
    // behind it is waiting. A finished set is done whatever the run says.
    let run = crate::view::fetch_status_fresh(v)
        .then(|| v.fetch.status.as_ref().map(|s| s.state.as_str()))
        .flatten();
    let mut active_taken = false;
    for (set, fetch_key, store_key) in [
        ("keep", "fetch-keep", "store-keep"),
        ("buffer", "fetch-buffer", "store-buffer"),
    ] {
        let Some(s) = v.fetch.sets.iter().find(|s| s.name == set) else {
            continue;
        };
        let complete = s.fetched >= s.total;
        let (fetch_class, store_class) = if complete {
            ("done", "done")
        } else if active_taken {
            ("waiting", "waiting")
        } else {
            active_taken = true;
            match run {
                Some("running") => ("running", "running"),
                Some("failed") => ("failed", "waiting"),
                Some("done" | "waiting" | "cooling" | "budget" | "stopped") => {
                    ("waiting", "waiting")
                }
                _ => ("none", "waiting"),
            }
        };
        m.insert(
            fetch_key,
            StepState::with(
                fetch_class,
                format!("{} of {} pages", int(s.fetched), int(s.total)),
            ),
        );
        m.insert(store_key, StepState::new(store_class));
    }

    // Queues, from the nodes' look.
    if let Some(q) = v
        .azure
        .queues
        .as_ref()
        .filter(|q| !v.azure.queues_stale && q.error.is_none())
    {
        if let (Some(&bulk), Some(&prio)) = (q.counts.get("ocr-bulk"), q.counts.get("ocr-priority"))
        {
            m.insert(
                "queues",
                StepState::with(
                    "waiting",
                    format!("ocr-bulk {}, ocr-priority {}", int(bulk), int(prio)),
                ),
            );
            if bulk.saturating_add(prio) > 0 {
                m.get_mut("queues").unwrap().label = "queued";
            }
            if let Some(n) = v.throughput.step("ocr_claim").and_then(|s| s.last_hour) {
                let step = m.get_mut("queues").unwrap();
                step.rate = Some(format!("{} pages/h*", int(n as u64)));
                step.rate_scope = "Pages the controller took off the queues in the last full \
                    hour. The counts in the box are stock.";
            }
        }
    }

    // OCR: the BOINC usnm_ocr app's assigned replicas.
    if let Some(count) =
        crate::html::summary_stage(v, "boinc_usnm_ocr_in_progress").and_then(|s| s.count)
    {
        let mut step = StepState::with(
            if count > 0 { "running" } else { "waiting" },
            format!("{} usnm_ocr replicas assigned", int(count)),
        );
        step.rate_scope =
            "Scheduler stock, not throughput: assigned replicas are not unique pages \
            or active devices. Completion and collect rates are not connected.";
        if let Some(n) = v.throughput.step("usnm_ocr").and_then(|s| s.last_hour) {
            step.rate = Some(format!("{} pages/h*", int(n as u64)));
            step.rate_scope = "Last full hour's workunits with a canonical result (Step \
                throughput panel). The replicas in the box are stock.";
        }
        m.insert("nodes", step);
    }
    for key in ["fetch-keep", "fetch-buffer", "store-keep", "store-buffer"] {
        if let Some(step) = m.get_mut(key).filter(|s| s.class == "running") {
            step.rate = Some(format!("{} pages/h*", int(v.fetch.last_hour.pages)));
            step.rate_scope =
                "Last-hour scan-fetch completions across keep + buffer, not a per-set rate. \
                The fetch and store boxes share this counter; do not add them.";
        }
    }

    // The bulk OCR archive download, from its status file.
    if let Some(b) = v.fetch.bulk.value.as_ref().filter(|_| {
        v.fetch.bulk.error.is_none()
            && v.fetch
                .bulk
                .modified
                .is_some_and(|t| (v.generated_at - t).num_seconds() < 3600)
    }) {
        let class = match b.state.as_str() {
            "running" => "running",
            "done" | "finished" => "done",
            // The downloader stops with an error on these.
            "failed" | "disk" | "blocked" => "failed",
            _ => "waiting",
        };
        m.insert(
            "bulk",
            StepState::with(
                class,
                format!("{} of {} archives", int(b.done), int(b.archives)),
            ),
        );
    }

    // The Serial Set, from the status a runner pushes. No host runs it
    // since its OCR node was retired, so without a fresh status it is
    // stopped, not merely quiet.
    if !v.serial_set.iter().any(|x| !x.stale) {
        let mut step = StepState::new("none");
        step.label = "stopped; status unknown";
        m.insert("sset-fetch", step);
    }
    if let Some(x) = v.serial_set.iter().find(|x| !x.stale) {
        let st = &x.status;
        let class = match x.state.as_str() {
            "finished" => "done",
            "running" => "running",
            _ => "waiting",
        };
        m.insert(
            "sset-fetch",
            StepState::with(
                class,
                format!("{} of {} volumes", int(x.done), int(st.to_fetch)),
            ),
        );
        m.insert(
            "sset-curated",
            StepState::with(
                if st.curated == 0 { "waiting" } else { class },
                format!("{} volumes, {} pages", int(st.curated), int(st.pages)),
            ),
        );
        // A finished fetch has no rate: its run-to-date average would only
        // fall as time passes.
        if x.state != "finished"
            && st.started.is_some_and(|at| at <= v.generated_at)
            && st.volumes_per_hour.is_finite()
            && st.volumes_per_hour >= 0.0
        {
            let step = m.get_mut("sset-fetch").unwrap();
            step.rate = Some(format!("{:.1} volumes/h*", st.volumes_per_hour));
            step.rate_scope = "Reported run-to-date average since collector start, not last hour. \
                Includes curated, empty and incomplete volumes; not successful uploads per hour.";
        }
    }
    for (key, id, label) in [
        ("boinc-ready", "boinc_unsent", "queued"),
        ("boinc-assigned", "boinc_in_progress", "assigned"),
    ] {
        if let Some(count) = crate::html::summary_stage(v, id).and_then(|s| s.count) {
            let mut step = StepState::with("waiting", format!("{} result replicas", int(count)));
            step.label = if count > 0 { label } else { "waiting" };
            step.rate_scope = "Scheduler stock, not throughput. Assigned replicas are not active devices \
                or unique pages; source cache age is unavailable. Completion/dispatch rates are not connected.";
            if let Some(n) = v
                .throughput
                .results_last_hour
                .filter(|_| key == "boinc-assigned")
            {
                step.rate = Some(format!("{} results/h*", int(n as u64)));
                step.rate_scope =
                    "Replicas back in the last full hour from usnm_ocr, usnm_quality \
                    and usnm_qwen. Replicas, not pages; other apps aren't counted.";
            }
            m.insert(key, step);
        }
    }
    // What the volunteer lane does with its work, from the same counters.
    if let Some(q) = v
        .throughput
        .quorum
        .iter()
        .filter_map(|q| Some((q.valid_day?, q.inconclusive_day?)))
        .reduce(|a, b| (a.0 + b.0, a.1 + b.1))
        .filter(|_| v.throughput.fresh("boinc"))
    {
        m.insert(
            "boinc-validation",
            StepState::with(
                if q.0 + q.1 > 0.0 {
                    "running"
                } else {
                    "waiting"
                },
                format!(
                    "{} valid, {} inconclusive in 24 h",
                    int(q.0 as u64),
                    int(q.1 as u64)
                ),
            ),
        );
        if let Some(n) = v.throughput.valid_last_hour {
            let step = m.get_mut("boinc-validation").unwrap();
            step.rate = Some(format!("{} valid results/h*", int(n as u64)));
            step.rate_scope = "Replicas validated, by when they came back, across usnm_ocr, \
                usnm_quality and usnm_qwen. Replicas, not pages.";
        }
    }
    if let Some(s) = v
        .throughput
        .step("stage")
        .filter(|s| s.last_hour.is_some() && v.throughput.fresh("ship"))
    {
        let n = s.last_hour.unwrap_or(0.0);
        let mut step = StepState::with(if n > 0.0 { "running" } else { "waiting" }, String::new());
        step.rate = Some(format!("{} pages/h*", int(n as u64)));
        step.rate_scope = "Chunks staged in the last full hour, from the shipper's logs.";
        m.insert("boinc-staging", step);
    }
    m
}

fn step_title<'a>(svg: &'a str, key: &str) -> Option<&'a str> {
    let (_, rest) = svg.split_once(&format!("data-state=\"@@cls:{key}@@\""))?;
    let (_, rest) = rest.split_once("class=\"ttl\"")?;
    let (_, rest) = rest.split_once('>')?;
    let (title, _) = rest.split_once("</text>")?;
    Some(title.trim_start_matches(|c: char| c.is_ascii_digit() || c == ' '))
}

/// The boxes of a diagram with a live state, as plain text for screen
/// readers: each box's title and what it says.
pub fn summary(svg: &str, steps: &BTreeMap<&'static str, StepState>) -> String {
    let mut out = String::new();
    let mut rest = svg;
    while let Some(i) = rest.find("data-state=\"@@cls:") {
        let after = &rest[i + "data-state=\"@@cls:".len()..];
        let Some(j) = after.find("@@") else { break };
        let key = &after[..j];
        rest = &after[j..];
        let title = rest
            .find("class=\"ttl\"")
            .and_then(|t| rest[t..].split_once('>'))
            .and_then(|(_, r)| r.split_once("</text>"))
            .map(|(t, _)| t.trim_start_matches(|c: char| c.is_ascii_digit() || c == ' '));
        let Some(title) = title else { continue };
        let (label, text) = steps.get(key).map_or(("not tracked here".into(), ""), |s| {
            (s.status_line(), s.text.as_str())
        });
        out.push_str(&format!("<li>{}: {}", title, esc(&label)));
        if !text.is_empty() {
            out.push_str(&format!(" ({})", esc(text)));
        }
        out.push_str("</li>");
    }
    out
}

/// A diagram with its markers filled in from `steps`. A marker for a step
/// not in the map reads "not tracked here"; none is left in the output.
pub fn fill(svg: &str, steps: &BTreeMap<&'static str, StepState>) -> String {
    let mut out = String::with_capacity(svg.len() + 512);
    let mut rest = svg;
    while let Some(i) = rest.find("@@") {
        out.push_str(&rest[..i]);
        let after = &rest[i + 2..];
        let Some(j) = after.find("@@") else {
            out.push_str("@@");
            rest = after;
            continue;
        };
        let (kind, step) = after[..j].split_once(':').unwrap_or(("", ""));
        let state = steps.get(step);
        match kind {
            "cls" => out.push_str(state.map_or("none", |s| s.class)),
            "lbl" => out.push_str(&esc(&state.map_or_else(
                || StepState::new("none").status_line(),
                StepState::status_line,
            ))),
            "txt" => out.push_str(&esc(state.map_or("", |s| s.text.as_str()))),
            _ => {}
        }
        rest = &after[j + 2..];
    }
    out.push_str(rest);
    out
}

fn mobile_flow(svg: &str, steps: &BTreeMap<&'static str, StepState>) -> String {
    let filled = fill(svg, steps);
    let mut out = String::from("<ol class=\"mobile-flow\" aria-label=\"Pipeline steps\">");
    let mut cards = Vec::new();
    for group in filled
        .split("<g ")
        .skip(1)
        .filter_map(|s| s.split_once("</g>").map(|(g, _)| g))
    {
        if !group.contains("class=\"box") {
            continue;
        }
        let lines: Vec<_> = group
            .split("<text ")
            .skip(1)
            .filter_map(|s| {
                let (_, text) = s.split_once('>')?;
                let (text, _) = text.split_once("</text>")?;
                (!text.trim().is_empty()).then_some(text)
            })
            .collect();
        if let Some((title, body)) = lines.split_first() {
            let order = title
                .split_whitespace()
                .next()
                .and_then(|s| s.parse::<usize>().ok())
                .unwrap_or(if group.contains("class=\"box x\"") {
                    0
                } else {
                    usize::MAX
                });
            // Text is trusted SVG content or already escaped by fill().
            cards.push((
                order,
                format!("<li><h4>{title}</h4><p>{}</p></li>", body.join(" ")),
            ));
        }
    }
    cards.sort_by_key(|(order, _)| *order);
    for (_, card) in cards {
        out.push_str(&card);
    }
    out.push_str("</ol>");
    out
}

/// The "Pipelines" section.
pub fn section(v: &View) -> String {
    let st = steps(v);
    let mut o = String::with_capacity(48 * 1024);
    o.push_str(
        "<section class=\"wide\" id=\"pipelines\"><details data-refresh-key=\"pipelines\"><summary><h2>Pipelines</h2> — diagrams and rates</summary>\
         <p class=\"note\">One diagram for each data set: where it comes from, whether it needs OCR, where \
         each copy is stored and what still has to happen before it is searchable, plus the separate \
         volunteer lane. The drawings are \
         fixed; the bar on each box and the italic line under it are the live state from this page's \
         own data. On phones, step cards show the same boxes in step order; branches and storage \
         lanes remain in the wide-screen maps. Rates marked * are shared counters or run averages, explained below each diagram. \
         Rate unknown means a throughput counter is missing, not zero. Steps without telemetry \
         show as not tracked here, not presumed idle.</p>",
    );
    o.push_str(LEGEND);
    for d in &DIAGRAMS {
        let _ = std::fmt::Write::write_fmt(
            &mut o,
            format_args!(
                "<h3 id=\"pipeline-{}\">{}</h3><figure style=\"margin:0\">{}</figure>\
                 {}<ul class=\"sr diagram-state\" aria-label=\"Live state of each step\">{}</ul><table class=\"kv\">",
                d.id,
                esc(d.heading),
                fill(d.svg, &st),
                mobile_flow(d.svg, &st),
                summary(d.svg, &st)
            ),
        );
        for (k, val) in d.answers {
            let _ = std::fmt::Write::write_fmt(
                &mut o,
                format_args!("<tr><td>{}</td><td>{}</td></tr>", esc(k), esc(val)),
            );
        }
        o.push_str("</table>");
        let active: Vec<_> = st
            .iter()
            .filter(|(key, step)| {
                d.svg.contains(&format!("@@cls:{key}@@"))
                    && (step.class == "running" || matches!(step.label, "queued" | "assigned"))
            })
            .collect();
        if !active.is_empty() {
            o.push_str(
                "<table class=\"step-rates\"><caption>Active steps: rates and measurement scope</caption>\
                <thead><tr><th>Step</th><th>Rate</th><th>Window / scope</th></tr></thead><tbody>",
            );
            for (key, step) in active {
                let _ = std::fmt::Write::write_fmt(
                    &mut o,
                    format_args!(
                        "<tr><td>{}</td><td>{}</td><td>{}</td></tr>",
                        esc(step_title(d.svg, key).unwrap_or(key)),
                        esc(step.rate.as_deref().unwrap_or("rate unknown")),
                        esc(step.rate_scope)
                    ),
                );
            }
            o.push_str("</tbody></table>");
        }
    }
    o.push_str("</details></section>");
    o
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::fetch::Fetch;
    use crate::hosts::Hosts;
    use crate::nodes::Nodes;
    use crate::sset::{SsetStatus, Ssets};
    use crate::view::{build, SetView, Settings, SsetView};
    use chrono::Utc;
    use quick_xml::events::Event;
    use quick_xml::Reader;

    fn empty_view() -> View {
        let dir = tempfile::tempdir().unwrap();
        let mut fetch = Fetch::new(dir.path().to_owned(), None);
        let nodes = Nodes::open(dir.path().join("state"), &[]).unwrap();
        build(
            &mut fetch,
            &nodes,
            &Hosts::new(Vec::new()),
            &Ssets::default(),
            None,
            &Settings::default(),
            Utc::now(),
        )
    }

    fn all_svgs() -> Vec<(&'static str, &'static str)> {
        let mut v = vec![("legend", LEGEND)];
        v.extend(DIAGRAMS.iter().map(|d| (d.id, d.svg)));
        v
    }

    /// Parses to the end, with matching tags; returns the element names.
    fn well_formed(xml: &str) -> Vec<String> {
        let mut r = Reader::from_str(xml);
        let mut names = Vec::new();
        loop {
            match r.read_event() {
                Ok(Event::Eof) => break,
                Ok(Event::Start(e) | Event::Empty(e)) => {
                    names.push(e.name().as_ref().to_owned());
                }
                Ok(_) => {}
                Err(e) => panic!("not well-formed: {e}"),
            }
        }
        names
    }

    #[test]
    fn each_svg_is_well_formed_and_described() {
        for (name, svg) in all_svgs() {
            let names = well_formed(svg);
            assert_eq!(names.first().map(String::as_str), Some("svg"), "{name}");
            assert!(svg.contains("viewBox="), "{name} has no viewBox");
            assert!(svg.contains("<title id="), "{name} has no title");
            assert!(svg.contains("<desc id="), "{name} has no description");
            assert!(svg.contains("role=\"img\""), "{name}");
            // Plain SVG: no scripts, external files or hard-coded fonts.
            for bad in ["<script", "<image", "xlink:href", "http://fonts", "@import"] {
                assert!(!svg.contains(bad), "{name} has {bad}");
            }
        }
    }

    #[test]
    fn filled_diagrams_are_well_formed_with_no_marker_left() {
        let st = steps(&empty_view());
        for (name, svg) in all_svgs() {
            let out = fill(svg, &st);
            assert!(!out.contains("@@"), "{name} keeps a marker");
            well_formed(&out);
        }
        // With nothing read, the steps the dashboard can't see say so.
        let out = fill(DIAGRAMS[1].svg, &st);
        assert!(out.contains("not tracked here"));
        // Pages users find are queued now (#1082).
        assert!(!out.contains("class=\"box azure\" data-state=\"not-built\""));
    }

    #[test]
    fn state_comes_from_the_view() {
        let mut v = empty_view();
        v.fetch.sets.push(SetView {
            name: "keep",
            total: 10,
            fetched: 10,
            bytes: 0,
        });
        v.fetch.sets.push(SetView {
            name: "buffer",
            total: 1_000,
            fetched: 5,
            bytes: 0,
        });
        v.serial_set.push(SsetView {
            name: "usnm-sset".into(),
            received: Utc::now(),
            age_secs: 0,
            stale: false,
            state: "running".into(),
            status: SsetStatus {
                to_fetch: 900,
                curated: 120,
                pages: 50_000,
                ..SsetStatus::default()
            },
            done: 120,
        });
        let st = steps(&v);
        assert_eq!(st["fetch-keep"].class, "done");
        assert_eq!(st["fetch-keep"].text, "10 of 10 pages");
        assert_eq!(st["fetch-buffer"].text, "5 of 1,000 pages");
        assert_eq!(st["sset-fetch"].class, "running");
        assert_eq!(st["sset-fetch"].text, "120 of 900 volumes");
        assert_eq!(st["sset-curated"].text, "120 volumes, 50,000 pages");
        let out = fill(DIAGRAMS[3].svg, &st);
        assert!(out.contains("data-state=\"running\""));
        assert!(out.contains("120 of 900 volumes"));
    }

    #[test]
    fn live_text_is_escaped() {
        let mut st = BTreeMap::new();
        st.insert("fetch-keep", StepState::with("done", "<b>&".into()));
        let out = fill("<text>@@txt:fetch-keep@@</text>", &st);
        assert_eq!(out, "<text>&lt;b&gt;&amp;</text>");
    }

    #[test]
    fn mobile_steps_keep_descriptions_rates_and_logical_order() {
        let mut st = steps(&empty_view());
        st.insert("nodes", StepState::with("running", "<worker>&".into()));
        let flow = mobile_flow(DIAGRAMS[1].svg, &st);
        assert!(!flow.contains("<svg"));
        assert!(!flow.contains("@@"));
        assert!(flow.contains("&lt;worker&gt;&amp;"));
        assert!(flow.contains("running; rate unknown"));
        assert!(flow.find("1  Damage pass") < flow.find("2  Manifests"));
        assert!(flow.find("6  Queues") < flow.find("7  BOINC usnm_ocr"));
        assert!(flow.contains("collected on-prem"));
        assert!(!flow.contains("node 3"));
        assert_eq!(
            flow.matches("<li>").count(),
            DIAGRAMS[1].svg.matches("class=\"box ").count()
        );
    }

    #[test]
    fn the_page_has_every_diagram_once() {
        let html = crate::html::render(&empty_view());
        assert!(html.contains("<h2>Pipelines</h2>"));
        for d in &DIAGRAMS {
            assert_eq!(
                html.matches(&format!("<title id=\"{}-t\">", d.id)).count(),
                1
            );
            assert!(html.contains(&esc(d.heading)));
        }
        assert!(html.find("Across the ecosystem") < html.find("Pipelines"));
        assert!(html.find("Pipelines") < html.find("Operational details"));
        assert!(
            html.contains("<details data-refresh-key=\"pipelines\"><summary><h2>Pipelines</h2>")
        );
        // Element ids are unique across the inlined SVGs.
        let mut ids: Vec<&str> = html
            .split(" id=\"")
            .skip(1)
            .filter_map(|s| s.split('"').next())
            .collect();
        let n = ids.len();
        ids.sort_unstable();
        ids.dedup();
        assert_eq!(ids.len(), n, "duplicate element ids");
    }

    #[test]
    fn nothing_private_is_written() {
        let mut text: Vec<String> = all_svgs().iter().map(|(_, s)| s.to_string()).collect();
        for d in &DIAGRAMS {
            for (k, v) in d.answers {
                text.push(format!("{k} {v} {}", d.heading));
            }
        }
        for t in text {
            for word in t.split(|c: char| !(c.is_ascii_digit() || c == '.')) {
                let o: Vec<u8> = word
                    .split('.')
                    .map_while(|p| p.parse::<u8>().ok())
                    .collect();
                if word.split('.').count() == 4 && o.len() == 4 {
                    let private = o[0] == 10
                        || (o[0] == 172 && (16..32).contains(&o[1]))
                        || (o[0] == 192 && o[1] == 168);
                    assert!(!private, "private address {word}");
                }
            }
            for name in [
                "pve",
                "unifi",
                ".lab.example",
                "/tank",
                "/srv/",
                "ocr-node",
                "node3",
            ] {
                assert!(!t.to_lowercase().contains(name), "internal name {name}");
            }
            // The public view shows these as they are: no container or VM
            // numbers, and nothing the public scrubber would change.
            assert!(
                !t.contains("CT ") && !t.contains("VM "),
                "a container number in {t}"
            );
            for line in t
                .split(['<', '>'])
                .filter(|l| !l.starts_with('/') && !l.contains('=') && !l.contains('{'))
            {
                assert_eq!(crate::public::scrub(line), line, "scrub changes {line}");
            }
        }
    }

    #[test]
    fn a_stale_status_and_an_unread_step_are_not_shown_as_live() {
        let mut v = empty_view();
        v.serial_set.push(SsetView {
            name: "usnm-sset".into(),
            received: Utc::now(),
            age_secs: 99_999,
            stale: true,
            state: "running".into(),
            status: SsetStatus::default(),
            done: 0,
        });
        let st = steps(&v);
        assert_eq!(st["sset-fetch"].class, "none");
        assert_eq!(st["sset-fetch"].label, "stopped; status unknown");
        for k in ["rebuild", "index-ocr", "ingest", "release-loc", "index-loc"] {
            assert!(!st.contains_key(k), "{k} is not read from anywhere");
        }
    }

    #[test]
    fn an_empty_set_is_complete_and_the_run_state_goes_to_the_next() {
        let mut v = empty_view();
        for (name, total) in [("keep", 0), ("buffer", 50)] {
            v.fetch.sets.push(SetView {
                name,
                total,
                fetched: 0,
                bytes: 0,
            });
        }
        v.fetch.status = Some(crate::fetch::FetchStatus {
            state: "cooling".into(),
            updated_at: v.generated_at.to_rfc3339(),
            ..Default::default()
        });
        v.fetch.status_error = None;
        v.fetch.plan_error = None;
        let st = steps(&v);
        assert_eq!(st["fetch-keep"].class, "done");
        assert_eq!(st["fetch-buffer"].class, "waiting");
        v.fetch.status.as_mut().unwrap().state = "failed".into();
        assert_eq!(steps(&v)["fetch-buffer"].class, "failed");
    }

    #[test]
    fn active_fetch_rates_are_shared_last_hour_counts_not_per_set_estimates() {
        let mut v = empty_view();
        v.fetch.sets.push(SetView {
            name: "keep",
            total: 100,
            fetched: 50,
            bytes: 0,
        });
        v.fetch.sets.push(SetView {
            name: "buffer",
            total: 100,
            fetched: 0,
            bytes: 0,
        });
        v.fetch.status_error = None;
        v.fetch.plan_error = None;
        v.fetch.status = Some(crate::fetch::FetchStatus {
            state: "running".into(),
            updated_at: v.generated_at.to_rfc3339(),
            ..Default::default()
        });
        v.fetch.last_hour.pages = 1234;
        let st = steps(&v);
        for key in ["fetch-keep", "store-keep"] {
            assert_eq!(st[key].rate.as_deref(), Some("1,234 pages/h*"));
            assert!(st[key].rate_scope.contains("not a per-set rate"));
            assert!(st[key].status_line().contains("running; 1,234 pages/h*"));
        }
        assert_eq!(st["fetch-buffer"].class, "waiting");
        assert!(st["fetch-buffer"].rate.is_none());
        assert!(summary(DIAGRAMS[1].svg, &st).contains("1,234 pages/h*"));
        v.fetch.status.as_mut().unwrap().updated_at =
            (v.generated_at - chrono::Duration::minutes(16)).to_rfc3339();
        assert_ne!(steps(&v)["fetch-keep"].class, "running");
        assert!(steps(&v)["fetch-keep"].rate.is_none());
        v.fetch.status.as_mut().unwrap().updated_at = v.generated_at.to_rfc3339();
        v.fetch.status_error = Some("missing".into());
        assert!(steps(&v)["fetch-keep"].rate.is_none());
    }

    #[test]
    fn serial_set_rate_is_a_run_average_not_an_upload_rate() {
        let mut v = empty_view();
        v.serial_set.push(SsetView {
            name: "collector".into(),
            received: v.generated_at,
            age_secs: 0,
            stale: false,
            state: "running".into(),
            status: SsetStatus {
                started: Some(v.generated_at - chrono::Duration::hours(2)),
                volumes_per_hour: 16.25,
                curated: 30,
                ..Default::default()
            },
            done: 32,
        });
        let st = steps(&v);
        assert_eq!(st["sset-fetch"].rate.as_deref(), Some("16.2 volumes/h*"));
        assert!(st["sset-fetch"].rate_scope.contains("run-to-date"));
        assert!(st["sset-curated"].status_line().contains("rate unknown"));
        v.serial_set[0].state = "finished".into();
        assert!(steps(&v)["sset-fetch"].rate.is_none());
        assert_eq!(steps(&v)["sset-fetch"].class, "done");
        v.serial_set[0].state = "running".into();
        v.serial_set[0].status.volumes_per_hour = f64::NAN;
        assert!(steps(&v)["sset-fetch"].rate.is_none());
        v.serial_set[0].stale = true;
        assert_eq!(steps(&v)["sset-fetch"].label, "stopped; status unknown");
    }

    #[test]
    fn queue_stock_is_not_throughput_and_errors_do_not_imply_zero() {
        let mut v = empty_view();
        v.azure.queues_stale = false;
        v.azure.queues = Some(usnm_ocr_contract::status::QueueStats {
            counts: [("ocr-bulk".into(), 607), ("ocr-priority".into(), 0)].into(),
            ..Default::default()
        });
        let st = steps(&v);
        assert_eq!(st["queues"].label, "queued");
        assert_eq!(st["queues"].status_line(), "queued; rate unknown");
        assert_ne!(st["queues"].class, "running");
        v.azure.queues.as_mut().unwrap().error = Some("failed".into());
        assert!(!steps(&v).contains_key("queues"));
        v.azure.queues.as_mut().unwrap().error = None;
        v.azure.queues.as_mut().unwrap().counts.remove("ocr-bulk");
        assert!(!steps(&v).contains_key("queues"));
    }

    #[test]
    fn volunteer_assignments_have_unknown_rate_and_never_prove_active_computation() {
        let mut v = empty_view();
        let mut source = crate::pipeline::tests::fixture(v.generated_at);
        source["stages"] = serde_json::json!([
            {"id":"boinc_unsent","label":"Ready","count":500,"state":"observed","detail":""},
            {"id":"boinc_in_progress","label":"Assigned","count":100,"state":"observed","detail":""}
        ]);
        v.pipeline.snapshot = Some(
            crate::pipeline::parse(&serde_json::to_vec(&source).unwrap(), v.generated_at).unwrap(),
        );
        v.pipeline.stage_freshness = ["boinc_unsent", "boinc_in_progress"]
            .iter()
            .map(|id| crate::pipeline::StageFreshness {
                id: (*id).into(),
                age_secs: Some(5),
                stale: false,
                historical: false,
            })
            .collect();
        let st = steps(&v);
        assert_eq!(st["boinc-assigned"].label, "assigned");
        assert_ne!(st["boinc-assigned"].class, "running");
        assert_eq!(st["boinc-assigned"].text, "100 result replicas");
        assert!(fill(DIAGRAMS[4].svg, &st).contains("assigned; rate unknown"));
        assert!(!st.contains_key("boinc-validation"));
        v.pipeline
            .stage_freshness
            .iter_mut()
            .for_each(|s| s.stale = true);
        assert!(!steps(&v).contains_key("boinc-assigned"));
    }

    #[test]
    fn a_connected_counter_replaces_rate_unknown_and_a_missing_one_does_not() {
        let mut v = empty_view();
        v.azure.queues_stale = false;
        v.azure.queues = Some(usnm_ocr_contract::status::QueueStats {
            counts: [("ocr-bulk".into(), 7), ("ocr-priority".into(), 0)].into(),
            ..Default::default()
        });
        let mut source = crate::pipeline::tests::fixture(v.generated_at);
        source["stages"] = serde_json::json!([
            {"id":"boinc_usnm_ocr_in_progress","label":"A","count":79,"state":"observed","detail":""},
            {"id":"boinc_unsent","label":"U","count":500,"state":"observed","detail":""},
            {"id":"boinc_in_progress","label":"I","count":100,"state":"observed","detail":""}
        ]);
        v.pipeline.snapshot = Some(
            crate::pipeline::parse(&serde_json::to_vec(&source).unwrap(), v.generated_at).unwrap(),
        );
        v.pipeline.stage_freshness = [
            "boinc_usnm_ocr_in_progress",
            "boinc_unsent",
            "boinc_in_progress",
        ]
        .iter()
        .map(|id| crate::pipeline::StageFreshness {
            id: (*id).into(),
            age_secs: Some(5),
            stale: false,
            historical: false,
        })
        .collect();
        let st = steps(&v);
        for key in ["nodes", "queues", "boinc-assigned"] {
            assert!(st[key].rate.is_none(), "{key}");
        }
        assert!(!st.contains_key("boinc-staging"));
        assert!(!st.contains_key("boinc-validation"));
        let t = &mut v.throughput;
        let at = rate_of_step("usnm_ocr", Some(41.0));
        t.steps = vec![
            at,
            rate_of_step("ocr_claim", Some(12.0)),
            rate_of_step("stage", Some(0.0)),
        ];
        t.sources = ["boinc", "ship"]
            .iter()
            .map(|name| crate::throughput::SourceRow {
                name: (*name).to_owned(),
                received: None,
                observed_at: None,
                stale: false,
            })
            .collect();
        t.results_last_hour = Some(90.0);
        t.valid_last_hour = Some(30.0);
        t.quorum = vec![crate::throughput::QuorumRow {
            app: "usnm_qwen",
            valid_day: Some(158.0),
            inconclusive_day: Some(422.0),
            invalid_day: None,
            error_day: None,
            waiting_day: None,
            valid_week: None,
            inconclusive_week: None,
            pages_day: None,
            valid_bins: Vec::new(),
            inconclusive_bins: Vec::new(),
        }];
        let st = steps(&v);
        assert_eq!(st["nodes"].rate.as_deref(), Some("41 pages/h*"));
        assert_eq!(st["queues"].rate.as_deref(), Some("12 pages/h*"));
        assert_eq!(st["boinc-assigned"].rate.as_deref(), Some("90 results/h*"));
        assert!(st["boinc-ready"].rate.is_none());
        assert_eq!(
            st["boinc-validation"].text,
            "158 valid, 422 inconclusive in 24 h"
        );
        assert_eq!(
            st["boinc-validation"].rate.as_deref(),
            Some("30 valid results/h*")
        );
        assert_eq!(st["boinc-staging"].class, "waiting");
        assert_eq!(st["boinc-staging"].rate.as_deref(), Some("0 pages/h*"));
        // A collector that stopped doesn't keep them looking live.
        v.throughput.sources.iter_mut().for_each(|s| s.stale = true);
        let st = steps(&v);
        assert!(!st.contains_key("boinc-validation"));
        assert!(!st.contains_key("boinc-staging"));
    }

    fn rate_of_step(id: &'static str, last_hour: Option<f64>) -> crate::throughput::StepRate {
        crate::throughput::StepRate {
            id,
            label: id,
            unit: "pages",
            last_hour,
            last_day: None,
            day_hours_known: 0,
            seconds_per_page: None,
            failed_day: None,
            limit: None,
            scope: "",
            bins: Vec::new(),
            bin_known: Vec::new(),
            days: Vec::new(),
            detail: Default::default(),
        }
    }

    #[test]
    fn ocr_step_is_the_boinc_app_not_the_retired_workers() {
        let mut v = empty_view();
        let mut source = crate::pipeline::tests::fixture(v.generated_at);
        source["stages"] = serde_json::json!([
            {"id":"boinc_usnm_ocr_in_progress","label":"Assigned","count":79,"state":"observed","detail":""}
        ]);
        v.pipeline.snapshot = Some(
            crate::pipeline::parse(&serde_json::to_vec(&source).unwrap(), v.generated_at).unwrap(),
        );
        v.pipeline.stage_freshness = vec![crate::pipeline::StageFreshness {
            id: "boinc_usnm_ocr_in_progress".into(),
            age_secs: Some(5),
            stale: false,
            historical: false,
        }];
        let st = steps(&v);
        assert_eq!(st["nodes"].class, "running");
        assert_eq!(st["nodes"].text, "79 usnm_ocr replicas assigned");
        assert!(st["nodes"].rate.is_none());
        v.pipeline.stage_freshness[0].stale = true;
        assert!(!steps(&v).contains_key("nodes"));
        for svg in [DIAGRAMS[1].svg, DIAGRAMS[2].svg] {
            assert!(!svg.contains("node 3"));
            assert!(!svg.contains("Configured OCR workers"));
            assert!(svg.contains("BOINC usnm_ocr"));
        }
        assert!(!DIAGRAMS[3].svg.contains("node 3"));
    }

    #[test]
    fn bulk_download_state_comes_from_a_fresh_status_file() {
        let mut v = empty_view();
        v.fetch.bulk.value = Some(crate::fetch::BulkStatus {
            state: "running".into(),
            archives: 3011,
            done: 120,
            ..Default::default()
        });
        assert!(
            !steps(&v).contains_key("bulk"),
            "no modified time, not fresh"
        );
        v.fetch.bulk.modified = Some(v.generated_at - chrono::Duration::minutes(5));
        let st = steps(&v);
        assert_eq!(st["bulk"].class, "running");
        assert_eq!(st["bulk"].text, "120 of 3,011 archives");
        assert!(fill(DIAGRAMS[5].svg, &st).contains("120 of 3,011 archives"));
        for state in ["disk", "blocked"] {
            v.fetch.bulk.value.as_mut().unwrap().state = state.into();
            assert_eq!(steps(&v)["bulk"].class, "failed", "{state}");
        }
        v.fetch.bulk.modified = Some(v.generated_at - chrono::Duration::hours(2));
        assert!(!steps(&v).contains_key("bulk"));
    }

    #[test]
    fn current_sources_and_hosts_are_drawn() {
        let keep = DIAGRAMS[1].svg;
        assert!(keep.contains("ndnp-batches"));
        assert!(keep.contains("Wayback Machine"));
        assert!(keep.contains("usnm-loc-fetch"));
        assert!(!keep.contains("served to nodes"));
        assert!(!DIAGRAMS[0].svg.contains("qw-index"));
        assert!(!DIAGRAMS[1].svg.contains("qw-index"));
        assert!(!DIAGRAMS[4].svg.contains("mirror coverage"));
        assert!(DIAGRAMS[3].svg.contains("stopped"));
        // Queues and ocr-sync are in the home band, above the Azure band.
        for (svg, id) in [
            (DIAGRAMS[1].svg, "loc-keep"),
            (DIAGRAMS[2].svg, "loc-buffer"),
        ] {
            let azure = svg.find("class=\"band a\"").unwrap();
            let y = |g: &str| {
                let at = svg.find(&format!("id=\"{id}-{g}\"")).unwrap();
                let card = &svg[at..];
                let y: u32 = card
                    .split("y=\"")
                    .nth(1)
                    .unwrap()
                    .split('"')
                    .next()
                    .unwrap()
                    .parse()
                    .unwrap();
                y
            };
            let band_y: u32 = svg[azure..]
                .split("y=\"")
                .nth(1)
                .unwrap()
                .split('"')
                .next()
                .unwrap()
                .parse()
                .unwrap();
            assert!(y("q") < band_y && y("sync") < band_y && y("out") > band_y);
        }
    }

    #[test]
    fn screen_readers_get_the_live_state_as_text() {
        let st = steps(&empty_view());
        let s = summary(DIAGRAMS[3].svg, &st);
        assert!(s.contains("<li>"));
        assert!(s.contains("not tracked here"));
        let html = crate::html::render(&empty_view());
        assert_eq!(
            html.matches("class=\"sr diagram-state\"").count(),
            DIAGRAMS.len()
        );
    }
}
