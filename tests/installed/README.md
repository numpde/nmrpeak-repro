# Installed scientific service qualification

`test/scientific-service` runs the installed provider and both real runner images
with their normal entrypoints. It creates an isolated local API/model peer and
SDK shared-delivery inbox. It does not contact the central API, create external
Jobs, publish host ports, deploy or push.

```sh
make test/scientific-service \
  SCIENTIFIC_IMAGES=/tmp/nmrpeak-service-47b9ebc-installed-images.json \
  SCIENTIFIC_OUTPUT=/tmp/nmrpeak-qualification-new-run \
  DOCKER_CONTEXT=science WHEELHOUSE=/home/ra/Downloads/wheelhouse
```

The output path must not exist and must have an existing physical parent. The
image selection file contains `parent`, `hf` and `chf` records with immutable
`image_id`, inspected `labels` and `sdk.wheel_sha256`. The sample selects the
identified source-47b9ebc image set. These supplied assertions are not trusted as installation
proof: the lane rechecks actual images, every noncache SDK member against the
pinned wheel, and installed provider runtime sources against their committed
image-input manifests. Metadata imports must leave Torch unloaded.

The checkpoint volumes selected by the committed HF/CHF releases must already
exist. The lane mounts them read-only, uses fresh identity/journal/session state,
and disables service restart. Production limits are unchanged: this test overlay
selects 4 CPUs, 12 GiB, no additional swap and 256 PIDs for each runner, plus the
adapter's existing 1 CPU, 256 MiB and 64 PIDs. The sum is a 9-CPU/24.25-GiB
three-container budget, not one enclosing kernel cgroup or a host reservation.
Fixture processes have a separate 1-CPU/512-MiB/128-PID allowance. Initialization
and bounded metadata probes run before the complete service. Current memory
admission requires that budget plus headroom; it cannot reserve future host load.
Cooperating qualifiers serialize on the selected engine socket directory.

Discovery remains empty until readiness and the initial worker/cgroup samples.
Each family receives small structured → medium structured → small prose, exposing
the next Job only after the preceding local handoff. Complete ordered raw strings
are compared directly with the pinned synthetic calculations; all public
provenance fields are checked independently of public result construction.
Interpretation replies are scripted source-faithful tool calls. This tests the
real prose transport/tool/preparation path, not general interpretation quality or
chemical accuracy. The 120-second per-route check is an arrival-time acceptance
threshold; the overall campaign has an original 600-second observation budget.

Artifacts include exact terminal bodies, selected inputs, references, proxy and
service logs, actual installed-file inventories, resource/process samples and
shutdown observations. The queue contains locally generated fixture publication
material with no central authority. Keep the output directory private. Scientific
worker disappearance and scratch release are checked after normal provider exit
and before stopping outer runners. Fixture containment is recorded separately.
Only exact owned container IDs and labelled, unattached test volumes are removed;
external checkpoints and existing deployments are untouched. Indeterminate cleanup retains affected resources. Unresolved owned containers
block another qualifier until inspected; volume-only residue remains recorded
but is not an admission blocker because new runs select fresh state.

Passing this success lane does not establish model-object/tensor identity,
rejected/abandoned history independence, fault isolation, lost replies,
post-possession worker termination, resource responsiveness under faults, denied
accesses, lease inheritance, disclosure limits, maximum encoded payloads or API
publication. Those remain separate qualification obligations in note 013.

## Startup fault observations

First create a normal baseline with this lane. A fault comparison requires its
`result.json` and adjacent captured profile/configuration/input artifacts; a
historical result without `scientific-profile.json` is insufficient.

```sh
make test/scientific-service \
  SCIENTIFIC_IMAGES=/tmp/nmrpeak-service-47b9ebc-installed-images.json \
  SCIENTIFIC_OUTPUT=/tmp/nmrpeak-fault-new-run \
  SCIENTIFIC_BASELINE=/tmp/nmrpeak-installed-service-qualification/run-12/result.json \
  SCIENTIFIC_STARTUP_FAULT=hf-hold \
  DOCKER_CONTEXT=science WHEELHOUSE=/home/ra/Downloads/wheelhouse
```

Select `hf-hold`, `chf-hold`, `hf-kill` or `chf-kill` explicitly. The observer
starts before the provider in the exact owned runner and signals the first
original SDK worker through a retained pidfd. It refuses an already present
worker or ambiguous selection. A hold observes state `T` while the healthy
sibling completes its three ordered reference calculations, then resumes that
same original process and requires all six calculations. Kill observes actual
death through the pidfd and requires only the healthy sibling's three results;
the unavailable family's Jobs remain offered by the fixture but unstarted.

The observer is one additional process within the existing runner CPU/memory/PID
grant. No capability, mount, network or production entrypoint changes are added.
Its private directory and output log are provisioned before launch. A detached
launch acknowledgement is not completion; status files and captured output
retain later failures. The helper has one 660-second allowance covering the
600-second campaign and containment grace. It never starts or replaces a model.

Comparisons require identical image IDs, rendered resource/environment/execution
settings, selected scientific inputs/references and scientific/observation
profile. Common kernel boot and equal monotonic offsets establish event-clock
comparability; time-namespace inode equality is not required. The driver checks
240-second startup, healthy completion overhead of at most 10 seconds, and
Attempt-read observation gaps of at most 4 seconds during each healthy route.
The last metric observes API scheduling, not every possible control-effect
latency. `healthy-service.json`, immutable first `healthy-passed.json`, API event
records and startup observer records retain the measurements.

Scientific close, native termination, scratch release and fixture removal remain
separate facts. The kill probes currently return nonzero when scientific close
of the dead owner cannot be confirmed, preserving all evidence and stopped
resources. This does not erase the separately observed healthy-sibling results.
A complete deliberate-death acceptance oracle still needs owner-bound terminal
SDK receipts; arbitrary exit 1 is never accepted. Inspect retained original
resources before owner-scoped removal and a new campaign. Fixture evidence export
is attempted even when shutdown fails. The failed run's qualification status
must remain failed after manual containment.

Startup hold/death does not qualify faults during active generation, pending
analysis cleanup, idle-death withdrawal, permission reaction, scientific no-replay
counts, denied access, or the other outstanding note-013 requirements. Stable
process identity alone does not prove model-object identity or invocation counts.
