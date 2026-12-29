//! The table's columns, and writing and reading it as Parquet.
use super::{lists::Page, purged::Attempt};
use anyhow::{ensure, Context};
use arrow_array::{
    builder::{FixedSizeListBuilder, Int32Builder, ListBuilder},
    Array, ArrayRef, BooleanArray, Float64Array, Int64Array, RecordBatch, StringArray,
    TimestampMillisecondArray,
};
use arrow_schema::SchemaRef;
use parquet::{
    arrow::{arrow_reader::ParquetRecordBatchReaderBuilder, ArrowWriter, ProjectionMask},
    basic::{Compression, ZstdLevel},
    file::properties::WriterProperties,
};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::File,
    path::Path,
    sync::Arc,
};

/// One page of one attempt.
#[derive(Debug, Clone)]
pub struct Row {
    /// The export the attempt came from.
    pub export: i64,
    pub workunit: String,
    /// BOINC accepted this attempt as the job's result.
    pub accepted: bool,
    /// None when the page list is gone or can't be read.
    pub pages_in_job: Option<i64>,
    pub attempt: Attempt,
    pub page: Option<Page>,
}

fn batch(rows: &[Row]) -> anyhow::Result<RecordBatch> {
    let ints = |f: &dyn Fn(&Row) -> Option<i64>| -> ArrayRef {
        Arc::new(rows.iter().map(f).collect::<Int64Array>())
    };
    let times = |f: &dyn Fn(&Row) -> Option<i64>| -> ArrayRef {
        Arc::new(
            rows.iter()
                .map(|r| f(r).map(|t| t * 1_000))
                .collect::<TimestampMillisecondArray>()
                .with_timezone("UTC"),
        )
    };
    let texts = |f: &dyn Fn(&Row) -> Option<String>| -> ArrayRef {
        Arc::new(rows.iter().map(f).collect::<StringArray>())
    };
    let page = |f: fn(&Page) -> Option<String>| texts(&|r: &Row| r.page.as_ref().and_then(f));

    let mut boxes = ListBuilder::new(FixedSizeListBuilder::new(Int32Builder::new(), 4));
    for r in rows {
        let regions = r.page.as_ref().and_then(|p| p.regions.as_ref());
        for sides in regions.into_iter().flatten() {
            boxes.values().values().append_slice(sides);
            boxes.values().append(true);
        }
        boxes.append(regions.is_some());
    }

    // All columns may be null, so the schema doesn't depend on the rows of one batch.
    let columns: Vec<(&str, ArrayRef)> = vec![
        ("result_id", ints(&|r| Some(r.attempt.id))),
        ("workunit_id", ints(&|r| Some(r.attempt.workunit))),
        ("workunit", texts(&|r| Some(r.workunit.clone()))),
        ("app_id", ints(&|r| r.attempt.app)),
        ("app_version", ints(&|r| r.attempt.app_version)),
        ("host_id", ints(&|r| r.attempt.host)),
        (
            "job_outcome",
            texts(&|r| Some(r.attempt.outcome.to_owned())),
        ),
        (
            "job_reason",
            texts(&|r| r.attempt.reason.map(str::to_owned)),
        ),
        ("exit_status", ints(&|r| r.attempt.exit_status)),
        ("validate_state", ints(&|r| r.attempt.validate_state)),
        (
            "accepted",
            Arc::new(
                rows.iter()
                    .map(|r| Some(r.accepted))
                    .collect::<BooleanArray>(),
            ),
        ),
        ("sent", times(&|r| r.attempt.sent)),
        ("received", times(&|r| r.attempt.received)),
        (
            "cpu_seconds_job",
            Arc::new(
                rows.iter()
                    .map(|r| r.attempt.cpu_seconds)
                    .collect::<Float64Array>(),
            ),
        ),
        ("pages_in_job", ints(&|r| r.pages_in_job)),
        ("kind", page(|p| Some(p.kind.to_owned()))),
        ("doc_id", page(|p| Some(p.doc_id.clone()))),
        ("batch", page(|p| p.batch.clone())),
        ("language", page(|p| p.language.clone())),
        ("group", page(|p| p.group.clone())),
        ("queued_for", page(|p| p.queued_for.clone())),
        ("scan_sha256", page(|p| p.scan_sha256.clone())),
        ("reader", page(|p| Some(p.reader.to_owned()))),
        ("reader_version", page(|p| p.reader_version.clone())),
        ("model", page(|p| p.model.clone())),
        ("settings", page(|p| Some(p.settings.clone()))),
        ("image_digest", page(|p| p.image_digest.clone())),
        ("weights_digest", page(|p| p.weights_digest.clone())),
        (
            "prompt_version",
            ints(&|r| r.page.as_ref().and_then(|p| p.prompt_version)),
        ),
        (
            "regions",
            ints(&|r| r.page.as_ref()?.regions.as_ref().map(|b| b.len() as i64)),
        ),
        ("region_boxes", Arc::new(boxes.finish())),
        ("export", ints(&|r| Some(r.export))),
    ];
    Ok(RecordBatch::try_from_iter_with_nullable(
        columns
            .into_iter()
            .map(|(name, column)| (name, column, true)),
    )?)
}

/// The table's schema.
pub fn schema() -> anyhow::Result<SchemaRef> {
    Ok(batch(&[])?.schema())
}

pub struct Writer {
    schema: SchemaRef,
    inner: ArrowWriter<File>,
}

impl Writer {
    pub fn new(to: File) -> anyhow::Result<Self> {
        let schema = schema()?;
        let props = WriterProperties::builder()
            .set_compression(Compression::ZSTD(ZstdLevel::try_new(6)?))
            .build();
        Ok(Self {
            inner: ArrowWriter::try_new(to, schema.clone(), Some(props))?,
            schema,
        })
    }

    pub fn write(&mut self, rows: &[Row]) -> anyhow::Result<()> {
        if !rows.is_empty() {
            self.inner.write(&batch(rows)?)?;
        }
        Ok(())
    }

    /// Copies an earlier table's rows; returns the attempts in them.
    pub fn copy(&mut self, from: &Path) -> anyhow::Result<BTreeSet<i64>> {
        let mut seen = BTreeSet::new();
        let reader = ParquetRecordBatchReaderBuilder::try_new(File::open(from)?)?.build()?;
        for rows in reader {
            let rows = rows?;
            ensure!(
                rows.schema().fields() == self.schema.fields(),
                "the table has other columns than this version writes: run with --from-scratch"
            );
            seen.extend(ids(&rows)?.values().iter().copied());
            self.inner.write(&RecordBatch::try_new(
                self.schema.clone(),
                rows.columns().to_vec(),
            )?)?;
        }
        Ok(seen)
    }

    pub fn close(self) -> anyhow::Result<()> {
        self.inner.close()?;
        Ok(())
    }
}

fn ids(rows: &RecordBatch) -> anyhow::Result<&Int64Array> {
    rows.column_by_name("result_id")
        .and_then(|c| c.as_any().downcast_ref())
        .context("no result_id column")
}

/// What a written table holds.
#[derive(Debug, Default, PartialEq, Eq)]
pub struct Count {
    pub rows: u64,
    /// Distinct attempts by outcome.
    pub attempts: BTreeMap<String, u64>,
}

pub fn count(path: &Path) -> anyhow::Result<Count> {
    let builder = ParquetRecordBatchReaderBuilder::try_new(File::open(path)?)?;
    let mask = ProjectionMask::columns(builder.parquet_schema(), ["result_id", "job_outcome"]);
    let (mut count, mut seen) = (Count::default(), BTreeSet::new());
    for rows in builder.with_projection(mask).build()? {
        let rows = rows?;
        let outcomes: &StringArray = rows
            .column_by_name("job_outcome")
            .and_then(|c| c.as_any().downcast_ref())
            .context("no job_outcome column")?;
        count.rows += rows.num_rows() as u64;
        for (id, outcome) in ids(&rows)?.values().iter().zip(outcomes) {
            if seen.insert(*id) {
                let outcome = outcome.context("an attempt without an outcome")?;
                *count.attempts.entry(outcome.to_owned()).or_default() += 1;
            }
        }
    }
    Ok(count)
}
