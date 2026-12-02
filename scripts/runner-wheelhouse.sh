#!/usr/bin/env bash
# Project committed locks and acquire their target wheels into the shared pool.
set -euo pipefail

fail() { printf '%s\n' "$*" >&2; exit 2; }
case "${1:-}" in cpu-x86_64|benchmark-cu128|provider) ;; *) fail 'wheelhouse target must be cpu-x86_64, benchmark-cu128 or provider' ;; esac
readonly target="$1"
readonly repo_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")"
readonly python="${PYTHON:-python3}"
readonly revision="$(git -C "$repo_root" rev-parse --verify HEAD)"
[[ -z "$(git -C "$repo_root" status --short)" ]] || fail 'commit acquisition inputs before acquiring their wheels'
[[ "${NMRPEAK_WHEELHOUSE_INPUT_ORIGIN:-}" == 'command line' && -n "${NMRPEAK_WHEELHOUSE_INPUT:-}" ]] ||
    fail 'set WHEELHOUSE to the existing shared wheelhouse directory on the command line'
[[ -d "$NMRPEAK_WHEELHOUSE_INPUT" && ! -L "$NMRPEAK_WHEELHOUSE_INPUT" ]] || fail 'WHEELHOUSE must be an existing non-symlink directory'
wheelhouse=''
IFS= read -r -d '' wheelhouse < <(realpath -e -z -- "$NMRPEAK_WHEELHOUSE_INPUT") || fail 'could not resolve WHEELHOUSE'
readonly wheelhouse
[[ "$wheelhouse" != / && "$wheelhouse" != *','* && "$wheelhouse" != *$'\n'* && "$wheelhouse" != *$'\r'* ]] ||
    fail 'WHEELHOUSE must be a selected subdirectory path without commas or line breaks'
source "$repo_root/scripts/network-interface.sh"
require_local_docker
docker() { command docker --host "$NMRPEAK_DOCKER_HOST" "$@"; }
if [[ "$target" == benchmark-cu128 ]]; then
    base='docker.io/library/python:3.12.16-slim-bookworm@sha256:623674a14ef93d052bb9b0de4dbf5f28eb578a35263838941cc8aa43213c1487'
    installer_recipe=containers/benchmark/Dockerfile
else
    base='docker.io/library/python:3.14.10-slim-bookworm@sha256:59f6892d5620527923071f2ae8c374f90a9208728b70ff6e72e80d75ae2dc8ff'
    installer_recipe=containers/provider/Dockerfile
fi
readonly base installer_recipe
base_id="$(docker image inspect "$base" --format '{{.Id}}')" || fail 'the pinned Python base image must already exist on the selected engine'
[[ "$base_id" =~ ^sha256:[0-9a-f]{64}$ ]] || fail 'the pinned Python base image has an invalid Docker identity'

scratch="$(mktemp -d)"
retired_receipt="$scratch/retired"
cleanup() {
    local status=$?
    trap - EXIT
    if [[ ! -f "$retired_receipt" || -L "$retired_receipt" ]] || ! cmp -s -- "$retired_receipt" <(printf 'retired\n'); then
        printf 'Acquisition retirement is unconfirmed; preserve %s and inspect the shared owner evidence before retrying.\n' "$scratch" >&2
        (( status != 0 )) || status=1
    elif ! rm -rf -- "$scratch"; then
        printf 'Cannot remove acquisition inputs at %s.\n' "$scratch" >&2
        (( status != 0 )) || status=1
    fi
    exit "$status"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
chmod 0711 -- "$scratch"
if [[ "$target" == provider ]]; then
    git -C "$repo_root" show "$revision:requirements.lock" >"$scratch/composed.lock"
    git -C "$repo_root" show "$revision:dependencies/provider-core-api.lock" >"$scratch/api.lock"
    "$python" - "$scratch/composed.lock" "$scratch/consumer.lock" <<'PY'
import pathlib, sys
lines = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8").splitlines(keepends=True)
directives = [line.strip() for line in lines if line.strip().startswith(("-c ", "-r "))]
if directives != ["-c dependencies/provider-core-source.txt", "-r dependencies/provider-core-api.lock"]:
    raise SystemExit("Provider requirements must reference the expected source and API locks exactly once.")
pathlib.Path(sys.argv[2]).write_text("".join(line for line in lines if line.strip() not in directives), encoding="utf-8")
PY
    profiles=(api consumer)
elif [[ "$target" == benchmark-cu128 ]]; then
    git -C "$repo_root" show "$revision:containers/benchmark/requirements.lock" >"$scratch/benchmark.lock"
    profiles=(benchmark)
else
    git -C "$repo_root" show "$revision:families/nmrpeak/targets/cpu-x86_64/requirements.lock" >"$scratch/requirements.lock"
    git -C "$repo_root" show "$revision:dependencies/provider-core-native.lock" >"$scratch/native.lock"
    profiles=(native scientific)
fi
git -C "$repo_root" show "$revision:dependencies/provider-core-source.txt" >"$scratch/native-source.txt"
git -C "$repo_root" show "$revision:pyproject.toml" >"$scratch/project.toml"
"$python" - "$scratch/project.toml" >"$scratch/sdk-sources" <<'PYTHON'
import pathlib, sys, tomllib
sources = tomllib.loads(pathlib.Path(sys.argv[1]).read_text())["tool"]["wheelhouse"]["sources"]
for source in sources.values():
    print(source["wheel"] + "#sha256=" + source["sha256"])
PYTHON
mapfile -t sdk_sources < "$scratch/sdk-sources"
sdk_source_arguments=()
for source in "${sdk_sources[@]}"; do sdk_source_arguments+=(--source "$source"); done
chmod 0644 -- "$scratch"/*.lock "$scratch/native-source.txt"
native_source="$("$python" -c '
import re, sys
text = open(sys.argv[1], encoding="utf-8").read()
urls = re.findall(r"(?:https://github\.com/numpde/nmr-provider-tools/releases/download/[^/\s]+/|file:///wheelhouse/)[^\s]+\.whl", text)
hashes = re.findall(r"--hash=sha256:([0-9a-f]{64})", text)
if len(urls) != 1 or len(hashes) != 1:
    raise SystemExit("Cannot acquire SDK wheels: the committed source must identify one released or local wheel and SHA-256.")
print(urls[0] + "#sha256=" + hashes[0])
' "$scratch/native-source.txt")"

# Verify SDK code before either the native build owner or transport owner runs.
"$python" -I -S -B "$repo_root/make/bootstrap/acquisition/acquisition_tool/source_update.py" verify --source-dir "$repo_root/make/bootstrap/acquisition" || {
    printf '%s\n' 'Cannot verify the shared acquisition bootstrap.' >&2; exit 2;
}

# Build only the committed SDK installer closure before pip-based reports.
mkdir -p "$scratch/installer-context"
git -C "$repo_root" archive "$revision" \
    "$installer_recipe" "$installer_recipe.dockerignore" \
    make/bootstrap/acquisition/acquisition_tool/installer make/bootstrap/acquisition/type_requirements.py | tar -x -C "$scratch/installer-context"
source "$repo_root/make/bootstrap/acquisition/tools/inference_native.sh"
inference_retirement_confirmed=true
inference_cancellation_status=0
inference_diagnostic=
inference_result=
installer_status=0
if inference_native 'installer image build' untimed stdio \
    docker --host "$NMRPEAK_DOCKER_HOST" build \
    --platform linux/amd64 --pull=false --network none --target installer \
    --iidfile "$scratch/installer.id" --file "$scratch/installer-context/$installer_recipe" \
    "$scratch/installer-context"; then :; else installer_status=$?; fi
[[ -z "$inference_diagnostic" ]] || printf '%s' "$inference_diagnostic" >&2
if [[ "$installer_status" != 0 ]]; then
    printf 'Installer image build failed (exit %s); acquisition inputs are retained for inspection.\n' "$installer_status" >&2
    exit "$installer_status"
fi
[[ "$inference_retirement_confirmed" == true ]] || \
    fail 'The installer build client could not be confirmed retired; preserve the acquisition inputs and inspect Docker.'
installer_image="$(<"$scratch/installer.id")"
[[ "$installer_image" =~ ^sha256:[0-9a-f]{64}$ ]] || fail 'Docker returned an invalid installer image ID.'
[[ "$(docker image inspect "$installer_image" --format '{{.Id}} {{.Os}}/{{.Architecture}}')" == "$installer_image linux/amd64" ]] || \
    fail 'The installer image does not match its immutable Linux amd64 receipt.'

# A successful target-interpreter report proves that the complete selection is
# already available without contacting an index. Preserve the normal acquisition
# path on a report failure; its diagnostics do not classify every miss or error.
report_input="$scratch/report-input"
mkdir -p -- "$report_input/dependencies" "$report_input/families/nmrpeak/targets/cpu-x86_64" "$report_input/containers/benchmark"
case "$target" in
    provider)
        report_profiles=(provider)
        report_paths=(requirements.lock dependencies/provider-core-api.lock dependencies/provider-core-source.txt) ;;
    cpu-x86_64)
        report_profiles=(native scientific)
        report_paths=(requirements-native.lock dependencies/provider-core-native.lock dependencies/provider-core-source.txt families/nmrpeak/targets/cpu-x86_64/requirements.lock) ;;
    benchmark-cu128)
        report_profiles=(benchmark)
        report_paths=(containers/benchmark/requirements.lock) ;;
esac
for path in "${report_paths[@]}"; do
    git -C "$repo_root" show "$revision:$path" >"$report_input/$path"
    chmod 0644 -- "$report_input/$path"
done
git -C "$repo_root" show "$revision:repository_checks/image_wheel_report.py" >"$scratch/report.py"
chmod 0755 -- "$report_input" "$report_input/dependencies" "$report_input/families" "$report_input/families/nmrpeak" \
    "$report_input/families/nmrpeak/targets" "$report_input/families/nmrpeak/targets/cpu-x86_64" \
    "$report_input/containers" "$report_input/containers/benchmark"
check_offline_selection() {
    local phase="$1" profile path digest name report_status report_cid
    local -a paths lock_arguments
    offline_complete=1
    for profile in "${report_profiles[@]}"; do
        case "$profile" in
            provider) paths=(requirements.lock dependencies/provider-core-api.lock dependencies/provider-core-source.txt) ;;
            native) paths=(requirements-native.lock dependencies/provider-core-native.lock dependencies/provider-core-source.txt) ;;
            scientific) paths=(families/nmrpeak/targets/cpu-x86_64/requirements.lock) ;;
            benchmark) paths=(containers/benchmark/requirements.lock) ;;
        esac
        lock_arguments=()
        for path in "${paths[@]}"; do
            read -r digest _ < <(sha256sum -- "$report_input/$path")
            lock_arguments+=(--lock-sha256 "$digest")
        done
        local -a report_grants=(--platform linux/amd64 --pull never --read-only
            --cap-drop ALL --security-opt no-new-privileges --pids-limit 64 --memory 512m
            --tmpfs /tmp:rw,nosuid,nodev,noexec,size=128m
            --mount "type=bind,src=$report_input,dst=/input,readonly"
            --mount "type=bind,src=$wheelhouse,dst=/wheelhouse,readonly" --entrypoint python)
        local -a report_command=(-I -c "$(<"$scratch/report.py")"
            --source /input --pool /wheelhouse --profile "$profile" "${lock_arguments[@]}")
        if acquisition_worker offline report_status "$installer_image" report_grants report_command \
            >"$scratch/$profile-$phase.json" 2>"$scratch/$profile-$phase.log"; then :; else
            local owner_status=$?
            cat "$scratch/$profile-$phase.log" >&2
            printf 'Offline wheel check lifecycle failed for %s.\n' "$profile" >&2
            exit "$owner_status"
        fi
        if [[ "$report_status" != 0 && "$report_status" != 1 ]]; then
            cat "$scratch/$profile-$phase.log" >&2
            fail "Offline wheel check did not complete normally (status $report_status)."
        fi
        if (( report_status != 0 )); then
            cat "$scratch/$profile-$phase.log" >&2
            offline_complete=0
            break
        fi
        [[ -s "$scratch/$profile-$phase.json" ]] || fail 'Offline wheel check returned an empty report.'
    done
}
run_acquisition() {
check_offline_selection initial
if (( offline_complete )); then
    acquisition_message="All locked NMRPeak $target wheels are already available in $wheelhouse; no acquisition is needed."
    return 0
fi
if [[ "$target" != benchmark-cu128 && "$native_source" == file:* ]]; then
    fail 'Cannot acquire this local SDK candidate online: provide its hash-pinned wheel and complete locked dependencies in WHEELHOUSE; offline selection failed.'
fi
printf '%s\n' 'Offline selection was not established; continuing with the requested acquisition.' >&2
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$repo_root" "$python" -m repository_checks.wheelhouse_tool_asset check "$wheelhouse" ||
    fail 'the pinned wheelhouse tool is missing or invalid; run make wheelhouse/tool first'
tool_name="$(PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$repo_root" "$python" -c 'from repository_checks.wheelhouse_tool_asset import TOOL_NAME; print(TOOL_NAME)')"
readonly tool="$wheelhouse/$tool_name"
select_network_interface || exit "$?"
acquisition_set_route "$NETWORK_INTERFACE_SELECTED" || exit "$?"
worker_grants=(--platform linux/amd64 --pull never --read-only
    --cap-drop ALL --security-opt no-new-privileges --pids-limit 64 --memory 512m
    --tmpfs /tmp:rw,nosuid,nodev,noexec,size=128m
    --mount "type=bind,src=$tool,dst=/tool.pyz,readonly"
    --mount "type=bind,src=$wheelhouse,dst=/wheelhouse" --entrypoint python)
run_network_worker() {
    local profile="$1" operation="$2" status
    shift 2
    local -a grants=("${worker_grants[@]}" "$@")
    local -a application=(-I -S /tool.pyz "${worker_command[@]}")
    if acquisition_worker online status "$base" grants application; then :; else
        local owner_status=$?
        printf 'Cannot %s %s wheels: worker lifecycle failed.\n' "$operation" "$profile" >&2
        exit "$owner_status"
    fi
    (( status == 0 )) || fail "Cannot $operation $profile wheels: worker status $status. Inspect the preceding diagnostic; any verified pool files were preserved."
}
for profile in "${profiles[@]}"; do
    if [[ "$profile" == native ]]; then
        lock="$scratch/native.lock"
        locate_arguments=(--index-url https://pypi.org/simple --source "$native_source" "${sdk_source_arguments[@]}")
    elif [[ "$profile" == api ]]; then
        lock="$scratch/api.lock"
        locate_arguments=(--index-url https://pypi.org/simple --source "$native_source" "${sdk_source_arguments[@]}")
    elif [[ "$profile" == consumer ]]; then
        lock="$scratch/consumer.lock"
        locate_arguments=(--index-url https://pypi.org/simple)
    elif [[ "$profile" == benchmark ]]; then
        lock="$scratch/benchmark.lock"
        locate_arguments=()
    else
        lock="$scratch/requirements.lock"
        locate_arguments=()
    fi
    worker_command=(locate --lock /input/requirements.lock --pool /wheelhouse "${locate_arguments[@]}")
    run_network_worker "$profile" locate \
        --mount "type=bind,src=$lock,dst=/input/requirements.lock,readonly" >"$scratch/pylock.$profile.toml"
    [[ -s "$scratch/pylock.$profile.toml" ]] || fail "Cannot locate $profile wheels: the worker returned an empty projection."
    chmod 0644 -- "$scratch/pylock.$profile.toml" || exit "$?"
    worker_command=(acquire --lock /input/pylock.toml --source-lock /input/source.lock --pool /wheelhouse)
    run_network_worker "$profile" acquire \
        --mount "type=bind,src=$scratch/pylock.$profile.toml,dst=/input/pylock.toml,readonly" \
        --mount "type=bind,src=$lock,dst=/input/source.lock,readonly"
done
check_offline_selection final
(( offline_complete )) || fail 'Acquisition completed, but the locked wheel selection still fails offline.'
acquisition_message="Acquired the locked NMRPeak $target wheel selection in $wheelhouse."

}
# The verified shared owner owns worker and route lifecycles for this scope.
source "$repo_root/make/bootstrap/acquisition/acquisition_tool/owner.sh"
acquisition_message=''
acquisition_scope --endpoint "$NMRPEAK_DOCKER_HOST" --bootstrap-image "$base" \
    --retired-receipt "$retired_receipt" -- run_acquisition
[[ -f "$retired_receipt" && ! -L "$retired_receipt" ]] && cmp -s -- "$retired_receipt" <(printf 'retired\n') ||
    fail 'Acquisition retirement is unconfirmed; no success can be reported.'
printf '%s\n' "$acquisition_message"
