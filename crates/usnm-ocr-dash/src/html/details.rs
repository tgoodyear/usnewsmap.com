//! Operational-detail panels in their existing page order.

use super::ecosystem::pipeline_panel;
use super::fmt::*;
use crate::view::{NextRow, View};
use chrono::{DateTime, Utc};
use std::borrow::Cow;
use std::fmt::Write as _;

fn next_table(o: &mut String, label: &str, rows: &[NextRow]) {
    if rows.is_empty() {
        o.push_str("<p class=\"muted\">None.</p>");
        return;
    }
    o.push_str(&scroll(label));
    o.push_str("<table><tr><th>#</th><th>doc_id</th><th>Lang</th><th>Manifest</th></tr>");
    for (i, r) in rows.iter().enumerate() {
        let _ = write!(
            o,
            "<tr><td class=\"r\">{}</td><td><code>{}</code></td><td>{}</td><td><code>{}</code></td></tr>",
            i + 1,
            esc(&r.doc_id),
            esc(&r.lang),
            esc(&r.manifest)
        );
    }
    o.push_str("</table></div>");
}

pub(super) fn at_a_glance(v: &View, o: &mut String) {
    let now = v.generated_at;
    o.push_str("<section class=\"wide\"><h2>At a glance</h2><table><tr><th>What</th><th>State</th><th>Progress</th><th class=\"r\">Per hour</th><th class=\"r\">Done in</th></tr>");
    {
        let f = &v.fetch;
        let per_hour = if f.last_hour.pages > 0 {
            f.last_hour.pages_per_hour
        } else {
            f.last_day.pages_per_hour
        };
        let run = f.status.as_ref().map_or_else(
            || "-".to_owned(),
            |s| {
                format!(
                    "this run: {} of {} pages of <code>{}</code>",
                    int(s.finished),
                    int(s.pages),
                    esc(&manifest_name(&s.manifest))
                )
            },
        );
        let _ = write!(
            o,
            "<tr><td>Scan fetch</td><td>{}</td><td>{run}; {} pages fetched across all runs</td><td class=\"r\">{per_hour:.0} pages</td><td class=\"r\">-</td></tr>",
            fetch_badge(f),
            int(f.total.pages)
        );
        if let Some(e) = f.queue_error.as_deref().filter(|_| f.queue_configured) {
            let _ = write!(
                o,
                "<tr><td>Fetch queue</td><td>{}</td><td class=\"err\">{}</td><td class=\"r\">-</td><td class=\"r\">-</td></tr>",
                badge("critical", "unknown"),
                esc(e)
            );
        } else if f.queue_configured {
            let qs = &f.queue_summary;
            let _ = write!(
                o,
                "<tr><td>Fetch queue</td><td>{}</td><td>{}</td><td class=\"r\">-</td><td class=\"r\">-</td></tr>",
                if qs.queued + qs.fetching > 0 {
                    badge("good", &format!("{} waiting", int((qs.queued + qs.fetching) as u64)))
                } else {
                    badge("good", "empty")
                },
                meter(
                    qs.pages_fetched,
                    qs.pages,
                    &format!(
                        "{} of {} pages in {} manifests; {} left",
                        int(qs.pages_fetched),
                        int(qs.pages),
                        int(qs.manifests as u64),
                        int(qs.pages_left)
                    )
                )
            );
        }
        if let Some(k) = f.sets.iter().find(|s| s.name == "keep") {
            let _ = write!(
                o,
                "<tr><td>Keep set, {}</td><td>{}</td><td>{}</td><td class=\"r\">-</td><td class=\"r\">{}</td></tr>",
                esc(&f.plan.as_deref().map(manifest_name).unwrap_or_default()),
                if k.fetched >= k.total { badge("good", "done") } else { badge("good", "planned") },
                meter(k.fetched, k.total, &format!("{} of {} pages", int(k.fetched), int(k.total))),
                f.keep_eta_secs.map_or_else(|| "-".to_owned(), span)
            );
        }
        if let Some(b) = &f.bulk.value {
            let _ = write!(
                o,
                "<tr><td>Bulk OCR archives</td><td>{}</td><td>{}</td><td class=\"r\">{}/s</td><td class=\"r\">{}</td></tr>",
                state_badge(&b.state),
                meter(b.done, b.archives, &format!("{} of {} archives", int(b.done), int(b.archives))),
                bytes(b.bytes_per_sec.max(0.0) as u64),
                bulk_eta(b).map_or_else(|| "-".to_owned(), span)
            );
        }
    }
    for n in &v.nodes {
        let state = match n.state {
            "working" => badge("good", "working"),
            "idle" | "retired" => badge("warning", n.state),
            other => badge("critical", other),
        };
        let _ = write!(
            o,
            "<tr><td>OCR {}</td><td>{state}</td><td>{} done in the last day; last page {}; up {}</td><td class=\"r\">{} pages</td><td class=\"r\">-</td></tr>",
            esc(&n.name),
            int(n.last_day.done),
            n.last_page_at.map_or_else(|| "-".to_owned(), |t| ago(now, t)),
            n.uptime_secs.map_or_else(|| "-".to_owned(), span),
            int(n.pages_per_hour)
        );
    }
    for x in &v.serial_set {
        let _ = write!(
            o,
            "<tr><td>Serial Set, {}</td><td>{}</td><td>{}</td><td class=\"r\">{:.1} volumes</td><td class=\"r\">{}</td></tr>",
            esc(&x.name),
            sset_badge(x),
            meter(x.done, x.status.to_fetch, &format!("{} of {} volumes", int(x.done), int(x.status.to_fetch))),
            x.status.volumes_per_hour,
            sset_eta(x)
        );
    }
    o.push_str("</table></section>");

    o.push_str(&pipeline_panel(&v.pipeline));
    feed_panel(&v.feed, o);
}

/// A whole number of seconds with thousands separators; nothing for a value that isn't a
/// number of seconds (the feed is checked for its codes, not for each number's range).
fn whole_seconds(n: f64) -> Option<String> {
    (n.is_finite() && n >= 0.0).then(|| format!("{}s", int(n.round() as u64)))
}

/// tick_trend's evidence: the median of the last hour's ticks, which the check judges, the
/// median it fires over as the evaluator sent it, and the p90 for reference (#2055). An
/// evaluator from before #2054 sends the p90 only; it is shown without a limit, since no limit
/// applies to it any more.
fn tick_trend_detail(check: &crate::feed::Check) -> Option<String> {
    let p50 = check.p50_s.and_then(whole_seconds).map(|p50| {
        match check.threshold_p50_s.and_then(whole_seconds) {
            Some(limit) => format!("p50 {p50} (fires over {limit})"),
            None => format!("p50 {p50}"),
        }
    });
    let p90 = check
        .seconds
        .and_then(whole_seconds)
        .map(|p90| format!("p90 {p90}"));
    match (p50, p90) {
        (Some(p50), Some(p90)) => Some(format!("{p50}; {p90}")),
        (p50, p90) => p50.or(p90),
    }
}

/// controller_cap's evidence: the cap nearest its limit, and how fast it moves: its net change
/// an hour and, while it grows, the hours until the cap at that rate (#2055).
fn cap_detail(check: &crate::feed::Check) -> Option<String> {
    let (cap, percent) = check.cap.as_ref().zip(check.percent)?;
    let mut detail = format!("{cap} at {percent:.1}% (alert at 85%)");
    if let Some(rate) = check.per_hour.filter(|r| r.is_finite()) {
        // `{:+.1}` of a small negative is "-0.0"; a rate that rounds to nothing has no sign.
        let rate = if rate.abs() < 0.05 { 0.0 } else { rate };
        let _ = write!(detail, "; {rate:+.1} an hour");
        if let Some(hours) = check.hours_to_cap.filter(|h| h.is_finite() && *h >= 0.0) {
            let _ = write!(detail, ", {hours:.1} h to the cap at that rate");
        }
    }
    Some(detail)
}

fn feed_panel(v: &crate::feed::FeedView, o: &mut String) {
    use crate::feed::State;
    o.push_str("<section class=\"wide\" id=\"boinc-feed-health\"><h2>BOINC feed / stale data</h2>");
    if let Some(error) = v.error {
        let _ = write!(o, "<p class=\"stale\">{}</p>", esc(error));
    }
    o.push_str(
        "<table><tr><th>Check</th><th>State</th><th>Observed duration</th><th>Evidence</th></tr>",
    );
    for check in &v.checks {
        let (class, state) = match check.state {
            State::Healthy => ("good", "healthy"),
            State::Pending => ("warning", "pending"),
            State::Firing => ("critical", "alert"),
            State::Unknown => ("warning", "unknown"),
        };
        let detail = match check.code.as_str() {
            "qwen_refill_window" => check
                .remaining_s
                .map(|n| format!("{n}s until expiry (warn at 6h)")),
            "cpu_shortage" | "gpu_shortage" => check
                .idle_slots
                .zip(check.eligible_results)
                .map(|(idle, eligible)| {
                    format!("{eligible} modeled candidates / {idle} resource-eligible own slots")
                })
                .or_else(|| check.reason.clone()),
            "controller_tick" => {
                let seconds = check.seconds.map(|n| format!("{n:.0}s (limit 900s)"));
                // A reason shows whenever there is one: the hourly rule keeps the check firing
                // across a good tick, when the in-a-row count is 0 (#1698).
                let reason = check
                    .reason
                    .as_ref()
                    .map(|reason| match check.same_error_in_a_row {
                        Some(repeats) if repeats > 0 => {
                            let sticky = if check.sticky == Some(true) {
                                ", sticky"
                            } else {
                                ""
                            };
                            format!("{reason} ({repeats} in a row{sticky})")
                        }
                        _ => reason.clone(),
                    });
                match (seconds, reason) {
                    (Some(seconds), Some(reason)) => Some(format!("{seconds}; {reason}")),
                    (seconds, reason) => seconds.or(reason),
                }
            }
            "controller_cap" => cap_detail(check),
            "ownership_conflict" => check
                .ownership_conflicts
                .map(|n| format!("{n} claimed pages passed over")),
            "dead_letter_growth" => match check.results {
                Some(n) => Some(format!("{n} pages dead-lettered in 24 hours")),
                None => check.reason.clone(),
            },
            "controller_progress" => check.backlog.map(|n| format!("{n} pending")),
            "tick_trend" => tick_trend_detail(check),
            "usnm_ocr_no_work" | "usnm_qwen_no_work" => {
                check.backlog.map(|n| format!("{n} backlogged"))
            }
            // The BOINC database's backups and replica, and the hand-off root's R2 copy: the
            // reason, and the lag or age. The stopped main timer (#2118) has a reason only.
            "db_replica" | "db_dump" | "db_binlog" | "db_drill" | "handoff_r2_copy"
            | "main_timer_stopped" => {
                let measure = check.seconds.map(|n| {
                    if check.code == "db_replica" {
                        format!("lag {n:.0}s")
                    } else {
                        format!("{:.1} h old", n / 3600.0)
                    }
                });
                match (measure, check.reason.clone()) {
                    (Some(measure), Some(reason)) => Some(format!("{measure}; {reason}")),
                    (measure, reason) => measure.or(reason),
                }
            }
            // How long an enabled archive timer has been stopped (#2052), or why it isn't known.
            "archive_timer_stopped" => match check.seconds {
                Some(n) => Some(format!("stopped for {:.1} h", n / 3600.0)),
                None => check.reason.clone(),
            },
            // Free space on the server's root filesystem (#2508), or why it isn't known.
            "server_root_disk" => match (check.free_gb, check.threshold_gb) {
                (Some(free), Some(floor)) => {
                    Some(format!("{free:.1} GB free (alert under {floor:.0} GB)"))
                }
                _ => check.reason.clone(),
            },
            // Tasks whose container couldn't be stopped (#2796), or why that isn't known.
            "wrapper_stops" => match (check.results, check.hosts, check.versions.as_ref()) {
                (Some(results), Some(hosts), Some(versions)) => Some(format!(
                    "{}: {results} tasks on {hosts} computers, {}",
                    check.reason.as_deref().unwrap_or("fault"),
                    versions.join(", ")
                )),
                _ => check.reason.clone(),
            },
            // Own computers whose client doesn't see its GPU (#1698), or why that isn't known.
            "gpu_unusable" => match check.missing_gpus.as_deref() {
                Some(gpus) => Some(format!("not found by BOINC: {}", gpus.join(", "))),
                None => check.reason.clone(),
            },
            // Old unsent work that no live app version can take, or why that isn't known.
            "unsendable_work" => match (check.workunits, check.seconds) {
                (Some(units), Some(oldest)) => Some(format!(
                    "{units} unsent workunits no app version can take, oldest {:.1} days: {}",
                    oldest / 86400.0,
                    check.batches.as_deref().unwrap_or_default().join(", ")
                )),
                _ => check.reason.clone(),
            },
            "general_admission" => check.reason.as_ref().map(|reason| {
                let classes = check.plan_classes.as_deref().unwrap_or_default();
                if classes.is_empty() {
                    reason.clone()
                } else {
                    format!("{reason}: {}", classes.join(", "))
                }
            }),
            "feeder_allocation" => check.reason.as_ref().map(|reason| {
                let ids = check.app_ids.as_deref().unwrap_or_default();
                if ids.is_empty() {
                    reason.clone()
                } else {
                    let ids = ids.iter().map(u64::to_string).collect::<Vec<_>>();
                    format!("{reason}: app IDs {}", ids.join(", "))
                }
            }),
            _ => None,
        };
        // Own hosts the shortage checks leave out because their running tasks can't be counted
        // (#1698): busy, so not idle capacity, and not a reason for unknown.
        let detail = match check.excluded_hosts.as_deref() {
            Some(hosts) if !hosts.is_empty() => {
                let hosts = hosts
                    .iter()
                    .map(|h| format!("host {} ({})", h.host_id, h.reason))
                    .collect::<Vec<_>>()
                    .join(", ");
                Some(match detail {
                    Some(detail) => format!("{detail}; excludes unproven {hosts}"),
                    None => format!("excludes unproven {hosts}"),
                })
            }
            _ => detail,
        };
        // An unknown check names the source it waits on (#1698).
        let detail = match (&check.state, &check.cause) {
            (State::Unknown, Some(cause)) => Some(match detail {
                Some(detail) => format!("{detail}; waits on {cause}"),
                None => format!("waits on {cause}"),
            }),
            _ => detail,
        };
        let _ = write!(
            o,
            "<tr><td>{}</td><td>{}</td><td>{}s / {}s</td><td>{}</td></tr>",
            esc(&check.code),
            badge(class, state),
            check.duration_s,
            check.threshold_s,
            esc(&detail.unwrap_or_else(|| "—".into()))
        );
    }
    o.push_str("</table><p class=\"note\">Modeled candidate supply, not guaranteed scheduler dispatch. \
        Additional account restrictions, host/app quotas and scheduler request limits are unobserved. \
        Read-only observations; no work is admitted or scheduled here. \
        Missing or old sources are unknown, not healthy. Duration windows reset on gaps or clock changes.</p></section>");
}

pub(super) fn pool_and_hosts(v: &View, o: &mut String) {
    let now = v.generated_at;
    o.push_str("<section><h2>Pool and hosts</h2>");
    if v.hosts.is_empty() {
        o.push_str("<p class=\"muted\">No host stats yet.</p>");
    }
    for h in &v.hosts {
        let _ = write!(o, "<h3>{}</h3>", esc(&h.name));
        if let Some(e) = &h.error {
            let _ = write!(o, "<p class=\"err\">{}</p>", esc(e));
        }
        if let Some(r) = h.collected_at {
            let stale = h.age_secs.unwrap_or(0) > 300;
            let _ = write!(
                o,
                "<table class=\"kv\"><tr><td>Stats</td><td>collected {} {}</td></tr>",
                ago(now, r),
                if stale {
                    badge("warning", "stale")
                } else {
                    String::new()
                }
            );
            let _ = write!(
                o,
                "<tr><td>CPU</td><td>{} of {} CPUs; load {}</td></tr>\
                 <tr><td>Memory</td><td>{}</td></tr><tr><td>Up</td><td>{}</td></tr></table>",
                meter(
                    (h.cpu_pct * 10.0) as u64,
                    1000,
                    &format!("{:.1}%", h.cpu_pct)
                ),
                h.cpus,
                esc(&h
                    .load
                    .iter()
                    .map(|l| format!("{l:.2}"))
                    .collect::<Vec<_>>()
                    .join(" / ")),
                meter(
                    h.mem_used,
                    h.mem_total,
                    &format!("{} of {}", bytes(h.mem_used), bytes(h.mem_total))
                ),
                span(h.uptime_secs)
            );
        }
        for p in &h.pools {
            let health = if p.health == "ONLINE" {
                badge("good", &p.health)
            } else {
                badge("critical", &p.health)
            };
            let _ = write!(
                o,
                "<table class=\"kv\"><tr><td>Pool <code>{}</code></td><td>{health} {}</td></tr>\
                 <tr><td>Capacity</td><td>{}</td></tr><tr><td>Fragmentation</td><td>{}%</td></tr>\
                 <tr><td>Last scan</td><td>{}</td></tr><tr><td>Errors</td><td>{}</td></tr></table>",
                esc(&p.name),
                esc(&p.status_x),
                meter(
                    p.alloc,
                    p.size,
                    &format!("{} of {} ({}%)", bytes(p.alloc), bytes(p.size), p.cap_pct)
                ),
                p.frag_pct,
                esc(&p.scan),
                esc(&p.errors)
            );
        }
        if !h.datasets.is_empty() {
            o.push_str("<table><tr><th>Dataset</th><th>Used</th><th class=\"r\">Logical</th><th class=\"r\">Ratio</th></tr>");
            for d in &h.datasets {
                let used = if d.quota > 0 {
                    meter(
                        d.used,
                        d.quota,
                        &format!("{} of {} quota", bytes(d.used), bytes(d.quota)),
                    )
                } else {
                    bytes(d.used)
                };
                let _ = write!(
                    o,
                    "<tr><td><code>{}</code></td><td>{used}</td><td class=\"r\">{}</td><td class=\"r\">{:.2}x</td></tr>",
                    esc(&d.name),
                    bytes(d.logicalused),
                    d.compressratio
                );
            }
            o.push_str("</table>");
        }
        if !h.guests.is_empty() {
            o.push_str("<h3>Guests</h3><table><tr><th>ID</th><th>Name</th><th>State</th><th class=\"r\">CPU</th><th>Memory</th><th class=\"r\">Up</th></tr>");
            for g in &h.guests {
                let st = if g.status == "running" {
                    badge("good", &g.status)
                } else {
                    badge("critical", &g.status)
                };
                let _ = write!(
                    o,
                    "<tr><td>{}</td><td>{}</td><td>{st}</td><td class=\"r\">{:.1}% of {}</td><td>{}</td><td class=\"r\">{}</td></tr>",
                    match (v.public, g.kind == "lxc") {
                        (true, true) => Cow::Borrowed("container"),
                        (true, false) => Cow::Borrowed("VM"),
                        (false, true) => Cow::Owned(format!("CT {}", g.vmid)),
                        (false, false) => Cow::Owned(format!("VM {}", g.vmid)),
                    },
                    esc(&g.name),
                    g.cpu_pct,
                    g.cpus,
                    meter(g.mem, g.maxmem, &format!("{} of {}", bytes(g.mem), bytes(g.maxmem))),
                    span(g.uptime_secs)
                );
            }
            o.push_str("</table>");
        }
    }
    o.push_str("</section>");
}

pub(super) fn downloads(v: &View, o: &mut String) {
    let now = v.generated_at;
    let f = &v.fetch;
    o.push_str("<section><h2>Scan downloads</h2>");
    if let Some(e) = &f.status_error {
        let _ = write!(o, "<p class=\"err\">{}</p>", esc(e));
    }
    if let Some(e) = &f.plan_error {
        let _ = write!(o, "<p class=\"err\">Plan: {}</p>", esc(e));
    }
    if let Some(e) = &f.index_error {
        let _ = write!(o, "<p class=\"err\">Index: {}</p>", esc(e));
    }
    let _ = write!(
        o,
        "<p>{} {} pages fetched across all runs ({}), from the fetch index.</p>",
        fetch_badge(f),
        int(f.total.pages),
        bytes(f.total.bytes)
    );
    if let Some(s) = &f.status {
        let state = state_badge(&s.state);
        let hold = match s.loc_hold_secs {
            Some(h) => format!(
                " {}",
                badge("warning", &format!("LoC hold, {} left", span(h)))
            ),
            None => String::new(),
        };
        let _ = write!(
            o,
            "<table class=\"kv\"><tr><td>Last run</td><td>{state}{hold} since {}, version {}</td></tr>\
             <tr><td>Manifest</td><td><code>{}</code></td></tr>\
             <tr><td>This run</td><td>{}</td></tr>\
             <tr><td>Routes</td><td>{}</td></tr>\
             <tr><td>Last page</td><td><code>{}</code>, status written {}</td></tr>",
            time_str(&s.started_at),
            esc(&s.version),
            esc(&manifest_name(&s.manifest)),
            meter(
                s.finished,
                s.pages,
                &format!(
                    "{} of {} pages ({} already there, {} fetched, {} failed{})",
                    int(s.finished),
                    int(s.pages),
                    int(s.already_there),
                    int(s.fetched),
                    int(s.failed_permanent + s.failed_transient),
                    prefetch_left_note(s)
                )
            ),
            prefetch_routes_line(s),
            esc(&s.last_doc_id),
            time_str(&s.updated_at)
        );
        if let Some(e) = &s.error {
            let _ = write!(
                o,
                "<tr><td>Error</td><td class=\"err\">{}</td></tr>",
                esc(e)
            );
        }
        let _ = write!(
            o,
            "<tr><td>Buffer</td><td>{}</td></tr></table>",
            meter(
                s.buffer_bytes,
                s.buffer_cap,
                &format!("{} of {} cap", bytes(s.buffer_bytes), bytes(s.buffer_cap))
            )
        );
        let routes: Vec<(&str, &crate::fetch::RouteCounts)> = s
            .bucket
            .iter()
            .map(|b| ("LoC bucket", b))
            .chain(s.mirrors.iter().map(|(n, m)| (n.as_str(), m)))
            .collect();
        if !routes.is_empty() {
            o.push_str("<h3>Routes this run</h3><table><tr><th>Route</th><th class=\"r\">Requests</th><th class=\"r\">JP2s</th><th class=\"r\">Misses</th><th class=\"r\">md5 mismatches</th><th class=\"r\">Holds</th><th>Held</th></tr>");
            for (name, r) in routes {
                let _ = write!(
                    o,
                    "<tr><td>{}</td><td class=\"r\">{}</td><td class=\"r\">{}</td><td class=\"r\">{}</td><td class=\"r\">{}</td><td class=\"r\">{}</td><td>{}</td></tr>",
                    esc(name),
                    int(r.requests),
                    int(r.taken()),
                    int(r.misses),
                    int(r.md5_mismatches),
                    int(r.holds),
                    r.held_secs.map_or_else(|| "-".to_owned(), |h| format!("{} left", span(h)))
                );
            }
            o.push_str("</table>");
        }
    }
    if let Some(p) = &f.pacer.value {
        let until =
            DateTime::<Utc>::from_timestamp_millis(p.hold_until_ms as i64).filter(|t| *t > now);
        let _ = write!(
            o,
            "<h3>LoC budget</h3><table class=\"kv\"><tr><td>Pacer</td><td>{}{}</td></tr>\
             <tr><td>Sent</td><td>{} requests since the pacer started</td></tr>\
             <tr><td>State</td><td>written {}</td></tr></table>\
             <p class=\"note\">Every LoC request from the scan fetcher and the bulk download goes through this pacer.</p>",
            if p.slowed.as_ref().is_some_and(|v| !v.is_null()) {
                badge("warning", "slowed: LoC pushed back")
            } else {
                badge("good", "normal")
            },
            until.map_or_else(String::new, |t| format!(" {}", badge("warning", &format!("hold until {}", time(t))))),
            int(p.sent),
            f.pacer.modified.map_or_else(|| "-".to_owned(), |t| ago(now, t))
        );
    } else if let Some(e) = &f.pacer.error {
        let _ = write!(o, "<p class=\"err\">LoC pacer: {}</p>", esc(e));
    }
    if f.publish.configured {
        o.push_str("<h3>Publish fetched</h3>");
        if let Some(p) = &f.publish.value {
            let state = p.state(now);
            let _ = write!(
                o,
                "<p>{} Last completion: {}. Systemd result: {}; exit status: {}.</p>",
                badge(
                    match state {
                        "succeeded" => "good",
                        "running" => "warning",
                        _ => "critical",
                    },
                    state,
                ),
                p.finished_at
                    .map_or_else(|| "not observed".to_owned(), time),
                esc(p.result.as_deref().unwrap_or("not observed")),
                p.exit_status
                    .map_or_else(|| "not observed".to_owned(), |s| s.to_string()),
            );
            if let Some(error) = &p.error {
                let _ = write!(o, "<p class=\"err\">{}</p>", esc(error));
            }
        } else if let Some(error) = &f.publish.error {
            let _ = write!(
                o,
                "<p class=\"err\">Publisher metadata unknown: {}</p>",
                esc(error)
            );
        }
        o.push_str("<p class=\"note\">Completion is observed from systemd, not inferred from fetched markers. A successful run does not prove that new pages were published. Metadata may be unavailable after a restart.</p>");
    }
    let _ = write!(
        o,
        "<table><tr><th></th><th class=\"r\">Pages</th><th class=\"r\">Pages/h</th><th class=\"r\">MB/s</th><th class=\"r\">Data</th><th class=\"r\">LoC holds</th><th class=\"r\">Failures</th></tr>\
         <tr><td>Last hour</td><td class=\"r\">{}</td><td class=\"r\">{:.0}</td><td class=\"r\">{:.2}</td><td class=\"r\">{}</td><td class=\"r\">{}</td><td class=\"r\">{}</td></tr>\
         <tr><td>Last day</td><td class=\"r\">{}</td><td class=\"r\">{:.0}</td><td class=\"r\">{:.2}</td><td class=\"r\">{}</td><td class=\"r\">{}</td><td class=\"r\">{}</td></tr></table>",
        int(f.last_hour.pages), f.last_hour.pages_per_hour, f.last_hour.mb_per_s, bytes(f.last_hour.bytes), f.holds_last_hour, f.failures_last_hour,
        int(f.last_day.pages), f.last_day.pages_per_hour, f.last_day.mb_per_s, bytes(f.last_day.bytes), f.holds_last_day, f.failures_last_day,
    );
    if !f.holds_counted {
        o.push_str("<p class=\"note\">LoC holds are counted from the status file as it is read, so holds shorter than its 30-second rewrite can be missed.</p>");
    }
    if !f.sets.is_empty() {
        let _ = write!(
            o,
            "<h3>By set, plan <code>{}</code>{}</h3><table><tr><th>Set</th><th>Fetched</th><th class=\"r\">Data</th></tr>",
            esc(&f.plan.as_deref().map(manifest_name).unwrap_or_default()),
            if f.plan_pinned { " (pinned)" } else { "" }
        );
        for s in &f.sets {
            let _ = write!(
                o,
                "<tr><td>{}</td><td>{}</td><td class=\"r\">{}</td></tr>",
                s.name,
                meter(
                    s.fetched,
                    s.total,
                    &format!("{} of {}", int(s.fetched), int(s.total))
                ),
                bytes(s.bytes)
            );
        }
        o.push_str("</table><h3>Keep set by group, in fetch order</h3><table><tr><th>Group</th><th>Fetched</th><th class=\"r\">Data</th><th class=\"r\">Done in</th></tr>");
        for g in &f.groups {
            let _ =
                write!(
                o,
                "<tr><td>{}{}</td><td>{}</td><td class=\"r\">{}</td><td class=\"r\">{}</td></tr>",
                esc(g.name),
                if g.current { " <span class=\"badge\">now</span>" } else { "" },
                meter(g.fetched, g.total, &format!("{} of {}", int(g.fetched), int(g.total))),
                bytes(g.bytes),
                match (g.eta_secs, g.total > 0 && g.fetched >= g.total) {
                    (_, true) => "done".to_owned(),
                    (Some(e), _) => span(e),
                    (None, _) => "-".to_owned(),
                }
            );
        }
        let _ = write!(
            o,
            "</table><p class=\"note\">Done in: at the last hour's rate (the last day's if the last hour had none). Keep set done in {}.</p>",
            f.keep_eta_secs.map_or_else(|| "-".to_owned(), span)
        );
    }
    let _ = write!(
        o,
        "<h3>Failures{}</h3><p>{} pages given up for good: LoC can't serve them (permanent failures), or the JP2 it holds is cut short (<code>source_truncated</code>: the bytes match LoC's checksums but stop early). {} pages of queued manifests skipped for now because \
         loc.gov answers 503 for their issue while serving others (<code>loc_item_error</code>); the queue runs their manifest again after a day's cool-off. \
         {} other pages skipped this way are in no queued manifest, so they are asked for again only if they are queued again. \
         A manifest that ends with transient failures runs again, so most of these pages are fetched later: \
         <em>Fetched since</em> says which.</p>",
        if f.recent_failures.is_empty() {
            String::new()
        } else {
            format!(" ({} latest)", f.recent_failures.len())
        },
        int(f.dead_pages as u64),
        int(f.cooling_pages as u64),
        int(f.cooling_unqueued as u64)
    );
    if !f.recent_failures.is_empty() {
        o.push_str(&scroll("Latest failures"));
        o.push_str("<table><tr><th>When</th><th>doc_id</th><th>Kind</th><th>Error</th><th>Fetched since</th></tr>");
        for e in &f.recent_failures {
            let since = e.recovered_at.map_or_else(
                || "<span class=\"muted\">not yet</span>".to_owned(),
                |t| format!("{} {}", badge("good", "fetched"), ago(now, t)),
            );
            let _ = write!(
                o,
                "<tr><td>{}</td><td><code>{}</code></td><td>{}</td>{}<td>{since}</td></tr>",
                ago(now, e.at),
                esc(&e.doc_id),
                esc(&e.kind),
                failure_msg(&e.error, Some(e.at))
            );
        }
        o.push_str("</table></div>");
    }
    o.push_str("</section>");
}

/// The pages a prefetch run left for later, after the run's other counts.
/// The fetch queue's count shows only when the hand-off left pages, so a
/// status written with it off reads as before.
fn prefetch_left_note(s: &crate::fetch::FetchStatus) -> String {
    let mut note = String::new();
    if s.no_loc || s.deferred_needs_loc > 0 {
        note.push_str(&format!(", {} left for LoC", int(s.deferred_needs_loc)));
    }
    if s.queued_for_fetch > 0 {
        note.push_str(&format!(
            ", {} queued for the fetch service",
            int(s.queued_for_fetch)
        ));
    }
    note
}

/// Where a prefetch run's JP2s came from. `fetched_queue` is a part of
/// `fetched_mirror`, so it is named inside the mirror count.
fn prefetch_routes_line(s: &crate::fetch::FetchStatus) -> String {
    let queue = if s.fetched_queue > 0 {
        format!(", {} of them from the fetch queue", int(s.fetched_queue))
    } else {
        String::new()
    };
    format!(
        "{} JP2 ({} from mirrors{queue}, {} from LoC's bucket), {} through the item API",
        int(s.fetched_jp2),
        int(s.fetched_mirror),
        int(s.fetched_bucket),
        int(s.fetched_item_api)
    )
}

pub(super) fn fetch_queue(v: &View, o: &mut String) {
    let now = v.generated_at;
    let f = &v.fetch;
    o.push_str("<section><h2>Fetch queue</h2>");
    if let Some(e) = &f.queue_error {
        let _ = write!(o, "<p class=\"err\">{}</p>", esc(e));
    }
    if !f.queue_configured {
        o.push_str("<p class=\"muted\">No manifests directory configured.</p>");
    } else if f.queue.is_empty() {
        o.push_str("<p class=\"muted\">No queued manifests.</p>");
    } else {
        o.push_str(&scroll("Fetch queue"));
        o.push_str("<table><tr><th>Manifest</th><th>Kind</th><th>State</th><th>Fetched</th></tr>");
        for m in &f.queue {
            let state = match m.state {
                "fetched" => badge("good", "fetched"),
                "fetching" => badge("good", "fetching"),
                "cooling" => badge("warning", "cooling off"),
                other => badge("warning", other),
            };
            let _ = write!(
                o,
                "<tr><td><code>{}</code></td><td>{}</td><td>{state}{}</td><td>{}</td></tr>",
                esc(&m.name),
                m.kind,
                m.marked_at
                    .map_or_else(String::new, |t| format!(" {}", ago(now, t))),
                match &m.error {
                    Some(e) => format!("<span class=\"err\">{}</span>", esc(e)),
                    None => meter(
                        m.fetched,
                        m.pages,
                        &format!("{} of {} pages", int(m.fetched), int(m.pages))
                    ),
                }
            );
        }
        o.push_str("</table></div>");
    }
    o.push_str(
        "<p class=\"note\">The queue runs OCR's manifests first, then the quality pass's, each in name order. \
         Fetched counts every page of a manifest in the fetch index, by any run.</p>",
    );
    o.push_str("<h3>Bulk OCR archives</h3>");
    match (&f.bulk.value, &f.bulk.error) {
        (Some(b), _) => {
            let _ = write!(
                o,
                "<table class=\"kv\"><tr><td>Download</td><td>{} {}</td></tr>\
                 <tr><td>Archives</td><td>{}</td></tr>\
                 <tr><td>Data</td><td>{}</td></tr>\
                 <tr><td>This run</td><td>{} archives, {}; {}/s</td></tr>\
                 <tr><td>Failed</td><td>{}</td></tr>\
                 <tr><td>Status</td><td>written {}; done in {}</td></tr></table>",
                state_badge(&b.state),
                if f.bulk
                    .modified
                    .is_some_and(|t| now - t > chrono::Duration::minutes(30))
                {
                    badge("warning", "stale")
                } else {
                    String::new()
                },
                meter(
                    b.done,
                    b.archives,
                    &format!("{} of {}", int(b.done), int(b.archives))
                ),
                meter(
                    b.bytes_done,
                    b.bytes_total,
                    &format!("{} of {}", bytes(b.bytes_done), bytes(b.bytes_total))
                ),
                int(b.fetched_this_run),
                bytes(b.bytes_this_run),
                bytes(b.bytes_per_sec.max(0.0) as u64),
                int(b.failed.len() as u64),
                time_str(&b.updated_at),
                bulk_eta(b).map_or_else(|| "-".to_owned(), span)
            );
        }
        (None, Some(e)) => {
            let _ = write!(o, "<p class=\"err\">{}</p>", esc(e));
        }
        (None, None) => o.push_str(
            "<p class=\"muted\">The bulk download's status file isn't configured here.</p>",
        ),
    }
    o.push_str("</section>");
}

pub(super) fn serial_set(v: &View, o: &mut String) {
    let now = v.generated_at;
    o.push_str("<section><h2>Serial Set</h2>");
    if v.serial_set.is_empty() {
        o.push_str("<p class=\"muted\">No Serial Set status pushed yet.</p>");
    }
    for x in &v.serial_set {
        let st = &x.status;
        let time_opt = |t: Option<DateTime<Utc>>| t.map_or_else(|| "-".to_owned(), time);
        let _ = write!(
            o,
            "<h3>{} {}</h3><table class=\"kv\"><tr><td>Volumes</td><td>{}</td></tr>\
             <tr><td>Result</td><td>{} curated, {} empty, {} incomplete (some documents unread)</td></tr>\
             <tr><td>Pages curated</td><td>{}</td></tr>\
             <tr><td>Current volume</td><td><code>{}</code></td></tr>\
             <tr><td>Rate</td><td>{:.1} volumes and {:.0} documents an hour since {}</td></tr>\
             <tr><td>Left</td><td>{} volumes, about {} documents; done in {}</td></tr>\
             <tr><td>Status</td><td>made {}, received {}{}</td></tr></table>",
            esc(&x.name),
            sset_badge(x),
            meter(x.done, st.to_fetch, &format!("{} of {} volumes", int(x.done), int(st.to_fetch))),
            int(st.curated),
            int(st.empty),
            int(st.incomplete),
            int(st.pages),
            esc(st.current_volume.as_deref().unwrap_or("-")),
            st.volumes_per_hour,
            st.documents_per_hour,
            time_opt(st.started),
            int(st.left),
            int(st.documents_left_estimate),
            sset_eta(x),
            time_opt(st.at),
            ago(now, x.received),
            if x.stale { " (stale: pushed every 10 minutes)" } else { "" }
        );
    }
    o.push_str("</section>");
}

pub(super) fn nodes(v: &View, o: &mut String) {
    let now = v.generated_at;
    o.push_str("<section><h2>Nodes</h2>");
    if v.nodes.is_empty() {
        o.push_str("<p class=\"muted\">No nodes configured.</p>");
    }
    for n in &v.nodes {
        let state = match n.state {
            "working" | "idle" => badge("good", "reporting"),
            "retired" => badge("warning", "retired"),
            _ => badge("critical", "no status"),
        };
        let _ = write!(o, "<h3>{} {state}</h3>", esc(&n.name));
        if let Some(e) = &n.error {
            let _ = write!(
                o,
                "<p class=\"err\">{}: {}{}</p>",
                esc(&n.url),
                esc(e),
                n.last_ok
                    .map(|t| format!("; last answered {}", ago(now, t)))
                    .unwrap_or_default()
            );
        }
        if !crate::view::node_status_fresh(n, now) {
            let _ = write!(
                o,
                "<p class=\"muted\">{}</p>",
                if n.state == "retired" {
                    "Retired: no answer for over a day. OCR runs through BOINC (#1053); its counters aren't shown."
                } else {
                    "No current status; its counters aren't shown."
                }
            );
            continue;
        }
        let routes = if n.routes.is_empty() {
            "none".to_owned()
        } else {
            n.routes
                .iter()
                .map(|(l, e)| format!("{} → {}", esc(l), esc(e)))
                .collect::<Vec<_>>()
                .join(", ")
        };
        let cache = |o: &usnm_ocr_contract::status::Outcomes| {
            let all = o.from_cache + o.from_loc;
            if all == 0 {
                "-".to_owned()
            } else {
                format!(
                    "{} cache / {} LoC ({:.0}% cache)",
                    o.from_cache,
                    o.from_loc,
                    pct(o.from_cache, all)
                )
            }
        };
        let _ = write!(
            o,
            "<table class=\"kv\"><tr><td>Worker</td><td>{} (<code>{}</code>), {}, up {} since {}</td></tr>\
             <tr><td>Last page done</td><td>{}</td></tr>\
             <tr><td>Engine</td><td>{} {}; models {}</td></tr>\
             <tr><td>Routes</td><td>{routes}</td></tr>\
             <tr><td>Concurrency</td><td>{}; {} in flight</td></tr>\
             <tr><td>Scans</td><td>{}</td></tr>{}</table>",
            esc(&n.version),
            esc(&n.node_id),
            n.state,
            n.uptime_secs.map_or_else(|| "-".to_owned(), span),
            n.started_at.map_or_else(|| "-".to_owned(), time),
            n.last_page_at.map_or_else(|| "none yet".to_owned(), |t| format!("{}, {}", time(t), ago(now, t))),
            esc(&n.engine),
            esc(&n.engine_version),
            esc(&n.models.join(", ")),
            n.concurrency,
            n.in_flight.len(),
            n.scan_cache_url.as_deref().map_or_else(
                || "from LoC only".to_owned(),
                |u| format!("scan server {} first", esc(u))
            ),
            n.loc_hold_secs
                .map(|h| format!(
                    "<tr><td>LoC</td><td>{}</td></tr>",
                    badge("warning", &format!("hold, {} left", span(h)))
                ))
                .unwrap_or_default()
        );
        let _ = write!(
            o,
            "<table><tr><th></th><th class=\"r\">Done</th><th class=\"r\">Failed</th><th class=\"r\">Abandoned</th><th class=\"r\">Dead-lettered</th><th>Scans</th></tr>\
             <tr><td>Last hour</td><td class=\"r\">{}</td><td class=\"r\">{}</td><td class=\"r\">{}</td><td class=\"r\">{}</td><td>{}</td></tr>\
             <tr><td>Last day</td><td class=\"r\">{}</td><td class=\"r\">{}</td><td class=\"r\">{}</td><td class=\"r\">{}</td><td>{}</td></tr></table>\
             <p>{} pages an hour ({:.2} a minute) over the last hour.</p>",
            n.last_hour.done, n.last_hour.failed, n.last_hour.abandoned, n.last_hour.dead_lettered, cache(&n.last_hour),
            n.last_day.done, n.last_day.failed, n.last_day.abandoned, n.last_day.dead_lettered, cache(&n.last_day),
            int(n.pages_per_hour),
            n.pages_per_min
        );
        if !n.in_flight.is_empty() {
            let _ = write!(
                o,
                "<h3>In flight on {} ({})</h3>{}",
                esc(&n.name),
                n.in_flight.len(),
                scroll(&format!("In flight on {}", n.name))
            );
            o.push_str("<table><tr><th>doc_id</th><th>Lang</th><th>Queue</th><th>Stage</th><th>Started</th></tr>");
            for p in &n.in_flight {
                let _ = write!(
                    o,
                    "<tr><td><code>{}</code></td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>",
                    esc(&p.doc_id),
                    esc(&p.language),
                    esc(&p.queue),
                    esc(&p.stage),
                    ago(now, p.started_at)
                );
            }
            o.push_str("</table></div>");
        }
    }
    o.push_str("</section>");
}

pub(super) fn whats_next(v: &View, o: &mut String) {
    let x = &v.next;
    o.push_str("<section><h2>What's next</h2>");
    let _ = write!(
        o,
        "<h3>To fetch (next {}): queued manifests, in the queue's order</h3>",
        x.to_fetch.len()
    );
    next_table(o, "To fetch", &x.to_fetch);
    o.push_str(
        "<p class=\"note\">What is OCRed next is decided by the on-prem OCR queue and BOINC, \
         which this dashboard doesn't read yet.</p>",
    );
    o.push_str("<h3>Seed plan</h3>");
    match &x.seed_plan {
        Some(p) => {
            o.push_str("<table class=\"kv\">");
            for (k, val) in p {
                let _ = write!(o, "<tr><td>{}</td><td>{}</td></tr>", esc(k), esc(val));
            }
            o.push_str("</table>");
        }
        None => o.push_str("<p class=\"note\">No seed plan file. The seeder's settings (USNM_OCR_SEED_*) are on the on-prem ocr-sync timer in the build container.</p>"),
    }
    o.push_str("</section>");
}

pub(super) fn ocred(v: &View, o: &mut String) {
    let d = &v.ocred;
    o.push_str("<section><h2>What's been OCRed</h2>");
    let _ = write!(
        o,
        "<p>{} pages OCRed by the direct queue workers, from the journals copied here ({}){}. \
         Those workers are retired (#1053): OCR now runs through BOINC, whose output isn't counted here. \
         The pages whose searchable text is our OCR are in the corpus data flow's search-inclusion stage.</p>",
        int(d.pages),
        if d.journals.is_empty() { "none".to_owned() } else { esc(&d.journals.join(", ")) },
        d.last_at.map_or_else(String::new, |t| format!(", newest page {}", time(t)))
    );
    let pairs = |o: &mut String, title: &str, rows: &[(String, u64)]| {
        if rows.is_empty() {
            return;
        }
        let _ = write!(o, "<h3>{title}</h3><table>");
        for (k, n) in rows {
            let _ = write!(
                o,
                "<tr><td>{}</td><td class=\"r\">{}</td></tr>",
                if k.is_empty() {
                    "-".to_owned()
                } else {
                    clip(k)
                },
                int(*n)
            );
        }
        o.push_str("</table>");
    };
    pairs(o, "By language", &d.by_language);
    pairs(o, "By engine", &d.by_engine);
    for l in &d.latest {
        let _ = write!(o, "<h3>Latest on {} ({})</h3>", esc(&l.node), l.rows.len());
        if l.rows.is_empty() {
            o.push_str("<p class=\"muted\">None yet.</p>");
            continue;
        }
        o.push_str(&scroll(&format!("Latest on {}", l.node)));
        o.push_str("<table><tr><th>doc_id</th><th>Lang</th><th>Engine</th><th>Outcome</th><th>Uploaded</th><th>Scan</th><th class=\"r\">Secs</th><th>Finished</th></tr>");
        for c in &l.rows {
            let _ = write!(
                o,
                "<tr><td><code>{}</code></td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td class=\"r\">{:.0}</td><td>{}</td></tr>",
                esc(&c.doc_id),
                esc(&c.language),
                clip(&c.engine),
                match c.outcome.as_str() {
                    "done" => badge("good", "done"),
                    other => badge(
                        "warning",
                        &match &c.error_kind {
                            Some(k) => format!("{other} ({k})"),
                            None => other.to_owned(),
                        }
                    ),
                },
                if c.uploaded { "yes" } else { "no" },
                esc(&c.scan),
                c.secs,
                time(c.finished_at)
            );
        }
        o.push_str("</table></div>");
    }
    let _ = write!(
        o,
        "<h3>Imports</h3><p class=\"note\">{}",
        esc(v.azure.imports)
    );
    if let Some(u) = &d.workbook_url {
        let _ = write!(o, " See the <a href=\"{}\">OCR nodes workbook</a>.", esc(u));
    }
    o.push_str("</p></section>");
}

pub(super) fn queues(v: &View, o: &mut String) {
    let now = v.generated_at;
    o.push_str("<section><h2>Queues and dead letters</h2>");
    match (&v.azure.queues, &v.azure.queues_from) {
        (Some(q), Some(from)) => {
            let _ = write!(
                o,
                "<p>As {} saw them {}{}.</p>",
                esc(from),
                ago(now, q.checked_at),
                if v.azure.queues_stale {
                    format!(" {}", badge("warning", "stale"))
                } else {
                    String::new()
                }
            );
            if let Some(e) = &q.error {
                let _ = write!(o, "<p class=\"err\">{}</p>", esc(e));
            }
            o.push_str("<table><tr><th>Queue</th><th class=\"r\">Messages</th></tr>");
            for (name, n) in &q.counts {
                let _ = write!(
                    o,
                    "<tr><td><code>{}</code></td><td class=\"r\">{}</td></tr>",
                    esc(name),
                    int(*n)
                );
            }
            o.push_str("</table>");
            if v.azure.queues_metrics_only {
                o.push_str("<p class=\"muted\">Dead-letter message bodies are not read by this metrics-only source.</p>");
            } else if q.dead_letters.is_empty() {
                o.push_str("<p class=\"muted\">No dead letters visible.</p>");
            } else {
                let _ = write!(
                    o,
                    "<h3>Dead letters, oldest first ({})</h3>{}",
                    q.dead_letters.len(),
                    scroll("Dead letters")
                );
                o.push_str("<table><tr><th>doc_id</th><th>From</th><th>Cause</th><th class=\"r\">Received</th><th>Node</th><th>When</th><th>Error</th></tr>");
                for d in &q.dead_letters {
                    let cause = match &d.kind {
                        Some(k) => format!("{} ({k})", d.cause),
                        None => d.cause.clone(),
                    };
                    let _ = write!(
                        o,
                        "<tr><td><code>{}</code></td><td>{}</td><td>{}</td><td class=\"r\">{}</td><td>{}</td><td>{}</td>{}</tr>",
                        if d.doc_id.is_empty() { "-".to_owned() } else { esc(&d.doc_id) },
                        esc(&d.from),
                        esc(&cause),
                        d.dequeue_count,
                        esc(&d.node),
                        time_str(&d.at),
                        msg(&d.error, None)
                    );
                }
                o.push_str("</table></div>");
            }
        }
        _ => {
            if let Some(error) = &v.azure.queues_error {
                let _ = write!(
                    o,
                    "<p class=\"err\">Queue metrics unavailable: {}</p>",
                    esc(error)
                );
            } else if v.azure.queues_metrics_only {
                o.push_str("<p class=\"muted\">No successful pgmq observation yet.</p>");
            } else {
                o.push_str(
                    "<p class=\"muted\">No queue counts: no configured worker reports them.</p>",
                );
            }
        }
    }
    let _ = write!(
        o,
        "<p class=\"note\">{}</p></section>",
        esc(v.azure.queues_note)
    );
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn check(code: &str, fields: serde_json::Value) -> crate::feed::Check {
        let mut check =
            json!({"code": code, "state": "healthy", "duration_s": 0, "threshold_s": 0});
        for (name, value) in fields.as_object().unwrap() {
            check[name] = value.clone();
        }
        serde_json::from_value(check).unwrap()
    }

    #[test]
    fn prefetch_lines_show_the_fetch_queue_counts_only_when_set() {
        let mut s = crate::fetch::FetchStatus {
            fetched_jp2: 5,
            fetched_mirror: 3,
            fetched_bucket: 2,
            deferred_needs_loc: 4,
            ..Default::default()
        };
        assert_eq!(
            prefetch_routes_line(&s),
            "5 JP2 (3 from mirrors, 2 from LoC's bucket), 0 through the item API"
        );
        assert_eq!(prefetch_left_note(&s), ", 4 left for LoC");
        s.queued_for_fetch = 7;
        s.fetched_queue = 2;
        assert_eq!(
            prefetch_routes_line(&s),
            "5 JP2 (3 from mirrors, 2 of them from the fetch queue, 2 from LoC's bucket), 0 through the item API"
        );
        assert_eq!(
            prefetch_left_note(&s),
            ", 4 left for LoC, 7 queued for the fetch service"
        );
    }

    #[test]
    fn tick_trend_shows_the_median_and_the_limit_it_was_sent() {
        let trend = |fields| tick_trend_detail(&check("tick_trend", fields));
        assert_eq!(
            trend(json!({"seconds": 1501.4, "p50_s": 998.0, "threshold_p50_s": 1320})).as_deref(),
            Some("p50 998s (fires over 1,320s); p90 1,501s")
        );
        // The limit is the evaluator's, not a number of the dashboard's.
        assert_eq!(
            trend(json!({"seconds": 700, "p50_s": 62.4, "threshold_p50_s": 900})).as_deref(),
            Some("p50 62s (fires over 900s); p90 700s")
        );
        // No tick in the hour: the evaluator sends nulls.
        assert_eq!(
            trend(json!({"seconds": null, "p50_s": null, "threshold_p50_s": 1320})),
            None
        );
        // An evaluator from before the median: the p90, without the limit that no longer holds.
        assert_eq!(
            trend(json!({"seconds": 640.0})).as_deref(),
            Some("p90 640s")
        );
        assert_eq!(trend(json!({"p50_s": 700.0})).as_deref(), Some("p50 700s"));
        assert_eq!(
            trend(json!({"p50_s": -1.0, "seconds": 5.0})).as_deref(),
            Some("p90 5s")
        );
    }

    #[test]
    fn the_cap_shows_its_rate_and_the_hours_left() {
        let cap = |fields| cap_detail(&check("controller_cap", fields));
        let base = json!({"cap": "dispatch_journals", "percent": 96.1});
        assert_eq!(
            cap(base.clone()).as_deref(),
            Some("dispatch_journals at 96.1% (alert at 85%)")
        );
        let with = |per_hour: serde_json::Value, hours: serde_json::Value| {
            let mut fields = base.clone();
            fields["per_hour"] = per_hour;
            fields["hours_to_cap"] = hours;
            cap(fields).unwrap()
        };
        assert_eq!(
            with(json!(120.46), json!(3.2)),
            "dispatch_journals at 96.1% (alert at 85%); +120.5 an hour, 3.2 h to the cap at that rate"
        );
        // Falling: an archive removes more than comes in, and there is no time to the cap.
        assert_eq!(
            with(json!(-300), json!(null)),
            "dispatch_journals at 96.1% (alert at 85%); -300.0 an hour"
        );
        assert_eq!(
            with(json!(-0.01), json!(null)),
            "dispatch_journals at 96.1% (alert at 85%); +0.0 an hour"
        );
        assert_eq!(with(json!(null), json!(null)), cap(base.clone()).unwrap());
        // No cap named: nothing to show, whatever else came.
        assert_eq!(cap(json!({"per_hour": 5.0, "hours_to_cap": 1.0})), None);
    }
}
