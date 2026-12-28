//! The `usnm-boinc handoff` command line (#469): its clap definitions and the dispatch to
//! this module's functions. `main.rs` only names the group.
use clap::Subcommand;
use std::path::PathBuf;

#[derive(Subcommand)]
pub enum HandoffCommands {
    /// Copy exactly one object, without downloading adjacent jobs or scans.
    GetFile {
        #[arg(long)]
        from_url: String,
        #[arg(long)]
        path: String,
        #[arg(long)]
        to: PathBuf,
    },
    /// A line job's sidecars (#1621): exactly its two `line-read/` objects, copied beside the
    /// job's record under --root, which must already be there; nothing for a page job.
    GetLineRead {
        #[arg(long)]
        from_url: String,
        #[arg(long)]
        root: PathBuf,
        #[arg(long)]
        job: String,
    },
    /// Copy every object under a prefix of the hand-off container into a directory.
    Get {
        #[arg(long)]
        from_url: String,
        #[arg(long)]
        prefix: String,
        #[arg(long)]
        to: PathBuf,
    },
    /// Write every file under a directory to a prefix of the hand-off container.
    Put {
        #[arg(long)]
        from: PathBuf,
        #[arg(long)]
        to_url: String,
        #[arg(long)]
        prefix: String,
    },
    /// Server side: copy one exported job into the hand-off root. Prints `reserved` (submit
    /// it) or the stage the server already had. With --list, --job may be repeated: the jobs
    /// are copied --parallel at a time and each prints `<id> <state>`, in the order given.
    Pull {
        #[arg(long)]
        from_url: String,
        #[arg(long)]
        root: PathBuf,
        #[arg(long, required = true)]
        job: Vec<String>,
        /// Print `<id> <state>` for each job, and allow more than one --job.
        #[arg(long)]
        list: bool,
        /// With --list, how many jobs are copied at once.
        #[arg(long, default_value_t = 1, requires = "list")]
        parallel: usize,
        /// The scans the controller pushed to this host (`keep/<batch>/...`): the job's page
        /// comes from there when it matches, and from the container otherwise (#1116).
        #[arg(long)]
        scans: Option<PathBuf>,
        /// Refer to the staged scan (`scan.json`) instead of copying it into the job folder,
        /// when the kept store (USNM_KEPT_SCANS) also holds one (#2653). The other pages are
        /// copied, and stderr says how many and why. Without --scans only an original in the
        /// kept store is referred to.
        #[arg(long)]
        share_scans: bool,
    },
    /// Server side: write a job's spool files, its host id and trust.json to the container.
    /// With --root (the server's hand-off root), a page submitted in an OCR bundle gets its
    /// share of the bundle's result, or is requeued alone if it failed there (prints
    /// `requeued`).
    PutSpool {
        #[arg(long)]
        to_url: String,
        #[arg(long)]
        root: Option<PathBuf>,
        #[arg(long)]
        spool: PathBuf,
        #[arg(long)]
        job: String,
        #[arg(long)]
        host_id: Option<u64>,
        #[arg(long)]
        trust: Option<PathBuf>,
        /// For a unit that failed for good (#1869): a file with one row from the database,
        /// the result's `exit_status`, a tab, and its `stderr_out` in hex. What
        /// can be read from it goes to `spool/<job>/failed_result.json`. A row that can't be
        /// read, or a write that fails, is logged and never fails the command.
        #[arg(long)]
        failed_result: Option<PathBuf>,
    },
    /// Server side: write trust.json to the container, as it is now. The spool-out step runs it
    /// after its last put-spool, so that a hold recorded meanwhile is in the list its results are
    /// collected with (#2738).
    PutTrust {
        #[arg(long)]
        to_url: String,
        #[arg(long)]
        trust: PathBuf,
    },
    /// Server side, by an operator (#2518): settle a submitted single-page job whose own
    /// workunit BOINC assimilated without result.json or text.txt as a terminal failure. Writes
    /// the `_no_output_files` marker in its assimilator spool and nothing else, so the next tick
    /// collects it as `failed` and `--dead-letter-failed` dead-letters its claim. Refuses
    /// unless outputs are really missing. Prints what it wrote, or `already`.
    SettleMissingOutput {
        #[arg(long)]
        root: PathBuf,
        /// The job's assimilator results directory (the one holding its layout.xml).
        #[arg(long)]
        spool: PathBuf,
        #[arg(long)]
        job: String,
    },
    /// Server side: print the BOINC workunit a job runs in (its own, or its OCR bundle's).
    Workunit {
        #[arg(long)]
        root: PathBuf,
        #[arg(long)]
        job: String,
    },
    /// Hand-off job side: copy a job's spool, its failed result (#1869) and trust.json (when
    /// there) down; prints the host id, `unknown`, or `requeued` (the page went back to BOINC
    /// alone).
    GetSpool {
        #[arg(long)]
        from_url: String,
        #[arg(long)]
        job: String,
        #[arg(long)]
        spool: PathBuf,
        #[arg(long)]
        trust_out: PathBuf,
    },
}

pub async fn run(command: HandoffCommands) -> anyhow::Result<()> {
    use crate::handoff as x;
    match command {
        HandoffCommands::GetFile { from_url, path, to } => {
            x::get_file(usnm_store::open(&from_url)?.as_ref(), &path, &to).await?;
        }
        HandoffCommands::GetLineRead {
            from_url,
            root,
            job,
        } => {
            let n = x::get_line_read(usnm_store::open(&from_url)?.as_ref(), &root, &job).await?;
            eprintln!("{n} line-read objects copied for job {job}");
        }
        HandoffCommands::Get {
            from_url,
            prefix,
            to,
        } => {
            let n = x::get(usnm_store::open(&from_url)?.as_ref(), &prefix, &to).await?;
            eprintln!("{n} objects copied from {prefix}/ to {}", to.display());
        }
        HandoffCommands::Put {
            from,
            to_url,
            prefix,
        } => {
            let n = x::put(usnm_store::open(&to_url)?.as_ref(), &from, &prefix).await?;
            eprintln!("{n} files written from {} to {prefix}/", from.display());
        }
        HandoffCommands::Pull {
            from_url,
            root,
            job,
            list,
            parallel,
            scans,
            share_scans,
        } => {
            let scans = crate::scan_share::Scans {
                staged: scans,
                kept: crate::kept::roots(),
                share: share_scans,
            };
            anyhow::ensure!(list || job.len() == 1, "more than one --job needs --list");
            let state = |pulled: &x::Pulled| -> anyhow::Result<String> {
                Ok(match pulled {
                    x::Pulled::Reserved => "reserved".into(),
                    x::Pulled::Already(stage) => serde_json::to_value(stage)?
                        .as_str()
                        .unwrap_or("?")
                        .to_string(),
                })
            };
            let store = usnm_store::open(&from_url)?;
            if list {
                let pulled = x::pull_many(store, &root, &job, scans, parallel).await?;
                for (id, pulled) in job.iter().zip(&pulled) {
                    println!("{id} {}", state(pulled)?);
                }
            } else {
                let pulled = x::pull_with(store.as_ref(), &root, &job[0], scans).await?;
                println!("{}", state(&pulled)?);
            }
        }
        HandoffCommands::PutSpool {
            to_url,
            root,
            spool,
            job,
            host_id,
            trust,
            failed_result,
        } => {
            let store = usnm_store::open(&to_url)?;
            match x::put_spool(
                store.as_ref(),
                root.as_deref(),
                &spool,
                &job,
                host_id,
                trust.as_deref(),
            )
            .await?
            {
                x::Spooled::Files(n) => {
                    eprintln!("{n} spool files written for {job}");
                    if let Some(row) = failed_result {
                        match crate::failed_result::put(store.as_ref(), &spool, &job, &row).await {
                            Ok(true) => eprintln!("failed result written for {job}"),
                            Ok(false) => {}
                            Err(e) => eprintln!(
                                "failed result for {job} not written ({e:#}); going on without it"
                            ),
                        }
                    }
                }
                x::Spooled::Requeued { why, alone } => {
                    let next = crate::bundle::spool::next_step(alone);
                    eprintln!("{job} failed in its bundle ({why}); requeued {next}");
                    println!("requeued");
                }
            }
        }
        HandoffCommands::PutTrust { to_url, trust } => {
            let store = usnm_store::open(&to_url)?;
            x::put_trust(store.as_ref(), Some(&trust)).await?;
        }
        HandoffCommands::SettleMissingOutput { root, spool, job } => {
            use crate::bundle::spool::Settled;
            match crate::bundle::spool::settle_missing_output(&root, &spool, &job)? {
                Settled::Marked(path) => println!("wrote {}", path.display()),
                Settled::Already(path) => println!("already {}", path.display()),
            }
        }
        HandoffCommands::Workunit { root, job } => {
            println!("{}", crate::bundle::submit::workunit(&root, &job)?);
        }
        HandoffCommands::GetSpool {
            from_url,
            job,
            spool,
            trust_out,
        } => {
            let store = usnm_store::open(&from_url)?;
            let host = match x::get_spool(store.as_ref(), &job, &spool).await? {
                x::Spool::Requeued => {
                    println!("requeued");
                    return Ok(());
                }
                x::Spool::Files(host) => host,
            };
            crate::failed_result::get(store.as_ref(), &job, &spool).await;
            if !x::get_trust(store.as_ref(), &trust_out).await? {
                eprintln!("no gold/trust.json in the hand-off container");
            }
            println!("{}", host.map_or("unknown".into(), |h| h.to_string()));
        }
    }
    Ok(())
}
