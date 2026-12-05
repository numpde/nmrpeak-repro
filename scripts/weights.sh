#!/usr/bin/env bash
# The product declares the Zenodo object. The shared byte owner resumes and
# authenticates it; the shared acquisition scope owns route and worker lifetime.
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
export PYTHONPATH=$root
source "$root/make/bootstrap/acquisition/tools/container_operation.sh"
case ${1-} in
    check)
        [[ $# == 1 ]]
        operation_begin --host "$root" weights-check archive weights.json
        operation_call --controller 'admit scientific weights archive' untimed stdio \
            bash -c 'trap "" HUP INT TERM; exec "$@"' bash \
            python3 -B -m repository_checks.nmrpeak_weights check "$root"
        ;;
    download)
        [[ $# == 3 && $3 != none ]]
        export NMR_SELECTED_DOCKER_ENDPOINT=$2
        route=$3
        operation_begin "$root" weights-download archive weights.json
        run=$operation_record_run
        source "$operation_tools/test.sh"
        test_capture provider
        source_root=$run/inputs/repository
        read -r image < "$run/inputs/test-image.id"
        operation_call 'select durable weights destination' 30 stdio python3 -B -m repository_checks.nmrpeak_weights location "$root" > "$run/inputs/weights-directory"
        read -r artifact_pool < "$run/inputs/weights-directory"
        mkdir -p -m 700 -- "$artifact_pool"
        grants=(--read-only --cap-drop ALL --security-opt no-new-privileges:true --cpus 2 --memory 512m --pids-limit 64
            --tmpfs /tmp:rw,nosuid,nodev,size=64m --env PYTHONPATH=/recipe --env PYTHONDONTWRITEBYTECODE=1 --entrypoint python
            --mount "type=bind,src=$artifact_pool,dst=/pool"
            --mount "type=bind,src=$source_root/repository_checks/nmrpeak_weights.py,dst=/recipe/repository_checks/nmrpeak_weights.py,readonly"
            --mount "type=bind,src=$source_root/families/nmrpeak/weights.declaration.json,dst=/recipe/families/nmrpeak/weights.declaration.json,readonly"
            --mount "type=bind,src=$source_root/make/bootstrap/acquisition/acquisition_tool/context.py,dst=/recipe/make/bootstrap/acquisition/acquisition_tool/context.py,readonly"
            --mount "type=bind,src=$source_root/make/bootstrap/acquisition/acquisition_tool/adapters/public_release.py,dst=/recipe/make/bootstrap/acquisition/acquisition_tool/adapters/public_release.py,readonly")
        operation_call --controller --acquisition-receipt "$run/logs/weights.retired" 'acquire declared Zenodo weights' untimed stdio \
            bash "$operation_tools/acquire.sh" "$NMR_SELECTED_DOCKER_ENDPOINT" "$image" "$route" \
            --retired-receipt "$run/logs/weights.retired" "${grants[@]}" -- \
            -B -m repository_checks.nmrpeak_weights fetch /recipe /pool
        ;;
    *) printf '%s\n' 'Use weights check or download ENDPOINT NETWORK_INTERFACE.' >&2; exit 2 ;;
esac
