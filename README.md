# nmrpeak-repro

Deployment repository for an NMRPeak NMR API provider.

[Documentation](https://numpde.github.io/nmrpeak-repro/) — analysis offerings,
operator instructions, scientific references, and licensing.

The provider serves `mol_from_1h_peaks` (HF: molecular formula and proton peaks)
and `mol_from_1h_13c_formula` (CHF: formula, proton peaks, and carbon peaks).
Production model runners use CPU. See the documentation for the structured-input
and freeform-text routes and deployment requirements.

## Build and operate a named deployment

Runtime definitions are checked in under `deployments/localhost` and
`deployments/nmr-dapp32-com`. They use the same small operator launcher and
static Compose workflow as Chef/Mol. Run the checkout on the selected host and
select its local Unix-socket Docker engine. The checked-in bind paths are literal
`/home/ra/...` paths on that Docker host; `~` below means that host operator's
home, not the container home. The localhost CA bind additionally requires the
existing API trust file at
`/home/ra/repos/nmrnet-repro/secrets/deployments/nmr-localhost/api-ca.crt`.
Deployment creates neither credentials nor that trust file.
Select the local engine explicitly:

```sh
make config DEPLOYMENT=localhost DOCKER_CONTEXT=science
make up DEPLOYMENT=localhost DOCKER_CONTEXT=science
make status DEPLOYMENT=localhost DOCKER_CONTEXT=science
make logs DEPLOYMENT=localhost DOCKER_CONTEXT=science
make down DEPLOYMENT=localhost DOCKER_CONTEXT=science
```

`config` renders the plan. `up` uses existing local images, admits the selected
provider's exact published image outputs before draining the incumbent, verifies each mounted checkpoint through its original native verifier without
loading the model, requires the incumbent’s clean SDK retirement, and starts the checked-in services without building or pulling.
A later startup failure retains its actual state; no rollback or orphan removal
is inferred. Shared proxy/outbox services must already be running.

Build with `make build`: choose `PROFILE=provider`,
`PROFILE=hf-runner` or `PROFILE=chf-runner`.
Omitting PROFILE opens the shared menu, ordered by recent successful outputs.
WHEELHOUSE remains explicit. The shared builder selects the declared target
and complete environment. Each fixed `:local` alias must resolve to the exact
immutable image ID from its successful build record. Before retirement, `up`
compares each declared service image with that selected output and admits the
product/native role contract. The provider receives its inspected OCI image ID
as scientific result provenance. It runs installed images, not uncommitted
application edits.

Each deployment binds only its own canonical signer and ordered interpreter
endpoint directory beneath `~/.local/share/nmr/credentials/<API hostname>/<API
profile>/<provider ID>/`. Numeric endpoint filenames preserve their priority;
each TOML names its sibling key. Secrets must pass the unchanged SDK owner/mode
rule as UID65532 (host165531 on the measured rootless science mapping). Parent
directories stay operator-private; the mounted endpoint leaf needs traversal by
the mapped runtime group. Public TOMLs and CA certificates must be readable,
root/runtime-owned inside the container and not group/other writable (0644).
No up-time copies, chmods, key rotation or credential provisioning occur.

SDK `ProviderLifetime` owns the new provider's private lifetime volume. Existing
external identity-lock and journal volumes remain untouched and are not mounted
by the new service. Before activation, retire the legacy provider and resolve
its retained work with the old image under its original ownership. The new SDK
lock does not interoperate with the old `provider.lock`, and new startup does
not inspect, replay or block on legacy records. `down` preserves named volumes.
NMRPeak permits at most two jobs in progress, one on HF and one on CHF. Each
model's place stays occupied until the SDK releases that job's claim, including
delivery and cleanup. Input preparation remains limited to one job at a time,
and the shared byte budgets still apply. Both models must load before the
provider announces availability.

Each `[generations]` ID names an operator-selected logical run; change it deliberately
for a new run. It does not attest model artifacts or authorize replay of an
existing Attempt. [Note 035](notes/035_scientific_sdk_migration_status.txt)
records the earlier migration state. The installed scientific-service campaigns
below check the current behavior; container startup alone proves neither API
publication nor scientific correctness.

## Prepare deployment inputs

1. Prepare, resolve, acquire and check each selected complete environment through
   the shared package owner. Reuse the verified wheel cache and select its
   acquisition route explicitly; `make help` describes the common targets.
2. Reuse the verified weights archive, or obtain the pinned archive through
   `weights/download`. The reviewed release declarations are already checked in
   for [HF](models/nmrpeak_hf_v1/releases/nmrpeak-zenodo-19122815-hf.json) and
   [CHF](models/nmrpeak_chf_v1/releases/nmrpeak-zenodo-19122815-chf.json).
   Use the existing [checkpoint-import procedure](docs/benchmark.md#prepare-checkpoint-volumes)
   to populate their named read-only checkpoint volumes; ordinary deployment
   neither downloads nor imports weights. New candidate release declarations
   are unnecessary for these two reviewed releases.
3. Build `PROFILE=provider`, `hf-runner`, and `chf-runner` with the same
   wheelhouse and selected Docker context. Build owners capture committed source,
   verify the declared package selection, and publish immutable image IDs for
   later deployment admission.
4. Have the SDK-owned shared API proxy/outbox running, install the host inputs
   above and complete any legacy-owner handoff. Then use the named deployment
   workflow. Rendering the plan does not establish any of these prerequisites.

## Check the software

The maintained tests run in a pinned Docker image. On Linux, use Git, Make,
Bash, Python 3.14+, Docker with Compose and a local Unix-socket context, and a regular
Docker-enabled account. Every Docker-using Make target requires
`DOCKER_CONTEXT=<name>` or an interactive selection; there is no default. The
package acquisition requires a network-route choice. Choose a local Unix-socket
Docker context and an available network interface, or use `system` for the
default route. The shared acquisition owner captures base and OS artifacts for
offline image construction:

```bash
git submodule update --init --recursive
make packages/prepare PROFILE=test-runner WHEELHOUSE=/absolute/path/to/wheelhouse DOCKER_CONTEXT=<name>
make packages/lock PROFILE=test-runner WHEELHOUSE=/absolute/path/to/wheelhouse DOCKER_CONTEXT=<name>
make packages/acquire PROFILE=test-runner WHEELHOUSE=/absolute/path/to/wheelhouse NETWORK_INTERFACE=system DOCKER_CONTEXT=<name>
make packages/check PROFILE=test-runner WHEELHOUSE=/absolute/path/to/wheelhouse DOCKER_CONTEXT=<name>
make build PROFILE=test-runner WHEELHOUSE=/absolute/path/to/wheelhouse DOCKER_CONTEXT=<name>
make test PROFILE=test-runner TEST_SUITE=all DOCKER_CONTEXT=<name>
```

Builds and dependency acquisition ask for a route when one is needed and not
supplied. A complete wheelhouse can be checked without a network route. Choose
a listed interface, or `system` for the default route; there is no default
selection. Unattended commands that need a route must set `NETWORK_INTERFACE`
on the Make command line. Interface-bound dependency downloads use a temporary
proxy for tools that honor it; it is not an egress firewall. `make test`
captures the selected committed checkout, uses the exact profile image output,
and runs without network, API credentials, weights, or GPUs. It checks
software behavior using fixtures; live provider and model qualification are
separate opt-in operations. `make help` lists preparation and deployment commands.

For a focused subset, use for example
`make test/unit TEST_PATTERN=test_input_interpreter.py DOCKER_CONTEXT=<name>`.
`TEST_PATTERN` is available for the unit, contract, integration and repository
lanes; an empty selection fails. A subset result does not qualify the full suite.
Offline tests retain their captured source, exact commands and logs in dated
`tmp/*_test` runs. The shared SDK owner retires each test container before the
run is completed or marked failed. Unconfirmed retirement leaves the run
unfinished and keeps its inputs available. Normal artifact retention owns cleanup.

`make test/integration DOCKER_CONTEXT=<name>` checks NMRPeak's operator
stop while an admitted Job awaits a prose-interpretation HTTPS reply. It
requires the provider to stop admitting Jobs, retain the admitted Job until
its report is accepted by local delivery, and cleanly close the connection.
These consumer tests deliberately do not inspect the SDK's HTTP helper.
The SDK tests cover subprocess startup, exit confirmation and cleanup:
[HTTP-helper shutdown tests](https://github.com/numpde/nmr-provider-tools/blob/fix/release-settled-cancelled-attempts/packages/provider-core/tests/integration/chat/adversarial/test_fuzz_provider_http_shutdown.py).

NMRPeak waits for accepted Jobs to finish their existing work and local
report handoff; requesting an operator stop is not a cancellation confirmed
by the central NMR Jobs API. A hard shutdown cutoff requires a way to
durably recover the original started Attempt after a provider restart.
Configuration v4 therefore has no shutdown deadline that permits dropping an
unaccepted report. A permanent delivery refusal keeps the original report and
process alive; the SDK does not infer permission to resubmit it.

Interpreter endpoints are read in filename order from the selected provider's
canonical `interpreters/provider/openai-chat-completions.d/` directory, mounted
read-only at the configured container path. Each `.toml` file names
the complete chat-completions URL, model, and a private sibling key file:

```toml
url = "https://model.example/v1/chat/completions"
model = "model-name"
key_file = "model.key"
```

An endpoint may also specify `ca_file` and `reasoning_effort`. Key and CA
references must be sibling filenames. The provider reads those installed files
directly; deployment creates no endpoint snapshot. Migrate older files containing
`id`, `base_url`, or an inline `api_key` to this format before updating the
deployment. Public policy lives in `deployments/<name>/config/provider.toml`,
mounted through the read-only `/config` directory; credentials and API CA retain
their separate grants. `provider.toml` captures conversation budgets in
`[interpreter.policy]` and HTTP bounds in `[interpreter.transport]`, using the same
field names as the shared SDK. Set the overall deadline with
`interpretation_budget_seconds` in the policy table.
`interpreter.max_freeform_input_bytes` separately bounds source prose before a
model visit and retains the default of 16384 bytes.

Runtime keys are installed once under
`~/.local/share/nmr/credentials/<API-hostname>/<profile>/<provider-id>/`.
The API config selects `credential.json` there; ordered interpreter TOMLs and
sibling keys live in `interpreters/provider/openai-chat-completions.d/`.
The provider binds the signer and endpoint directory read-only. Checked-in
Compose supplies nonsecret configuration and CA bindings; ordinary startup
creates no generation snapshot and copies no keys.
Ancestors stay operator-owned `0700`; the endpoint directory is operator-owned
with the mapped runtime group and mode `0750`. Secret files belong to the
mapped provider UID and use `0400` or `0600`. Replacing an installed credential
requires API-authorized rotation and provider recreation; review retained
Attempt and delivery obligations before retiring the previous credential.
Rebuild affected runtime images before activating runtime source changes.
Current validation includes isolated CPU suites and cached builds; GPU and
broader scientific qualification have their own acceptance requirements.

`make packages/images/retire DOCKER_CONTEXT=<name>` removes obsolete owned
images from the selected local engine. It retains current inputs, image IDs
recorded by retained generations and build captures, images used by running or
stopped containers, and images with unfamiliar aliases or digests. It also keeps
images created in the last 24 hours. Creation time is an age buffer, not a
guarantee that a recently tagged cached image is reserved for 24 hours. Use a
deployment pin or a separate intentional alias to retain an image across source
changes.

Retirement coordinates with maintained image work in this checkout. Other
checkouts and direct Docker operations do not take that lock and must be kept
out of the maintenance window. Provider, runner and test-base builds retain dated records
under `tmp/YYYYMMDD-HHMMSS-microseconds_build/`: captured inputs, a private build
log and `images.json` containing the inspected image ID and original tags.
Confirmed failures end in `.failed`; unconfirmed engine or worker retirement
leaves `.in-progress` with the original evidence. Completed records are not
permanent image pins.

`make tmp/clean` removes unprotected input payloads after seven days and whole
unprotected records after thirty days. It keeps the latest successful output per
operation, engine and profile, unfinished operations and their dependencies.
`make tmp/timer/install` installs this checkout's daily user cleanup timer.
Runner and benchmark lock staging also retain dated records with the actual
candidate and its digest. Use `make packages/stage PROFILE=hf-runner` with the
selected `WHEELHOUSE`, `DOCKER_CONTEXT` and `NETWORK_INTERFACE`, review the
printed dated run, then use `make packages/apply PROFILE=hf-runner STAGE=<run>`
with the same wheelhouse and engine. Apply verifies current dependency intent
and retains a copy of the reviewed inputs in its own dated run. HF and CHF
share the CPU environment; `PROFILE=benchmark` selects the separate Python 3.12
CUDA environment.
Image retirement checks current engine operations, retained deployments and
container references. Completed build records do not permanently pin obsolete
images. Scientific and SDK worker retirement remain with their existing owners.

## CPU/GPU experiment

The [benchmark guide](docs/benchmark.md) explains how to run a comparison.
The [2026-10-15 experiment](benchmark/20261015T065506.188575Z-4331147244aa/README.md)
includes the machine description, methods, raw observations, results, and limits
on their interpretation. Reproduce its calculations offline:

```bash
make benchmark/verify RUN=benchmark/20261015T065506.188575Z-4331147244aa
```

This checks the archived evidence and report without repeating model inference.

## Retained-work diagnostics

Legacy Attempt records, frozen generations and identity locks remain in place.
The operator of the retired deployment must record their disposition with its
preserved old image and original tools before activating this port. This source
supplies no replacement migration or archival command; retain that environment
until its operator has settled the outstanding obligations. The new service has no journal reader, migration
bridge or legacy identity lock; its SDK lifetime excludes only owners using the
same new lifetime volume. It does not migrate, replay or delete old obligations.
See note 035 for that deferred handoff.

Host operation records, output suggestions and cleanup use the verified archive
selected by [hub/release.json](hub/release.json). The existing
daily cleanup timer follows that pin through the cold bootstrap. Run
`make hub/setup` to install it and `make hub/verify` to verify it. Runtime SDK
locks are separate.

Interpreter startup uses the released SDK's endpoint reader and
`InterpreterSettings.from_config`. It admits one to four filename-ordered TOML
files, including hidden files, within a directory of at most 32 entries. Each
definition is limited to 64 KiB. Keys and optional CA files name siblings; the
SDK captures them once, with private keys limited to 16 KiB and CA files to
1 MiB. Key text follows the SDK's trailing CR/LF normalization. Peak's scientific
interpretation, route diagnostics and conversation policy remain local.

The provider and both scientific runners are networkless. API and interpreter HTTPS share `/run/nmr-api-proxy/proxy.sock`; interpreter endpoints and TLS credentials remain captured by the SDK. Checkpoint and session grants are unchanged.

The shared service must admit `api.openai.com:443` before activating this source. ProArt activation with this topology remains unqualified; this change does not synchronize or restart that deployment.


The installed scientific-service campaign uses `make test/scientific-service
CAMPAIGN=normal DOCKER_CONTEXT=<engine>`. Its dated run retains the actual six
reference reports, two prose-model requests, grants and shutdown evidence. Run
one explicit sibling fault with `CAMPAIGN=idle-hf`, `active-chf-hold` or
`active-hf-cleanup` and `BASELINE=<normal-run>/result.json`.
The corresponding HF/CHF idle, active kill/hold and cleanup alternatives
are available through the command's selection. `CAMPAIGN=handoff-hf` or
`delivery-chf` selects captured-result death or acknowledgement loss. Every
campaign uses selected immutable shared build outputs and already installed
checkpoint volumes. Bash owns the fixed topology through the shared operation;
Python projects scientific inputs and validates retained evidence. Startup
overlap is outside this service: both original models must load before it can
announce or accept jobs. Partial-startup failure and retirement remain covered
by the scientific-execution unit tests and the SDK's native-owner checks.
The installed campaigns use real scientific workers with isolated API and model
peers; they do not establish delivery through a deployed API.
