# Installed scientific service qualification

`test/scientific-service` runs the installed provider and both real runner images
with their normal entrypoints. It creates an isolated local API/model peer and
SDK shared-delivery inbox. It does not contact the central API, create external
Jobs, publish host ports, deploy or push.

```sh
make test/scientific-service \
  SCIENTIFIC_IMAGES=/tmp/nmrpeak-service-4f9f4e5-installed-images.json \
  SCIENTIFIC_OUTPUT=/tmp/nmrpeak-qualification-new-run \
  DOCKER_CONTEXT=science WHEELHOUSE=/home/ra/Downloads/wheelhouse
```

The output path must not exist and must have an existing physical parent. The
image selection file contains `parent`, `hf` and `chf` records with immutable
`image_id`, inspected `labels` and `sdk.wheel_sha256`. Note 021 records the
identified image set. These supplied assertions are not trusted as installation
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
