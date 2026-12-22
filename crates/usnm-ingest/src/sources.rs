//! Where the pages and texts come from: `catalog/sources.toml`, compiled in
//! (04 §4.13). A batch's name says which source its scans are from, by its
//! first word (`psu_pst_bonadea` is Penn State's, `pst_bonadea` is LoC's).
//! A release counts its pages by source in the manifest, and stops before it
//! indexes anything when a batch belongs to no source here.

use std::collections::{BTreeMap, BTreeSet};
use std::sync::LazyLock;

use anyhow::{bail, ensure, Context};
use chrono::NaiveDate;
use serde::{Deserialize, Serialize};
use usnm_core::time::date_from_day;

/// The registry's text.
pub const SOURCES_TOML: &str = include_str!("../../../catalog/sources.toml");

/// The registry.
pub static SOURCES: LazyLock<Registry> =
    LazyLock::new(|| Registry::parse(SOURCES_TOML).expect("built-in catalog/sources.toml"));

/// How far along a source is.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Status {
    Planned,
    Fetching,
    Released,
}

/// One place we take scans, text or data from.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Source {
    pub id: String,
    pub name: String,
    pub holder: String,
    /// What we take: `scans`, `text`, `metadata`.
    pub takes: Vec<String>,
    pub rights: String,
    pub rights_url: String,
    pub home: String,
    /// The section that says how it is fetched and curated.
    pub design: String,
    /// The dates of what we take, in words.
    pub dates: Option<String>,
    pub status: Status,
    /// The first words of its batches' names, for a source of scans.
    #[serde(default)]
    pub batch_prefixes: Vec<String>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Registry {
    #[serde(rename = "source")]
    pub sources: Vec<Source>,
}

impl Registry {
    pub fn parse(text: &str) -> anyhow::Result<Self> {
        let r: Self = toml::from_str(text).context("catalog/sources.toml")?;
        let mut ids = BTreeSet::new();
        let mut prefixes = BTreeSet::new();
        for s in &r.sources {
            ensure!(ids.insert(&s.id), "source `{}` is listed twice", s.id);
            let scans = s.takes.iter().any(|t| t == "scans");
            ensure!(
                scans != s.batch_prefixes.is_empty(),
                "source `{}`: a source of scans, and no other, has batch_prefixes",
                s.id
            );
            for p in &s.batch_prefixes {
                ensure!(
                    !p.is_empty() && !p.contains('_'),
                    "source `{}`: `{p}` isn't a batch name's first word",
                    s.id
                );
                ensure!(prefixes.insert(p), "batch prefix `{p}` is listed twice");
            }
        }
        Ok(r)
    }

    /// The source `batch`'s scans are from.
    pub fn of_batch(&self, batch: &str) -> Option<&Source> {
        let (prefix, _) = batch.split_once('_')?;
        self.sources
            .iter()
            .find(|s| s.batch_prefixes.iter().any(|p| p == prefix))
    }

    /// Fail when a batch belongs to no source.
    pub fn check<'a>(&self, batches: impl IntoIterator<Item = &'a str>) -> anyhow::Result<()> {
        let unknown: Vec<&str> = batches
            .into_iter()
            .filter(|b| self.of_batch(b).is_none())
            .collect();
        if unknown.is_empty() {
            return Ok(());
        }
        let prefixes: BTreeSet<&str> = unknown
            .iter()
            .map(|b| b.split_once('_').map_or(*b, |(p, _)| p))
            .collect();
        bail!(
            "{} batches come from no source in catalog/sources.toml (first: {}). Add {} to \
             batch_prefixes of the source they are from, or add the source, and release again",
            unknown.len(),
            unknown[0],
            prefixes
                .iter()
                .map(|p| format!("`{p}`"))
                .collect::<Vec<_>>()
                .join(", "),
        )
    }
}

/// One source's part of a version (the manifest's `built_from.sources`).
/// Each page counts once, for the source whose copy the version keeps. A
/// title with pages from two sources counts for both.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct SourceCounts {
    pub id: String,
    /// Batches of the version from this source, whether or not any of
    /// their copies were kept.
    pub batches: u64,
    pub pages: u64,
    pub titles: u64,
    /// The first and last dates of its pages, `None` when it has none.
    pub first: Option<NaiveDate>,
    pub last: Option<NaiveDate>,
}

/// Counts a version's pages by source. Batches of no registered source
/// (synthetic ones: [`Registry::check`] stops a real release) are left out.
#[derive(Debug, Default)]
pub struct Tally {
    by_source: BTreeMap<&'static str, Part>,
}

#[derive(Debug, Default)]
struct Part {
    batches: u64,
    pages: u64,
    titles: BTreeSet<String>,
    days: Option<(u32, u32)>,
}

impl Tally {
    pub fn batch(&mut self, batch: &str) {
        if let Some(s) = SOURCES.of_batch(batch) {
            self.by_source.entry(&s.id).or_default().batches += 1;
        }
    }

    /// `pages` pages of `lccn` on `day` kept from `batch`.
    pub fn pages(&mut self, batch: &str, lccn: &str, day: u32, pages: u32) {
        if pages == 0 {
            return;
        }
        let Some(s) = SOURCES.of_batch(batch) else {
            return;
        };
        let part = self.by_source.entry(&s.id).or_default();
        part.pages += u64::from(pages);
        if !part.titles.contains(lccn) {
            part.titles.insert(lccn.to_owned());
        }
        part.days = Some(
            part.days
                .map_or((day, day), |(a, b)| (a.min(day), b.max(day))),
        );
    }

    /// The counts, in the registry's order.
    pub fn counts(&self) -> Vec<SourceCounts> {
        SOURCES
            .sources
            .iter()
            .filter_map(|s| self.by_source.get(s.id.as_str()).map(|p| (s, p)))
            .map(|(s, p)| SourceCounts {
                id: s.id.clone(),
                batches: p.batches,
                pages: p.pages,
                titles: p.titles.len() as u64,
                first: p.days.map(|(d, _)| date_from_day(d)),
                last: p.days.map(|(_, d)| date_from_day(d)),
            })
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use usnm_core::ids::{PSU_BATCH_PREFIX, PSU_SITE};

    #[test]
    fn a_batch_belongs_to_its_source_by_its_first_word() {
        let id = |b: &str| SOURCES.of_batch(b).map(|s| s.id.as_str());
        assert_eq!(id("pst_bonadea"), Some("loc"));
        assert_eq!(id("wa_duwamish"), Some("loc"));
        assert_eq!(id("psu_pst_bonadea"), Some("psu"));
        assert_eq!(id("psux_a"), None);
        assert_eq!(id("batch_fx_early"), None);
        assert_eq!(id("wa"), None);
        // The registry and the links agree on Penn State.
        let psu = SOURCES.of_batch("psu_pst_bonadea").unwrap();
        assert_eq!(psu.batch_prefixes, [PSU_BATCH_PREFIX.trim_end_matches('_')]);
        assert_eq!(psu.home.trim_end_matches('/'), PSU_SITE);
    }

    #[test]
    fn a_batch_of_no_source_stops_the_release() {
        SOURCES.check(["wa_duwamish", "psu_pst_bonadea"]).unwrap();
        let e = SOURCES
            .check(["wa_duwamish", "zz_a", "zz_b", "yy_c"])
            .unwrap_err()
            .to_string();
        assert!(e.starts_with("3 batches"), "{e}");
        assert!(e.contains("(first: zz_a)"), "{e}");
        assert!(e.contains("Add `yy`, `zz` to"), "{e}");
    }

    #[test]
    fn a_broken_registry_does_not_parse() {
        let entry = |id: &str, takes: &str, prefixes: &str| {
            format!(
                "[[source]]\nid = \"{id}\"\nname = \"n\"\nholder = \"h\"\ntakes = [{takes}]\n\
                 rights = \"r\"\nrights_url = \"u\"\nhome = \"h\"\ndesign = \"d\"\n\
                 status = \"planned\"\nbatch_prefixes = [{prefixes}]\n"
            )
        };
        let ok = entry("a", "\"scans\"", "\"xa\"");
        Registry::parse(&ok).unwrap();
        for bad in [
            // The same id, or the same prefix, twice.
            format!("{ok}{}", entry("a", "\"scans\"", "\"xb\"")),
            format!("{ok}{}", entry("b", "\"scans\"", "\"xa\"")),
            // Scans without a prefix, a prefix without scans.
            entry("a", "\"scans\"", ""),
            entry("a", "\"text\"", "\"xa\""),
            entry("a", "\"scans\"", "\"xa_\""),
        ] {
            assert!(Registry::parse(&bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn a_tally_counts_each_source() {
        let mut t = Tally::default();
        for b in ["pst_a", "wa_b", "psu_pst_c", "psu_pst_d", "batch_fx"] {
            t.batch(b);
        }
        t.pages("pst_a", "sn1", 100, 4);
        t.pages("wa_b", "sn2", 90, 2);
        t.pages("wa_b", "sn2", 95, 0);
        t.pages("psu_pst_c", "sn1", 101, 3);
        t.pages("batch_fx", "sn9", 1, 8);
        let day = |d| Some(date_from_day(d));
        assert_eq!(
            t.counts(),
            [
                SourceCounts {
                    id: "loc".into(),
                    batches: 2,
                    pages: 6,
                    titles: 2,
                    first: day(90),
                    last: day(100),
                },
                SourceCounts {
                    id: "psu".into(),
                    batches: 2,
                    pages: 3,
                    titles: 1,
                    first: day(101),
                    last: day(101),
                },
            ]
        );
    }
}
