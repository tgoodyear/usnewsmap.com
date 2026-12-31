# Contributing

Issues and pull requests are welcome. For anything bigger than a small fix, open an issue first so the approach can be agreed before you write the code.

The [design documents](docs/design/README.md) explain how the system works and why. If a change alters a decision recorded there, update the document or the [ADR](docs/design/adr/README.md) in the same pull request. Work worth a write-up (a measurement, an experiment, a change whose numbers someone will want later) gets a [technical note](docs/notes/README.md).

## Run the checks

[`boinc/`](boinc/README.md) holds the shell, XML and Bicep that host a stock BOINC server, and has no Rust; CI checks it when a pull request touches it, and its README lists those checks. CI runs the Rust checks when a pull request touches Rust code and the web checks when it touches the web app (`scripts/ci/changes.sh`). The BOINC worker, Qwen and NDLOCR-Lite image workflows, the two native app workflows and the dashboard workflow have no trigger of their own besides a manual dispatch. `ci.yml` calls each of them only when its `changes` job finds that something the workflow builds changed (the three image workflows on pull requests and pushes, the others on pull requests only): a workspace crate they depend on, a file such a crate embeds with `include_str!` or `include_bytes!`, a file their own recipe reads, the Rust toolchain file, or a change to what Cargo resolves for those crates across all targets (including non-host native builds), using release-only dependencies for release binaries and dev dependencies for tests/examples. The OCR worker's EL9 build in `ci.yml` uses the same test. A change confined to `src/` and `tests/` in `crates/usnm-ocr-dash` (the LAN dashboard) builds the dashboard but not the worker, skips the BOINC image workflows and the RHEL 10 and Tesseract check, and skips the infra job's Bicep, naming, workbook and script-test steps; the shared-key and named-argument scans still run. On main, a dashboard change still builds both binaries, runs the RHEL 10 and Tesseract check and publishes the OCR worker release, which holds both. A pull request that only changes documentation (Markdown anywhere, or anything under `docs/`) runs none of this workflow's checks beyond the `changes` job itself and, when it changes Markdown, the format check (`npm run format:check`). CodeQL (`.github/workflows/codeql.yml`) analyses only the languages a pull request touches (`scripts/ci/codeql-languages.sh`), so a change to only HTML, CSS, Markdown, Bicep or JSON data runs no analysis; `package.json`, lock files and `tsconfig*.json` count as JavaScript. Every language runs on main weekly. Run the ones that apply before you push:

```sh
cargo fmt --all --check
cargo clippy --workspace --all-targets --locked -- -D warnings
cargo nextest run --workspace --locked   # cargo install --locked cargo-nextest; `cargo test --workspace --locked` also works, more slowly
cargo test --doc --workspace --locked    # nextest does not run doctests

cd web
npm ci
npx --yes audit-ci@7.1.0 --config audit-ci.jsonc
npm run lint
npm run format:check
python3 ../scripts/ci/check-doc-links.py
npm run typecheck
npm test
npm run build
```

The infrastructure checks, and the scan for shared keys, run on every pull request that changes anything other than Markdown or `docs/` (from the repository root):

Before the script suite, follow the [Python 3.12 virtual-environment setup](docs/guides/development.md#script-tests) and install `scripts/pictures/requirements.txt`; the discovered picture tests require PyArrow. CI installs this pinned prerequisite automatically.

```sh
scripts/ci/lint-bicep.sh
scripts/ci/no-shared-keys.sh
scripts/ci/no-positional-args.py
scripts/ci/check-engine-pins.py
scripts/ci/run-unit-tests.py
python3 -m unittest scripts/ocr-survey/test_gold.py
python3 -m unittest discover -s scripts/ocr-survey -p test_transcription.py
python3 scripts/ocr-survey/golden_score.py --out crates/usnm-ocr-survey/tests/golden --check
python3 -m unittest scripts/ocr-node/test_quality_jpeg_cache.py scripts/ocr-node/test_quality_jpeg_list.py
shellcheck -x -S warning boinc/scripts/start-boinc-bridge.sh boinc/scripts/provision-boinc.sh boinc/scripts/boinc-app-release.sh boinc/scripts/onprem/image-security-check.sh
scripts/lib/env_settings.py --check
scripts/ci/check-names.py --base origin/main
scripts/ci/check-workbooks.py
scripts/ci/check-workbooks.py --module boinc/infra/boinc/modules/workbook.bicep
scripts/ci/build-bicep.sh
AZURE_ENV_NAME=dev USNM_VNET_ADDRESS_PREFIX=192.0.2.0/24 bicep build-params infra/main.bicepparam --stdout > /dev/null
```

`scripts/ci/no-private-addresses.sh` runs on every pull request, documentation included, with `scripts/ci/check-rust-toolchain.py`, `scripts/ci/no-case-collisions.py` and `scripts/ci/base-images.sh --check`. The gold set and OCR node tests need `pillow`; the `infra` job also runs shellcheck over the OCR node install scripts and the fetch service's installer (see [the CI map](docs/guides/development.md#what-ci-runs), which also lists the checks and tests that run in CI and are not in the commands above).

Use Bicep CLI v0.48.1, the single version pinned in `scripts/ci/bicep-version`; CI installs that release. The lint and build helpers above verify the pinned compiler and cover every tracked `.bicep` template. The checks on the JSON data files are listed in the [development guide](docs/guides/development.md#json-data-files). The end-to-end tests are described in [`web/README.md`](web/README.md), and the Quickwit parity tests in the [development guide](docs/guides/development.md#against-quickwit).

Local nightly fuzz targets for untrusted OCR Parquet, ALTO and dead letters live
in [`fuzz/`](fuzz/README.md), outside the production workspace. Its README covers
seed regeneration, memory budgets and bounded smoke runs.

## Rules

- **Entra ID only.** Every service signs in with a managed identity. Don't add account keys, SAS tokens, connection strings with keys or instrumentation keys ([ADR-0009](docs/design/adr/0009-entra-identity-only.md)). `scripts/ci/no-shared-keys.sh` fails the build if one appears.
- **No real data from production.** Never commit search log content or real search queries ([ADR-0012](docs/design/adr/0012-anonymous-search-log.md)), production logs, traces or data dumps. Tests use the synthetic corpus in `fixtures/`. `python3 fixtures/generate.py` rebuilds it, and CI checks that the result matches what is committed.
- **No secrets.** The repository holds none, and pull requests never get Azure access. Only `main` deploys, through its GitHub Environment.
- **Settings through pull requests.** An environment's public settings are committed in `infra/env/<env>.json`. Change them with `scripts/azure/settings.sh` and a pull request, like any other change. Add a new setting to `infra/env/schema.json`, marked public or private, with the line in `infra/main.bicepparam` that reads it. Nothing that identifies a subscription, tenant, identity or person (ids, addresses, resource ids) goes in the repository. The settings the schema marks private (principals, addresses, resource ids) are in the settings store, under the environment's label ([operations](docs/operations/environments-and-deploys.md#settings)). The subscription and tenant ids (`AZURE_SUBSCRIPTION_ID`, `AZURE_TENANT_ID`), which the scripts need before they can reach the store, stay in the local settings file with the stack's outputs. `scripts/lib/env_settings.py --check` fails the build on a private or unknown setting in a committed file.
- **No private addresses, host names or container numbers.** Never commit an RFC 1918 address (the 10/8, 172.16/12 and 192.168/16 blocks), a private host name or internal domain, or the number of a container or VM, in code, scripts, Bicep, docs or tests. Code reads them from an environment variable or a key-value store, with no real value as the default, and fails with a clear message when one is missing. Docs, notes and reports say what the machine does ("the storage host", "the BOINC server container"). Tests use made-up names under `.example` or `.invalid`, container numbers from 900 up, and the RFC 5737 documentation ranges (`192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24`), or build a private address from its octets when the test is about private addresses. A private value an environment needs, such as its VNet block, is a setting. `scripts/ci/no-private-addresses.sh` fails the build on any of them. The names it looks for come from the `USNM_PRIVATE_NAMES` repository secret, so a pull request from a fork is checked for addresses and numbers only.
- **Named arguments only.** Scripts and command-line tools take named arguments (`scripts/azure/settings.sh --env prod --key USNM_X --value true`), never positional ones: a positional interface breaks silently when its order changes, while a named one fails loudly. Each parses its flags, fails on an unknown or missing one and prints its usage. A subcommand (`usnm-ingest enqueue`, `jaocr.py run`) is a name too. `scripts/ci/no-positional-args.py` fails the build on a script that reads `$1` or `sys.argv` outside its flag parser, a positional argparse argument, or a clap field that isn't `long` (#277).

## Pull requests

Keep each pull request to one change, and say what it changes and how you tested it. CI skips the jobs a change can't affect, so an infrastructure-only fix doesn't wait on the Rust and web builds. [What CI runs](docs/guides/development.md#what-ci-runs) lists each job, when it runs, which ones the repository requires, and the local commands that match.

Request GitHub Copilot Review for every pull request. Use the latest Copilot review's
summary verdict, not just its GitHub review state, to decide merge eligibility:

| Copilot verdict              | Required action                                                                                                                                                                                                                                                  |
| ---------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Green / Approved             | Merge is allowed when CI also passes.                                                                                                                                                                                                                            |
| Yellow / Changes recommended | Address the concerns with at least one new commit. Reply to the review threads and resolve them once their issues are fixed. Request another review if fewer than three Copilot review rounds have occurred. Yellow is not a merge allowance after three rounds. |
| Blue / Needs a closer look   | Address concerns with at least one new commit if applicable. If a commit was pushed and fewer than three Copilot review rounds have occurred, request another review. After three or more rounds, a final Blue review allows merge when CI passes.               |

Do not bypass required CI or other repository merge protections. Examples of this
review cycle are [#1165](https://github.com/tgoodyear/usnewsmap.com/pull/1165),
[#1143](https://github.com/tgoodyear/usnewsmap.com/pull/1143) and
[#1138](https://github.com/tgoodyear/usnewsmap.com/pull/1138).
