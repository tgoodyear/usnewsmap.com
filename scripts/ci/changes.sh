#!/usr/bin/env bash
# Which parts of CI a change needs, as step outputs rust/web/image/e2e/fixtures/
# ops/code/markdown/ocr_worker/page_language=true|false (ocr_worker: the OCR
# worker's EL9 build, its Tesseract image and, on main, its release;
# page_language: the page-language detector's test on text of known
# language; code: anything but
# documentation changed, so the infrastructure checks and the shared-key scan run; markdown: a Markdown
# file changed, so Prettier checks its format), and provision=true|false:
# whether it changes the Azure stack beyond what a deploy applies (the API
# image and infra/quickwit/searcher.yaml, which scripts/ci/roll-api.sh
# applies), so scripts/azure/provision.sh must run. Documentation (Markdown
# anywhere, and docs/ except the executable GPU-study scripts) counts for no
# output but markdown: a change to it alone runs only the Markdown format check.
# ocr_gold: the OCR gold set (scripts/ocr-survey/, fixtures/ocr-gold/, and the
# Rust scorer's golden files that gold.py writes), whose unit tests and golden
# check run in the infra job. Most fixtures/ocr-gold/ files count for none
# of rust/quickwit/web/image/fixtures. The v1 lock is embedded in the Rust
# mirror CLI, and it and reviewed selections also build the bridge.
# edge: the Cloudflare fallback Worker (edge/fallback-worker/: JavaScript, its Wrangler config
# and deploy script), whose job runs its node:test tests and shellchecks the script (ADR-0027, #1098),
# the BOINC dashboard feed Worker (edge/boinc-feed/: JavaScript, fixtures and Wrangler config)
# the validator Container's Worker (edge/validator-container/) and the open reading test (edge/bench/),
# whose node:test tests run in the same job.
# check: check.usnewsmap.com (edge/check/: its Worker, page, language configurations, scripts and
# task-building tools; #1620), whose job tests, lints and dry-run builds them.
# boinc_pages: the BOINC project's own web pages (boinc/project/html/), which
# only need a PHP syntax check; a change to them alone runs nothing else, except under
# html/ops/ (a daily task), which contrib checks too.
# contrib: the hosting for the stock BOINC server (boinc/: shell,
# XML and Bicep; ADR-0019), which no other job builds.
# Everything runs for a default workflow_dispatch (scripts/azure/bootstrap.sh dispatches ci
# to publish images), for a change to the workflows themselves, and whenever
# the changed files can't be worked out; everything but ops, which runs only
# when its own files change (the snapshots, the index history, their schemas,
# checkers and writers, its requirements, or ci.yml, which defines the job).
# quickwit_parity / quickwit_pipeline: what each Quickwit test builds or loads:
# the workspace crates their tests and fixture generators depend on (from cargo metadata), the
# workspace manifest and lock file only when the packages Cargo resolves for
# those crates change, and the fixtures, index configs and Quickwit scripts.
# quickwit is their union, gating the required aggregate; quickwit_suites is
# the selected-suite JSON matrix, so an unrelated suite never starts.
# image and e2e are narrowed the same way: image for the workspace crates
# usnm-api (docker/Dockerfile.api) and usnm-ingest (docker/Dockerfile.ingest) build, e2e (the web
# end-to-end job) for those usnm-api builds, the API that
# scripts/ci/start-api-fixtures.sh starts. A crate outside a closure (the BOINC
# or OCR survey crates, say) runs neither.
# The infra job (code) checks the workbook definitions, so any change to
# infra/workbooks/ runs it; infra/workbooks/boinc.json, which the BOINC stack
# loads, also runs contrib, which builds that stack.
# infra: what the infra job's Bicep, naming, workbook and script-test steps read.
# `code` still runs that job's shared-key and named-argument scans over every
# crate; `infra` alone runs the rest. It is false for a change confined to
# files none of those steps name (test_changes.py checks that): src/ and tests/
# of the dashboard crate, the API's site presentation (src/site.rs and
# src/site/), and web/ but for web/public/, web/src/examples.json and shell
# scripts, which scripts read.
# queue: the live PostgreSQL + pgmq job: the crates usnm-store, usnm-state, usnm-ocr-worker and
# usnm-controller depend on, and the schemas and fixtures of the queue and quality databases.
# images: the image job's matrix, a JSON list. A pull request builds only the
# images whose own inputs changed (image_api, image_ingest, image_ja_ocr below);
# main and a dispatch build all three whenever `image`, as `publish` pushes all three.
# ocr_worker, ocr_dash: the OCR worker's and the LAN dashboard's EL9 build.
# ocr_worker also runs the RHEL 10 and Tesseract image check. On main, either
# one runs the release job, whose release holds both binaries.
# boinc_worker, boinc_qwen, boinc_ndlocr, boinc_native, boinc_ocr_native,
# ocr_dashboard: the BOINC worker image workflows, the native BOINC apps'
# builds on five targets and the dashboard's static build, which ci.yml calls
# as reusable workflows when these outputs are true (#1585). They run for what each builds, not for
# anything under crates/: a crate counts when it is in the closure of what the
# image or binary builds (normal and build dependencies from cargo metadata,
# plus the roots' own dev-dependencies for what builds examples or runs
# tests), the files those crates embed with include_str!/include_bytes!
# count, and the workspace manifest and lock file count only when the packages
# Cargo resolves for the roots change or the manifest's other settings do.
# Files the image's own recipe reads are listed below. ci.yml's `changes` job is the only
# filter: those workflows have no `paths:` of their own.
# A pull request builds the three BOINC worker images (boinc_worker, boinc_qwen,
# boinc_ndlocr) only for their own recipe: the files listed below,
# their workflow and build action. A change that reaches them only through the
# crates (a crate in the closure, a file the crates embed elsewhere, what Cargo
# resolves) builds them once on main, after the merge, which a manual publish
# from main rebuilds anyway (#1585). The native apps and the dashboard keep
# the crate closure on pull requests too.
# boinc_worker_arches: the worker's architectures, as a JSON list. A pull
# request builds amd64 alone unless the worker's recipe changed (its
# Containerfile, the engine's Containerfile, the apt bases' lock or the script
# that reads it, .dockerignore, its workflow or build action); main builds both (#1585).
# boinc_qwen_models: the Qwen models the image workflow's check job builds, as
# a JSON list (#1585). The two share the usnm-boinc build stage and differ only
# in their weights, so a change that reaches only that stage (crates, the files
# they embed elsewhere, the toolchain, .dockerignore) builds the first, on main
# and on a pull request. A change to the image's own directory or scripts, to
# its workflow or build action, and a run of everything build both, as
# publishing does.
set -euo pipefail
out=${GITHUB_OUTPUT:-/dev/stdout}
# Known only once the changed files are; "run everything" keeps them.
provision=false
ops=false
forced=
all() {
  printf 'rust=true\nquickwit=true\nquickwit_parity=true\nquickwit_pipeline=true\nquickwit_suites=["parity","pipeline"]\nweb=true\nimage=true\ne2e=true\nfixtures=true\nops=%s\ncode=true\nmarkdown=true\nprovision=%s\nocr_worker=true\nocr_dash=true\nocr_dashboard=true\nboinc_worker=true\nboinc_qwen=true\nboinc_ndlocr=true\nboinc_native=true\nboinc_ocr_native=true\ninfra=true\npage_language=true\ncontrib=true\nocr_gold=true\nboinc_pages=true\nedge=true\ncheck=true\nqueue=true\nimages=["api","ingest","ja-ocr"]\nboinc_qwen_models=["2b","8b"]\nboinc_worker_arches=["amd64","arm64"]\n' "$ops" "$provision" >> "$out"
  echo "running everything: $1"
  exit 0
}
if [ "${GITHUB_EVENT_NAME:-}" = workflow_dispatch ]; then
  case "${CI_SCOPE:-full}" in
    full) all "full workflow dispatch" ;;
    ocr-worker)
      [ "${GITHUB_REF:-}" = refs/heads/main ] || {
        echo "ocr-worker publication scope requires refs/heads/main" >&2
        exit 1
      }
      for part in rust quickwit quickwit_parity quickwit_pipeline web image e2e fixtures ops code markdown provision ocr_worker ocr_dash ocr_dashboard boinc_worker boinc_qwen boinc_ndlocr boinc_native boinc_ocr_native infra page_language contrib ocr_gold boinc_pages edge check queue; do
        case "$part" in rust|queue|ocr_worker) value=true ;; *) value=false ;; esac
        printf '%s=%s\n' "$part" "$value" >> "$out"
      done
      printf '%s\n' 'quickwit_suites=[]' 'images=[]' 'boinc_qwen_models=[]' 'boinc_worker_arches=[]' >> "$out"
      echo "OCR worker checks and attested release only; no application rollout"
      exit 0
      ;;
    *) echo "unknown workflow dispatch scope: $CI_SCOPE" >&2; exit 1 ;;
  esac
fi
case "${GITHUB_EVENT_NAME:-}" in
  pull_request) range="origin/$GITHUB_BASE_REF...HEAD" ;;
  push)
    before=${BEFORE_SHA:-}
    [ -n "$before" ] && ! [[ $before =~ ^0+$ ]] || all "no previous commit"
    # Two dots: the trees before and after the push (a force push included).
    range="$before..$GITHUB_SHA"
    ;;
  *) all "event ${GITHUB_EVENT_NAME:-unknown}" ;;
esac
# Both sides of a rename: a source file moved under docs/ is still a removal
# the checks must see.
files=$(git diff --name-only --no-renames "$range") || all "git diff failed for $range"
[ -n "$files" ] || all "no changed files found"
echo "$files" | sed 's/^/changed: /'
# Prettier formats Markdown anywhere (.prettierrc.json, .prettierignore).
if grep -Eq '\.md$' <<< "$files"; then markdown=true; else markdown=false; fi
# Documentation is only read, except the executable GPU-study scripts, which
# have regression tests in scripts/ci/. No README is compiled into an image.
files=$(awk '!/\.md$/ && ($0 !~ /^docs\// || $0 ~ /^docs\/reports\/2026-11-gpu-studies\/scripts\/.*\.(py|sh)$/)' <<< "$files")
if grep -Eq '^boinc/project/html/' <<< "$files"; then boinc_pages=true; else boinc_pages=false; fi
# html/ops/ holds a daily task, not a page: the server image checks run it, so it stays in contrib.
files=$(awk '!/^boinc\/project\/html\// || /^boinc\/project\/html\/ops\//' <<< "$files")
# has LIST REGEX: whether a line of LIST matches, as `grep -Eq` says. A short list, which most
# changes are, is matched here: this script asks about a hundred times, and starting a grep for each
# took most of its time. A long one goes to grep, which compiles the expression once for all lines.
# test_changes.py checks that the two agree on every expression here.
has() {
  local line
  [ -n "$1" ] || return 1
  if [ "${#1}" -gt 1000 ]; then
    grep -Eq "$2" <<< "$1"
    return
  fi
  while IFS= read -r line; do
    if [[ $line =~ $2 ]]; then return 0; fi
  done <<< "$1"
  return 1
}
matches() { has "$files" "$1"; }
# Gold fixtures are excluded from application/image rules. The embedded v1 lock
# is considered separately for Rust below, and for BOINC's contrib checks.
built=$(grep -Ev '^fixtures/ocr-gold/' <<< "$files" || true)
matches_built() { has "$built" "$1"; }
# infra/quickwit/ holds the index configs (read by the ingest image) and the
# searcher config (applied on deploy). Everything else under infra/ needs a
# provision, an environment's committed settings (infra/env/) included.
if [ -n "$files" ] && grep -E '^infra/' <<< "$files" | grep -Evq '^infra/quickwit/'; then
  provision=true
fi
# The index version snapshots and the index history must match their schemas
# (and what writes them); azure/searches.sh's date-span summary has its tests there too.
matches '^(ops/version-snapshots/|ops/index-history(\.schema)?\.json$|scripts/(ops/(check-version-snapshots|test_check_version_snapshots|compare-versions|check-index-history|test_check_index_history|reconstruct-index-history)|azure/test_date_spans)\.py$|scripts/lib/date-spans\.jq$|scripts/ci/requirements-ops\.txt$)' && ops=true
# Another workflow or dependabot.yml defines no job here. An edit to ci.yml
# outside a job (triggers, env) or to the changes job runs everything; an edit
# inside other jobs forces just the flags those jobs' `if:` lines read.
matches '^\.github/workflows/ci\.yml$' && {
  lines=$(mktemp)
  forced=$(git diff -U0 "$range" -- .github/workflows/ci.yml | awk '
    /^@@/ { split($3, a, ","); start = substr(a[1], 2) + 0; n = (a[2] == "" ? 1 : a[2] + 0)
            for (i = 0; i < n; i++) changed[start + i] = 1; if (n == 0) changed[start] = 1; next }
    END { for (l in changed) print l }' | sort -n > "$lines"
    awk -v list="$lines" '
      BEGIN { while ((getline l < list) > 0) hit[l] = 1 }
      /^jobs:/ { injobs = 1; next }
      !injobs { if (hit[NR]) print "ALL"; next }
      /^  [a-z0-9_-]+:$/ { job = $1; if (job == "changes:") job = "ALL"; hitjob[job] = hitjob[job] || hit[NR]; cur = job; next }
      { if (hit[NR]) hitjob[cur] = 1
        while (match($0, /outputs\.[a-z0-9_]+/)) { flags[cur] = flags[cur] " " substr($0, RSTART + 8, RLENGTH - 8); $0 = substr($0, RSTART + RLENGTH) } }
      END { for (j in hitjob) if (hitjob[j]) { if (j == "ALL") print "ALL"; else print flags[j] } }' .github/workflows/ci.yml | tr -s ' \n' ' ')
  rm -f "$lines"
  case " $forced " in *" ALL "*) ops=true; all "workflow changed" ;; esac
  for flag in markdown ops provision boinc_pages; do
    if [[ " $forced " == *" $flag "* ]]; then printf -v "$flag" true; fi
  done
  echo "workflow jobs changed, forcing:$forced"
}
# A workflow, or the composite action it builds with, is an input of its own
# job: editing it runs that job and no other. The first argument may name more
# than one output: an edit to the Qwen workflow builds every model.
workflow_input() {
  local re="^\.github/(workflows/$2\.yml$"
  [ -z "${3:-}" ] || re="$re|actions/$3/"
  if matches "$re)"; then forced="$forced $1"; fi
}
workflow_input "boinc_worker boinc_worker_arm64" boinc-worker boinc-worker-build
workflow_input "boinc_qwen boinc_qwen_8b" boinc-qwen boinc-qwen-build
workflow_input boinc_ndlocr boinc-ndlocr-lite
workflow_input boinc_native boinc-quality-native
workflow_input boinc_ocr_native boinc-ocr-native
workflow_input ocr_dashboard ocr-dashboard
# The composite actions ci.yml's jobs call are steps of those jobs, as if written in ci.yml:
# editing one runs the jobs that call it, by the flags their `if:` lines read
# (test_changes.py checks this list against ci.yml).
action_input() {
  local action=$1; shift
  if matches "^\.github/actions/$action/"; then forced="$forced $*"; fi
}
action_input setup-rust rust queue quickwit page_language ocr_worker ocr_dash e2e
action_input setup-node-web web e2e
action_input build-check-image image contrib
# Workflow files are settled above; they are not code for the file rules below.
files=$(grep -Ev '^\.github/' <<< "$files" || true)
# The Rust build and tests: the crates, the files compiled into binaries
# (index config, place overrides, the example searches the API warms, the
# reconstructed index history), the fixtures the tests read, and the Python
# metric the damage port is checked against (its tables, its word lists and
# their sha256).
rust_files='^(ocr/engines/engines\.toml$|ocr/engines/(xiaomi|claude)-languages\.toml$|ocr/engines/tesseract/models\.lock$|ocr/models/chr-phoenix/SHA256SUMS$|ocr/qe/resources\.lock\.json$|rust-toolchain\.toml$|fixtures/|ocr/contract/|infra/quickwit/|catalog/|web/src/examples\.json$|ops/index-history\.json$|ocr/ja-ocr/damage_v2\.py$|ocr/ja-ocr/wordlists/|scripts/dev/quickwit-fixtures\.sh)'
# usnm-api's tests check web/index.html.
rust="^(crates/|Cargo\.(toml|lock)$|ocr/engines/engines\.toml$|ocr/routing/|web/index\.html$)|$rust_files"
# The Quickwit job (parity against a real searcher, a release into a real
# writer) runs `cargo test -p usnm-search --test quickwit_parity` and
# `cargo test -p usnm-ingest --test pipeline`: the files those tests load
# here, plus (below) the workspace crates they build and the dependencies
# Cargo resolves for them. Not catalog/, web/src/examples.json,
# ops/index-history.json or other CI scripts, which the rust job's own tests
# cover; editing them doesn't change what Quickwit is asked to do. The job
# targets only these integration tests; tests in crates that are merely
# dependencies (such as usnm-api) are not built or run. The ingest pipeline
# target is a module tree, not a single pipeline.rs file. Its API calls load
# RefData and assemble status sources; they do not serve the site. Parity's
# setup also runs core/ingest examples, but those do not call the API. Their
# normal/build source closure excludes ingest's API dev-dependency; resolution
# still includes dev-dependencies, which Cargo builds for examples.
quickwit_common='^(rust-toolchain\.toml$|fixtures/|infra/quickwit/|scripts/dev/(quickwit-fixtures\.sh|free_port\.py)$|scripts/ci/(install-quickwit\.sh|rust-test-times\.py)$)'
# shellcheck disable=SC2034 # read by name through ${!part}
quickwit_parity="$quickwit_common|^crates/usnm-search/tests/quickwit_parity\.rs$"
# shellcheck disable=SC2034 # read by name through ${!part}
quickwit_pipeline="$quickwit_common|^crates/usnm-ingest/tests/pipeline/"
# The web job also checks the format, so Prettier's config counts.
web='^(web/|catalog/sources\.toml$|ocr/engines/engines\.toml$|ocr/engines/tesseract/models\.lock$|fixtures/|scripts/ci/(web-e2e|start-api-fixtures)\.sh$|\.prettier(rc\.json|ignore)$)'
# The Quickwit pin is the ingest image's base, so a new one republishes it.
# Crates count for these two below, by closure.
# shellcheck disable=SC2034 # read by name through ${!part}
e2e="$rust_files|$web"
# shellcheck disable=SC2034 # read by name through ${!part}
image="$rust_files|^(web/|ocr/ja-ocr/|docker/|\.dockerignore$|infra/quickwit-image\.json$|scripts/data/build-page-language-words\.py$|scripts/ci/(check-(api|ingest|ja-ocr)-image|quickwit-image|roll-api|head-of-main|indexnow)\.sh$)"
# What each image's build and smoke test read, for a pull request's matrix. Crates count by
# what a release build of the image's root compiles (narrow_release, below), so usnm-ingest's
# dev-dependency on usnm-api doesn't rebuild the ingest image for an API change. The Japanese
# OCR image is Python; its tests also read usnm-core's page-language word list and parity
# fixtures, and the script that writes the list.
# shellcheck disable=SC2034 # read by name through ${!part}
image_api="$rust_files|^(web/|docker/Dockerfile\.api$|\.dockerignore$|scripts/ci/check-api-image\.sh$)"
# shellcheck disable=SC2034 # read by name through ${!part}
image_ingest="$rust_files|^(docker/Dockerfile\.ingest$|\.dockerignore$|infra/quickwit-image\.json$|scripts/ci/check-ingest-image\.sh$)"
# shellcheck disable=SC2034 # read by name through ${!part}
image_ja_ocr='^(docker/Dockerfile\.ja-ocr$|\.dockerignore$|ocr/ja-ocr/|scripts/ci/check-ja-ocr-image\.sh$|scripts/data/build-page-language-words\.py$|crates/usnm-core/(data/page-language-words\.txt|tests/data/(damage|page-language)-parity\.jsonl\.zst)$)'
# The BOINC integration tests execute this wrapper at run time. Its changes
# need the Rust tests, but it is not an input to the serving/ingest images above. So do changes
# to the released workers' list and the script that runs the tests' jobs in them, and to the tick,
# whose configuration digest usnm-controller's tests compare with their own, and to the cases the
# scheduler, PHP, Python and Rust share for which batches a class takes.
rust="$rust|^boinc/images/server/bridge-job\.sh$|^boinc/scripts/(batch_scheduler\.py|batch-rule-cases\.json)$|^boinc/project/served-ocr-workers\.json$|^scripts/ci/(rust-test-times|released-workers)\.py$|^\.config/nextest\.toml$"
# The queue job: usnm-store and usnm-state (by closure, below) against PostgreSQL + pgmq, with
# the queue's schema and fixture (#967) and the OCR-quality results database's schema and
# loader (#962), usnm-ocr-worker's fetch queue and page-text table against their schemas (#1413,
# #1907), usnm-controller's job table against its own, and usnm-ocr-local's page table. No crate
# reads these scripts, so they are not the rust job's.
# shellcheck disable=SC2034 # read by name through ${!part}
queue='^(rust-toolchain\.toml$|scripts/onprem/(queue|quality|fetch|page-text)/|crates/usnm-ocr-local/)'
# The profile lock and the NDLOCR-Lite pins it hashes: `routes check`'s
# tests read them (#1481).
rust="$rust|^ocr/engines/(profiles|ndlocr-lite/models)\.lock$"
# The synthetic corpus must match its generator.
# shellcheck disable=SC2034 # read by name through ${!part}
fixtures='^fixtures/'
# The OCR worker's EL9 build, RHEL 10 check and release, and the LAN dashboard's
# EL9 build. The crates each builds are a closure (narrow_release, below); what
# is listed here is what is not a crate: the Tesseract image, the catalog and
# routes the worker reads, the toolchain and the release script. The dashboard
# shares the release but not the engine: it reads the engine catalog, the
# Tesseract models lock and the routes only through the worker crate it links.
# shellcheck disable=SC2034 # read by name through ${!part}
ocr_worker='^(ocr/engines/tesseract/|ocr/engines/engines\.toml$|ocr/routing/|ocr/contract/fixtures/|rust-toolchain\.toml$|scripts/ci/(ocr-worker-release\.sh|tesseract-base\.sh|ocr-engine-cgroup-smoke\.py|ocr-engine-contract/.*)$)'
ocr_dash='^(ocr/engines/engines\.toml$|ocr/engines/tesseract/models\.lock$|rust-toolchain\.toml$)'
# ocr-dashboard.yml builds the same binary for musl, from the same inputs.
# shellcheck disable=SC2034 # read by name through ${!part}
ocr_dashboard=$ocr_dash
# The BOINC worker images (.github/workflows/boinc-*.yml) build usnm-boinc from
# the checkout (COPY . .), so what each one adds to the crates is its own
# Containerfile, its smoke tests and what they download or pin. The worker and
# NDLOCR images also build usnm-boinc's examples (narrow_examples). Both builds also run
# their image under the wrapper that volunteers get (check-ocr-image.sh), so what makes that wrapper
# and that check runs them too.
# shellcheck disable=SC2034 # read by name through ${!part}
boinc_worker='^(ocr/engines/tesseract/|ocr/engines/engines\.toml$|boinc/apps/(Containerfile|job\.toml)$|boinc/images/(ci\.hcl|base/Containerfile)$|boinc/scripts/((smoke-worker|check_ocr_image|check_old_podman|check_wrapper_suspend|native_test_bundle|patch-wrapper-[a-z-]+)\.py|check-ocr-image\.sh)$|scripts/ci/tesseract-base\.sh$|rust-toolchain\.toml$|\.dockerignore$)'
# The Qwen image also reads its pinned apt base with scripts/ci/apt-base.sh and installs it with
# boinc/apps/apt-ubuntu-snapshot.sh (#1683).
# shellcheck disable=SC2034 # read by name through ${!part}
boinc_qwen='^(boinc/apps/qwen/|boinc/apps/apt-ubuntu-snapshot\.sh$|scripts/ci/apt-base\.sh$|boinc/scripts/qwen_(disk|cold_cache)\.py$|rust-toolchain\.toml$|\.dockerignore$)'
# What sets the second Qwen model (8b) apart from the first, so a pull request builds it too
# (#1585): the image's own directory, whose pins usnm-boinc also embeds (the Qwen weights and disk
# policy), and the scripts that check each Qwen payload. Crates, the files they embed elsewhere,
# the toolchain and .dockerignore reach only the build stage and context the two share.
# shellcheck disable=SC2034 # read by name through ${!part}
boinc_qwen_8b='^(boinc/apps/qwen/|boinc/scripts/qwen_(disk|cold_cache)\.py$)'
# What the worker's arm64 build reads that amd64's doesn't already check: the two Containerfiles,
# whose bases and Rust image differ by architecture, the pinned apt bases, one per architecture,
# and the script that reads them (#1681), and the build context's filter (#1585).
# shellcheck disable=SC2034 # read by name through ${!part}
boinc_worker_arm64='^(boinc/apps/Containerfile$|ocr/engines/tesseract/(Containerfile|base\.lock)$|scripts/ci/tesseract-base\.sh$|\.dockerignore$)'
# shellcheck disable=SC2034 # read by name through ${!part}
boinc_ndlocr='^(ocr/engines/ndlocr-lite/|boinc/apps/ndlocr-lite/|boinc/images/(ci\.hcl|base/Containerfile)$|boinc/scripts/((smoke-ndlocr(-worker)?|check_ndlocr_image|check_ocr_image|check_old_podman|check_wrapper_suspend|native_test_bundle|patch-wrapper-[a-z-]+)\.py|check-ocr-image\.sh)$|ocr/ja-ocr/(testdata/|alto\.py$|jaocr\.py$|undigitized\.py$)|rust-toolchain\.toml$|\.dockerignore$)'
# The native apps (boinc-quality-native.yml) build usnm-quality-app and
# usnm-qwen-app and test those and the two crates they share with the engines;
# usnm-ocr-contract's tests read the v1 contract files. The Linux NVIDIA 2B release inputs
# are assembled by qwen_vulkan_bundle.py within the disk policy's bundle bound and checked
# against the 6 GB release's runtime (#1234).
# shellcheck disable=SC2034 # read by name through ${!part}
boinc_native='^(ocr/contract/|boinc/apps/qwen/(amd-device-map\.cpp|disk-policy\.json|libgomp\.lock)$|boinc/apps/qwen/licenses/|boinc/scripts/(test_amd_device_map\.py|patch_amd_vulkan_identity\.py|build_amd_vulkan_runtime\.ps1|(test_)?qwen_vulkan_bundle\.py|qwen_variants\.toml)$|boinc/infra/boinc/releases/prod-onprem-usnm_qwen-nvidia_vulkan_6gb_8b\.json$|rust-toolchain\.toml$)'
# The native OCR app (boinc-ocr-native.yml) builds usnm-ocr-app and the static Tesseract,
# fetches the locked models for its smoke test, and checks and stages the build as a release
# would, against the container engine's version.
# shellcheck disable=SC2034 # read by name through ${!part}
boinc_ocr_native='^(boinc/apps/native/|boinc/scripts/(smoke-native-ocr\.(sh|ps1)|check-native-ocr-build\.py|compare-native-builds\.py|install\.py)$|scripts/ci/apt-base\.sh$|scripts/ci/fetch-tesseract-models\.sh$|boinc/images/appver/check_appver\.py$|ocr/engines/tesseract/(models\.lock|Containerfile)$|rust-toolchain\.toml$|\.dockerignore$)'
# The page-language detector's test on text of known language (05 §5.5.8):
# the detector, its word lists and the language table it reads them by, its
# crate's manifest and the lock file, the samples and their test, and the
# scripts that write the lists and the samples.
# shellcheck disable=SC2034 # read by name through ${!part}
page_language='^(crates/usnm-core/src/page_language/|crates/usnm-core/src/lang\.rs$|crates/usnm-core/data/page-language-words\.txt$|crates/usnm-core/Cargo\.toml$|Cargo\.lock$|crates/usnm-core/tests/page_language_samples\.rs$|fixtures/page-language/|scripts/data/(page-language-samples|build-page-language-words)\.py$)'
# The BOINC server hosting: its scripts, templates and Bicep (its Markdown counts as
# documentation, above), and the workflow, which matches earlier.
# shellcheck disable=SC2034 # read by name through ${!part}
contrib='^(boinc/|web/public/\.well-known/|fixtures/ocr-gold/(selections/|bundle-v[12]\.lock\.json$)|scripts/ocr-survey/transcription\.py$|infra/workbooks/boinc\.json$|crates/usnm-boinc/|scripts/ci/(check-boinc-server-image|registry-retry)\.sh$)'
# shellcheck disable=SC2034 # read by name through ${!part}
ocr_gold='^(scripts/ocr-survey/|fixtures/ocr-gold/|crates/usnm-ocr-survey/tests/golden/)'
# The fallback Worker, the BOINC dashboard feed and mail Workers and the open reading test: their source, tests, fixtures, Wrangler
# configs and deploy script (their READMEs count as documentation, above).
# shellcheck disable=SC2034 # read by name through ${!part}
edge='^edge/(fallback-worker|boinc-feed|boinc-mail|validator-container|bench)/'
# check.usnewsmap.com: everything under edge/check/ but its Markdown.
# shellcheck disable=SC2034 # read by name through ${!part}
check='^edge/check/'
# The workspace's `cargo metadata`, read once for every closure helper below. The closures run in
# subshells, which couldn't pass a copy read on first use back, so it is read before the first
# `narrow`. Only the fields the helpers use are kept, a tenth of the text, as each helper parses it
# again. Empty when cargo can't say: the helpers then fail, and the part runs.
workspace_metadata=
read_workspace_metadata() {
  workspace_metadata=$(cargo metadata --format-version 1 --no-deps --offline | jq -c '
    {packages: [.packages[] | {name, manifest_path,
      dependencies: [.dependencies[] | select(.path) | {name, path, kind}]}]}') || workspace_metadata=
}
# closure_crates ROOT...: the directories of the workspace crates the roots
# depend on, directly or not (normal, build and dev dependencies: path
# dependencies in their manifests), from cargo metadata, so a new dependency
# can't leave the list stale.
closure_crates() {
  [ -n "$workspace_metadata" ] || return 1
  jq -r --arg root "$PWD/" --args '
    (.packages | map({key: .name, value: .}) | from_entries) as $p
    | def close: . as $s | ([$s[], ($s[] | $p[.].dependencies[] | select(.path) | .name)] | unique) as $n
        | if $n == $s then $s else $n | close end;
    $ARGS.positional | close | .[] | $p[.].manifest_path | ltrimstr($root) | rtrimstr("Cargo.toml")' "$@" <<< "$workspace_metadata"
}
# closure_build_crates DEV ROOT...: the directories of the workspace crates a
# build of the roots compiles: the roots and their normal and build
# dependencies, transitively, as `cargo build` follows them. A dev-dependency
# of a dependency is never built, so the worker's dev-dependency on the ingest
# crate doesn't make the dashboard's binary depend on it. DEV=true adds the
# roots' own dev-dependencies (a build of their examples compiles them).
closure_build_crates() {
  local dev=$1; shift
  [ -n "$workspace_metadata" ] || return 1
  jq -r --arg root "$PWD/" --argjson dev "$dev" --args '
    (.packages | map({key: .name, value: .}) | from_entries) as $p
    | def build_deps: map($p[.].dependencies[] | select(.path and .kind != "dev") | .name);
      def close: . as $s | (($s + ($s | build_deps)) | unique) as $n
        | if $n == $s then $s else $n | close end;
    $ARGS.positional as $r
    | (if $dev then $r + ($r | map($p[.].dependencies[] | select(.path) | .name)) else $r end | unique) | close
    | .[] | $p[.].manifest_path | ltrimstr($root) | rtrimstr("Cargo.toml")' "$@" <<< "$workspace_metadata"
}
# read_workspace_embeds: what every workspace crate embeds in its binaries with include_str! or
# include_bytes! (a literal path, relative to the file naming it, in src/, examples/ or build.rs),
# one FILE//EMBEDDED per line, EMBEDDED as a regular expression. Read once, like the metadata: ten
# closures overlap, and a scan for each one is slow. No path from find holds
# "//". Tests and their fixtures are not built. embeds_listed stays false when the scan fails.
workspace_embeds=
embeds_listed=false
read_workspace_embeds() {
  local all dir sub paths=()
  [ -n "$workspace_metadata" ] || return 0
  all=$(jq -r --arg root "$PWD/" '.packages[].manifest_path | ltrimstr($root) | rtrimstr("Cargo.toml")' \
    <<< "$workspace_metadata") || return 0
  while IFS= read -r dir; do
    [ -d "$dir" ] || continue
    for sub in src examples build.rs; do
      [ ! -e "$dir$sub" ] || paths+=("$dir$sub")
    done
  done <<< "$all"
  if [ "${#paths[@]}" -gt 0 ]; then
    workspace_embeds=$(find "${paths[@]}" -name '*.rs' -type f -exec perl -0777 -ne '
      use File::Basename;
      while (/\binclude_(?:str|bytes)!\s*\(\s*"([^"]+)"/g) {
        my @p;
        for (split m{/}, dirname($ARGV) . "/" . $1) {
          next if $_ eq "" or $_ eq ".";
          if ($_ eq "..") { pop @p } else { push @p, $_ }
        }
        (my $path = join("/", @p)) =~ s/[][\\.*^\$()+?{|]/\\$&/g;
        print "$ARGV//^$path\$\n";
      }' {} +) || return 0
  fi
  embeds_listed=true
}
# closure_embeds DIR...: sets `embeds` to what the crates in DIR... embed, as one regular
# expression. Fails when the scan did.
closure_embeds() {
  local line file dir
  embeds=
  [ "$embeds_listed" = true ] || return 1
  while IFS= read -r line; do
    file=${line%%//*}
    for dir in "$@"; do
      case $file in "$dir"src/* | "$dir"examples/* | "$dir"build.rs) embeds="$embeds|${line#*//}"; break ;; esac
    done
  done <<< "$workspace_embeds"
  embeds=${embeds#|}
}
# closure_tree KIND DIR ROOT...: packages and features across all targets,
# without local workspace paths (a git source keeps its revision). Release
# builds exclude dev dependencies so their unified features cannot mask a
# release-only feature change. Tests and examples include the roots' dev deps.
closure_tree() {
  local kind=$1 dir=$2 edges=normal,build p args=(); shift 2
  [ "$kind" = release ] || edges=normal,build,dev
  for p in "$@"; do args+=(-p "$p"); done
  (cd "$dir" && cargo tree --locked --target all "${args[@]}" -e "$edges" --prefix none -f '{p} {f}' | sed 's| (/[^)]*)||' | sort -u)
}
# root_settings: the workspace manifest at revision $1 without its member list
# and [workspace.dependencies], whose effect on these crates the package tree
# shows. Anything else there (profiles, workspace.package, lints, patches)
# can change how the tests build without changing the tree.
root_settings() {
  git show "$1:Cargo.toml" | awk '
    /^members = \[/ { skip = 1 } skip { if (/^\]/) skip = 0; next }
    /^\[/ { deps = ($0 == "[workspace.dependencies]") } !deps'
}
# lock_changed KIND ROOT...: whether the packages resolved for the roots differ
# between the base and this revision (a crate added outside them changes
# neither). True if that can't be worked out.
lock_cache=
lock_changed() {
  local key="$*" result=true
  case $lock_cache in
    *"|$key=true|"*) return 0 ;;
    *"|$key=false|"*) return 1 ;;
  esac
  if lock_changed_uncached "$@"; then result=true; else result=false; fi
  lock_cache="$lock_cache|$key=$result|"
  [ "$result" = true ]
}
lock_changed_uncached() {
  local kind=$1 before after; shift
  [ -n "$lock_base" ] || open_lock_base
  [ "$lock_base" = open ] || return 0
  before=$(closure_tree "$kind" "$lock_base_dir" "$@") || before=
  after=$(closure_tree "$kind" . "$@") || after=
  [ -z "$before" ] || [ -z "$after" ] || [ "$before" != "$after" ]
}
# open_lock_base: checks out the base once for every lock_changed, and removes
# it when the script ends. Sets lock_base to "open", or to "none" when the
# packages count as changed without a look at them.
lock_base='' lock_base_dir=''
open_lock_base() {
  local base
  lock_base=none
  case "$range" in *...*) base=$(git merge-base "${range%%...*}" "${range##*...}") ;; *) base=${range%%..*} ;; esac || return 0
  [ "$(root_settings "$base")" = "$(root_settings HEAD)" ] || return 0
  lock_base_dir=$(mktemp -d)
  git worktree add -q --detach "$lock_base_dir" "$base" || { rm -rf "$lock_base_dir"; return 0; }
  trap 'git worktree remove --force "$lock_base_dir" || true' EXIT
  lock_base=open
}
# fail_open KIND PART: run PART because what it builds can't be worked out. The
# build kinds are forced, which the loop below honours for any change; the
# pattern '.' matches only built files, and a change to the gold set alone has
# none, though the BOINC images embed its lock. KIND test keeps '.', so the
# application jobs still leave the gold set out.
fail_open() {
  if [ "$1" = test ]; then printf -v "$2" '.'; else forced="$forced $2"; fi
}
# _narrow KIND PART ROOT...: run PART when a crate in the roots' closure
# changed, or the workspace manifest or lock file changed what Cargo resolves
# for them. KIND test takes the closure the tests build (closure_crates).
# KIND release takes what a release build of the roots compiles and KIND
# examples also the roots' dev-dependencies (closure_build_crates); both add the
# files those crates embed (the gold set's embedded lock among them). Fails
# open: when cargo or perl can't say, PART runs.
_narrow() {
  local kind=$1 part=$2 dirs='' embeds listed=true; shift 2
  matches_built "${!part}" && return 0
  case $kind in
    test)
      if [ "$part" = quickwit_parity ]; then
        dirs=$(closure_build_crates false "$@") || listed=false
      else
        dirs=$(closure_crates "$@") || listed=false
      fi
      ;;
    release) dirs=$(closure_build_crates false "$@") || listed=false ;;
    examples) dirs=$(closure_build_crates true "$@") || listed=false ;;
  esac
  if [ "$listed" = false ] || [ -z "$dirs" ]; then
    echo "cargo metadata failed: running $part"
    fail_open "$kind" "$part"
    return 0
  elif {
    local crate_changes=$built
    case "$part" in
      quickwit_*)
        crate_changes=$(grep -Ev '^crates/[^/]+/tests/' <<< "$crate_changes" || true)
        if [ "$part" = quickwit_pipeline ]; then
          crate_changes=$(grep -Ev '^crates/usnm-api/src/(site\.rs$|site/)' <<< "$crate_changes" || true)
        fi
        ;;
    esac
    has "$crate_changes" "^(${dirs//$'\n'/|})"
  }; then
    printf -v "$part" '.'
    return 0
  fi
  if [ "$kind" != test ]; then
    # shellcheck disable=SC2086 # one argument per crate directory
    if ! closure_embeds $dirs; then
      echo "can't list what $* embed: running $part"
      fail_open "$kind" "$part"
      return 0
    elif [ -n "$embeds" ] && matches "$embeds"; then
      forced="$forced $part"
      return 0
    fi
  fi
  local resolution_files='^Cargo\.(toml|lock)$'
  # Example builds resolve the roots' dev-dependencies too, even though their
  # unused source code cannot change fixture output. Recheck that resolution
  # for manifests outside parity's normal/build source closure.
  if [ "$part" = quickwit_parity ]; then
    resolution_files="$resolution_files|^crates/[^/]+/Cargo\.toml$"
  fi
  if matches_built "$resolution_files" && {
    if [ "$part" = quickwit_parity ]; then
      # Parity tests and fixture examples run in separate Cargo invocations;
      # a combined tree could hide a feature change through unification.
      lock_changed "$kind" usnm-search || lock_changed "$kind" usnm-ingest
    else
      lock_changed "$kind" "$@"
    fi
  }; then
    echo "the packages resolved for $* changed: running $part"; printf -v "$part" '.'
  fi
}
narrow() { _narrow test "$@"; }
narrow_release() { _narrow release "$@"; }
narrow_examples() { _narrow examples "$@"; }
read_workspace_metadata
read_workspace_embeds
narrow quickwit_parity usnm-search usnm-ingest
narrow quickwit_pipeline usnm-ingest
narrow image usnm-api usnm-ingest
narrow_release image_api usnm-api
narrow_release image_ingest usnm-ingest
narrow queue usnm-store usnm-state usnm-ocr-worker usnm-controller
narrow e2e usnm-api
narrow_release ocr_worker usnm-ocr-worker
narrow_release ocr_dash usnm-ocr-dash
narrow_release ocr_dashboard usnm-ocr-dash
# A pull request builds the BOINC worker images for their own recipe only; main builds them for
# the crates too (#1585).
if [ "${GITHUB_EVENT_NAME:-}" != pull_request ]; then
  narrow_examples boinc_worker usnm-boinc
  narrow_release boinc_qwen usnm-boinc
  narrow_examples boinc_ndlocr usnm-boinc usnm-ocr-adapter
fi
narrow_examples boinc_native usnm-quality-app usnm-qwen-app usnm-ocr-quality usnm-ocr-contract
narrow_examples boinc_ocr_native usnm-ocr-app
# Changes to the shared Quickwit workflow/action or its matrix force both
# suites; suite-specific workflow inputs can force just their own flag.
if [[ " $forced " == *" quickwit "* ]] || [[ " $forced " == *" quickwit_suites "* ]]; then
  forced="$forced quickwit_parity quickwit_pipeline"
fi
selected_parity=false
selected_pipeline=false
# The images whose own inputs changed. Any of them also selects `image`, the union.
images=()
for part in image_api image_ingest image_ja_ocr; do
  if matches_built "${!part}" || [[ " $forced " == *" $part "* ]]; then
    name=${part#image_}
    images+=("${name//_/-}")
  fi
done
selected_image=false
selected_qwen=false
selected_worker=false
for part in rust queue quickwit_parity quickwit_pipeline web image e2e fixtures ocr_worker ocr_dash ocr_dashboard boinc_worker boinc_qwen boinc_ndlocr boinc_native boinc_ocr_native; do
  if matches_built "${!part}" ||
    { [ "$part" = rust ] && matches '^fixtures/ocr-gold/bundle-v1\.lock\.json$'; } ||
    { [ "$part" = image ] && [ "${#images[@]}" -gt 0 ]; } ||
    [[ " $forced " == *" $part "* ]]; then
    echo "$part=true" >> "$out"
    case "$part" in
      quickwit_parity) selected_parity=true ;;
      quickwit_pipeline) selected_pipeline=true ;;
      image) selected_image=true ;;
      boinc_qwen) selected_qwen=true ;;
      boinc_worker) selected_worker=true ;;
    esac
  else echo "$part=false" >> "$out"; fi
done
case "$selected_parity/$selected_pipeline" in
  true/true) echo 'quickwit=true'; echo 'quickwit_suites=["parity","pipeline"]' ;;
  true/false) echo 'quickwit=true'; echo 'quickwit_suites=["parity"]' ;;
  false/true) echo 'quickwit=true'; echo 'quickwit_suites=["pipeline"]' ;;
  false/false) echo 'quickwit=false'; echo 'quickwit_suites=[]' ;;
esac >> "$out"
# A pull request builds the images whose inputs changed. It builds all three when the image job
# or its action changed, or when only what publishing reads did (roll-api.sh, say), as main
# and a dispatch always do.
if [ "$selected_image" = false ]; then
  echo 'images=[]'
elif [ "${GITHUB_EVENT_NAME:-}" = pull_request ] && [ "${#images[@]}" -gt 0 ] &&
  [[ " $forced " != *" image "* ]]; then
  printf 'images=["%s"]\n' "$(printf '%s\n' "${images[@]}" | paste -sd, - | sed 's/,/","/g')"
else
  echo 'images=["api","ingest","ja-ocr"]'
fi >> "$out"
# variants OUTPUT SELECTED PART FIRST SECOND [MAIN]: the JSON list of what the image workflow
# builds when SELECTED. It builds FIRST alone unless PART (what sets SECOND apart) changed or was
# forced by the workflow; with MAIN=both, a push builds both whatever changed.
variants() {
  local output=$1 selected=$2 part=$3 first=$4 second=$5 main=${6:-}
  if [ "$selected" = false ]; then
    echo "$output=[]"
  elif { [ "${GITHUB_EVENT_NAME:-}" = pull_request ] || [ "$main" != both ]; } &&
    ! matches_built "${!part}" && [[ " $forced " != *" $part "* ]]; then
    printf '%s=["%s"]\n' "$output" "$first"
  else
    printf '%s=["%s","%s"]\n' "$output" "$first" "$second"
  fi
}
variants boinc_qwen_models "$selected_qwen" boinc_qwen_8b 2b 8b >> "$out"
variants boinc_worker_arches "$selected_worker" boinc_worker_arm64 amd64 arm64 both >> "$out"
for part in page_language contrib ocr_gold edge check; do
  if matches "${!part}" || [[ " $forced " == *" $part "* ]]; then echo "$part=true" >> "$out"; else echo "$part=false" >> "$out"; fi
done
echo "ops=$ops" >> "$out"
echo "markdown=$markdown" >> "$out"
echo "boinc_pages=$boinc_pages" >> "$out"
if [ -n "$files" ] || [[ " $forced " == *" code "* ]]; then echo "code=true" >> "$out"; else echo "code=false" >> "$out"; fi
# The infra job's Bicep, naming, workbook and script-test steps read nothing in
# the dashboard crate's src/ and tests/ (its manifest is read, with every
# crate's, by the selector's own tests), the API's site presentation, or web/
# but for web/public/ (indexnow.sh and the native OCR smoke test read it),
# web/src/examples.json (compare-versions.py reads it) and shell scripts
# (test_boinc_scripts.py reads every one). A change confined to them skips
# those steps. Anything else, a crate's other Rust sources included, runs them.
infra_files=$( { grep -Ev '^(crates/usnm-ocr-dash/(src|tests)/|crates/usnm-api/src/(site\.rs$|site/)|web/)' <<< "$files"
  grep -E '^web/(public/|src/examples\.json$)|^web/.*\.sh$' <<< "$files"; } || true)
if [ -n "$infra_files" ] || [[ " $forced " == *" infra "* ]]; then echo "infra=true" >> "$out"; else echo "infra=false" >> "$out"; fi
echo "provision=$provision" >> "$out"
