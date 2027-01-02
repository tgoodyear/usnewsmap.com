//! The `usnm-boinc` command line, top level only. Each app and each group of commands keeps its
//! clap definitions and its dispatch in a `cli` module next to its code (`surya::cli`,
//! `quality::cli`, `qwen::cli`, `assess::cli`, `gold::cli`, `ndlocr::cli`, `claim::cli`,
//! `handoff::cli`, `host_trust::cli`, `trial::cli`), and the commands that carry one job from
//! export to publication are in `cli::job`. This file names them, in the order `--help` lists
//! them, and routes each to its module.
use clap::{Parser, Subcommand};
use usnm_boinc::{
    assess, claim, cli::job, cli::migrate, cloud, controller_retry, gate, gold, handoff,
    host_trust, ndlocr, quality, qwen, readings, recall, settle, start_failures, surya, trial,
};

#[derive(Parser)]
#[command(about = "Opt-in stock BOINC newspaper OCR batch pilot")]
struct Cli {
    #[command(subcommand)]
    command: Commands,
}
#[derive(Subcommand)]
enum Commands {
    /// OFF-by-default onboarding and independent-host OCR spot checks; never modifies trust.
    #[command(subcommand)]
    HostTrust(host_trust::cli::HostTrustCommands),
    /// Export selected cached pages and reserve their native requested-work ledger entries.
    Export(job::ExportArgs),
    /// Prepare exactly one fresh attempt of a reviewed, permanently failed single-page job.
    Retry(job::RetryArgs),
    /// Prepare the retry of a failed container usnm_ocr page from the controller (#1938): live
    /// hand-off and Cosmos state, an archived journal, no local root or spool.
    ControllerRetry(controller_retry::ControllerRetryArgs),
    /// BOINC as a consumer of the OCR work queues (#296).
    #[command(subcommand)]
    Claim(claim::cli::ClaimCommands),
    /// Run one page inside the pinned BOINC worker container.
    Work(job::WorkArgs),
    /// Publish a page on the local producer; this is NOT public readiness proof.
    PrepareDownload(job::PrepareDownloadArgs),
    /// Stage and submit one reserved job with stock create_work.
    Submit(job::SubmitArgs),
    /// Submit several reserved pages as one OCR bundle workunit (#1059).
    SubmitBundle(job::SubmitBundleArgs),
    /// The scans of bundles submitted with --bundle-from-originals, for the web server.
    #[command(subcommand)]
    BundlePages(job::BundlePagesCommands),
    /// Line jobs' merged pages (#1621): lines that took the model's reading, fallbacks, and
    /// whether rule v1 would admit each page.
    LineReport(job::LineReportArgs),
    /// The pages a line campaign reads (#1621), from LoC's bulk OCR unpacked and local scan
    /// copies, as JSONL: each page's ALTO sha256, lines to read, test-set mark and scan copy.
    LinePages(job::LinePagesArgs),
    /// Read line crops with the host's Tesseract (#1666), as a line job's worker does: the line
    /// model alone, or with --words each word in its script. For measuring on the Cherokee
    /// test set; one JSON line per crop.
    LineCrops(job::LineCropsArgs),
    /// Stage one line export's pages (#1621) from local copies: scans with sidecars, LoC's
    /// ALTO and a prefetch manifest, checked against the page list, for the BOINC host.
    LineStage(job::LineStageArgs),
    /// Stage one line export of Georgia Historic Newspapers pages (#1622), which have no LoC
    /// ALTO: scans under their wire keys, the line finder's boxes and a prefetch manifest,
    /// checked against the GHN page list, for the BOINC host.
    LineStageGhn(job::LineStageGhnArgs),
    /// Stage one export of Penn State pages (#1592) from the scan store: scans with sidecars and
    /// a prefetch manifest, checked against the batch's scan catalog, for the BOINC host.
    PsuStage(job::PsuStageArgs),
    /// Reconcile an uncertain submission after checking the server for its workunit name.
    Reconcile(job::ReconcileArgs),
    /// Mark the uncertain submissions an inventory names as submitted when BOINC's database has
    /// their workunit. One whose workunit is missing is left until a person names it with
    /// --absent. Prints one JSON line for each; changes the journals only with --apply
    /// (docs/boinc/server/batch-scheduler.md).
    SettleSubmitting(settle::SettleArgs),
    /// Read stock batch_collect_assimilator's spool and publish native ALTO/Parquet: one job
    /// (--root, --spool, --job), or a group of jobs in one process (--jobs).
    Collect(job::CollectArgs),
    /// Quarantine explicitly pinned contract-invalid canonical outputs; never requeue.
    RejectOutput(job::RejectOutputArgs),
    /// Verify the gold bundle and download the original files it refers to (network; outside the
    /// job container).
    GoldStage(gold::cli::GoldStageArgs),
    /// Score an engine on the gold bundle, offline; writes counts only, no text.
    GoldRun(gold::cli::GoldRunArgs),
    /// The JP2 against IIIF JPEG assessment (#456), app `usnm_assess`.
    #[command(subcommand)]
    Assess(assess::cli::AssessCommands),
    /// Trial readings of new Tesseract models, for study only, app `usnm_ocr`.
    #[command(subcommand)]
    Trial(trial::cli::TrialCommands),
    /// The gold check as BOINC work (#462), app `usnm_gold`.
    #[command(subcommand)]
    Gold(gold::cli::GoldCommands),
    /// The Surya 2 test on volunteer CPUs and GPUs (#516), app `usnm_surya`.
    #[command(subcommand)]
    Surya(surya::cli::SuryaCommands),
    /// The OCR quality estimate on volunteer CPUs (#522), app `usnm_quality`.
    #[command(subcommand)]
    Quality(quality::cli::QualityCommands),
    /// The vision-language readings on volunteer GPUs and CPUs (#522), app `usnm_qwen`.
    #[command(subcommand)]
    Qwen(qwen::cli::QwenCommands),
    /// Japanese NDLOCR-Lite staging, redundant validation and ocr-ja publication.
    #[command(subcommand)]
    Ndlocr(ndlocr::cli::NdlocrCommands),
    /// The remote hand-off between the OCR node and the BOINC server (#469, docs/boinc/server/scan-cache-handoff.md).
    #[command(subcommand)]
    Handoff(handoff::cli::HandoffCommands),
    /// Adapter for the cloud BOINC server (dev only; not used by the running bridge).
    #[command(subcommand)]
    Cloud(cloud::cli::CloudCommands),
    /// List the open workunits of one exporter build, worker version and job kind; cancels them
    /// only with --apply (docs/boinc/server/job-gate.md).
    Recall(recall::RecallArgs),
    /// List the computers that cannot start an app version, because its program was blocked or is
    /// missing; with --apply each gets one task of it a day (docs/boinc/server/batch-scheduler.md).
    StartFailures(start_failures::StartFailuresArgs),
    /// Add the finished work BOINC has purged to the table of every reading attempt, failures
    /// included (docs/boinc/server/readings-table.md).
    Readings(readings::ReadingsArgs),
    /// The server's checks before a job becomes a workunit (docs/boinc/server/job-gate.md).
    #[command(subcommand)]
    Gate(gate::GateCommands),
    /// Inspect the local submission/publication journal; emits no page text.
    Status(job::StatusArgs),
    /// Copy pipeline documents from Cosmos DB into PostgreSQL with their ETags, or verify the
    /// two match (#1367, docs/boinc/server/local-state.md).
    DocsMigrate(migrate::DocsMigrateArgs),
    /// Move work-queue messages from an Azure queue to pgmq, deleting each only after its
    /// send commits (#1367, docs/boinc/server/local-state.md).
    QueueMove(migrate::QueueMoveArgs),
}

/// Export, collect and claim log to stderr (stdout carries their output): warnings,
/// and the `ocr-sync` lock waits from `usnm_ocr_local` at info (#1133).
/// `RUST_LOG` overrides it. The other commands keep their own output.
fn log_to_stderr() {
    let filter = tracing_subscriber::EnvFilter::try_from_default_env()
        .unwrap_or_else(|_| tracing_subscriber::EnvFilter::new("warn,usnm_ocr_local=info"));
    let _ = tracing_subscriber::fmt()
        .with_env_filter(filter)
        .with_writer(std::io::stderr)
        .try_init();
}

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    let command = Cli::parse().command;
    if matches!(
        command,
        Commands::Export(_)
            | Commands::Collect(_)
            | Commands::Ndlocr(_)
            | Commands::Retry(_)
            | Commands::ControllerRetry(_)
            | Commands::Claim(_)
            | Commands::DocsMigrate(_)
            | Commands::QueueMove(_)
    ) {
        log_to_stderr();
    }
    let result = match command {
        Commands::HostTrust(command) => host_trust::cli::run(command).await,
        Commands::Export(args) => job::export(args).await,
        Commands::Retry(args) => job::retry(args).await,
        Commands::ControllerRetry(args) => controller_retry::controller_retry(args).await,
        Commands::Claim(command) => claim::cli::run(command).await,
        Commands::Work(args) => {
            let worked = job::work(args).await;
            if let Err(error) = &worked {
                if let Some(failure) = usnm_ocr_worker::engine::EngineFailure::from_error(error) {
                    // The error as main would print it, then how the engine ended: last, where
                    // it survives the truncation of `stderr_out` (#1869).
                    eprintln!("Error: {error:?}");
                    eprintln!("{}", failure.line());
                    std::process::exit(1);
                }
            }
            worked
        }
        Commands::PrepareDownload(args) => job::prepare_download(args),
        Commands::Submit(args) => job::submit(args).await,
        Commands::SubmitBundle(args) => job::submit_bundle(args).await,
        Commands::BundlePages(command) => job::bundle_pages(command),
        Commands::LineReport(args) => job::line_report(args),
        Commands::LinePages(args) => job::line_pages(args),
        Commands::LineStage(args) => job::line_stage(args),
        Commands::LineStageGhn(args) => job::line_stage_ghn(args),
        Commands::PsuStage(args) => job::psu_stage(args),
        Commands::LineCrops(args) => job::line_crops(args).await,
        Commands::Reconcile(args) => job::reconcile(args),
        Commands::SettleSubmitting(args) => settle::settle(args).await,
        Commands::Collect(args) => job::collect(args).await,
        Commands::RejectOutput(args) => job::reject_output(args),
        Commands::GoldStage(args) => gold::cli::gold_stage(args).await,
        Commands::GoldRun(args) => gold::cli::gold_run(args).await,
        Commands::Assess(command) => assess::cli::run(command).await,
        Commands::Trial(command) => trial::cli::run(command).await,
        Commands::Gold(command) => gold::cli::run(command).await,
        Commands::Surya(command) => surya::cli::run(command).await,
        Commands::Quality(command) => quality::cli::run(command).await,
        Commands::Qwen(command) => qwen::cli::run(command).await,
        Commands::Ndlocr(command) => ndlocr::cli::run(command).await,
        Commands::Handoff(command) => handoff::cli::run(command).await,
        Commands::Cloud(command) => cloud::cli::run(command).await,
        Commands::Recall(args) => recall::recall(args).await,
        Commands::StartFailures(args) => start_failures::run(args).await,
        Commands::Readings(args) => readings::run(args),
        Commands::Gate(command) => gate::run(command).await,
        Commands::Status(args) => job::status(args),
        Commands::DocsMigrate(args) => migrate::docs_migrate(args).await,
        Commands::QueueMove(args) => migrate::queue_move(args).await,
    };
    usnm_boinc::scan_share::report();
    if let Err(error) = &result {
        if error.downcast_ref::<qwen::retain::CaptureError>().is_some()
            || error
                .downcast_ref::<qwen::validate::StagedJobError>()
                .is_some()
        {
            eprintln!("{error:#}");
            std::process::exit(3);
        }
        if error
            .downcast_ref::<usnm_boinc::TerminalRecorded>()
            .is_some()
        {
            eprintln!("Error: {error:?}");
            std::process::exit(usnm_boinc::TERMINAL_RECORDED_EXIT);
        }
    }
    result
}

#[cfg(test)]
mod claim_cli_tests {
    use super::*;
    use usnm_boinc::claim::cli::ClaimCommands;

    #[test]
    fn a_source_truncated_dead_letter_names_doc_ids_and_no_job() {
        // #1457: pages whose JP2 LoC holds cut short were never exported.
        let base = [
            "usnm-boinc",
            "claim",
            "dead-letter",
            "--handoff-url",
            "h",
            "--queue-url",
            "q",
        ];
        let cli = Cli::try_parse_from(
            [
                &base[..],
                &["--source-truncated", "a", "--source-truncated", "b"],
            ]
            .concat(),
        )
        .unwrap();
        let Commands::Claim(ClaimCommands::DeadLetter {
            jobs,
            source_truncated,
            ..
        }) = cli.command
        else {
            panic!("expected claim dead-letter");
        };
        assert_eq!(
            (jobs.len(), source_truncated),
            (0, vec!["a".into(), "b".into()])
        );
        for extra in [
            &["--source-truncated", "a", "--job", "j"][..],
            &[
                "--source-truncated",
                "a",
                "--supersedes-failed-job",
                "j",
                "--curated-url",
                "c",
            ],
            &[],
        ] {
            assert!(
                Cli::try_parse_from([&base[..], extra].concat()).is_err(),
                "{extra:?}"
            );
        }
    }
}

#[cfg(test)]
mod claim_renew_cli_tests {
    use super::*;
    use usnm_boinc::claim::cli::ClaimCommands;

    #[test]
    fn claim_renew_takes_named_flags_and_a_lease_of_1_to_168_hours() {
        let base = [
            "usnm-boinc",
            "claim",
            "renew",
            "--handoff-url",
            "h",
            "--queue-url",
            "q",
            "--summary",
            "s.json",
            "--nonce",
            "n",
            "--claim",
            "a:b",
            "--claim",
            "c:d:e",
        ];
        let args = [&base[..], &["--lease-hours", "36"]].concat();
        let cli = Cli::try_parse_from(args).unwrap();
        let Commands::Claim(ClaimCommands::Renew {
            claims,
            lease_hours,
            ..
        }) = cli.command
        else {
            panic!("expected claim renew");
        };
        assert_eq!(
            (claims, lease_hours),
            (vec!["a:b".into(), "c:d:e".into()], 36)
        );
        for bad in [
            &["--lease-hours", "0"][..],
            &["--lease-hours", "169"],
            &[],
            &["--lease-hours", "36", "extra"],
        ] {
            assert!(
                Cli::try_parse_from([&base[..], bad].concat()).is_err(),
                "{bad:?}"
            );
        }
    }
}

#[cfg(test)]
mod qwen_runtime_tests {
    use super::*;
    use usnm_boinc::qwen::cli::QwenCommands;

    #[test]
    fn staged_gpu_jobs_allow_four_hours_unless_explicitly_bounded() {
        let args = [
            "usnm-boinc",
            "qwen",
            "stage",
            "--quality-root",
            "quality",
            "--root",
            "qwen",
            "--engine-image",
            "sha256:image",
            "--engine-llama",
            "sha256:llama",
            "--engine-weights",
            "sha256:weights",
        ];
        for override_secs in [None, Some("1800")] {
            let mut command = args.to_vec();
            if let Some(value) = override_secs {
                command.extend(["--gpu-timeout-secs", value]);
            }
            let cli = Cli::try_parse_from(command).unwrap();
            let Commands::Qwen(QwenCommands::Stage {
                gpu_timeout_secs,
                cpu_timeout_secs,
                ..
            }) = cli.command
            else {
                panic!("expected Qwen staging command");
            };
            assert_eq!(
                gpu_timeout_secs,
                if override_secs.is_some() {
                    1800
                } else {
                    14_400
                }
            );
            assert_eq!(cpu_timeout_secs, 7200);
        }
    }
}

#[cfg(test)]
mod page_deadline_tests {
    use super::*;

    #[test]
    fn a_retry_deadline_outside_1_to_3600_is_refused_as_it_is_parsed() {
        let retry = [
            "usnm-boinc",
            "retry",
            "--root",
            "r",
            "--spool",
            "s",
            "--job",
            "j",
            "--expected-error-mask",
            "2",
            "--app-version-num",
            "1",
            "--image",
            "sha256:image",
            "--reviewed-reason",
            "timed out",
            "--handoff-url",
            "h",
            "--curated-url",
            "c",
            "--reference-url",
            "f",
            "--state-file",
            "state.json",
        ];
        let deadline_retry = [
            "usnm-boinc",
            "claim",
            "deadline-retry",
            "--handoff-url",
            "h",
            "--curated-url",
            "c",
            "--supersedes-failed-job",
            "j",
        ];
        for args in [&retry[..], &deadline_retry[..]] {
            for (value, ok) in [("1", true), ("3600", true), ("0", false), ("3601", false)] {
                let mut command = args.to_vec();
                command.extend(["--timeout-secs", value]);
                match Cli::try_parse_from(command) {
                    Ok(_) => assert!(ok, "{} took --timeout-secs {value}", args[1]),
                    Err(error) => {
                        assert!(!ok, "{} refused --timeout-secs {value}: {error}", args[1]);
                        assert_eq!(error.kind(), clap::error::ErrorKind::ValueValidation);
                    }
                }
            }
        }
    }
}

#[cfg(test)]
mod migrate_cli_tests {
    use super::*;

    #[test]
    fn the_migration_commands_take_named_flags() {
        let cli = Cli::try_parse_from([
            "usnm-boinc",
            "docs-migrate",
            "--from",
            "https://a.documents.azure.com/",
            "--to",
            "postgres://h/usnm_state?user=u",
            "--container",
            "batches",
            "--container",
            "ops",
            "--verify",
        ])
        .unwrap();
        let Commands::DocsMigrate(args) = cli.command else {
            panic!("expected docs-migrate");
        };
        assert_eq!(args.containers, ["batches", "ops"]);
        assert!(args.verify);
        assert_eq!((args.page_size, args.max_ru_per_sec), (100, 200.0));

        let cli = Cli::try_parse_from([
            "usnm-boinc",
            "queue-move",
            "--from",
            "https://a.queue.core.windows.net/ocr-bulk",
            "--to",
            "postgres://h/usnm_queue?user=u&queue=ocr-bulk",
            "--max",
            "10",
            "--dry-run",
        ])
        .unwrap();
        let Commands::QueueMove(args) = cli.command else {
            panic!("expected queue-move");
        };
        assert_eq!(
            (args.max, args.dry_run, args.concurrency),
            (Some(10), true, 4)
        );
        // No positional arguments.
        assert!(Cli::try_parse_from(["usnm-boinc", "queue-move", "a", "b"]).is_err());
    }
}
