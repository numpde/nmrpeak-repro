# CPU/GPU comparison

The [2026-10-15 experiment](https://github.com/numpde/nmrpeak-repro/tree/main/benchmark/20261015T065506.188575Z-4331147244aa)
includes the machine description, protocol, limitations, raw observations, and
derived results in Git. Reproduce its calculations offline without GPUs or weights:

```bash
make benchmark/verify RUN=benchmark/20261015T065506.188575Z-4331147244aa
```

Verification checks file hashes, corpus identity, completeness and byte-for-byte
report regeneration in temporary storage. It does not repeat inference or RDKit
validation. The experiment README also gives commands to repeat the measurement
at its original source revision.

Run on the Linux x86_64 machine being measured, using Git, Make, Bash, Python
3.14+, and a local Unix-socket Docker context with BuildKit. Every Docker-using
Make command requires `DOCKER_CONTEXT=<name>` on the command line or an
interactive context selection; it never assumes Docker's default context. Use
any available local Unix-socket context and a regular Docker-enabled account.
GPU runs require `nvidia-smi`, a compatible NVIDIA driver and NVIDIA Container
Toolkit. Initialize the pinned submodules and use a clean,
committed checkout:

```bash
git submodule update --init --recursive
for PROFILE in provider hf-runner chf-runner test-runner benchmark; do
  make packages/prepare PROFILE=$PROFILE WHEELHOUSE=/absolute/path/to/wheelhouse DOCKER_CONTEXT=<name>
  make packages/lock PROFILE=$PROFILE WHEELHOUSE=/absolute/path/to/wheelhouse DOCKER_CONTEXT=<name>
  make packages/acquire PROFILE=$PROFILE WHEELHOUSE=/absolute/path/to/wheelhouse NETWORK_INTERFACE=system DOCKER_CONTEXT=<name>
  make packages/check PROFILE=$PROFILE WHEELHOUSE=/absolute/path/to/wheelhouse DOCKER_CONTEXT=<name>
  make build PROFILE=$PROFILE WHEELHOUSE=/absolute/path/to/wheelhouse DOCKER_CONTEXT=<name>
done
```

To select a route without a prompt, set `NETWORK_INTERFACE=system` or replace
`system` with an available interface name on each acquisition command.
Without a selection, an interactive terminal offers a choice with no default;
unattended acquisition requires an explicit selection. An interface selection
starts a temporary bound proxy for acquisition tools; base artifacts are
acquired through the selected route and imported into the selected Docker
engine. It does not change host routes, DNS, or daemon configuration.

The build prepares the current HF/CHF CPU runner images and one common benchmark
image. The run measures both models on the current CPU stack, the common image on
CPU, and the common image on every discovered GPU, sequentially. It does not
submit Jobs, contact an interpreter, or change the deployed provider.

## Prepare checkpoint volumes

Imported HF and CHF checkpoint volumes must already exist. Their reviewed release
identities, volume markers, and checkpoint bytes are verified before execution.
If they are missing, reuse an existing public weights archive at its absolute
path to import both checkpoints into the local engine:

```bash
make checkpoint/import RUNNER=nmrpeak_hf_v1 RELEASE=nmrpeak-zenodo-19122815-hf ARCHIVE=/absolute/path/to/weights.zip DOCKER_CONTEXT=<name>
make checkpoint/import RUNNER=nmrpeak_chf_v1 RELEASE=nmrpeak-zenodo-19122815-chf ARCHIVE=/absolute/path/to/weights.zip DOCKER_CONTEXT=<name>
```

If no archive is available, `make weights/download` acquires the pinned archive
into `weights/weights.zip`. Reuse that verified file across checkouts and lanes.
Once the images and checkpoints are ready, start the comparison:

```bash
make benchmark DOCKER_CONTEXT=<name>
```

The shared operation retains each run under its dated `tmp` record. The report
is in `<run>/benchmark/`; captured inputs and operation-owned worker logs remain
beside it for recovery. New runs are not written into the published experiment
directory. The report contains:

- `manifest.json`: captured source revision, immutable image/checkpoint/corpus identities,
  hardware, driver, resource settings, activity snapshots, and per-run status.
- `cases.json`: the exact synthetic runner inputs used in the comparison.
- `measurements.jsonl` and `outputs.jsonl`: consolidated measurements and candidates.
- `logs/`: worker events and complete stderr, including upstream notices and
  tracebacks. The operation also retains worker logs if interrupted before the
  benchmark report is consolidated.
- `summary.json` and `comparison.md`: derived results, including incomplete runs.
- operation-owned failure evidence when orchestration fails.

Host provenance includes CPU inventory, OS version, kernel release/architecture,
kernel-reported RAM and swap totals, Docker server version, and observation time.
Workers record Python and relevant library versions. Collection does not dump
environment variables, account/network configuration or system serial numbers.
Earlier runs may lack these fields; disclose missing provenance instead of
filling historical fields with current observations.

For a result used to support a shared claim, copy the reviewed `<run>/benchmark/`
report into a new `benchmark/<timestamp>-<source-revision>/` directory. Commit
the report, raw logs and derived outputs with a methods README describing the
machine, protocol, results and limitations. Add a precise exception under
`/benchmark/*` in `.gitignore`; preserve the source-revision suffix. Review for
sensitive material before publication, and disclose any redactions. After
finalizing that directory's contents, create its checksum inventory:

```bash
cd benchmark/<timestamp>-<source-revision>
sha256sum README.md cases.json manifest.json logs/* measurements.jsonl outputs.jsonl summary.json comparison.md > SHA256SUMS
```

Include any additional evidence files in that command (such as the historical
experiment's separately dated `machine-observation.json`). From the repository
root, run `make benchmark/verify RUN=benchmark/<timestamp>-<source-revision>`
before committing.
Do not publish a prose summary whose supporting observations exist only in an
ignored directory or temporary logs. Preserve published runs; corrections and
new measurements must explain their provenance.

## Selection and quick qualification

```bash
make benchmark/devices
make benchmark DEVICES=cpu DOCKER_CONTEXT=<name>
make benchmark DEVICES='GPU-<full-uuid>' MODELS=hf CASES=small REPETITIONS=1 WARMUPS=0 DOCKER_CONTEXT=<name>
```

CPU references are always included. `DEVICES=all` is the default; it requires at
least one GPU. Multiple UUIDs can be supplied separated by spaces. Missing GPUs
and CUDA execution failures are reported explicitly; the run never falls back to
CPU. Each GPU container sees only its selected device, exposed as `cuda:0`.

`MODELS` defaults to `hf chf`; `CASES` defaults to all three committed synthetic
cases. The cases cover relative short, medium, and long input sizes. They are
workload fixtures, not real reference spectra or scientific accuracy evidence.
Every case passes the maintained parser and tokenizer admission before timing.

Defaults are three warm-up passes and twenty measured passes per case, after one
initial case pass. Only the first actual generation on each freshly loaded model
is labelled first generation. `REPETITIONS`, `WARMUPS`, `THREADS` (1..8), and
`TIMEOUT` (seconds per model/device container, default 7200) can be overridden.
Timeouts, Ctrl-C, and SIGTERM trigger owned-container cleanup and preserve an
incomplete report. SIGKILL, host failure, or Docker daemon failure can prevent
cleanup; raw event logs remain the available evidence.

## What is measured

All lanes use batch size one, FP32 without autocast or TF32, and the maintained
beam-search decoding policy. Inputs, checkpoints, dictionaries, seed, and policy
are identical between devices. The common CPU/GPU image uses the same pinned
software; the current CPU stack is a separate operational reference, since its
PyTorch version differs.

Generation latency includes input materialization, tokenization, tensor creation
and transfer, beam search, and candidate string formatting. CUDA synchronization
surrounds wall-clock timing. RDKit candidate validation and JSON event writing
happen after the measured call. Model loading plus device transfer and checkpoint
verification are recorded separately from generation. Filesystem caches are not
cleared, so loading times are not cold-disk measurements.

The report includes median and nearest-rank p95, input token count, candidate
validity and character lengths, exact ranked output equality, canonical molecule
set overlap, and speed ratios against both CPU references. Output differences
are retained; numerical differences are not silently treated as equivalent.

Host RSS is the cumulative process high-water mark. GPU allocated/reserved peaks
are reset before each generation and include the resident model. Neither is total
host or GPU memory use. Each container is configured for an eight-CPU quota,
32 GiB memory with no additional swap allowance, and 1 GiB shared memory. Execution
is not pinned to particular cores. CPU compute threads default to eight and
interop threads to one.

Host load averages are recorded before and after each lane; GPU selections also
record GPU utilization, memory, process IDs and temperatures. CPU-only selections
do not inventory GPU activity. The benchmark does not isolate competing host
workloads, and these snapshots cannot establish absence of interference throughout
a lane.

## Image and container authority

Builds use allowlisted committed source and pinned upstream closures; secrets,
weights, local deployment state, and benchmark results are excluded. The common
package owner resolves and acquires the selected complete environment before
the offline build. Review a candidate produced by `make packages/lock
PROFILE=benchmark`; do not edit generated lock data by hand.

CPU runner and CUDA benchmark builds select and verify their locked wheels from
the shared wheelhouse, then install them without network access. Declared OS
packages are acquired by the shared owner and supplied to the build as verified
offline inputs.
CPU and CUDA wheels and different package versions are not interchangeable.

The common image pins PyTorch 2.10.0 with CUDA 12.8 for Ada and Blackwell support.
Before selecting it, the PyTorch security advisories were reviewed, including the
checkpoint issue fixed in 2.10.0:
https://github.com/pytorch/pytorch/security/advisories/GHSA-63cw-57p8-fm3p
An OSV check of all 61 pinned benchmark packages also reported advisories in the
inherited scikit-learn, tqdm, and transformers pins, and a torch.jit.script issue
([GHSA-rrmf-rvhw-rf47](https://github.com/advisories/GHSA-rrmf-rvhw-rf47), fixed in
PyTorch 2.13). This benchmark preserves the reviewed family dependency intent and
CUDA 12.8 compatibility; it is not an advisory-free
image. It executes committed JIT code and fixed local configuration, with synthetic
inputs, no tokenizer/model downloads, no tqdm CLI, and no TF-IDF training. The
production dependency lock is unchanged. Review advisories again when refreshing
the benchmark lock.

Only the existing reviewed, SHA-256-verified checkpoints are deserialized; loading
uses the existing trusted-checkpoint `weights_only=False` policy.

Runtime uses the selected local Docker endpoint and immutable image IDs, with no
network, read-only root and checkpoint mounts, dropped capabilities, no new
privileges, bounded resources, and the image's fixed non-root identity. The harness mount
contains only committed worker code and synthetic cases. Output goes through
host-opened stdout/stderr files; containers have no writable host mount or engine
socket. Temporary writes use bounded tmpfs. GPU access is an explicit UUID grant;
GPU containers still share the host kernel and driver.

The benchmark is opt-in. Ordinary tests check its measurements, reporting, source
selection, and command construction without requiring weights or a GPU; they do
not enforce speed thresholds.
