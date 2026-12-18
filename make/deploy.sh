#!/usr/bin/env bash
set -euo pipefail
unset NMRPEAK_IMAGE_ID NMRPEAK_HF_IMAGE_ID NMRPEAK_CHF_IMAGE_ID
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
source "${HUB_RELEASE_ROOT:?Run through make}/tools/deployment.sh"

deployment_compose_argv() {
    deployment_plan python3 -B -m make.deployment compose "$1" "$2" "$3"
}

deployment_admit() {
    local rendered=$2 run=$3
    deployment_plan python3 -B -m make.deployment probes \
        "$rendered" "$run/inputs/image-facts.json" "$run/inputs"
    deployment_probe provider
    deployment_probe hf-runner
    deployment_probe chf-runner
    read -r -d '' NMRPEAK_IMAGE_ID < "$run/inputs/provider.image"
    read -r -d '' NMRPEAK_HF_IMAGE_ID < "$run/inputs/hf-runner.image"
    read -r -d '' NMRPEAK_CHF_IMAGE_ID < "$run/inputs/chf-runner.image"
    export NMRPEAK_IMAGE_ID NMRPEAK_HF_IMAGE_ID NMRPEAK_CHF_IMAGE_ID
}

deployment_run "$root" "$@"
