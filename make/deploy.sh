#!/usr/bin/env bash
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
source "$root/make/bootstrap/acquisition/tools/deployment.sh"
deployment_compose_argv() {
    deployment_plan python3 -B -m make.deployment compose "$1" "$2" "$3"
}
deployment_admit() {
    local root=$1 rendered=$2 run=$3 endpoint=$4 revision=$5
    local -a images
    deployment_plan python3 -B -m make.deployment image-refs "$rendered" "$run/inputs/images.argv"
    mapfile -d '' -t images < "$run/inputs/images.argv"
    deployment_images "$run/inputs/images.jsonl" "${images[@]}"
    deployment_plan python3 -B -m make.deployment prepare "$root" "$rendered" "$run/inputs/images.jsonl" "$run" "$revision"
    deployment_probe provider
    deployment_probe hf-runner
    deployment_probe chf-runner
}
deployment_run "$root" "$@"
