//! Title languages corrected by hand (`catalog/overrides/title-languages.json`,
//! #2443): a title whose LoC record lists the wrong languages takes the
//! entry's instead, so its pages are indexed, filtered and counted under
//! the right ones.

use std::collections::BTreeMap;
use std::sync::OnceLock;

use anyhow::Context;
use serde::Deserialize;
use serde_json::Value;
use usnm_core::names::LANGUAGES;

use super::{valid_lccn, TITLE_LANGUAGES};
use crate::audit::{Audit, Earlier};

/// One entry of [`TITLE_LANGUAGES`].
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct TitleLanguages {
    /// When it was decided (`YYYY-MM-DD`).
    pub added: String,
    /// Its earlier versions, oldest first (with `updated`).
    #[serde(default)]
    pub history: Vec<Earlier>,
    /// The title's languages, as the catalog stores them (MARC codes,
    /// [`LANGUAGES`]), in the order its record would list them.
    pub languages: Vec<String>,
    pub lccn: String,
    /// Why: what the record lists, what the title's text is, and what the
    /// index would do without it.
    pub reason: String,
    /// The issue or pull request where it was decided.
    #[serde(rename = "ref")]
    pub reference: u32,
    /// Where the languages come from.
    pub source: String,
    /// When it last changed (`YYYY-MM-DD`), with `history`.
    #[serde(default)]
    pub updated: Option<String>,
}

impl TitleLanguages {
    pub fn audit(&self) -> Audit<'_> {
        Audit {
            added: &self.added,
            history: &self.history,
            reason: &self.reason,
            reference: self.reference,
            source: &self.source,
            updated: self.updated.as_deref(),
        }
    }
}

/// A code the catalog stores for one of LoC's language names.
fn known_code(code: &str) -> bool {
    LANGUAGES.iter().any(|(_, c)| *c == code)
}

/// At least one known language code, none twice: the value of `languages`.
fn language_list(v: &Value) -> bool {
    v.as_array().is_some_and(|codes| {
        !codes.is_empty()
            && codes.iter().enumerate().all(|(i, c)| {
                c.as_str()
                    .is_some_and(|c| known_code(c) && !codes[..i].iter().any(|d| d == c))
            })
    })
}

/// The title languages in `json` (in the form of [`TITLE_LANGUAGES`]), by
/// LCCN, each checked: an audit trail ([`crate::audit`]), a valid LCCN
/// given once, in ascending order, and at least one known language code,
/// none twice.
pub fn title_languages(json: &str) -> anyhow::Result<BTreeMap<String, Vec<String>>> {
    const FILE: &str = "catalog/overrides/title-languages.json";
    let entries: Vec<TitleLanguages> = serde_json::from_str(json).context(FILE)?;
    let mut out = BTreeMap::new();
    let mut last: Option<&str> = None;
    for e in &entries {
        let at = || format!("{FILE}: `{}`", e.lccn);
        anyhow::ensure!(valid_lccn(&e.lccn), "{}: not a valid LCCN", at());
        anyhow::ensure!(
            last.is_none_or(|l| l < e.lccn.as_str()),
            "{}: out of order or given twice (entries are sorted by lccn)",
            at()
        );
        last = Some(&e.lccn);
        e.audit()
            .check(&[("languages", language_list)])
            .with_context(at)?;
        let codes = Value::from(e.languages.clone());
        anyhow::ensure!(
            language_list(&codes),
            "{}: `languages` must list at least one known language code \
             (usnm_core::names::LANGUAGES), none twice",
            at()
        );
        out.insert(e.lccn.clone(), e.languages.clone());
    }
    Ok(out)
}

/// The title languages compiled into the binary.
pub fn compiled() -> anyhow::Result<&'static BTreeMap<String, Vec<String>>> {
    static LANGS: OnceLock<Result<BTreeMap<String, Vec<String>>, String>> = OnceLock::new();
    LANGS
        .get_or_init(|| title_languages(TITLE_LANGUAGES).map_err(|e| format!("{e:#}")))
        .as_ref()
        .map_err(|e| anyhow::anyhow!("{e}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn entry(lccn: &str, languages: &str) -> String {
        format!(
            r#"{{"added": "2026-12-12", "languages": {languages}, "lccn": "{lccn}", "reason": "Why.", "ref": 2443, "source": "Where from."}}"#
        )
    }

    #[test]
    fn the_title_languages_in_git_parse_sorted_and_valid() {
        crate::audit::assert_keys_sorted(TITLE_LANGUAGES);
        let langs = compiled().unwrap();
        // The Rhode Island Israelite is Yiddish with some English (#2443).
        assert_eq!(langs["sn92063918"], ["yid", "eng"]);
    }

    #[test]
    fn entries_must_be_valid_sorted_and_name_known_languages() {
        let one = |e: String| title_languages(&format!("[{e}]"));
        assert_eq!(
            one(entry("sn92063918", r#"["yid", "eng"]"#)).unwrap()["sn92063918"],
            ["yid", "eng"]
        );
        // No languages, an unknown code, a code twice, a name not a code.
        for bad in [r#"[]"#, r#"["xyz"]"#, r#"["yid", "yid"]"#, r#"["yiddish"]"#] {
            let err = one(entry("sn92063918", bad)).unwrap_err();
            assert!(format!("{err:#}").contains("`languages`"), "{bad}: {err:#}");
        }
        assert!(one(entry("not an lccn", r#"["eng"]"#)).is_err());
        // Out of order, and given twice.
        for pair in [["sn92063919", "sn92063918"], ["sn92063918", "sn92063918"]] {
            let json = format!(
                "[{}, {}]",
                entry(pair[0], r#"["eng"]"#),
                entry(pair[1], r#"["eng"]"#)
            );
            let err = title_languages(&json).unwrap_err();
            assert!(format!("{err:#}").contains("out of order"), "{err:#}");
        }
        // The audit trail: no source, and an unknown field.
        let no_source = entry("sn92063918", r#"["eng"]"#).replace("Where from.", " ");
        assert!(one(no_source).is_err());
        let extra = entry("sn92063918", r#"["eng"]"#).replace("{", r#"{"city": "x", "#);
        assert!(one(extra).is_err());
        // An earlier version's languages are checked like the entry's.
        let changed = |was: &str| {
            entry("sn92063918", r#"["yid", "eng"]"#).replace(
                r#""lccn""#,
                &format!(
                    r#""history": [{{"languages": {was}, "reason": "Then.", "ref": 1, "source": "Record.", "updated": "2026-12-12"}}], "lccn""#
                ),
            ).replace(r#""source": "Where from.""#, r#""source": "Where from.", "updated": "2026-12-13""#)
        };
        assert!(one(changed(r#"["heb", "eng"]"#)).is_ok());
        assert!(one(changed(r#"["hebrew"]"#)).is_err());
    }
}
