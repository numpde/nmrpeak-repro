#!/usr/bin/env bash
# One fixed scientific topology and campaign schedule; shared operation owns
# clients, workers, captured logs and final retirement under caller cancellation.
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
export PYTHONPATH=$root:${HUB_RELEASE_ROOT:?Run through make}
shared=${HUB_RELEASE_ROOT:?Run through make}/tools
source "$shared/container_operation.sh"
operation_begin --exclusive "$root" scientific-service scientific-service result.json
run=$operation_record_run
source "$shared/test.sh"
test_capture test-runner
source_root=$run/inputs/repository
science_python=(python3 -B "$source_root/scripts/scientific-service-test.py")
observer=/run/qualification/observer.py
ordered_container_retirement=true
declare -A service_ids=()
science_deadline=$((SECONDS + 600))

for role in provider hf-runner chf-runner; do
    image_current_inputs "$role"
    operation_call "select $role scientific build output" 30 stdio \
        python3 -I -S -B "$shared/../hub/image_build.py" current-image "$root" "$run" "$role" "$NMR_SELECTED_DOCKER_ENDPOINT" > "$run/inputs/$role.id"
    read -r image < "$run/inputs/$role.id"
    operation_metadata "$run/inputs/$role.image.json" image inspect --format \
        '{"id":{{json .Id}},"user":{{json (index .Config "User")}},"labels":{{json (index .Config "Labels")}},"os":{{json .Os}},"architecture":{{json .Architecture}}}' "$image"
done
operation_call 'bind scientific campaign and references' 30 stdio "${science_python[@]}" plan --run "$run" "$@"
while IFS= read -r -d '' assignment; do export "$assignment"; done < "$run/inputs/campaign.env"
read -r campaign_kind < "$run/inputs/campaign-kind"
read -r fault_family < "$run/inputs/campaign-family"
read -r fault_action < "$run/inputs/campaign-action"
read -r fault_root < "$run/inputs/campaign-fault_root"
read -r handoff_root < "$run/inputs/campaign-handoff_root"
read -r owner < "$run/inputs/campaign-owner"

for role in provider hf-runner chf-runner; do
    read -r image < "$run/inputs/$role.id"
    inventory_role=$role
    if [[ $role == provider ]]; then inventory_role=parent; else inventory_role=${role%-runner}; fi
    operation_run 90 --network none --read-only --user 65532:65532 --cap-drop ALL \
        --security-opt no-new-privileges:true --cpus 1 --memory 256m --memory-swap 256m --pids-limit 64 \
        --entrypoint python --mount "type=bind,src=$source_root/tests/installed/image_inventory.py,dst=/inventory.py,readonly" \
        "$image" -P -B /inventory.py "$inventory_role"
    cp -- "$run/logs/worker-${#operation_worker_results[@]}/stdout.log" "$run/inputs/installed-$role.json"
    operation_remove "$operation_container"
done
read -r image < "$run/inputs/provider.id"
operation_run 30 --network none --read-only --user 65532:65532 --cap-drop ALL \
    --security-opt no-new-privileges:true --cpus 1 --memory 256m --memory-swap 256m --pids-limit 64 \
    --entrypoint python --mount "type=bind,src=$source_root/tests/installed/scientific_service_observer.py,dst=$observer,readonly" \
    "$image" -P -B "$observer" memory
cp -- "$run/logs/worker-${#operation_worker_results[@]}/stdout.log" "$run/inputs/engine-memory.json"
operation_remove "$operation_container"
science_python_admission=("${science_python[@]}" admit "$run")
operation_call 'admit installed scientific roles and engine headroom' 30 stdio "${science_python_admission[@]}" installed

for lane in hf chf; do
    if [[ $lane == hf ]]; then volume=$HF_CHECKPOINT_VOLUME; else volume=$CHF_CHECKPOINT_VOLUME; fi
    operation_metadata "$run/inputs/$lane.checkpoint-volume" volume inspect --format '{{.Name}}' "$volume"
    [[ $(< "$run/inputs/$lane.checkpoint-volume") == "$volume" ]]
done
operation_call 'render fixed scientific topology' 30 stdio \
    "${engine[@]}" compose --env-file /dev/null -p "$owner" -f "$source_root/compose/provider.yaml" \
    -f "$source_root/compose/scientific-service-test.yml" -f "$run/fault-compose.json" config --format json > "$run/compose.json"

# Anonymous volumes remain owned by this exact final anchor. Shared removal of
# the anchor with --volumes retires them after every scientific borrower.
read -r fixture_image < "$run/inputs/test-image.id"
anchor_grants=(--network none --init --user 0:0 --read-only --cap-drop ALL --cap-add CHOWN
    --security-opt no-new-privileges:true --cpus 1 --memory 512m --memory-swap 512m --pids-limit 128
    --entrypoint python --mount "type=bind,src=$source_root/tests/installed/scientific_service_observer.py,dst=$observer,readonly")
for directory in fixture-state fixture-config fixture-interpreter fixture-ipc lifetime; do
    anchor_grants+=(--mount "type=volume,dst=/$directory")
done
for directory in hf-session chf-session; do
    anchor_grants+=(--mount "type=volume,dst=/$directory,volume-driver=local,volume-opt=type=tmpfs,volume-opt=device=tmpfs,\"volume-opt=o=size=1m,uid=65532,gid=65532,mode=0700\"")
done
operation_create "${anchor_grants[@]}" "$fixture_image" -P -B "$observer" initialize
anchor=$operation_container
operation_retire_order=("$anchor")
operation_call 'initialize exact fixture volume roots' 30 stdio "${engine[@]}" start --attach "$anchor"
operation_call 'capture exact anonymous fixture volumes' 30 stdio "${engine[@]}" inspect --format '{{json .}}' "$anchor" > "$run/inputs/volume-anchor.json"

create_role() {
    local role=$1 image network=none
    local -a options=() grants=() application=()
    operation_call "project $role scientific grants" 30 stdio "${science_python[@]}" project "$run" "$role"
    mapfile -d '' -t options < "$run/inputs/$role.options"
    mapfile -d '' -t grants < "$run/inputs/$role.grants"
    mapfile -d '' -t application < "$run/inputs/$role.application"
    mapfile -d '' -t image_arguments < "$run/inputs/$role.image"
    [[ ${options[0]} == --container-user && ${#options[@]} == 2 && ${#image_arguments[@]} == 1 ]]
    if [[ $role == provider ]]; then network=container:${service_ids[fixture]}; fi
    operation_create --network "$network" --user "${options[1]}" \
        --label "io.numpde.nmrpeak.scientific-role=$role" \
        "${grants[@]}" "${image_arguments[0]}" "${application[@]}"
    service_ids[$role]=$operation_container
    operation_retire_order=("${service_ids[provider]-}" "${service_ids[hf-runner]-}" "${service_ids[chf-runner]-}" "${service_ids[fixture]-}" "$anchor")
    # Empty entries are never lifecycle identities.
    local -a admitted_order=()
    for image in "${operation_retire_order[@]}"; do [[ -z $image ]] || admitted_order+=("$image"); done
    operation_retire_order=("${admitted_order[@]}")
}

science_exec() {
    local role=$1 output=$2; shift 2
    operation_call "observe $role scientific boundary" 30 stdio \
        "${engine[@]}" exec "${service_ids[$role]}" python -P -B "$observer" "$@" > "$run/$output"
}

sample() {
    science_exec fixture observed-peer.json peer
    if [[ -n ${service_ids[provider]-} ]]; then science_exec provider observed-handoff.json handoff "$handoff_root"; fi
    if [[ -n $fault_family && -n ${service_ids[$fault_family-runner]-} ]]; then
        science_exec "$fault_family-runner" observed-fault.json fault "$fault_root"
    fi
}

science_admit() { operation_call "admit scientific $1" 30 stdio "${science_python[@]}" admit "$run" "$1"; }
science_wait() {
    local stage=$1 budget=$2 status deadline=$((SECONDS + $2))
    while :; do
        sample
        if [[ $stage == active ]]; then
            science_exec "$fault_family-runner" observed-active.json active
        fi
        status=0
        operation_call "check scientific $stage" 30 stdio "${science_python[@]}" pending "$run" "$stage" || status=$?
        if [[ $status == 0 ]]; then return 0; fi
        [[ $status == 3 ]] || return "$status"
        if (( SECONDS >= deadline || SECONDS >= science_deadline )); then
            printf 'Scientific campaign did not reach %s within its preselected allowance.\n' "$stage" >&2
            return 124
        fi
        sleep 0.2
    done
}

arm_fault() {
    local action=$1 original=null
    if [[ -f $run/inputs/original-worker.json ]]; then original=$(< "$run/inputs/original-worker.json"); fi
    operation_call 'arm original scientific worker observer' 30 stdio "${engine[@]}" exec --detach \
        "${service_ids[$fault_family-runner]}" python -P -B "$observer" arm "$fault_root" "$action" "$original"
    science_wait armed 10
    if [[ $campaign_kind != startup ]]; then
        science_wait injected 10
        science_admit injected
    fi
}

runtime_snapshot() {
    local stage=$1 role
    for role in provider hf-runner chf-runner; do science_exec "$role" "observed-runtime-$role.json" runtime; done
    science_admit "$stage"
}

record_containers() {
    local output=$1 role
    for role in provider hf-runner chf-runner fixture; do
        operation_call "retain $role exact scientific state" 30 stdio "${engine[@]}" inspect --format '{{json .}}' "${service_ids[$role]}" > "$run/inputs/$role.container.json"
    done
    operation_call 'assemble scientific container observations' 30 stdio \
        "${science_python[@]}" collect "$run" "$output"
}

create_role fixture
operation_call 'start isolated scientific fixture' 30 stdio "${engine[@]}" start "${service_ids[fixture]}"
science_wait peer 30
science_admit baseline
for role in hf-runner chf-runner; do
    create_role "$role"
    operation_call "start exact $role" 30 stdio "${engine[@]}" start "${service_ids[$role]}"
done
if [[ $campaign_kind == startup ]]; then arm_fault "$fault_action"; fi
create_role provider
operation_call 'record scientific provider startup intent' 30 stdio "${science_python[@]}" clock "$run" startup
operation_call 'start actual scientific provider' 30 stdio "${engine[@]}" start "${service_ids[provider]}"
record_containers started.json
science_wait service 240
if [[ $campaign_kind == startup ]]; then science_wait injected 10; science_admit injected; fi
operation_call 'admit scientific startup timing' 30 stdio "${science_python[@]}" clock "$run" ready
runtime_snapshot before
if [[ $campaign_kind == idle ]]; then
    science_wait idle 30
    science_admit idle-initial
    arm_fault kill
    science_wait withdrawn 10
    science_admit withdrawn
fi
operation_call 'release selected six scientific Jobs' 30 stdio "${engine[@]}" exec "${service_ids[fixture]}" python -P -B "$observer" touch release-jobs
case $campaign_kind in
    handoff)
        science_wait captured 120
        science_admit captured
        operation_call 'select captured original scientific worker' 30 stdio "${science_python[@]}" original "$run" "$fault_family"
        arm_fault kill
        operation_call 'release original captured handoff' 30 stdio "${engine[@]}" exec "${service_ids[provider]}" python -P -B "$observer" release-fault "$handoff_root"
        ;;
    delivery)
        science_wait ack 120
        held_until=$((SECONDS + 2))
        while :; do
            sample; science_admit delivery-held
            (( SECONDS < held_until )) || break
            sleep 0.2
        done
        operation_call 'release original durable acknowledgement retry' 30 stdio "${engine[@]}" exec "${service_ids[fixture]}" python -P -B "$observer" touch release-ack
        ;;
    active)
        if [[ $fault_action == cleanup ]]; then
            science_wait cleanup 30
            science_admit cleanup-pending
            operation_call 'release observed scientific close' 30 stdio "${engine[@]}" exec "${service_ids[$fault_family-runner]}" python -P -B "$observer" release-fault /run/nmrpeak/qualification-close
        else
            science_wait active 120
            science_admit active-held
            arm_fault "$fault_action"
            operation_call 'release healthy sibling scientific history' 30 stdio "${engine[@]}" exec "${service_ids[fixture]}" python -P -B "$observer" touch release-healthy
            if [[ $fault_action == kill ]]; then
                science_wait withdrawn 10
                science_admit withdrawn
            fi
        fi
        ;;
esac
if [[ $campaign_kind == startup || $campaign_kind == active || $campaign_kind == idle ]]; then
    science_wait healthy 360
    science_admit healthy
fi
if [[ $fault_action == hold ]]; then
    operation_call 'release original held scientific worker' 30 stdio "${engine[@]}" exec "${service_ids[$fault_family-runner]}" python -P -B "$observer" release-fault "$fault_root"
    science_wait finished 10
    science_admit resumed
fi
science_wait passed 360
if [[ $campaign_kind == active || $campaign_kind == handoff ]]; then science_wait retired 31; fi
if [[ $campaign_kind == handoff || $fault_action == hold ]]; then
    science_wait withdrawn 10
    science_admit withdrawn
fi
if [[ $campaign_kind == active && $fault_action == cleanup ]]; then science_exec "$fault_family-runner" observed-closed.json closed; fi
sample
science_admit finished
if [[ $campaign_kind == handoff ]]; then
    held=$(< "$run/handoff-held.json")
    science_exec fixture handoff-exact-content.json exact-handoff "$held"
fi
runtime_snapshot after
science_admit stop-intent
operation_call 'cooperatively stop scientific provider' 90 stdio "${engine[@]}" stop --timeout 60 "${service_ids[provider]}"
for role in hf-runner chf-runner; do science_exec "$role" "observed-stop-$role.json" stop-proof; done
if [[ $campaign_kind == idle ]]; then
    operation_call 'retain stopped provider idle observations' 30 stdio "${engine[@]}" logs "${service_ids[provider]}" > "$run/provider.log" 2>&1
    operation_call 'project stopped provider idle observations' 30 stdio python3 -B "$source_root/tests/installed/scientific_service_observer.py" idle-log "$run/provider.log" > "$run/observed-idle-retirement.json"
fi
record_containers stopped.json
science_admit stop
for role in hf-runner chf-runner fixture; do
    operation_call "cooperatively stop scientific $role" 90 stdio "${engine[@]}" stop --timeout 60 "${service_ids[$role]}"
done
record_containers stopped.json
for role in provider hf-runner chf-runner fixture; do
    operation_call "retain scientific $role disclosure log" 30 stdio "${engine[@]}" logs "${service_ids[$role]}" > "$run/$role.log" 2>&1
done
operation_call 'retain actual scientific fixture artifacts' 30 stdio "${engine[@]}" cp "${service_ids[fixture]}:/fixture-state/." "$run/fixture-artifacts"
science_admit final
for role in provider hf-runner chf-runner fixture; do
    operation_remove "${service_ids[$role]}"
done
operation_remove "$anchor"
printf 'Scientific campaign evidence: %s\n' "$run"
