//! Make gold units with stock `create_work`, one result each.
//!
//! Each unit's inputs, in input template order: its job (`gold.json`), the bundle tar (staged
//! once in the download tree, sticky), and each original file mirrored there once from the
//! verified campaign cache. The client gets ordinary project downloads, checks BOINC's file
//! checksum, and keeps them as sticky files, so a host fetches each once for all its units.
//!
//! Write-ahead, as for the assessment: `submitting` before `create_work`, `submitted` after. A
//! unit left at `submitting` is skipped until a person checks the server for its workunit name
//! (`usnm_gold_<job id>`) and either removes the marker (absent) or renames it to `submitted`.
use super::job::{Assignment, Engine, File, Job, JOB_FILE, MAX_JSON, VERSION};
use super::{prepare, validate};
use crate::{atomic, read};
use anyhow::{ensure, Context};
use std::path::{Path, PathBuf};
use tokio::process::Command;
use usnm_ocr_contract::boinc::is_sha256;

pub const APP: &str = "usnm_gold";
/// The app of native gold units (#1418, docs/boinc/apps/native-ocr.md): its own app, so a container
/// unit can never be dispatched to a native version, or the reverse.
pub const NATIVE_APP: &str = "usnm_gold_native";

/// Whether `name` is a BOINC app whose results are gold reports.
pub fn is_gold_app(name: &str) -> bool {
    name == APP || name == NATIVE_APP
}
pub const RESULT_TEMPLATE: &str = "templates/usnm_gold_out";
const INPUT_PREFIX: &str = "usnm_gold_input_";

#[derive(Debug, Clone)]
pub struct Options {
    pub app: &'static str,
    pub root: PathBuf,
    pub project: PathBuf,
    pub units: u32,
    pub target_host: Option<u64>,
    /// Pin the units to this `usnm_gold` version, which must be a `docker_lines` one, and put
    /// them in its batch, [`crate::submit::LINE_BATCH`] (#1621): gold for the line worker goes
    /// out next to the live gold version without either taking the other's units.
    pub docker_lines_version: Option<u32>,
    pub engine: Engine,
}

#[derive(Debug, Default)]
pub struct Summary {
    pub submitted: usize,
    pub already: usize,
    pub uncertain: usize,
}

/// The bundle tar's physical name: one per bundle, shared by every unit.
pub fn bundle_physical(p: &prepare::Prepared) -> String {
    format!(
        "usnm_gold_v{}_{}.tar",
        p.bundle_version,
        &p.bundle.sha256[..16]
    )
}

/// The input template for a prepared bundle: the job, then the sticky tar and originals.
pub fn input_template(p: &prepare::Prepared) -> String {
    let mut infos = String::from("  <file_info><number>0</number></file_info>\n");
    let mut refs = format!(
        "    <file_ref><file_number>0</file_number><open_name>{JOB_FILE}</open_name><copy_file/></file_ref>\n"
    );
    let names = std::iter::once(&p.bundle.name).chain(p.remotes.iter().map(|r| &r.name));
    for (i, name) in names.enumerate() {
        let n = i + 1;
        // Kept on the host for later units, and never deleted from the server by file_deleter
        // (later units of the campaign still name the tar).
        infos.push_str(&format!(
            "  <file_info><number>{n}</number><sticky/><no_delete/></file_info>\n"
        ));
        refs.push_str(&format!(
            "    <file_ref><file_number>{n}</file_number><open_name>{name}</open_name><copy_file/></file_ref>\n"
        ));
    }
    format!("<input_template>\n{infos}  <workunit>\n{refs}  </workunit>\n</input_template>\n")
}

pub fn template_name(p: &prepare::Prepared) -> String {
    format!(
        "templates/usnm_gold_v{}_{}_in",
        p.bundle_version,
        &p.manifest_sha256[..16]
    )
}

pub(super) fn remote_physical(s: &prepare::Staged) -> anyhow::Result<String> {
    ensure!(
        super::job::remote_name_ok(&s.name),
        "invalid original cache name {:?}",
        s.name
    );
    Ok(format!("{INPUT_PREFIX}{}", s.name))
}

pub(super) fn verify_file(path: &Path, expected: &prepare::Staged) -> anyhow::Result<()> {
    let (bytes, md5, sha256) = prepare::md5_sha256(path)
        .with_context(|| format!("checking original file {}", path.display()))?;
    ensure!(
        bytes == expected.bytes
            && md5 == expected.md5
            && sha256 == expected.sha256
            && expected.name.starts_with(&expected.sha256),
        "{} disagrees with prepared.json",
        path.display()
    );
    Ok(())
}

/// The file that becomes `destination` once it is whole. A copy that is killed leaves it, so its
/// name starts with the destination's: it can be told whose it is.
pub(crate) fn partial(destination: &Path) -> anyhow::Result<tempfile::NamedTempFile> {
    let mut name = destination.file_name().context("no name")?.to_owned();
    name.push(".tmp");
    Ok(tempfile::Builder::new()
        .prefix(&name)
        .tempfile_in(destination.parent().context("no parent")?)?)
}

pub(crate) fn publish_original(
    destination: &Path,
    source: &Path,
    expected: &prepare::Staged,
) -> anyhow::Result<()> {
    verify_file(source, expected)?;
    if destination.exists() {
        verify_file(destination, expected)?;
        return Ok(());
    }
    let parent = destination.parent().context("no parent")?;
    crate::public_dirs(parent)?;
    let mut staged = partial(destination)?;
    std::io::copy(&mut std::fs::File::open(source)?, staged.as_file_mut())?;
    verify_file(staged.path(), expected)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        staged
            .as_file()
            .set_permissions(std::fs::Permissions::from_mode(0o664))?;
    }
    staged.as_file().sync_all()?;
    staged.persist_noclobber(destination).map_err(|e| e.error)?;
    verify_file(destination, expected)
}

pub fn job(p: &prepare::Prepared, engine: &Engine, unit: u32) -> anyhow::Result<Job> {
    let file = |s: &prepare::Staged| File {
        bytes: s.bytes,
        name: s.name.clone(),
        sha256: s.sha256.clone(),
    };
    let mut j = Job {
        assignment: None,
        bundle: file(&p.bundle),
        bundle_version: p.bundle_version,
        engine: engine.clone(),
        id: String::new(),
        manifest_sha256: p.manifest_sha256.clone(),
        remotes: p.remotes.iter().map(file).collect(),
        unit,
        v: VERSION,
    };
    j.id = j.identity()?;
    j.validate()?;
    ensure!(
        serde_json::to_vec_pretty(&j)?.len() <= MAX_JSON,
        "targeted gold job is over the size limit"
    );
    ensure!(
        serde_json::to_vec_pretty(&j)?.len() <= MAX_JSON,
        "the job is over {MAX_JSON} bytes: the bundle names too many original files"
    );
    Ok(j)
}

pub fn create_work_args(
    app: &str,
    p: &prepare::Prepared,
    job: &Job,
) -> anyhow::Result<Vec<String>> {
    ensure!(is_gold_app(app), "{app} is not a gold app");
    let mut args: Vec<String> = [
        "--appname",
        app,
        "--wu_name",
        &job.workunit(),
        "--wu_template",
        &template_name(p),
        "--result_template",
        RESULT_TEMPLATE,
        // One result per unit: each result measures the host that ran it, so results of one
        // unit are not expected to agree, and the validator checks each against the bundle.
        "--min_quorum",
        "1",
        "--target_nresults",
        "1",
        "--max_error_results",
        "3",
        "--max_total_results",
        "4",
        "--max_success_results",
        "1",
        "--rsc_fpops_est",
        "5e12",
        "--rsc_fpops_bound",
        "1e14",
        "--rsc_memory_bound",
        "1610612736",
        "--rsc_disk_bound",
        "2147483648",
        "--delay_bound",
        "259200",
    ]
    .iter()
    .map(|s| s.to_string())
    .collect();
    args.push(format!("{}_gold_json", job.id));
    args.push(bundle_physical(p));
    for r in &p.remotes {
        args.push(remote_physical(r)?);
    }
    Ok(args)
}

pub(crate) async fn hier_path(project: &Path, physical: &str) -> anyhow::Result<PathBuf> {
    let output = Command::new(project.join("bin/dir_hier_path"))
        .arg(physical)
        .current_dir(project)
        .output()
        .await?;
    ensure!(output.status.success(), "dir_hier_path failed");
    let path = String::from_utf8(output.stdout)?;
    let path = Path::new(path.trim());
    ensure!(!path.as_os_str().is_empty(), "empty staging path");
    Ok(if path.is_absolute() {
        path.to_owned()
    } else {
        project.join(path)
    })
}

fn publish(path: &Path, from: &Path) -> anyhow::Result<()> {
    let parent = path.parent().context("no parent")?;
    crate::public_dirs(parent)?;
    let tmp = path.with_extension("part");
    std::fs::copy(from, &tmp)?;
    #[cfg(unix)]
    {
        // Apache serves the download tree through the BOINC group.
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&tmp, std::fs::Permissions::from_mode(0o664))?;
    }
    std::fs::rename(&tmp, path)?;
    Ok(())
}

pub fn units_dir(root: &Path) -> PathBuf {
    root.join("units")
}

pub(crate) fn assignment_enabled(config: &str) -> anyhow::Result<bool> {
    use quick_xml::{events::Event, Reader};
    let mut reader = Reader::from_str(config);
    let mut path = Vec::new();
    let (mut roots, mut configs, mut settings) = (0, 0, 0);
    let mut value = String::new();
    loop {
        let event = reader.read_event()?;
        let empty = matches!(&event, Event::Empty(_));
        match event {
            Event::Start(e) | Event::Empty(e) => {
                ensure!(
                    path != ["boinc", "config", "enable_assignment"],
                    "nested assignment setting"
                );
                let name = e.name().as_ref().to_owned();
                if path.is_empty() {
                    roots += 1;
                    ensure!(name == "boinc", "expected boinc config root");
                }
                path.push(name);
                if path == ["boinc", "config"] {
                    configs += 1;
                }
                if path == ["boinc", "config", "enable_assignment"] {
                    settings += 1;
                }
                if empty {
                    path.pop();
                }
            }
            Event::End(_) => {
                path.pop();
            }
            Event::Text(e) if path == ["boinc", "config", "enable_assignment"] => {
                value.push_str(&e);
            }
            Event::CData(e) if path == ["boinc", "config", "enable_assignment"] => {
                value.push_str(&e);
            }
            Event::GeneralRef(_) if path == ["boinc", "config", "enable_assignment"] => {
                anyhow::bail!("assignment setting must be a literal integer");
            }
            Event::Eof => break,
            _ => {}
        }
    }
    ensure!(
        roots == 1 && configs == 1 && settings <= 1 && path.is_empty(),
        "ambiguous assignment config"
    );
    Ok(settings == 1 && value.trim() == "1")
}

/// `create_work`'s pin and batch for a `docker_lines` gold version: pinned, because the live
/// `docker` gold version also admits batch 1621 and the gold routing hook would refuse a unit
/// sent with the wrong worker.
pub fn docker_lines_args(version: u32) -> [String; 4] {
    [
        "--app_version_num".into(),
        version.to_string(),
        "--batch".into(),
        crate::submit::LINE_BATCH.to_string(),
    ]
}

pub async fn run(opts: &Options) -> anyhow::Result<Summary> {
    ensure!(
        opts.docker_lines_version.is_none_or(|v| v > 0),
        "--docker-lines-version must be positive"
    );
    ensure!(
        (1..=1000).contains(&opts.units),
        "--units must be 1 to 1000"
    );
    ensure!(
        opts.engine
            .image
            .strip_prefix("sha256:")
            .is_some_and(is_sha256),
        "--engine-image must be the worker image's full sha256 digest"
    );
    let project = opts.project.canonicalize()?;
    if let Some(host) = opts.target_host {
        ensure!(host > 0, "--target-host must be positive");
        let config = std::fs::read_to_string(project.join("config.xml"))?;
        ensure!(
            assignment_enabled(&config)?,
            "targeted work requires an explicitly enabled <enable_assignment>1</enable_assignment>"
        );
    }
    let p = prepare::read(&opts.root)?;
    let (bytes, _, sha) = prepare::md5_sha256(&opts.root.join(prepare::BUNDLE_COPY))?;
    ensure!(
        bytes == p.bundle.bytes && sha == p.bundle.sha256,
        "bundle.tar changed since prepare"
    );
    // The template, the shared tar and the validator's expectations, before any unit.
    atomic(
        &project.join(template_name(&p)),
        input_template(&p).as_bytes(),
    )?;
    let tar = hier_path(&project, &bundle_physical(&p)).await?;
    let current = tar.is_file()
        && prepare::md5_sha256(&tar)
            .is_ok_and(|(b, _, s)| b == p.bundle.bytes && s == p.bundle.sha256);
    if !current {
        publish(&tar, &opts.root.join(prepare::BUNDLE_COPY))?;
    }
    for r in &p.remotes {
        let source = opts.root.join("cache").join(&r.name);
        let destination = hier_path(&project, &remote_physical(r)?).await?;
        publish_original(&destination, &source, r)?;
    }
    let mut summary = Summary::default();
    let assignment_path = opts.root.join("assignment.json");
    let assignment: Option<Assignment> = if assignment_path.exists() {
        let previous: Option<Assignment> = serde_json::from_slice(&read(&assignment_path, 1024)?)?;
        ensure!(
            previous.as_ref().map(|a| a.host_id) == opts.target_host,
            "campaign target changed; use a fresh campaign root"
        );
        previous
    } else {
        ensure!(
            opts.target_host.is_none() || !units_dir(&opts.root).exists(),
            "cannot target a pre-existing campaign; use a fresh campaign root"
        );
        let assignment = if let Some(host_id) = opts.target_host {
            let nonce = tempfile::NamedTempFile::new_in(&opts.root)?;
            Some(Assignment {
                campaign: usnm_ocr_contract::boinc::sha256(
                    nonce.path().as_os_str().as_encoded_bytes(),
                ),
                host_id,
            })
        } else {
            None
        };
        atomic(&assignment_path, &serde_json::to_vec(&assignment)?)?;
        assignment
    };
    let mut jobs = Vec::new();
    for unit in 0..opts.units {
        let mut j = job(&p, &opts.engine, unit)?;
        if let Some(assignment) = &assignment {
            j.assignment = Some(assignment.clone());
            j.v = 2;
            j.id = j.identity()?;
            j.validate()?;
        }
        jobs.push(j);
    }
    validate::add_jobs(&validate::expected_dir(&project), &p, &jobs)?;
    for j in jobs {
        let dir = units_dir(&opts.root).join(format!("{:04}", j.unit));
        let path = dir.join(JOB_FILE);
        if path.exists() {
            let old: Job = serde_json::from_slice(&read(&path, MAX_JSON)?)?;
            ensure!(
                old == j,
                "{} was made for another engine or bundle; use a fresh campaign root",
                dir.display()
            );
        } else {
            atomic(&path, &serde_json::to_vec_pretty(&j)?)?;
        }
        if dir.join("submitted").exists() {
            summary.already += 1;
            continue;
        }
        if dir.join("submitting").exists() {
            summary.uncertain += 1;
            continue;
        }
        atomic(&dir.join("submitting"), j.workunit().as_bytes())?;
        publish(
            &hier_path(&project, &format!("{}_gold_json", j.id)).await?,
            &path,
        )?;
        let mut args = create_work_args(opts.app, &p, &j)?;
        if let Some(host) = opts.target_host {
            args.extend(["--target_host".to_string(), host.to_string()]);
        }
        if let Some(version) = opts.docker_lines_version {
            args.extend(docker_lines_args(version));
        }
        let status = Command::new(project.join("bin/create_work"))
            .current_dir(&project)
            .args(args)
            .status()
            .await?;
        ensure!(
            status.success(),
            "create_work failed for {}; {} is uncertain until checked",
            j.workunit(),
            dir.display()
        );
        std::fs::rename(dir.join("submitting"), dir.join("submitted"))?;
        summary.submitted += 1;
    }
    Ok(summary)
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use std::collections::BTreeMap;

    pub(crate) fn prepared() -> prepare::Prepared {
        prepare::Prepared {
            bundle: prepare::Staged {
                bytes: 100,
                md5: "0".repeat(32),
                name: "bundle.tar".into(),
                sha256: "1".repeat(64),
                url: None,
            },
            bundle_version: 1,
            crops: BTreeMap::from([
                (
                    "a-1".to_string(),
                    (
                        "bln600".to_string(),
                        prepare::Expected {
                            ref_chars: 100,
                            ref_words: 20,
                        },
                    ),
                ),
                (
                    "b-1".to_string(),
                    (
                        "nzz".to_string(),
                        prepare::Expected {
                            ref_chars: 50,
                            ref_words: 10,
                        },
                    ),
                ),
            ]),
            manifest_sha256: "2".repeat(64),
            remotes: vec![prepare::Staged {
                bytes: 68,
                md5: "3".repeat(32),
                name: format!("{}.zip", "4".repeat(64)),
                sha256: "4".repeat(64),
                url: Some("https://ndownloader.figshare.com/files/1".into()),
            }],
        }
    }

    pub(crate) fn engine() -> Engine {
        Engine {
            base: format!("docker.io/t@sha256:{}", "5".repeat(64)),
            dpi: 300,
            image: format!("sha256:{}", "6".repeat(64)),
            psm: 3,
            timeout_secs: 300,
            version: "5.5.0".into(),
        }
    }

    #[test]
    fn assignment_opt_in_uses_active_unambiguous_xml_not_comments() {
        assert!(assignment_enabled(
            "<boinc><config><enable_assignment> 1\n </enable_assignment></config></boinc>"
        )
        .unwrap());
        assert!(!assignment_enabled("<boinc><config><!-- <enable_assignment>1</enable_assignment> --><enable_assignment>0</enable_assignment></config></boinc>").unwrap());
        assert!(!assignment_enabled(
            "<boinc><config><!-- <enable_assignment>1</enable_assignment> --></config></boinc>"
        )
        .unwrap());
        assert!(assignment_enabled("<boinc><config><enable_assignment>1</enable_assignment><enable_assignment>0</enable_assignment></config></boinc>").is_err());
        assert!(assignment_enabled("<boinc><config/><config/></boinc>").is_err());
        assert!(assignment_enabled("<boinc><config>").is_err());
        assert!(assignment_enabled(
            "<boinc><config><enable_assignment>1&#48;</enable_assignment></config></boinc>"
        )
        .is_err());
    }

    #[test]
    fn targeted_campaigns_have_distinct_validated_retry_stable_identities() {
        let legacy = job(&prepared(), &engine(), 0).unwrap();
        let mut a = legacy.clone();
        a.assignment = Some(Assignment {
            campaign: "a".repeat(64),
            host_id: 42,
        });
        a.v = 2;
        a.id = a.identity().unwrap();
        a.validate().unwrap();
        let retry: Job = serde_json::from_slice(&serde_json::to_vec(&a).unwrap()).unwrap();
        retry.validate().unwrap();
        assert_eq!(a.identity().unwrap(), retry.identity().unwrap());
        let mut b = a.clone();
        b.assignment.as_mut().unwrap().campaign = "b".repeat(64);
        assert_ne!(a.identity().unwrap(), b.identity().unwrap());
        assert!(b.validate().is_err());
        b.id = b.identity().unwrap();
        b.validate().unwrap();
        b.assignment.as_mut().unwrap().host_id = 43;
        assert_ne!(a.identity().unwrap(), b.identity().unwrap());
        assert_ne!(legacy.identity().unwrap(), a.identity().unwrap());
        assert!(!serde_json::to_string(&legacy)
            .unwrap()
            .contains("assignment"));
    }

    #[tokio::test]
    async fn targeting_requires_positive_host_and_explicit_assignment_opt_in() {
        let tmp = tempfile::tempdir().unwrap();
        std::fs::write(tmp.path().join("config.xml"), "<boinc><config/></boinc>").unwrap();
        let mut options = Options {
            app: APP,
            root: tmp.path().join("campaign"),
            project: tmp.path().to_path_buf(),
            units: 1,
            engine: engine(),
            target_host: Some(0),
            docker_lines_version: None,
        };
        assert!(run(&options)
            .await
            .unwrap_err()
            .to_string()
            .contains("must be positive"));
        options.target_host = Some(42);
        assert!(run(&options)
            .await
            .unwrap_err()
            .to_string()
            .contains("enable_assignment"));
        assert!(!options.root.exists());
        options.target_host = None;
        options.docker_lines_version = Some(0);
        assert!(run(&options)
            .await
            .unwrap_err()
            .to_string()
            .contains("--docker-lines-version must be positive"));
    }

    #[test]
    fn docker_lines_gold_is_pinned_into_the_line_batch() {
        assert_eq!(
            docker_lines_args(108),
            ["--app_version_num", "108", "--batch", "1621"].map(String::from)
        );
    }

    #[test]
    fn template_and_args_list_the_same_files() {
        let p = prepared();
        let j = job(&p, &engine(), 0).unwrap();
        let t = input_template(&p);
        assert_eq!(t.matches("<file_info>").count(), 3);
        assert_eq!(t.matches("<sticky/>").count(), 2);
        assert_eq!(t.matches("<no_delete/>").count(), 2);
        assert!(t.contains(&format!("<open_name>{}</open_name>", p.remotes[0].name)));
        let a = create_work_args(APP, &p, &j).unwrap();
        assert!(!a.iter().any(|s| s == "--remote_file"));
        let native = create_work_args(NATIVE_APP, &p, &j).unwrap();
        assert_eq!(native[1], NATIVE_APP);
        assert!(create_work_args("usnm_ocr", &p, &j).is_err());
        assert_eq!(
            &a[a.len() - 3..],
            vec![
                format!("{}_gold_json", j.id),
                bundle_physical(&p),
                format!("{INPUT_PREFIX}{}", p.remotes[0].name)
            ]
        );
        assert_eq!(
            remote_physical(&p.remotes[0]).unwrap(),
            format!("{INPUT_PREFIX}{}", p.remotes[0].name)
        );
        let mut bad = p.remotes[0].clone();
        bad.name = "../outside.zip".into();
        assert!(remote_physical(&bad).is_err());
        assert_ne!(job(&p, &engine(), 1).unwrap().id, j.id);
    }

    #[test]
    fn prepared_originals_are_verified_and_mirrored_once() {
        let tmp = tempfile::tempdir().unwrap();
        let source = tmp.path().join("source.zip");
        let destination = tmp.path().join("download.zip");
        let body = b"unchanged source archive";
        std::fs::write(&source, body).unwrap();
        let (bytes, md5, sha256) = prepare::md5_sha256(&source).unwrap();
        let expected = prepare::Staged {
            bytes,
            md5,
            name: format!("{sha256}.zip"),
            sha256,
            url: Some("https://publisher.example/archive.zip".into()),
        };

        publish_original(&destination, &source, &expected).unwrap();
        assert_eq!(std::fs::read(&destination).unwrap(), body);
        publish_original(&destination, &source, &expected).unwrap();
        assert_eq!(std::fs::read(&destination).unwrap(), body);

        std::fs::write(&destination, b"unexpected content").unwrap();
        assert!(publish_original(&destination, &source, &expected).is_err());
        assert_eq!(std::fs::read(&destination).unwrap(), b"unexpected content");
        std::fs::write(&destination, body).unwrap();

        let mut stale = expected.clone();
        stale.md5 = "0".repeat(32);
        assert!(publish_original(&destination, &source, &stale).is_err());
    }
}
