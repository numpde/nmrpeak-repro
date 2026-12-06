#!/usr/bin/env bash
# Scientific volume policy stays here and in the pure checkpoint projection.
# Shared owners hold cross-checkout exclusion, every client/worker, and results.
set -euo pipefail

checkpoint_run() {
    set -euo pipefail
    local checkpoint_action=$1 selection=$2 release_or_confirmation=$3 archive=$4 volume_name=$5
    local root endpoint run image checkpoint_descriptor helper_action
    local -a create_arguments=() worker_options=() worker_grants=() worker_application=()
    root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
    endpoint=${NMR_SELECTED_DOCKER_ENDPOINT:?Select the engine through Make}
    export PYTHONPATH=$root:${HUB_RELEASE_ROOT:?Run through make}
    source "${HUB_RELEASE_ROOT:?Run through make}/tools/container_operation.sh"
    operation_begin "$root" "checkpoint-$checkpoint_action" "$selection" checkpoint.json
    run=$operation_record_run
    source "$operation_tools/test.sh"
    test_capture provider
    read -r image < "$run/inputs/test-image.id"
    operation_call --controller 'admit scientific checkpoint declaration' untimed stdio \
        bash -c 'trap "" HUP INT TERM; exec "$@"' bash \
        python3 -B -m make.checkpoint prepare "$checkpoint_action" "$root" "$run" "$selection" \
        "$release_or_confirmation" "$archive" "$volume_name" "$operation_source_revision"
    operation_metadata "$run/inputs/volume-names" volume ls --filter "name=^$volume_name$" --format '{{.Name}}'
    if [[ ! -s $run/inputs/volume-names ]]; then
        [[ $checkpoint_action == import ]] || { printf '%s\n' 'Cannot recover a checkpoint volume that does not exist.' >&2; return 2; }
        operation_call --controller 'capture bounded checkpoint bytes' untimed stdio \
            bash -c 'trap "" HUP INT TERM; exec "$@"' bash \
            python3 -B -m make.checkpoint member "$run"
        mapfile -d '' -t create_arguments < "$run/inputs/create.argv"
        operation_call --effect 'create scientific checkpoint volume' 60 stdio \
            "${engine[@]}" "${create_arguments[@]}" > "$run/logs/volume-created"
        [[ $(cat "$run/logs/volume-created") == "$volume_name" ]]
        operation_metadata "$run/inputs/volume-observed.json" volume inspect --format \
            '{"Name":{{json .Name}},"Driver":{{json .Driver}},"Labels":{{json .Labels}}}' "$volume_name"
        operation_call 'admit original checkpoint volume creation' 30 stdio python3 -B -m make.checkpoint inspect "$run" created
        operation_effect_pending=false
        operation_call 'project checkpoint population' 30 stdio python3 -B -m make.checkpoint worker "$run" populate
        mapfile -d '' -t worker_options < "$run/inputs/worker.options"
        mapfile -d '' -t worker_grants < "$run/inputs/worker.grants"
        mapfile -d '' -t worker_application < "$run/inputs/worker.application"
        [[ ${worker_options[0]} == --container-user && ${#worker_options[@]} == 2 ]]
        exec {checkpoint_descriptor}< "$run/inputs/checkpoint.pt"
        operation_run --stdin "$checkpoint_descriptor" 3600 --pull never --network none \
            --user "${worker_options[1]}" "${worker_grants[@]}" "$image" "${worker_application[@]}"
        exec {checkpoint_descriptor}<&-
        operation_remove "$operation_container"
    else
        [[ $(cat "$run/inputs/volume-names") == "$volume_name" ]]
    fi
    operation_metadata "$run/inputs/volume-observed.json" volume inspect --format \
        '{"Name":{{json .Name}},"Driver":{{json .Driver}},"Labels":{{json .Labels}}}' "$volume_name"
    operation_call 'admit persistent checkpoint identity' 30 stdio python3 -B -m make.checkpoint inspect "$run" existing
    if [[ $checkpoint_action == recover ]]; then
        operation_metadata "$run/inputs/attached-containers" ps --all --quiet --no-trunc --filter "volume=$volume_name"
        [[ ! -s $run/inputs/attached-containers ]] || { printf '%s\n' 'Cannot recover a checkpoint volume while a container borrows it.' >&2; return 2; }
        helper_action=recoverable
    else
        helper_action=verify
    fi
    operation_call 'project checkpoint admission worker' 30 stdio python3 -B -m make.checkpoint worker "$run" "$helper_action"
    mapfile -d '' -t worker_options < "$run/inputs/worker.options"
    mapfile -d '' -t worker_grants < "$run/inputs/worker.grants"
    mapfile -d '' -t worker_application < "$run/inputs/worker.application"
    [[ ${worker_options[0]} == --container-user && ${#worker_options[@]} == 2 ]]
    operation_run 3600 --pull never --network none --user "${worker_options[1]}" \
        "${worker_grants[@]}" "$image" "${worker_application[@]}"
    operation_remove "$operation_container"
    if [[ $checkpoint_action == recover ]]; then
        operation_metadata "$run/inputs/volume-observed.json" volume inspect --format \
            '{"Name":{{json .Name}},"Driver":{{json .Driver}},"Labels":{{json .Labels}}}' "$volume_name"
        operation_call 'recheck original checkpoint ownership' 30 stdio python3 -B -m make.checkpoint inspect "$run" existing
        operation_metadata "$run/inputs/attached-containers" ps --all --quiet --no-trunc --filter "volume=$volume_name"
        [[ ! -s $run/inputs/attached-containers ]]
        operation_call --effect 'remove confirmed incomplete checkpoint' 60 stdio \
            "${engine[@]}" volume rm "$volume_name" > "$run/logs/volume-removed"
        [[ $(cat "$run/logs/volume-removed") == "$volume_name" ]]
        operation_metadata "$run/inputs/volume-names" volume ls --filter "name=^$volume_name$" --format '{{.Name}}'
        [[ ! -s $run/inputs/volume-names ]]
        operation_effect_pending=false
        operation_call 'record checkpoint recovery' 30 stdio python3 -B -m make.checkpoint complete "$run" recovered
    else
        operation_call 'record checkpoint admission' 30 stdio python3 -B -m make.checkpoint complete "$run" admitted
        printf '%s\n' "$volume_name"
    fi
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
    root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
    export PYTHONPATH=$root:${HUB_RELEASE_ROOT:?Run through make}
    case ${1-} in
        import) [[ $# == 4 ]]; checkpoint_action=import; selection=$2; release_or_confirmation=$3; archive=$4 ;;
        recover) [[ $# == 3 ]]; checkpoint_action=recover; selection=$2; release_or_confirmation=$3; archive= ;;
        *) printf '%s\n' 'Use checkpoint import RUNNER RELEASE ARCHIVE or recover VOLUME CONFIRM.' >&2; exit 2 ;;
    esac
    volume_name=$(python3 -B -m make.checkpoint key "$checkpoint_action" "$root" "$selection" "$release_or_confirmation")
    exec python3 -I -S -B "${HUB_RELEASE_ROOT:?Run through make}/hub/work.py" resource-lease \
        "${NMR_SELECTED_DOCKER_ENDPOINT:?Select the engine through Make}" "volume:$volume_name" -- \
        bash -c 'source "$1"; shift; checkpoint_run "$@"' bash "$root/scripts/checkpoint-volume.sh" \
        "$checkpoint_action" "$selection" "$release_or_confirmation" "$archive" "$volume_name"
fi
