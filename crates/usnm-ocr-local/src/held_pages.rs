//! The held-pages lists the batch controller writes to the hand-off container (#1751, #1758):
//! the pages whose work is settled for good, as `<prefix><plan>.<NNNN>.json`. `claim pull`
//! deletes a settled page's queue message when it comes back, and the seeder leaves such
//! pages out of its window and its retries (#1754), so both read them here.

use std::collections::{BTreeSet, HashMap};

use anyhow::{ensure, Context};
use serde::Deserialize;
use usnm_store::ObjectStore;

/// Each plan's list of pages whose held result is settled (#835): archived as held, by the
/// plan or by one that shared its worker (`archived_held`), each with the sha256 of the
/// message its job came from. `<prefix><plan>.json` in the hand-off container, written by
/// that plan's controller before it claims; a claim reads every plan's list.
pub const HELD_PAGES_PREFIX: &str = "scheduler/held-pages/";
/// The most one held-pages list may be: 200,000 entries (the controller's cap) of about
/// 150 bytes, with room to spare.
pub const HELD_PAGES_MAX_BYTES: usize = 64 << 20;
/// The most held-pages lists a claim reads (one per plan).
pub const HELD_PAGES_MAX_LISTS: usize = 1024;

/// Doc id -> the sha256s of the messages whose held results are settled ([`HELD_PAGES_PREFIX`]).
pub type HeldPages = HashMap<String, BTreeSet<String>>;

/// Every plan's held-pages list under [`HELD_PAGES_PREFIX`], merged; `None` when there is none.
pub async fn load_held_pages(handoff: &dyn ObjectStore) -> anyhow::Result<Option<HeldPages>> {
    let mut names: Vec<String> = handoff
        .list(HELD_PAGES_PREFIX.trim_end_matches('/'))
        .await?
        .into_iter()
        .filter(|n| n.starts_with(HELD_PAGES_PREFIX) && n.ends_with(".json"))
        .collect();
    names.sort();
    ensure!(
        names.len() <= HELD_PAGES_MAX_LISTS,
        "{} held-pages lists under {HELD_PAGES_PREFIX}, more than {HELD_PAGES_MAX_LISTS}",
        names.len()
    );
    let mut merged: Option<HeldPages> = None;
    for name in names {
        let Some(bytes) = handoff.get(&name).await? else {
            continue;
        };
        let pages = parse_held_pages(&bytes).with_context(|| format!("held-pages list {name}"))?;
        let all = merged.get_or_insert_with(HeldPages::new);
        for (doc_id, digests) in pages {
            all.entry(doc_id).or_default().extend(digests);
        }
    }
    Ok(merged)
}

/// Read one held-pages list: `{"schema_version": 1, "pages": {"<doc id>": ["<sha256>", ...]}}`.
pub fn parse_held_pages(bytes: &[u8]) -> anyhow::Result<HeldPages> {
    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct File {
        schema_version: u32,
        pages: HashMap<String, BTreeSet<String>>,
    }
    ensure!(
        bytes.len() <= HELD_PAGES_MAX_BYTES,
        "a held-pages list is over {HELD_PAGES_MAX_BYTES} bytes"
    );
    let file: File = serde_json::from_slice(bytes).context("invalid held-pages list")?;
    ensure!(
        file.schema_version == 1,
        "unsupported held-pages list version {}",
        file.schema_version
    );
    for (doc_id, digests) in &file.pages {
        ensure!(
            usnm_store::is_safe_segment(doc_id)
                && !digests.is_empty()
                && digests.iter().all(|d| {
                    d.len() == 64
                        && d.bytes()
                            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
                }),
            "invalid held-pages entry for {doc_id}"
        );
    }
    Ok(file.pages)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    const A: &str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    const B: &str = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";

    fn parse(v: serde_json::Value) -> anyhow::Result<HeldPages> {
        parse_held_pages(v.to_string().as_bytes())
    }

    fn err(v: serde_json::Value) -> String {
        format!("{:#}", parse(v).unwrap_err())
    }

    #[test]
    fn a_list_reads_into_digest_sets_by_doc_id() {
        let pages = parse(json!({
            "schema_version": 1,
            "pages": {"sn1-1900-01-01-1_0001": [B, A, A], "sn2.p": [A]},
        }))
        .unwrap();
        assert_eq!(pages.len(), 2);
        // Digests are a set: sorted, and a repeat counts once.
        let digests: Vec<&str> = pages["sn1-1900-01-01-1_0001"]
            .iter()
            .map(String::as_str)
            .collect();
        assert_eq!(digests, [B, A]);
        assert_eq!(pages["sn2.p"].len(), 1);
    }

    #[test]
    fn a_list_with_no_pages_is_valid() {
        assert!(parse(json!({"schema_version": 1, "pages": {}}))
            .unwrap()
            .is_empty());
    }

    #[test]
    fn another_schema_version_is_refused() {
        for v in [0, 2] {
            let msg = err(json!({"schema_version": v, "pages": {}}));
            assert!(
                msg.contains(&format!("unsupported held-pages list version {v}")),
                "{msg}"
            );
        }
    }

    #[test]
    fn a_missing_or_unknown_field_is_refused() {
        assert!(err(json!({"pages": {}})).contains("invalid held-pages list"));
        assert!(err(json!({"schema_version": 1})).contains("invalid held-pages list"));
        assert!(err(json!({"schema_version": 1, "pages": {}, "extra": 1}))
            .contains("invalid held-pages list"));
    }

    #[test]
    fn bytes_that_are_not_json_are_refused() {
        assert!(parse_held_pages(b"").is_err());
        assert!(parse_held_pages(b"[1]").is_err());
        assert!(parse_held_pages(&[0xff, 0xfe]).is_err());
    }

    #[test]
    fn a_page_with_no_digests_is_refused() {
        let msg = err(json!({"schema_version": 1, "pages": {"doc1": []}}));
        assert!(msg.contains("invalid held-pages entry for doc1"), "{msg}");
    }

    #[test]
    fn a_digest_must_be_sixty_four_lowercase_hex_digits() {
        let bad = [
            &A[..63],
            &format!("{A}a"),
            &"A".repeat(64),
            &"g".repeat(64),
            &format!(" {}", &A[..63]),
            "",
        ];
        for d in bad {
            let msg = err(json!({"schema_version": 1, "pages": {"doc1": [A, d]}}));
            assert!(
                msg.contains("invalid held-pages entry for doc1"),
                "{d:?}: {msg}"
            );
        }
    }

    #[test]
    fn a_doc_id_must_be_a_safe_path_segment() {
        for id in ["", "../x", "a/b", ".hidden", "a b", &"a".repeat(129)] {
            let msg = err(json!({"schema_version": 1, "pages": {id: [A]}}));
            assert!(msg.contains("invalid held-pages entry"), "{id:?}: {msg}");
        }
    }

    #[test]
    fn one_bad_entry_refuses_the_whole_list() {
        let msg = err(json!({"schema_version": 1, "pages": {"good": [A], "bad": ["nope"]}}));
        assert!(msg.contains("entry for bad"), "{msg}");
    }

    #[test]
    fn a_list_over_the_size_cap_is_refused_before_it_is_read() {
        let big = vec![b' '; HELD_PAGES_MAX_BYTES + 1];
        let msg = format!("{:#}", parse_held_pages(&big).unwrap_err());
        assert!(msg.contains("is over"), "{msg}");
        // At the cap it is read (and fails as JSON, not as too large).
        let at_cap = vec![b' '; HELD_PAGES_MAX_BYTES];
        let msg = format!("{:#}", parse_held_pages(&at_cap).unwrap_err());
        assert!(msg.contains("invalid held-pages list"), "{msg}");
    }
}
