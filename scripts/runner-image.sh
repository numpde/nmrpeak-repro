#!/usr/bin/env bash
set -euo pipefail

readonly selection="${1:-}"
readonly target="${2:-}"

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

if [[ "$selection" == benchmark ]]; then
    [[ "$target" == benchmark-cu128 ]] || fail 'benchmark image target must be benchmark-cu128'
else
    [[ "$target" == cpu-x86_64 ]] || fail "runner image target must be cpu-x86_64: ${target:-<unset>}"
fi

readonly repo_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")"
source "$repo_root/scripts/image-operation-lock.sh"
readonly python="${PYTHON:-python3}"
readonly revision="$(git -C "$repo_root" rev-parse --verify HEAD)"
[[ -z "$(git -C "$repo_root" status --short)" ]] ||
    fail 'cannot build a runner from a checkout with uncommitted changes'
selected_runners="$(PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$repo_root" \
    "$python" -m repository_checks.nmrpeak_image_inputs runners "$repo_root" "$revision" "$selection")"
mapfile -t runners <<<"$selected_runners"
hold_image_operation_lock "$repo_root"

source "$repo_root/scripts/network-interface.sh"
select_network_interface
readonly network_interface="$NETWORK_INTERFACE_SELECTED"
require_local_docker
docker() { command docker --host "$NMRPEAK_DOCKER_HOST" "$@"; }
[[ "${NMRPEAK_WHEELHOUSE_INPUT_ORIGIN:-}" == 'command line' && -n "${NMRPEAK_WHEELHOUSE_INPUT:-}" ]] ||
    fail 'set WHEELHOUSE to the existing shared wheelhouse directory on the command line'
[[ -d "$NMRPEAK_WHEELHOUSE_INPUT" && ! -L "$NMRPEAK_WHEELHOUSE_INPUT" ]] ||
    fail 'WHEELHOUSE must name an existing directory, not a symlink'
wheelhouse=''
IFS= read -r -d '' wheelhouse < <(realpath -e -z -- "$NMRPEAK_WHEELHOUSE_INPUT") || fail 'could not resolve WHEELHOUSE'
readonly wheelhouse
[[ "$wheelhouse" != / && "$wheelhouse" != *','* && "$wheelhouse" != *$'\n'* && "$wheelhouse" != *$'\r'* ]] ||
    fail 'WHEELHOUSE must be a selected subdirectory path without commas or line breaks'
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$repo_root" "$python" -m repository_checks.wheelhouse_tool_asset check "$wheelhouse" ||
    fail 'the pinned wheelhouse tool is missing or invalid; run make wheelhouse/tool first'
tool_metadata="$(PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$repo_root" "$python" -c 'from repository_checks.wheelhouse_tool_asset import TOOL_NAME, TOOL_SHA256; print(TOOL_NAME, TOOL_SHA256)')"
read -r tool_name tool_sha256 <<<"$tool_metadata"
readonly tool="$wheelhouse/$tool_name"

build_runner() (
    set +m
    readonly runner="$1"
    case "$runner" in
        nmrpeak_chf_v1)
            readonly image_repository="numpde/nmrpeak-chf-runner"
            readonly contract_id="nmrpeak.contribution.chf.v1"
            readonly entrypoint='["/usr/local/bin/python","-P","-m","nmrpeak_provider.native_launcher","nmrpeak_chf_v1","provider_core.process_worker"]'
            ;;
        nmrpeak_hf_v1)
            readonly image_repository="numpde/nmrpeak-hf-runner"
            readonly contract_id="nmrpeak.contribution.hf.v1"
            readonly entrypoint='["/usr/local/bin/python","-P","-m","nmrpeak_provider.native_launcher","nmrpeak_hf_v1","provider_core.process_worker"]'
            ;;
        benchmark)
            readonly image_repository='nmrpeak-repro/benchmark'
            readonly entrypoint='["python","-m","benchmark_tools.worker"]'
            ;;
        *)
            fail "Declared runner has no image build policy: $runner"
            ;;
    esac

    run="$("$python" -B "$repo_root/make/bootstrap/acquisition/tools/work.py" --root "$repo_root" begin --revision "$revision" --operation build --profile "$runner-$target" --engine "$NMRPEAK_DOCKER_HOST" --wheelhouse "$wheelhouse" --output images.json)"
    printf 'Build record: %s\n' "$run" >&2
    build_label=${run##*/}
    tmp="$run/inputs/build"
    install -d -m 0700 -- "$tmp"
    : > "$run/logs/build.log"
    chmod 0600 -- "$run/logs/build.log"
    exec {build_stdout}>&1 {build_stderr}>&2
    exec > >(tee -a "$run/logs/build.log") 2>&1
    log_pid=$!
    proxy_pid=''
    engine_active=0
    build_inputs_streamed=0
    worker_cid=''
    worker_label=''
    cleanup() {
        local status=$?
        trap - EXIT
        if (( engine_active )) && [[ -n "$worker_cid" ]] && retire_image_worker "$worker_cid" "$worker_label"; then
            engine_active=0
        fi
        if [[ -n "$proxy_pid" ]] && (( ! engine_active )); then
            kill "$proxy_pid" 2>/dev/null || true
            wait "$proxy_pid" 2>/dev/null || true
        fi
        if (( engine_active )); then
            if (( build_inputs_streamed )) && ! trim_streamed_image_capture "$tmp"; then
                printf 'Cannot confirm removal of streamed image build inputs at %s.\n' "$tmp" >&2
            fi
            printf 'Build or report retirement is unconfirmed; preserve %s, inspect report CID files, proxy.log and containers nmrpeak-{native,scientific,benchmark}-report-%s and proxy PID %s before cleanup or retrying.\n' "$tmp" "${build_label}" "${proxy_pid:-none}" >&2
        fi
        exec >&"$build_stdout" 2>&"$build_stderr"
        if (( ! engine_active )); then
            if ! wait "$log_pid"; then
                printf 'Cannot finish the retained build log at %s.\n' "$run" >&2
                (( status != 0 )) || status=1
            fi
            if (( status == 0 )); then
                "$python" -B "$repo_root/make/bootstrap/acquisition/tools/work.py" --root "$repo_root" publish "$run" --image-id-file "$image_id_file" "${tags[@]}" || status=$?
            else
                "$python" -B "$repo_root/make/bootstrap/acquisition/tools/work.py" --root "$repo_root" fail "$run" --exit-status "$status" ||
                    printf 'Cannot publish the settled failed build record at %s.\n' "$run" >&2
            fi
        fi
        exit "$status"
    }
    trap cleanup EXIT
    trap 'exit 129' HUP
    trap 'exit 130' INT
    trap 'exit 143' TERM

    readonly context="$tmp/context"
    install -d -m 0700 -- "$context"
    readonly image_input_id="$({
        PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$repo_root" \
            "$python" -m repository_checks.nmrpeak_image_inputs materialize \
            "$runner" "$repo_root" "$revision" "$context" \
            --source-allowlist "$tmp/source.json" --source-prefix "$context"
    })"
    if [[ "$runner" == benchmark ]]; then
        PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$repo_root" "$python" -m repository_checks.nmrpeak_lock \
            "$context" benchmark-cu128 "$context/containers/benchmark/requirements.lock"
    fi
    if [[ "$runner" == benchmark ]]; then
        readonly base='docker.io/library/python:3.12.16-slim-bookworm@sha256:623674a14ef93d052bb9b0de4dbf5f28eb578a35263838941cc8aa43213c1487'
    else
        readonly base='docker.io/library/python:3.14.10-slim-bookworm@sha256:59f6892d5620527923071f2ae8c374f90a9208728b70ff6e72e80d75ae2dc8ff'
    fi
    base_id="$(docker image inspect "$base" --format '{{.Id}}')" || fail 'the pinned Python base image must already exist on the selected Docker engine'
    [[ "$base_id" =~ ^sha256:[0-9a-f]{64}$ ]] || fail 'the pinned Python base image has an invalid Docker identity'
    printf '%s\n' "$base_id" >"$tmp/base.id"
    operator_uid="$(PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$repo_root" "$python" -m deployment.operator_container_uid "$base_id")"
    readonly operator_uid
    git -C "$repo_root" show "$revision:repository_checks/image_wheel_report.py" >"$tmp/report.py"
    read -r report_helper_hash _ < <(sha256sum -- "$tmp/report.py")
    readonly report_input="$tmp/report-input"
    install -d -m 0755 -- "$report_input" "$report_input/dependencies" \
        "$report_input/families/nmrpeak/targets/cpu-x86_64" "$report_input/containers/benchmark"
    chmod 0711 -- "$tmp"
    if [[ "$runner" == benchmark ]]; then
        paths=(containers/benchmark/requirements.lock)
        profiles=(benchmark)
        dockerfile=containers/benchmark/Dockerfile
    else
        paths=(requirements-native.lock dependencies/provider-core-native.lock dependencies/provider-core-source.txt families/nmrpeak/targets/cpu-x86_64/requirements.lock)
        profiles=(native scientific)
        dockerfile="models/$runner/runner/Dockerfile.runner"
    fi
    for path in "${paths[@]}"; do
        install -m 0644 -- "$context/$path" "$report_input/$path"
    done
    engine_active=1
    set +e
    docker build --platform linux/amd64 --pull=false --network none --target installer \
        --iidfile "$tmp/installer.id" --file "$tmp/context/$dockerfile" "$tmp/context"
    installer_status=$?
    set -e
    [[ "$installer_status" == 0 ]] || fail 'The installer image build failed; inspect the preserved build capture.'
    installer_image="$(<"$tmp/installer.id")"
    [[ "$installer_image" =~ ^sha256:[0-9a-f]{64}$ ]] || fail 'Docker returned an invalid installer image ID.'
    [[ "$(docker image inspect "$installer_image" --format '{{.Id}} {{.Os}}/{{.Architecture}}')" == "$installer_image linux/amd64" ]] || \
        fail 'The installer image does not match its immutable Linux amd64 receipt.'
    engine_active=0

    selection_files=()
    for profile in "${profiles[@]}"; do
        if [[ "$profile" == native ]]; then
            locks=(requirements-native.lock dependencies/provider-core-native.lock dependencies/provider-core-source.txt)
            wheel_directory=wheels/native
        elif [[ "$profile" == scientific ]]; then
            locks=(families/nmrpeak/targets/cpu-x86_64/requirements.lock)
            wheel_directory=wheels/scientific
        else
            locks=(containers/benchmark/requirements.lock)
            wheel_directory=wheels
        fi
        lock_arguments=()
        for path in "${locks[@]}"; do
            read -r digest _ < <(sha256sum -- "$context/$path")
            lock_arguments+=(--lock-sha256 "$digest")
        done
        engine_active=1
        worker_cid="$tmp/$profile.cid"
        worker_label="${build_label}-$profile"
        set +e
        docker run --name "nmrpeak-$profile-report-${build_label}" --cidfile "$tmp/$profile.cid" \
            --label "io.numpde.nmrpeak.wheel-report=${build_label}-$profile" \
            --platform linux/amd64 --pull never --network none --read-only --user "$operator_uid:65532" --cap-drop ALL \
            --security-opt no-new-privileges --pids-limit 64 --memory 512m \
            --tmpfs /tmp:rw,nosuid,nodev,noexec,size=128m \
            --mount "type=bind,src=$report_input,dst=/input,readonly" \
            --mount "type=bind,src=$wheelhouse,dst=/wheelhouse,readonly" \
            --entrypoint python "$installer_image" -I -c "$(<"$tmp/report.py")" \
            --source /input --pool /wheelhouse --profile "$profile" "${lock_arguments[@]}" >"$tmp/$profile.report.json"
        report_status=$?
        set -e
        retire_image_worker "$worker_cid" "$worker_label" || fail "The $profile wheel report worker could not be confirmed retired."
        engine_active=0
        worker_cid=''
        [[ "$report_status" == 0 && "$image_worker_exit_code" == 0 ]] || fail "The $profile wheel report worker failed."
        "$python" -I -S "$tool" report --report "$tmp/$profile.report.json" --pool /wheelhouse --directory "$wheel_directory" >"$tmp/$profile.selection.json"
        selection_files+=("$tmp/$profile.selection.json")
    done
    "$python" -I -c 'import json,sys; print(json.dumps(sum((json.load(open(p)) for p in sys.argv[1:]), [])))' \
        "${selection_files[@]}" >"$tmp/selection.json"
    readonly selection_id="$("$python" -I -S "$tool" identity --manifest "$tmp/selection.json")"
    [[ "$selection_id" =~ ^[0-9a-f]{64}$ ]] || fail 'shared wheelhouse tool returned an invalid selection identity'
    read -r build_identity _ < <(printf 'nmrpeak-runner-build-v1\n%s\n%s\n%s\n%s\n%s\n' \
        "$revision" "$image_input_id" "$selection_id" "$report_helper_hash" "$tool_sha256" | sha256sum)
    readonly image="$image_repository:${image_input_id#sha256:}"
    readonly selected_image="$image_repository-build:$build_identity"
    readonly image_id_file="$tmp/image.id"
    image_id="$(docker image ls --quiet --no-trunc "$selected_image")"
    build_action=Reused
    if [[ -z "$image_id" ]]; then
        build_action=Built
        build_network=default
        proxy_build_arguments=(--build-arg HTTP_PROXY= --build-arg HTTPS_PROXY= --build-arg http_proxy= --build-arg https_proxy= --build-arg NO_PROXY= --build-arg no_proxy= --build-arg ALL_PROXY= --build-arg all_proxy= --build-arg FTP_PROXY= --build-arg ftp_proxy=)
        if [[ "$network_interface" != system ]]; then
            build_network=host
            readonly ready_file="$tmp/proxy.port"
            "$python" -I -S -B "$repo_root/make/bootstrap/acquisition/acquisition_tool/source_update.py" verify --source-dir "$repo_root/make/bootstrap/acquisition"
            "$python" -I -S -B "$repo_root/make/bootstrap/acquisition/acquisition_tool/dns.py" \
                --interface "$network_interface" --output "$tmp/resolv.conf"
            previous_umask="$(umask)"
            umask 077
            setsid bash -c 'ulimit -f 2048; exec "$@"' bash "$python" "$repo_root/docker/bound_http_proxy.py" \
                --interface="$network_interface" --resolver-file "$tmp/resolv.conf" \
                --ready-file "$ready_file" </dev/null >"$tmp/proxy.log" 2>&1 &
            proxy_pid=$!
            umask "$previous_umask"
            for _ in {1..100}; do
                [[ -s "$ready_file" ]] && break
                kill -0 "$proxy_pid" 2>/dev/null || { tail -c 8192 "$tmp/proxy.log" >&2; fail "Network proxy stopped before the $runner build."; }
                sleep 0.05
            done
            [[ -s "$ready_file" ]] || { tail -c 8192 "$tmp/proxy.log" >&2; fail "Network proxy did not become ready before the $runner build."; }
            readonly proxy_url="http://127.0.0.1:$(<"$ready_file")"
            proxy_build_arguments=(
                --build-arg "HTTP_PROXY=$proxy_url"
                --build-arg "HTTPS_PROXY=$proxy_url"
                --build-arg "http_proxy=$proxy_url"
                --build-arg "https_proxy=$proxy_url"
                --build-arg "NO_PROXY="
                --build-arg "no_proxy="
                --build-arg "ALL_PROXY="
                --build-arg "all_proxy="
                --build-arg "FTP_PROXY="
                --build-arg "ftp_proxy="
            )
        fi

        engine_active=1
        set +e
        "$python" -I -S "$tool" stream --pool "$wheelhouse" --source-allowlist "$tmp/source.json" --manifest "$tmp/selection.json" |
        docker build --platform linux/amd64 --pull=false --network "$build_network" "${proxy_build_arguments[@]}" \
            --build-arg "SOURCE_REVISION=$revision" --build-arg "IMAGE_INPUT_ID=$image_input_id" \
            --label "io.numpde.nmrpeak.wheelhouse.selection=sha256:$selection_id" \
            --label "io.numpde.nmrpeak.build.input-id=sha256:$build_identity" \
            --iidfile "$image_id_file" --file "$dockerfile" -
        pipeline_status=("${PIPESTATUS[@]}")
        set -e
        build_inputs_streamed=1
        [[ "${pipeline_status[1]}" != 0 ]] || engine_active=0
        [[ "${pipeline_status[0]}" == 0 && "${pipeline_status[1]}" == 0 ]] ||
            fail "runner input stream or build failed (stream ${pipeline_status[0]}, build ${pipeline_status[1]})"
        engine_active=0
        build_inputs_streamed=0

        image_id="$(<"$image_id_file")"
    fi
    readonly image_id
    [[ "$image_id" =~ ^sha256:[0-9a-f]{64}$ ]] || fail "Docker returned a malformed $runner image ID: $image_id"
    [[ "$(docker image inspect "$image_id" --format '{{index .Config.Labels "org.opencontainers.image.revision"}}')" == "$revision" ]] ||
        fail "Selected $runner image does not record its committed source revision: $image_id"
    [[ "$(docker image inspect "$image_id" --format '{{index .Config.Labels "io.numpde.nmrpeak.image.input-id"}}')" == "$image_input_id" ]] ||
        fail "Selected $runner image does not record its exact input identity: $image_id"
    [[ "$(docker image inspect "$image_id" --format '{{index .Config.Labels "io.numpde.nmrpeak.build.input-id"}}')" == "sha256:$build_identity" ]] ||
        fail "Selected $runner image does not record its complete build identity: $image_id"
    [[ "$(docker image inspect "$image_id" --format '{{index .Config.Labels "io.numpde.nmrpeak.wheelhouse.selection"}}')" == "sha256:$selection_id" ]] ||
        fail "Selected $runner image does not record its wheel selection: $image_id"
    [[ "$(docker image inspect "$image_id" --format '{{.Os}}/{{.Architecture}}')" == linux/amd64 ]] ||
        fail "Selected $runner image is not Linux amd64: $image_id"
    [[ "$(docker image inspect "$image_id" --format '{{.Config.User}}')" == 65532:65532 ]] ||
        fail "Selected $runner image does not use the fixed non-root identity: $image_id"
    if [[ "$runner" == benchmark ]]; then
        [[ "$(docker image inspect "$image_id" --format '{{index .Config.Labels "io.numpde.nmrpeak.role"}}')" == benchmark ]] ||
            fail "Selected benchmark image does not record its role: $image_id"
    else
    [[ "$(docker image inspect "$image_id" --format '{{index .Config.Labels "io.numpde.nmrpeak.runner.ref"}}')" == "$runner" ]] ||
        fail "Selected $runner image does not record its runner reference: $image_id"
    [[ "$(docker image inspect "$image_id" --format '{{index .Config.Labels "io.numpde.nmrpeak.runner.contract-id"}}')" == "$contract_id" ]] ||
        fail "Selected $runner image does not record its runner contract: $image_id"
    [[ "$(docker image inspect "$image_id" --format '{{index .Config.Labels "io.numpde.nmrpeak.runner.target"}}')" == "$target" ]] ||
        fail "Selected $runner image does not record its target: $image_id"
    fi
    [[ "$(docker image inspect "$image_id" --format '{{json .Config.Entrypoint}}')" == "$entrypoint" ]] ||
        fail "Selected $runner image does not use its fixed entrypoint: $image_id"
    docker image tag "$image_id" "$selected_image"
    docker image tag "$image_id" "$image"
    if [[ "$runner" != benchmark ]]; then
        docker image tag "$image_id" "$image_repository:local"
    fi
    printf '%s\n' "$image_id" > "$image_id_file"
    tags=(--tag "$selected_image" --tag "$image")
    if [[ "$runner" != benchmark ]]; then tags+=(--tag "$image_repository:local"); fi
    printf '%s %s from %s as %s\n' "$build_action" "$image" "$image_input_id" "$image_id"
)

# Give each build its own process group, with its foreground tools in that
# group. Operator signals stop that group and join its original cleanup owner.
set -m
stop_build() {
    trap '' HUP INT TERM
    if [[ -n "$(jobs -pr)" ]]; then
        kill -TERM %+ 2>/dev/null || true
        wait %+ 2>/dev/null || true
    fi
    exit "$1"
}
trap 'stop_build 129' HUP
trap 'stop_build 130' INT
trap 'stop_build 143' TERM

for runner in "${runners[@]}"; do
    build_runner "$runner" &
    wait "$!"
done
