#!/usr/bin/env bash
set -euo pipefail
umask 077

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
shared=${HUB_RELEASE_ROOT:?Run through make}/tools
source "$shared/container_operation.sh"
source "$shared/image_build.sh"
benchmark_python=(env -i PATH=/usr/bin:/bin PYTHONPATH="$root:${HUB_RELEASE_ROOT:?Run through make}" \
    PYTHONDONTWRITEBYTECODE=1 python3 -B -m benchmark_tools.operation)

read -r -a selected_lanes <<< "${NMRPEAK_BENCHMARK_MODELS:-hf chf}"
read -r -a device_selectors <<< "${NMRPEAK_BENCHMARK_DEVICES:-all}"
read -r -a selected_cases <<< "${NMRPEAK_BENCHMARK_CASES:-}"
threads=${NMRPEAK_BENCHMARK_THREADS:-8}
warmups=${NMRPEAK_BENCHMARK_WARMUPS:-3}
repetitions=${NMRPEAK_BENCHMARK_REPETITIONS:-20}
timeout=${NMRPEAK_BENCHMARK_TIMEOUT:-7200}

if [[ ${#selected_lanes[@]} == 0 || ${#device_selectors[@]} == 0 ]]; then
    printf '%s\n' 'Benchmark selection requires at least one model lane and one device selector.' >&2
    exit 2
fi
if [[ ! $timeout =~ ^[1-9][0-9]*$ || $timeout -gt 7200 ]]; then
    printf '%s\n' 'Benchmark TIMEOUT must be an integer from 1 through 7200 seconds.' >&2
    exit 2
fi

operation_begin --exclusive "$root" benchmark benchmark benchmark.json
run=$operation_record_run
endpoint=$NMR_SELECTED_DOCKER_ENDPOINT
export PYTHONPATH=$root:${HUB_RELEASE_ROOT:?Run through make}

operation_call --controller 'capture benchmark source' untimed stdio \
    python3 -I -S -B "$shared/../hub/image_build.py" source \
    "$root" "$run" benchmark_tools

for profile in hf-runner chf-runner benchmark; do
    id_file=$run/inputs/$profile.image-id
    facts_file=$run/inputs/$profile.image.json
    image_current_inputs "$profile"
    operation_call --controller "select $profile image" untimed stdio \
        python3 -I -S -B "$shared/../hub/image_build.py" current-image \
        "$root" "$run" "$profile" "$endpoint" > "$id_file"
    image_id=$(< "$id_file")
    if [[ ! $image_id =~ ^sha256:[0-9a-f]{64}$ ]]; then
        printf 'Cannot select benchmark image for profile %s: shared build output is not a complete image ID.\n' "$profile" >&2
        exit 2
    fi
    operation_metadata "$facts_file" image inspect --format \
        '{"id":{{json .Id}},"labels":{{json (index .Config "Labels")}},"os":{{json .Os}},"architecture":{{json .Architecture}}}' \
        "$image_id"
done

version_file=$run/inputs/docker-server-version
operation_metadata "$version_file" version --format '{{.Server.Version}}'
docker_server_version=$(< "$version_file")

plan_arguments=(benchmark_tools.operation initialize
    --root "$root"
    --run "$run"
    --revision "$operation_source_revision"
    --docker-server-version "$docker_server_version"
    --threads "$threads"
    --warmups "$warmups"
    --repetitions "$repetitions")
for profile in hf-runner chf-runner benchmark; do
    plan_arguments+=(--image "$profile=$(< "$run/inputs/$profile.image-id")")
    plan_arguments+=(--image-facts "$profile=$run/inputs/$profile.image.json")
done
for lane in "${selected_lanes[@]}"; do plan_arguments+=(--lane "$lane"); done
for device in "${device_selectors[@]}"; do plan_arguments+=(--device "$device"); done
for case_id in "${selected_cases[@]}"; do plan_arguments+=(--case "$case_id"); done
operation_call --controller 'admit benchmark inputs' untimed stdio \
    "${benchmark_python[@]}" "${plan_arguments[@]:1}"

declare -a selected_devices
if [[ ${device_selectors[*]} == cpu ]]; then
    selected_devices=(baseline-cpu cpu)
else
    mapfile -t gpu_devices < "$run/inputs/selected-devices"
    selected_devices=(baseline-cpu cpu "${gpu_devices[@]}")
fi

for lane in "${selected_lanes[@]}"; do
    volume=$(< "$run/inputs/$lane.checkpoint-volume")
    expected_volume=$volume
    operation_metadata "$run/inputs/$lane.volume-name" volume inspect --format '{{.Name}}' "$volume"
    if [[ $(< "$run/inputs/$lane.volume-name") != "$expected_volume" ]]; then
        printf 'Cannot benchmark %s: selected checkpoint volume identity differs.\n' "$lane" >&2
        exit 2
    fi
done

for device in "${selected_devices[@]}"; do
    for lane in "${selected_lanes[@]}"; do
        volume=$(< "$run/inputs/$lane.checkpoint-volume")
        run_id=$lane-$device
        operation_call --controller 'record benchmark host activity' untimed stdio \
        "${benchmark_python[@]}" before \
            --run "$run" --run-id "$run_id"

        if [[ $device == baseline-cpu ]]; then
            profile=$lane-runner
            compute_device=cpu
        elif [[ $device == cpu ]]; then
            profile=benchmark
            compute_device=cpu
        else
            profile=benchmark
            compute_device=cuda
        fi
        image_id=$(< "$run/inputs/$profile.image-id")
        checkpoint_sha256=$(< "$run/inputs/$lane.checkpoint-sha256")
        create_arguments=(
            --init
            --network none
            --read-only
            --cap-drop ALL
            --security-opt no-new-privileges:true
            --pids-limit 256
            --cpus 8
            --memory 32g
            --memory-swap 32g
            --shm-size 1g
            --tmpfs /tmp:rw,noexec,nosuid,nodev,size=2g,mode=1777
            --mount "type=volume,src=$volume,dst=/checkpoint,readonly,volume-nocopy"
            --mount "type=bind,src=$run/inputs/repository/benchmark_tools,dst=/harness/benchmark_tools,readonly"
            --env PYTHONPATH=/harness:/opt/nmrpeak:/opt/unicore
            --env PYTHONHASHSEED=1
            --env CUBLAS_WORKSPACE_CONFIG=:4096:8
            --env OMP_NUM_THREADS=$threads
            --env MKL_NUM_THREADS=$threads
            --env HF_HUB_OFFLINE=1
            --env TRANSFORMERS_OFFLINE=1
            --env TOKENIZERS_PARALLELISM=false
            --env WANDB_DISABLED=true
            --env WANDB_MODE=offline
            --env TORCH_HOME=/tmp/torch
            --env XDG_CACHE_HOME=/tmp/cache
            --entrypoint python
        )

        if [[ $compute_device == cuda ]]; then
            if [[ ! $device =~ ^GPU-[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$ ]]; then
                printf 'Cannot benchmark: invalid GPU selector %s.\n' "$device" >&2
                exit 2
            fi
            create_arguments+=(--gpus "device=$device"
                --env NVIDIA_DRIVER_CAPABILITIES=compute,utility
                --env CUDA_VISIBLE_DEVICES=0)
        else
            create_arguments+=(--env CUDA_VISIBLE_DEVICES=
                --env NVIDIA_VISIBLE_DEVICES=void)
        fi
        create_arguments+=(
            "$image_id"
            -m benchmark_tools.worker
            --lane "$lane"
            --device "$compute_device"
            --checkpoint "$checkpoint_sha256"
            --corpus /harness/benchmark_tools/cases.json
            --threads "$threads"
            --warmups "$warmups"
            --repetitions "$repetitions"
        )
        if [[ $device == baseline-cpu ]]; then create_arguments+=(--baseline); fi
        for case_id in "${selected_cases[@]}"; do create_arguments+=(--case "$case_id"); done

        worker_result_count_before=${#operation_worker_results[@]}
        worker_exit=0
        operation_run "$timeout" "${create_arguments[@]}" || worker_exit=$?
        worker_result_count_after=${#operation_worker_results[@]}

        if (( worker_result_count_after == worker_result_count_before + 1 )); then
            operation_call --controller 'record benchmark worker' untimed stdio \
                "${benchmark_python[@]}" record-worker \
                --run "$run" --run-id "$run_id" \
                --worker-logs "$run/logs/worker-$worker_result_count_after" --exit-code "$worker_exit"
        elif (( worker_exit == 0 )); then
            printf '%s\n' 'Benchmark worker returned without a retained operation result.' >&2
            exit 70
        fi

        if (( worker_exit != 0 )); then break 2; fi
    done
done

operation_call --controller 'write benchmark report' untimed stdio \
    "${benchmark_python[@]}" finish --run "$run"
printf 'Benchmark report: %s\n' "$run/benchmark/comparison.md"
