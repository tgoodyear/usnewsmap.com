//! Pinned frozen pages: held-out evaluation pages the seeder never queues.
//!
//! A study freezes some pages as its test set; bulk recognition of them
//! would contaminate the comparison. The list is a TSV stored in the
//! curated store under [`path`], named by its SHA-256. The seeder reads one
//! only when `USNM_OCR_SEED_FROZEN` pins that SHA-256. A missing list, bytes
//! that don't hash to the pin, or a malformed row fail the run, so a bad pin
//! never queues a frozen page.
//!
//! Layout: a header row `page<TAB>...`, then one page per row. Column 1 is the
//! LoC page key `lccn/date/ed-N/seq-N` (a leading `/` is allowed); the other
//! columns are informational. An all-digit LCCN is still a string.

use std::collections::HashSet;

use anyhow::{bail, ensure, Context};
use futures::StreamExt;
use usnm_core::ids::PageKey;
use usnm_store::ObjectStore;

use crate::alternate::digest;
use crate::alternate_decisions::hash_ok;
use crate::ROOT;

/// The largest list read.
pub const MAX_BYTES: usize = 8 << 20;

/// Where the list pinned by `sha256` lives in the curated store.
pub fn path(sha256: &str) -> String {
    format!("{ROOT}/frozen-pages/{sha256}.tsv")
}

/// A verified frozen list: canonical page keys ([`PageKey`]'s display form).
#[derive(Debug, Clone, Default)]
pub struct Frozen {
    pub sha256: String,
    pages: HashSet<String>,
}

impl Frozen {
    pub fn len(&self) -> usize {
        self.pages.len()
    }

    pub fn is_empty(&self) -> bool {
        self.pages.is_empty()
    }

    /// Whether the page with `doc_id` (the ledger's and manifest's form) is
    /// frozen. A doc id that doesn't parse can't be matched, so it counts as
    /// frozen: the seeder would skip it as `bad_doc_id` anyway.
    pub fn has_doc_id(&self, doc_id: &str) -> bool {
        match PageKey::from_doc_id(doc_id) {
            Ok(k) => self.pages.contains(&k.to_string()),
            Err(_) => true,
        }
    }

    /// Parse list bytes, checking them against `sha256`.
    pub fn parse(sha256: &str, bytes: &[u8]) -> anyhow::Result<Self> {
        ensure!(hash_ok(sha256), "frozen page list: invalid SHA-256");
        ensure!(
            digest(bytes) == sha256,
            "frozen page list: bytes don't hash to the pinned {sha256}"
        );
        let text = std::str::from_utf8(bytes).context("frozen page list: not UTF-8")?;
        let mut lines = text.lines();
        let header = lines.next().unwrap_or_default();
        if header.split('\t').next().map(str::trim) != Some("page") {
            bail!("frozen page list: the header's first column must be `page`");
        }
        let mut pages = HashSet::new();
        for (i, line) in lines.enumerate() {
            if line.trim().is_empty() {
                continue;
            }
            let raw = line.split('\t').next().unwrap_or_default().trim();
            let key: PageKey = raw
                .trim_start_matches('/')
                .parse()
                .map_err(|e| anyhow::anyhow!("{e:?}"))
                .with_context(|| format!("frozen page list row {}: page {raw:?}", i + 2))?;
            pages.insert(key.to_string());
        }
        ensure!(!pages.is_empty(), "frozen page list: no pages");
        Ok(Self {
            sha256: sha256.to_owned(),
            pages,
        })
    }

    /// Read and verify the list pinned by `sha256` from the curated store.
    pub async fn load(curated: &dyn ObjectStore, sha256: &str) -> anyhow::Result<Self> {
        ensure!(hash_ok(sha256), "frozen page list: invalid SHA-256");
        let path = path(sha256);
        let mut chunks = curated
            .get_stream(&path)
            .await?
            .with_context(|| format!("no frozen page list at {path}"))?;
        let mut bytes = Vec::new();
        while let Some(chunk) = chunks.next().await {
            bytes.extend_from_slice(&chunk?);
            ensure!(
                bytes.len() <= MAX_BYTES,
                "frozen page list {path}: over {MAX_BYTES} bytes"
            );
        }
        Self::parse(sha256, &bytes).with_context(|| format!("reading {path}"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sha(b: &[u8]) -> String {
        digest(b)
    }

    #[test]
    fn parses_keys_with_all_digit_lccns_and_matches_doc_ids() {
        let b = b"page\tsets\n2012271201/1904-01-23/ed-1/seq-4\teng:keep\n/sn83030272/1890-05-01/ed-2/seq-10\tdeu:keep,deu:buffer\n";
        let f = Frozen::parse(&sha(b), b).unwrap();
        assert_eq!(f.len(), 2);
        let k: PageKey = "2012271201/1904-01-23/ed-1/seq-4".parse().unwrap();
        assert!(f.has_doc_id(&k.doc_id()));
        let k: PageKey = "sn83030272/1890-05-01/ed-2/seq-10".parse().unwrap();
        assert!(f.has_doc_id(&k.doc_id()));
        let k: PageKey = "sn83030272/1890-05-01/ed-2/seq-11".parse().unwrap();
        assert!(!f.has_doc_id(&k.doc_id()));
    }

    #[test]
    fn refuses_a_wrong_pin_header_or_row() {
        let b = b"page\tsets\n2012271201/1904-01-23/ed-1/seq-4\tx\n";
        assert!(Frozen::parse(&"0".repeat(64), b).is_err());
        let b = b"doc\tsets\n2012271201/1904-01-23/ed-1/seq-4\tx\n";
        assert!(Frozen::parse(&sha(b), b).is_err());
        let b = b"page\tsets\nnot-a-page\tx\n";
        assert!(Frozen::parse(&sha(b), b).is_err());
        let b = b"page\tsets\n";
        assert!(Frozen::parse(&sha(b), b).is_err());
    }
}
