//! Results that `usnm-boinc collect` kept because their host had no gold report yet, and whether
//! it has one now (`docs/boinc/server/gold-check.md`).
//!
//! This only chooses what to collect again. The collect step checks each result against the trust
//! list itself, so a wrong choice here publishes nothing.

use std::collections::{BTreeMap, BTreeSet};

use anyhow::Context;
use serde::Deserialize;
use serde_json::Value;

/// The hand-off store's copy of the trust list, which the collect step uses.
pub const OBJECT: &str = "gold/trust.json";

#[derive(Debug, Deserialize)]
struct Scope {
    language: String,
    profile: String,
}

type Hosts = BTreeMap<String, BTreeSet<u64>>;

#[derive(Debug, Deserialize)]
struct Policy {
    hosts: Hosts,
    scope: Scope,
    /// The scope is held from publication.
    #[serde(default)]
    hold: Option<Value>,
}

/// `Trust` of `usnm-boinc`, as far as this looks at it.
#[derive(Debug, Deserialize)]
pub struct TrustList {
    hosts: Hosts,
    scope: Option<Scope>,
    /// When there are any, the list's own `hosts` and `scope` do not count.
    #[serde(default)]
    policies: Vec<Policy>,
    /// Hosts held for an engine image, in every scope.
    #[serde(default)]
    holds: BTreeMap<String, BTreeMap<u64, Value>>,
}

/// What a result waits for: a gold report of `host` for `image` in this scope.
#[derive(Debug, PartialEq, Eq)]
struct Waits<'a> {
    host: u64,
    image: &'a str,
    language: &'a str,
    profile: &'a str,
}

/// Reads the reason that `Trust::refuse_job` gives (`crates/usnm-boinc/src/trust/gate.rs`). A
/// test there has the same text. Every other reason is `None`: a held scope or a held host is for
/// an operator.
fn waits(reason: &str) -> Option<Waits<'_>> {
    let (host, rest) = reason
        .strip_prefix("host ")?
        .split_once(" has no gold report for ")?;
    let (image, rest) = rest.split_once(" with CER <= ")?;
    let (_, scope) = rest.split_once(" in scope ")?;
    let (language, profile) = scope.split_once('/')?;
    Some(Waits {
        host: host.parse().ok()?,
        image,
        language,
        profile,
    })
}

/// Whether a result kept for this reason waits only for its host's gold report.
pub fn waits_for_gold(reason: &str) -> bool {
    waits(reason).is_some()
}

impl TrustList {
    pub fn parse(text: &str) -> anyhow::Result<Self> {
        serde_json::from_str(text).context("in the trust list")
    }

    /// Whether the host that the result of a job on `image` waited for is trusted now.
    pub fn trusts_now(&self, reason: &str, image: Option<&str>) -> bool {
        let Some(waits) = waits(reason).filter(|w| Some(w.image) == image) else {
            return false;
        };
        let of = |scope: &Scope| scope.language == waits.language && scope.profile == waits.profile;
        let hosts = if self.policies.is_empty() {
            self.scope.as_ref().is_some_and(of).then_some(&self.hosts)
        } else {
            let policy = self.policies.iter().find(|p| of(&p.scope));
            policy.filter(|p| p.hold.is_none()).map(|p| &p.hosts)
        };
        let listed = hosts
            .and_then(|hosts| hosts.get(waits.image))
            .is_some_and(|hosts| hosts.contains(&waits.host));
        let held = self.holds.get(waits.image);
        listed && !held.is_some_and(|hosts| hosts.contains_key(&waits.host))
    }
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    const REASON: &str =
        "host 42 has no gold report for sha256:aa with CER <= 0.05 in scope eng/eng";

    fn list(value: Value) -> TrustList {
        TrustList::parse(&value.to_string()).unwrap()
    }

    #[test]
    fn only_the_missing_gold_report_is_waited_for() {
        let expected = Waits {
            host: 42,
            image: "sha256:aa",
            language: "eng",
            profile: "eng",
        };
        assert_eq!(waits(REASON), Some(expected));
        for other in [
            "scope eng/eng is held from publication: no calibration",
            "host 42's trust for sha256:aa is held: differs (job b, peer host 7, now); an operator releases it with host-trust release-hold",
            "host x has no gold report for sha256:aa with CER <= 0.05 in scope eng/eng",
            "host 42 has no gold report for sha256:aa with CER <= 0.05",
            "",
        ] {
            assert!(!waits_for_gold(other), "{other}");
        }
    }

    #[test]
    fn a_host_is_trusted_for_its_image_and_scope_only() {
        let policy = |language: &str, image: &str, host: u64| {
            json!({"hosts": {image: [host]}, "manifest_sha256": "m", "max_cer": 0.05,
                "scope": {"language": language, "profile": language, "psm": 3, "dpi": 300}})
        };
        let trusts = |policies: Vec<Value>, holds: Value| {
            // The list's own hosts do not count beside policies.
            let all = json!({"v": 1, "max_cer": 0.05, "manifest_sha256": null, "scope": null,
                "hosts": {"sha256:aa": [42]}, "policies": policies, "holds": holds});
            list(all).trusts_now(REASON, Some("sha256:aa"))
        };
        let good = policy("eng", "sha256:aa", 42);
        assert!(trusts(
            vec![policy("deu", "sha256:aa", 1), good.clone()],
            json!({})
        ));
        assert!(!trusts(vec![policy("eng", "sha256:aa", 41)], json!({})));
        assert!(!trusts(vec![policy("eng", "sha256:bb", 42)], json!({})));
        assert!(!trusts(vec![policy("deu", "sha256:aa", 42)], json!({})));
        let mut held = good.clone();
        held["hold"] = json!("no calibration");
        assert!(!trusts(vec![held], json!({})));
        assert!(!trusts(
            vec![good.clone()],
            json!({"sha256:aa": {"42": {"job": "b"}}})
        ));
        assert!(trusts(
            vec![good],
            json!({"sha256:aa": {"41": {}}, "sha256:bb": {"42": {}}})
        ));
    }

    #[test]
    fn a_list_of_one_scope_has_its_hosts_at_the_top() {
        let one = |scope: Value| {
            list(
                json!({"v": 1, "max_cer": 0.05, "manifest_sha256": "m", "scope": scope,
                "hosts": {"sha256:aa": [42]}}),
            )
        };
        let eng = one(json!({"language": "eng", "profile": "eng", "psm": 3, "dpi": 300}));
        assert!(eng.trusts_now(REASON, Some("sha256:aa")));
        // The job's image is another one by now.
        assert!(!eng.trusts_now(REASON, Some("sha256:bb")));
        assert!(!eng.trusts_now(REASON, None));
        assert!(!one(Value::Null).trusts_now(REASON, Some("sha256:aa")));
    }
}
