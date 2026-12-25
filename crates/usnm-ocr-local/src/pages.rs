//! The merged parts `ocr-sync` writes, one per title and import:
//! `ocr-local/pages/<lccn>/<run>.parquet` (12 §12.5 Step 8). The 16 overlay
//! columns come first, as `usnm_overlay::schema` has them, with `ocred_at`
//! set from the part blob's creation time on the server rather than the
//! node's clock; then where the row came from and both texts' scores.
//!
//! The release (Step 9) scores both texts again rather than trusting these
//! scores; they are for choosing a row per page, for `ocr-sync --report`
//! and for the operator's estimates.
//! Schema v2 adds `ocr_reason`; `loc_text` and `reason` are deprecated,
//! equal aliases retained for older readers, never reader text.
//! Schema v3 adds `column_cut_reread`: for a read the BOINC controller made
//! under a column-cut plan's pinned re-read list, the list's sha256, and
//! null for every other read (#2122). The release serves such a read of the
//! page over every read without it ([`crate::replace`]). Readers take v1, v2
//! and v3 parts. `encode` writes v2 unless a row is marked, and v3 only then,
//! so the parts of every other read stay readable by a reader that predates
//! v3: only a marked re-read's part needs one that knows it, and that reader
//! goes out before the first re-read is enqueued.

use std::sync::Arc;

use anyhow::{bail, Context};
use arrow_array::builder::{Float64Builder, Int16Builder, Int32Builder, StringBuilder};
use arrow_array::{Array, ArrayRef, Float64Array, Int32Array, RecordBatch, StringArray};
use arrow_schema::{DataType, Field, Schema, SchemaRef};
use bytes::Bytes;
use parquet::arrow::arrow_reader::ParquetRecordBatchReaderBuilder;
use parquet::arrow::{ArrowWriter, ProjectionMask};
use parquet::basic::{Compression, ZstdLevel};
use parquet::file::properties::WriterProperties;
use usnm_core::text::Hyphenation;
use usnm_overlay::OverlayRow;

const SCHEMA_VERSION_KEY: &str = "usnm.ocr_local.schema_version";

/// The `fileIdentifierLocation` of the note the BOINC controller puts in the
/// published ALTO of a read made under a column-cut plan's pinned re-read
/// list (#2122). Its value is the list's sha256 (64 lowercase hex digits).
pub const COLUMN_CUT_REREAD_NOTE: &str = "usnm_column_cut_reread";

/// The re-read list's sha256 from a published ALTO's
/// [`COLUMN_CUT_REREAD_NOTE`], or none. Only the exact form the controller
/// writes counts, once, with a value of 64 lowercase hex digits: an ALTO
/// with no note, two notes or another value is not a re-read.
pub fn column_cut_reread(alto: &[u8]) -> Option<String> {
    let open = format!("fileIdentifierLocation=\"{COLUMN_CUT_REREAD_NOTE}\">");
    let name = COLUMN_CUT_REREAD_NOTE.as_bytes();
    let count = alto.windows(name.len()).filter(|w| *w == name).count();
    if count != 1 {
        return None;
    }
    let at = alto
        .windows(open.len())
        .position(|w| w == open.as_bytes())?
        + open.len();
    let rest = alto.get(at..)?;
    let end = rest.iter().position(|b| *b == b'<')?;
    let value = std::str::from_utf8(&rest[..end]).ok()?;
    is_sha256(value).then(|| value.to_owned())
}

/// 64 lowercase hex digits.
pub fn is_sha256(s: &str) -> bool {
    s.len() == 64 && s.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

/// One text's scores (`usnm_core::damage::score` against the title's
/// catalog languages plus English).
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Scores {
    /// The detected language (a catalog code) or `und`; none when the text
    /// had no words or LoC's score is unknown.
    pub lang: Option<String>,
    pub decision: Option<String>,
    pub damage_rate: Option<f64>,
    pub function_share: Option<f64>,
    pub head: Option<u32>,
}

impl Scores {
    pub fn of(text: &str, languages: &[&str]) -> Self {
        if text.trim().is_empty() {
            return Self::default();
        }
        let s = usnm_core::damage::score(text, languages);
        Self {
            lang: Some(s.lang),
            decision: Some(s.decision.as_str().to_owned()),
            damage_rate: s.damage_rate,
            function_share: s.function_share,
            head: Some(u32::try_from(s.damage.map_or(0, |d| d.head)).unwrap_or(u32::MAX)),
        }
    }
}

/// One imported page.
#[derive(Debug, Clone, PartialEq)]
pub struct Imported {
    /// `ocred_at` is the part blob's creation time on the server.
    pub row: OverlayRow,
    pub batch_version: u16,
    /// The part's path in `ocr-out`.
    pub source_part: String,
    pub node: String,
    /// `bulk` or `user`.
    pub reason: String,
    pub ours: Scores,
    pub loc: Scores,
    /// For a column-cut re-read (#2122): the pinned re-read list's sha256,
    /// from the ALTO's [`COLUMN_CUT_REREAD_NOTE`]. None for every other read.
    pub column_cut_reread: Option<String>,
}

/// The columns after the overlay's.
pub fn extra_fields() -> Vec<Field> {
    extra_fields_v(3)
}

/// The columns after the overlay's, as schema `version` (2 or 3) has them.
fn extra_fields_v(version: u8) -> Vec<Field> {
    let s = |n: &str, null: bool| Field::new(n, DataType::Utf8, null);
    let f = |n: &str| Field::new(n, DataType::Float64, true);
    let i = |n: &str| Field::new(n, DataType::Int32, true);
    vec![
        Field::new("batch_version", DataType::Int16, false),
        s("source_part", false),
        s("node", false),
        s("reason", false),
        Field::new("metric_version", DataType::Int32, false),
        s("ours_lang", true),
        s("ours_decision", true),
        f("ours_damage_rate"),
        f("ours_function_share"),
        i("ours_head"),
        s("loc_lang", true),
        s("loc_decision", true),
        f("loc_damage_rate"),
        f("loc_function_share"),
        i("loc_head"),
        s("ocr_reason", false),
    ]
    .into_iter()
    .chain((version >= 3).then(|| s("column_cut_reread", true)))
    .collect()
}

pub fn schema() -> SchemaRef {
    schema_v(3)
}

/// Schema `version` (2 or 3): what `encode` writes.
fn schema_v(version: u8) -> SchemaRef {
    let mut fields: Vec<Field> = usnm_overlay::schema()
        .fields()
        .iter()
        .map(|f| f.as_ref().clone())
        .collect();
    fields.extend(extra_fields_v(version));
    Arc::new(Schema::new_with_metadata(
        fields,
        [(SCHEMA_VERSION_KEY.to_owned(), version.to_string())]
            .into_iter()
            .collect::<std::collections::HashMap<_, _>>(),
    ))
}

/// A part's schema version: 1 (no `ocr_reason`), 2 (`ocr_reason`) or 3
/// (`ocr_reason` and `column_cut_reread`).
fn version(schema: &Schema) -> anyhow::Result<u8> {
    let has_reason = schema.index_of("ocr_reason").is_ok();
    let has_reread = schema.index_of("column_cut_reread").is_ok();
    match schema
        .metadata()
        .get(SCHEMA_VERSION_KEY)
        .map(String::as_str)
    {
        None | Some("1") if !has_reason && !has_reread => Ok(1),
        Some("2") if has_reason && !has_reread => Ok(2),
        Some("3") if has_reason && has_reread => Ok(3),
        version => {
            bail!(
                "unsupported local OCR schema {version:?} with ocr_reason column={has_reason}, \
                 column_cut_reread column={has_reread}"
            )
        }
    }
}

fn reasons(batch: &RecordBatch, version_two: bool) -> anyhow::Result<&StringArray> {
    let column = |name| {
        batch
            .column_by_name(name)
            .and_then(|c| c.as_any().downcast_ref::<StringArray>())
            .with_context(|| format!("local OCR `{name}` must be a string column"))
    };
    let legacy = column("loc_text")?;
    let alias = column("reason")?;
    let reason = if version_two {
        column("ocr_reason")?
    } else {
        legacy
    };
    for i in 0..batch.num_rows() {
        if reason.is_null(i)
            || legacy.is_null(i)
            || alias.is_null(i)
            || !matches!(reason.value(i), "bulk" | "user")
            || reason.value(i) != legacy.value(i)
            || reason.value(i) != alias.value(i)
        {
            bail!("local OCR row {i}: invalid or conflicting OCR reasons");
        }
    }
    Ok(reason)
}

/// A merged part holding `rows`.
pub fn encode(rows: &[Imported]) -> anyhow::Result<Vec<u8>> {
    let overlay: Vec<OverlayRow> = rows.iter().map(|r| r.row.clone()).collect();
    let mut cols = usnm_overlay::columns(&overlay)?;
    let mut version = Int16Builder::new();
    let mut source = StringBuilder::new();
    let mut node = StringBuilder::new();
    let mut reason = StringBuilder::new();
    let mut metric = Int32Builder::new();
    let mut reread = StringBuilder::new();
    let mut scores: Vec<(
        StringBuilder,
        StringBuilder,
        Float64Builder,
        Float64Builder,
        Int32Builder,
    )> = (0..2)
        .map(|_| {
            (
                StringBuilder::new(),
                StringBuilder::new(),
                Float64Builder::new(),
                Float64Builder::new(),
                Int32Builder::new(),
            )
        })
        .collect();
    for r in rows {
        if !matches!(r.reason.as_str(), "bulk" | "user") || r.reason != r.row.loc_text {
            bail!("invalid or conflicting local OCR reasons for {}", r.row.key);
        }
        if r.column_cut_reread
            .as_deref()
            .is_some_and(|v| !is_sha256(v))
        {
            bail!("invalid column-cut re-read list sha256 for {}", r.row.key);
        }
        reread.append_option(r.column_cut_reread.as_deref());
        version.append_value(i16::try_from(r.batch_version).context("batch version")?);
        source.append_value(&r.source_part);
        node.append_value(&r.node);
        reason.append_value(&r.reason);
        metric.append_value(i32::try_from(usnm_core::damage::VERSION).unwrap_or(i32::MAX));
        for (b, s) in scores.iter_mut().zip([&r.ours, &r.loc]) {
            b.0.append_option(s.lang.as_deref());
            b.1.append_option(s.decision.as_deref());
            b.2.append_option(s.damage_rate);
            b.3.append_option(s.function_share);
            b.4.append_option(s.head.map(|h| i32::try_from(h).unwrap_or(i32::MAX)));
        }
    }
    cols.push(Arc::new(version.finish()));
    cols.push(Arc::new(source.finish()));
    cols.push(Arc::new(node.finish()));
    cols.push(Arc::new(reason.finish()));
    cols.push(Arc::new(metric.finish()));
    for mut b in scores {
        cols.push(Arc::new(b.0.finish()) as ArrayRef);
        cols.push(Arc::new(b.1.finish()));
        cols.push(Arc::new(b.2.finish()));
        cols.push(Arc::new(b.3.finish()));
        cols.push(Arc::new(b.4.finish()));
    }
    cols.push(Arc::new(StringArray::from_iter_values(
        rows.iter().map(|r| r.reason.as_str()),
    )));
    // v3 only for a part with a marked re-read (#2122): every other part is
    // written as before, for readers that predate the column.
    let marked = rows.iter().any(|r| r.column_cut_reread.is_some());
    let version = if marked { 3 } else { 2 };
    if marked {
        cols.push(Arc::new(reread.finish()));
    }
    let props = WriterProperties::builder()
        .set_compression(Compression::ZSTD(
            ZstdLevel::try_new(6).expect("valid level"),
        ))
        .build();
    let schema = schema_v(version);
    let mut w = ArrowWriter::try_new(Vec::new(), schema.clone(), Some(props))?;
    w.write(&RecordBatch::try_new(schema, cols)?)?;
    Ok(w.into_inner()?)
}

/// A merged part's row without its text, for `--report`.
#[derive(Debug, Clone, PartialEq)]
pub struct StoredRow {
    pub doc_id: String,
    pub lccn: String,
    /// The base batch the page was queued from.
    pub batch: String,
    pub ocr_source: String,
    pub ocr_engine: String,
    /// The queue reason, never LoC's reader text.
    pub ocr_reason: String,
    /// The node that read it.
    pub node: String,
    /// The stored ALTO the row was imported with
    /// (`usnm_state::ocr_local::read_hash`), from its `source_part`, which
    /// names the node and the stamp the ALTO is stored under. None when that
    /// isn't a part's name.
    pub read: Option<std::num::NonZeroU64>,
    /// The damage metric version `ocr-sync` scored the row with. Rows of
    /// another version than `usnm_core::damage::VERSION` are read with no
    /// scores (`ours` and `loc` empty): their rates don't compare with
    /// this version's, so they rank last and count in no estimate. The
    /// release scores the chosen row again either way.
    pub metric_version: u32,
    pub ocred_at: i64,
    pub ours: Scores,
    pub loc: Scores,
    /// The pinned re-read list's sha256 for a column-cut re-read (#2122),
    /// none for every other read and for every row of a v1 or v2 part.
    pub column_cut_reread: Option<String>,
}

impl StoredRow {
    /// The page's language in ISO 639-3 (`deu`): the one `ocr-sync` detected
    /// in our text, which `ours.lang` holds as a catalog code (`ger`). None
    /// when no language was detected (`und`, or too few words) or the row's
    /// scores are another metric version's and were read as none.
    pub fn language(&self) -> Option<&'static str> {
        self.ours
            .lang
            .as_deref()
            .and_then(usnm_core::lang::marc_to_iso3)
    }

    /// The line-end rule for this row's text, as a worker would pick it now
    /// (`Hyphenation::for_page`): [`Hyphenation::Fraktur`] for a Fraktur
    /// model or a German page. A page with no [`language`](Self::language)
    /// has the engine alone decide.
    pub fn hyphenation(&self) -> Hyphenation {
        Hyphenation::for_page(&self.ocr_engine, self.language().unwrap_or_default())
    }
}

/// Read a merged part's rows, without the text column.
pub fn read_scores(bytes: Bytes) -> anyhow::Result<Vec<StoredRow>> {
    let builder = ParquetRecordBatchReaderBuilder::try_new(bytes)?;
    let schema = builder.schema().clone();
    let version = version(&schema)?;
    let wanted: Vec<usize> = (0..schema.fields().len())
        .filter(|&i| schema.field(i).name() != "text")
        .collect();
    let mask = ProjectionMask::roots(builder.parquet_schema(), wanted);
    let mut out = Vec::new();
    for batch in builder.with_projection(mask).build()? {
        let b = batch?;
        let reason = reasons(&b, version >= 2)?;
        macro_rules! col {
            ($name:expr, $t:ty) => {
                b.column_by_name($name)
                    .with_context(|| format!("merged part has no `{}` column", $name))?
                    .as_any()
                    .downcast_ref::<$t>()
                    .with_context(|| format!("column `{}` has an unexpected type", $name))?
            };
        }
        let doc_id = col!("doc_id", StringArray);
        let lccn = col!("lccn", StringArray);
        let batch_name = col!("batch", StringArray);
        let source = col!("ocr_source", StringArray);
        let engine = col!("ocr_engine", StringArray);
        let node = col!("node", StringArray);
        let part = col!("source_part", StringArray);
        let metric = col!("metric_version", Int32Array);
        let at = col!("ocred_at", arrow_array::TimestampMicrosecondArray);
        let reread = if version >= 3 {
            Some(col!("column_cut_reread", StringArray))
        } else {
            None
        };
        let s = |a: &StringArray, i: usize| (!a.is_null(i)).then(|| a.value(i).to_owned());
        let f = |a: &Float64Array, i: usize| (!a.is_null(i)).then(|| a.value(i));
        let h = |a: &Int32Array, i: usize| {
            (!a.is_null(i)).then(|| u32::try_from(a.value(i)).unwrap_or(0))
        };
        let mut sides = Vec::new();
        for side in ["ours", "loc"] {
            sides.push((
                col!(&format!("{side}_lang"), StringArray),
                col!(&format!("{side}_decision"), StringArray),
                col!(&format!("{side}_damage_rate"), Float64Array),
                col!(&format!("{side}_function_share"), Float64Array),
                col!(&format!("{side}_head"), Int32Array),
            ));
        }
        for i in 0..b.num_rows() {
            let score = |c: &(
                &StringArray,
                &StringArray,
                &Float64Array,
                &Float64Array,
                &Int32Array,
            )| Scores {
                lang: s(c.0, i),
                decision: s(c.1, i),
                damage_rate: f(c.2, i),
                function_share: f(c.3, i),
                head: h(c.4, i),
            };
            let current = u32::try_from(metric.value(i)).ok() == Some(usnm_core::damage::VERSION);
            out.push(StoredRow {
                doc_id: doc_id.value(i).to_owned(),
                lccn: lccn.value(i).to_owned(),
                batch: batch_name.value(i).to_owned(),
                ocr_source: source.value(i).to_owned(),
                ocr_engine: engine.value(i).to_owned(),
                ocr_reason: reason.value(i).to_owned(),
                node: node.value(i).to_owned(),
                read: crate::checks::parse_part_name(part.value(i))
                    .map(|n| usnm_state::ocr_local::read_hash(&n.node, &n.stamp)),
                metric_version: u32::try_from(metric.value(i)).unwrap_or(0),
                ocred_at: at.value(i),
                ours: if current {
                    score(&sides[0])
                } else {
                    Scores::default()
                },
                loc: if current {
                    score(&sides[1])
                } else {
                    Scores::default()
                },
                column_cut_reread: match reread.and_then(|c| s(c, i)) {
                    Some(v) if !is_sha256(&v) => {
                        bail!("local OCR row {i}: invalid column-cut re-read list sha256")
                    }
                    v => v,
                },
            });
        }
    }
    Ok(out)
}

/// The `doc_id` and text of the rows of a merged part at the places in
/// `rows` (0-based, in file order), reading only those two columns and
/// keeping only those rows' text.
pub fn read_texts(
    bytes: Bytes,
    rows: &std::collections::HashSet<usize>,
) -> anyhow::Result<Vec<(usize, (String, String))>> {
    use arrow_array::LargeStringArray;
    let builder = ParquetRecordBatchReaderBuilder::try_new(bytes)?;
    let schema = builder.schema().clone();
    let version = version(&schema)?;
    let mut names = vec!["doc_id", "text", "loc_text", "reason"];
    if version >= 2 {
        names.push("ocr_reason");
    }
    let wanted: Vec<usize> = names
        .iter()
        .map(|n| {
            schema
                .index_of(n)
                .with_context(|| format!("no `{n}` column"))
        })
        .collect::<anyhow::Result<_>>()?;
    let mask = ProjectionMask::roots(builder.parquet_schema(), wanted);
    let mut out = Vec::with_capacity(rows.len());
    let mut at = 0usize;
    for batch in builder.with_projection(mask).build()? {
        let b = batch?;
        reasons(&b, version >= 2)?;
        let doc_id = b
            .column_by_name("doc_id")
            .and_then(|c| c.as_any().downcast_ref::<StringArray>())
            .context("column `doc_id` has an unexpected type")?;
        let text = b
            .column_by_name("text")
            .and_then(|c| c.as_any().downcast_ref::<LargeStringArray>())
            .context("column `text` has an unexpected type")?;
        for i in 0..b.num_rows() {
            if rows.contains(&(at + i)) {
                let t = if text.is_null(i) { "" } else { text.value(i) };
                out.push((at + i, (doc_id.value(i).to_owned(), t.to_owned())));
            }
        }
        at += b.num_rows();
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::{HashMap, HashSet};

    fn imported() -> Imported {
        Imported {
            row: OverlayRow {
                key: "sn83045462/1890-05-03/ed-2/seq-7".parse().unwrap(),
                batch: "batch_dlc_test_ver01".into(),
                ocr_source: "usnm-tesseract".into(),
                ocr_engine: "tesseract/5.5.1 profile=eng".into(),
                loc_text: "bulk".into(),
                text: "The newspaper printed the actual page text.".into(),
                image_url: "https://tile.loc.gov/x".into(),
                ocred_at: chrono::DateTime::from_timestamp(1, 0).unwrap(),
            },
            batch_version: 1,
            source_part: "pages/source.parquet".into(),
            node: "node1".into(),
            reason: "bulk".into(),
            ours: Scores::default(),
            loc: Scores::default(),
            column_cut_reread: None,
        }
    }

    /// A part as an older writer made it: `encode`'s v2 columns, then the
    /// reasons given.
    fn part(version: Option<&str>, reason: Option<&str>, legacy: &str, alias: &str) -> Bytes {
        let reader =
            ParquetRecordBatchReaderBuilder::try_new(Bytes::from(encode(&[imported()]).unwrap()))
                .unwrap()
                .build()
                .unwrap();
        let batch = reader.into_iter().next().unwrap().unwrap();
        let mut fields: Vec<Field> = batch
            .schema()
            .fields()
            .iter()
            .map(|field| field.as_ref().clone())
            .collect();
        let mut cols = batch.columns().to_vec();
        cols[batch.schema().index_of("loc_text").unwrap()] =
            Arc::new(StringArray::from(vec![legacy]));
        cols[batch.schema().index_of("reason").unwrap()] = Arc::new(StringArray::from(vec![alias]));
        assert_eq!(fields.last().unwrap().name(), "ocr_reason");
        if let Some(reason) = reason {
            *cols.last_mut().unwrap() = Arc::new(StringArray::from(vec![reason]));
        } else {
            fields.pop();
            cols.pop();
        }
        let metadata: HashMap<String, String> = version
            .map(|v| (SCHEMA_VERSION_KEY.to_owned(), v.to_owned()))
            .into_iter()
            .collect();
        let schema = Arc::new(Schema::new_with_metadata(fields, metadata));
        let mut writer = ArrowWriter::try_new(Vec::new(), schema.clone(), None).unwrap();
        writer
            .write(&RecordBatch::try_new(schema, cols).unwrap())
            .unwrap();
        Bytes::from(writer.into_inner().unwrap())
    }

    #[test]
    fn legacy_and_version_two_parts_keep_reasons_separate_from_text() {
        for bytes in [
            part(None, None, "bulk", "bulk"),
            part(Some("1"), None, "user", "user"),
            part(Some("2"), Some("user"), "user", "user"),
            Bytes::from(encode(&[imported()]).unwrap()),
        ] {
            let scores = read_scores(bytes.clone()).unwrap();
            assert!(matches!(scores[0].ocr_reason.as_str(), "bulk" | "user"));
            let old_reader = usnm_overlay::read_part(bytes.clone()).unwrap();
            assert_eq!(old_reader[0].loc_text, scores[0].ocr_reason);
            let text = read_texts(bytes, &HashSet::from([0])).unwrap();
            assert_eq!(text[0].1 .1, imported().row.text);
        }
    }

    #[test]
    fn readers_reject_unknown_schemas_and_conflicting_or_invalid_reasons() {
        for bytes in [
            part(Some("3"), Some("bulk"), "bulk", "bulk"),
            part(None, Some("bulk"), "bulk", "bulk"),
            part(Some("1"), Some("bulk"), "bulk", "bulk"),
            part(Some("2"), None, "bulk", "bulk"),
            part(Some("2"), Some("user"), "bulk", "bulk"),
            part(None, None, "bulk", "user"),
            part(Some("2"), Some("missing"), "missing", "missing"),
            part(None, None, "search", "search"),
        ] {
            assert!(read_scores(bytes.clone()).is_err());
            assert!(read_texts(bytes, &HashSet::from([0])).is_err());
        }
        let mut row = imported();
        row.reason = "user".into();
        assert!(encode(&[row]).is_err());
    }

    const SHA: &str = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";

    #[test]
    fn a_version_three_part_keeps_the_re_read_marker_and_older_parts_read_as_unmarked() {
        let mut cut = imported();
        cut.column_cut_reread = Some(SHA.into());
        let bytes = Bytes::from(encode(&[imported(), cut]).unwrap());
        let rows = read_scores(bytes.clone()).unwrap();
        assert_eq!(rows[0].column_cut_reread, None);
        assert_eq!(rows[1].column_cut_reread.as_deref(), Some(SHA));
        // The overlay's own reader and the text reader take the new part.
        assert_eq!(usnm_overlay::read_part(bytes.clone()).unwrap().len(), 2);
        assert_eq!(read_texts(bytes, &HashSet::from([1])).unwrap().len(), 1);
        for older in [
            part(None, None, "bulk", "bulk"),
            part(Some("2"), Some("bulk"), "bulk", "bulk"),
        ] {
            assert_eq!(read_scores(older).unwrap()[0].column_cut_reread, None);
        }
    }

    /// The schema version of an encoded part.
    fn written_version(bytes: Bytes) -> String {
        let builder = ParquetRecordBatchReaderBuilder::try_new(bytes).unwrap();
        builder.schema().metadata()[SCHEMA_VERSION_KEY].clone()
    }

    #[test]
    fn only_a_part_with_a_marked_re_read_is_written_as_version_three() {
        // Unmarked rows: v2, without the column, as before #2122.
        let plain = Bytes::from(encode(&[imported(), imported()]).unwrap());
        assert_eq!(written_version(plain.clone()), "2");
        let builder = ParquetRecordBatchReaderBuilder::try_new(plain.clone()).unwrap();
        assert!(builder.schema().index_of("column_cut_reread").is_err());
        assert!(read_scores(plain)
            .unwrap()
            .iter()
            .all(|r| r.column_cut_reread.is_none()));
        // One marked row makes the part v3.
        let mut cut = imported();
        cut.column_cut_reread = Some(SHA.into());
        let marked = Bytes::from(encode(&[imported(), cut]).unwrap());
        assert_eq!(written_version(marked), "3");
    }

    #[test]
    fn a_marker_that_is_not_a_sha256_is_neither_written_nor_read() {
        let mut cut = imported();
        cut.column_cut_reread = Some("ABC".into());
        assert!(encode(&[cut]).is_err());
        // A v2 label on a part with the v3 column is refused too.
        let mut marked = imported();
        marked.column_cut_reread = Some(SHA.into());
        let bytes = Bytes::from(encode(&[marked]).unwrap());
        let reader = ParquetRecordBatchReaderBuilder::try_new(bytes)
            .unwrap()
            .build()
            .unwrap();
        let batch = reader.into_iter().next().unwrap().unwrap();
        let fields: Vec<Field> = batch
            .schema()
            .fields()
            .iter()
            .map(|f| f.as_ref().clone())
            .collect();
        let write = |version: &str, value: &str| {
            let mut cols = batch.columns().to_vec();
            *cols.last_mut().unwrap() = Arc::new(StringArray::from(vec![value]));
            let metadata: HashMap<String, String> =
                [(SCHEMA_VERSION_KEY.to_owned(), version.to_owned())].into();
            let schema = Arc::new(Schema::new_with_metadata(fields.clone(), metadata));
            let mut writer = ArrowWriter::try_new(Vec::new(), schema.clone(), None).unwrap();
            writer
                .write(&RecordBatch::try_new(schema, cols).unwrap())
                .unwrap();
            Bytes::from(writer.into_inner().unwrap())
        };
        assert!(read_scores(write("2", SHA)).is_err());
        assert!(read_scores(write("3", "not-a-sha")).is_err());
        assert_eq!(
            read_scores(write("3", SHA)).unwrap()[0]
                .column_cut_reread
                .as_deref(),
            Some(SHA)
        );
    }

    #[test]
    fn the_re_read_note_counts_only_in_the_controllers_exact_form_and_once() {
        let note = |v: &str| {
            format!(
                "<fileIdentifier fileIdentifierLocation=\"{COLUMN_CUT_REREAD_NOTE}\">{v}</fileIdentifier>"
            )
        };
        let alto = |notes: &str| {
            format!("<alto><Description><sourceImageInformation>{notes}</sourceImageInformation></Description></alto>")
        };
        assert_eq!(
            column_cut_reread(alto(&note(SHA)).as_bytes()).as_deref(),
            Some(SHA)
        );
        assert_eq!(
            column_cut_reread(
                alto(&format!(
                    "<alto:fileIdentifier fileIdentifierLocation=\"{COLUMN_CUT_REREAD_NOTE}\">{SHA}</alto:fileIdentifier>"
                ))
                .as_bytes()
            )
            .as_deref(),
            Some(SHA)
        );
        for bad in [
            alto(""),
            alto(&format!("{}{}", note(SHA), note(SHA))),
            alto(&note(&SHA.to_uppercase())),
            alto(&note(&SHA[1..])),
            alto(&note(&format!(" {SHA}"))),
            alto(&format!(
                "<fileIdentifier fileIdentifierLocation='{COLUMN_CUT_REREAD_NOTE}'>{SHA}</fileIdentifier>"
            )),
            alto(&format!("<!-- {COLUMN_CUT_REREAD_NOTE} -->{}", note(SHA))),
        ] {
            assert_eq!(column_cut_reread(bad.as_bytes()), None, "{bad}");
        }
    }
}
