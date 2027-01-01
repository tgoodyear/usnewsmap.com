//! What a submit may not go past. It is checked before the submit copies anything.
//!
//! The counts come from files the step can see: everything in the download tree named
//! `usnm_trial_`, whichever campaign put it there, the spool of the trials' batch, and the
//! campaign's own markers. BOINC's database isn't read.
use super::collect;
use anyhow::{ensure, Context};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::path::{Path, PathBuf};

pub const GB: u64 = 1_000_000_000;
/// All trial files in the download tree, those of earlier submits included.
pub const MAX_TRIAL_BYTES: u64 = 20 * GB;
/// What the download filesystem keeps free after the copy.
pub const MIN_FREE_BYTES: u64 = 150 * GB;
/// Trial units with no result yet, of every campaign.
pub const MAX_UNFINISHED: usize = 1200;

/// The free bytes of a path's filesystem.
pub type FreeBytes<'a> = &'a (dyn Fn(&Path) -> std::io::Result<u64> + Sync);

/// The limits of one submit: the constants above, or stricter ones.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Limits {
    pub max_trial_bytes: u64,
    pub min_free_bytes: u64,
    pub max_unfinished: usize,
}

impl Default for Limits {
    fn default() -> Self {
        Self {
            max_trial_bytes: MAX_TRIAL_BYTES,
            min_free_bytes: MIN_FREE_BYTES,
            max_unfinished: MAX_UNFINISHED,
        }
    }
}

impl Limits {
    /// The limits in the command line's units. None may be looser than the constant.
    pub fn new(max_trial_gb: u64, min_free_gb: u64, max_unfinished: usize) -> anyhow::Result<Self> {
        let bytes = |gb: u64| gb.checked_mul(GB).context("too many GB");
        let limits = Self {
            max_trial_bytes: bytes(max_trial_gb)?,
            min_free_bytes: bytes(min_free_gb)?,
            max_unfinished,
        };
        limits.check()?;
        Ok(limits)
    }

    pub fn check(&self) -> anyhow::Result<()> {
        ensure!(
            self.max_trial_bytes <= MAX_TRIAL_BYTES,
            "--max-trial-gb can't be above {}",
            MAX_TRIAL_BYTES / GB
        );
        ensure!(
            self.min_free_bytes >= MIN_FREE_BYTES,
            "--min-free-gb can't be below {}",
            MIN_FREE_BYTES / GB
        );
        ensure!(
            self.max_unfinished <= MAX_UNFINISHED,
            "--max-unfinished can't be above {MAX_UNFINISHED}"
        );
        Ok(())
    }

    /// Refuses a submit that would go past a limit. Returns those of `files` that aren't there yet.
    ///
    /// `sent` is the campaign's units that have a marker, `units` the ones to send now, and
    /// `files` the size of every file they need, by its own place in the download tree. A copy
    /// anywhere else in the tree takes space and saves none, since BOINC doesn't look there.
    pub fn allow(
        &self,
        project: &Path,
        sent: &HashSet<String>,
        units: &[String],
        mut files: BTreeMap<PathBuf, u64>,
        free: FreeBytes,
    ) -> anyhow::Result<BTreeMap<PathBuf, u64>> {
        self.check()?;
        let download = project.join("download");
        let there = trial_files(&download)?;
        files.retain(|path, _| !path.exists());
        let new: u64 = files.values().sum();
        let old: u64 = there.values().sum();
        ensure!(
            old + new <= self.max_trial_bytes,
            "the trial files in the download tree would be {} bytes ({old} there now, {new} new), over the limit of {}",
            old + new,
            self.max_trial_bytes
        );
        self.allow_copy(&download, new, free)?;

        let mut unfinished = sent.clone();
        unfinished.extend(
            there
                .keys()
                .filter_map(|n| unit_of_job(n))
                .map(str::to_owned),
        );
        for name in names(&collect::spool(project))? {
            if let Some(unit) = unit_of_output(&name) {
                unfinished.remove(unit);
            }
        }
        let before = unfinished.len();
        unfinished.extend(units.iter().cloned());
        ensure!(
            unfinished.len() <= self.max_unfinished,
            "{} trial units would be unfinished ({before} are now), over the limit of {}",
            unfinished.len(),
            self.max_unfinished
        );
        Ok(files)
    }

    /// Refuses a copy of `bytes` that would leave too little free space.
    pub fn allow_copy(&self, download: &Path, bytes: u64, free: FreeBytes) -> anyhow::Result<()> {
        let free = free(download)
            .with_context(|| format!("reading the free space of {}", download.display()))?;
        ensure!(
            free.saturating_sub(bytes) >= self.min_free_bytes,
            "the download filesystem has {free} bytes free and the copy needs {bytes}, which would leave less than {}",
            self.min_free_bytes
        );
        Ok(())
    }
}

/// The trial files in the download tree and their sizes, all copies of one name together. BOINC puts
/// a file in the tree's top or in one of the directories there. Only the top's entries need their
/// type, which some filesystems read for each one.
fn trial_files(download: &Path) -> anyhow::Result<HashMap<String, u64>> {
    let mut found = HashMap::new();
    let mut dirs = vec![(download.to_owned(), true)];
    while let Some((dir, top)) = dirs.pop() {
        for entry in
            std::fs::read_dir(&dir).with_context(|| format!("listing {}", dir.display()))?
        {
            let entry = entry?;
            let name = entry.file_name().to_string_lossy().into_owned();
            if name.starts_with("usnm_trial_") {
                *found.entry(name).or_default() += std::fs::metadata(entry.path())?.len();
            } else if top {
                let kind = entry.file_type()?;
                if kind.is_dir() || kind.is_symlink() && entry.path().is_dir() {
                    dirs.push((entry.path(), false));
                }
            }
        }
    }
    Ok(found)
}

/// The names in the spool, none when BOINC hasn't made it yet.
fn names(spool: &Path) -> anyhow::Result<Vec<String>> {
    match std::fs::read_dir(spool) {
        Ok(entries) => entries
            .map(|e| Ok(e?.file_name().to_string_lossy().into_owned()))
            .collect(),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(vec![]),
        Err(e) => Err(e).with_context(|| format!("listing {}", spool.display())),
    }
}

/// `usnm_trial_<sha256>` at the start of `name`, and what follows it.
fn unit(name: &str) -> Option<(&str, &str)> {
    let digest = name.strip_prefix("usnm_trial_")?;
    let end = digest
        .find(|c: char| !matches!(c, '0'..='9' | 'a'..='f'))
        .unwrap_or(digest.len());
    (end == 64).then(|| name.split_at("usnm_trial_".len() + end))
}

/// The unit whose job file this is.
fn unit_of_job(name: &str) -> Option<&str> {
    unit(name).filter(|(_, rest)| *rest == "_json").map(|u| u.0)
}

/// The unit that the assimilator wrote this file for: an output, or a note that there is none.
fn unit_of_output(name: &str) -> Option<&str> {
    unit(name)
        .filter(|(_, rest)| rest.starts_with('_'))
        .map(|u| u.0)
}
