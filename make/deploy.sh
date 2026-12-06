#!/usr/bin/env bash
set -euo pipefail
unset NMRPEAK_IMAGE_ID
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
source "${HUB_RELEASE_ROOT:?Run through make}/tools/deployment.sh"

deployment_compose_argv() {
    deployment_plan python3 -B -m make.deployment compose "$1" "$2" "$3"
}

deployment_admit() {
    local root=$1 rendered=$2 run=$3 endpoint=$4 revision=$5
    local -a images
    deployment_plan docker --host "$endpoint" compose --env-file /dev/null \
        --project-directory "$root" -f "$root/compose/images.yaml" \
        config --no-path-resolution --format json > "$run/inputs/image-declarations.json"
    deployment_plan python3 -B -m make.deployment select \
        "$root" "$rendered" "$run/inputs/image-declarations.json" "$endpoint" "$run/inputs"
    mapfile -d '' -t images < "$run/inputs/images.argv"
    deployment_images "$run/inputs/images.jsonl" "${images[@]}"
    deployment_plan python3 -B -m make.deployment probes \
        "$rendered" "$run/inputs/images.jsonl" "$run/inputs"
    deployment_probe provider
    deployment_probe hf-runner
    deployment_probe chf-runner
    read -r NMRPEAK_IMAGE_ID < "$run/inputs/provider-image-id"
    export NMRPEAK_IMAGE_ID
}

deployment_run "$root" "$@"
