#!/usr/bin/env bash
set -euo pipefail

readonly action="${1:-}"
readonly target="${2:-}"

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

[[ "$action" == stage || "$action" == check || "$action" == apply ]] ||
    fail 'runner lock action must be stage, check, or apply'
[[ "$target" == cpu-x86_64 ]] ||
    fail "runner lock target must be cpu-x86_64: ${target:-<unset>}"

readonly repo_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")"
readonly family_root="$repo_root/families/nmrpeak"
readonly target_root="$family_root/targets/$target"
readonly intent="$family_root/pyproject.toml"
readonly lock="$target_root/requirements.lock"
readonly renderer="$target_root/Dockerfile.lock"
readonly renderer_ignore="$target_root/Dockerfile.lock.dockerignore"
readonly compiler="$repo_root/containers/runner-lock/seed-and-compile.sh"
readonly python="${PYTHON:-python3}"
read -r repo_digest _ < <(printf '%s' "$repo_root" | sha256sum)
readonly canonical_command="make runner/lock/stage TARGET=$target"

require_regular_file() {
    [[ -f "$1" && ! -L "$1" ]] || fail "runner lock input must be a regular non-symlink file: $1"
}

require_regular_file "$intent"
require_regular_file "$lock"

check_file() {
    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$repo_root" \
        "$python" -m repository_checks.nmrpeak_lock "$repo_root" "$target" "$1"
}

if [[ "$action" == check ]]; then
    check_file "$lock"
    exit 0
fi

exec 9<"$family_root"
flock -x -w 600 9 || fail "runner lock operation is busy after 600 seconds: $family_root"
revision=$(git -C "$repo_root" rev-parse HEAD)
if [[ "$action" == apply ]]; then
    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$repo_root" "$python" "$repo_root/make/lock.py" \
        "$repo_root" "$target" "$NMRPEAK_DOCKER_HOST" "$revision"
    exit 0
fi
source "$repo_root/scripts/image-operation-lock.sh"
hold_image_operation_lock "$repo_root"

require_regular_file "$renderer"
require_regular_file "$renderer_ignore"
require_regular_file "$compiler"
source "$repo_root/scripts/network-interface.sh"
select_network_interface
readonly network_interface="$NETWORK_INTERFACE_SELECTED"
require_local_docker
docker() { command docker --host "$NMRPEAK_DOCKER_HOST" "$@"; }

run=$(python3 -B "$repo_root/make/bootstrap/acquisition/tools/work.py" --root "$repo_root" begin --operation lock --profile "runner-$target" \
    --engine "$NMRPEAK_DOCKER_HOST" --revision "$revision" --output runner-lock.json)
tmp="$run/inputs"
umask 077
proxy_pid=''
engine_active=0
cleanup() {
    local status=$?
    trap - EXIT
    if [[ -n "$proxy_pid" ]] && (( ! engine_active )); then
        kill "$proxy_pid" 2>/dev/null || true
        wait "$proxy_pid" 2>/dev/null || true
    fi
    if (( engine_active )); then
        printf 'Build or container retirement is unconfirmed; preserve inputs at %s and proxy PID %s; the proxy may remain accessible to local processes. Inspect Docker and the process before cleanup or retrying.\n' "$tmp" "${proxy_pid:-none}" >&2
    elif (( status == 0 )); then
        python3 -B "$repo_root/make/bootstrap/acquisition/tools/work.py" --root "$repo_root" complete "$run" || status=$?
    else
        if ! python3 -B "$repo_root/make/bootstrap/acquisition/tools/work.py" --root "$repo_root" fail "$run" --exit-status "$status"; then
            printf 'Cannot publish the settled runner-lock failure; inspect %s.\n' "$run" >&2
        fi
    fi
    exit "$status"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

readonly context="$tmp/context"
install -d -- "$context/containers/runner-lock" "$context/families/nmrpeak/targets/$target"
cp -- "$compiler" "$context/containers/runner-lock/seed-and-compile.sh"
cp -- "$renderer" "$context/families/nmrpeak/targets/$target/Dockerfile.lock"
cp -- "$renderer_ignore" "$context/families/nmrpeak/targets/$target/Dockerfile.lock.dockerignore"
cp -- "$intent" "$tmp/pyproject.toml"
cp -- "$lock" "$tmp/requirements.seed"
readonly input_digests="$(sha256sum -- "$intent" "$lock" "$renderer" "$renderer_ignore" "$compiler")"

build_network=default
proxy_build_arguments=(--build-arg HTTP_PROXY= --build-arg HTTPS_PROXY= --build-arg http_proxy= --build-arg https_proxy= --build-arg NO_PROXY= --build-arg no_proxy= --build-arg ALL_PROXY= --build-arg all_proxy= --build-arg FTP_PROXY= --build-arg ftp_proxy=)
run_network=bridge
proxy_run_arguments=(--env HTTP_PROXY= --env HTTPS_PROXY= --env http_proxy= --env https_proxy= --env NO_PROXY= --env no_proxy= --env ALL_PROXY= --env all_proxy= --env FTP_PROXY= --env ftp_proxy=)
if [[ "$network_interface" != system ]]; then
    build_network=host
    run_network=host
    readonly ready_file="$tmp/proxy.port"
    "$python" -I -S -B "$repo_root/make/bootstrap/acquisition/acquisition_tool/source_update.py" verify --source-dir "$repo_root/make/bootstrap/acquisition"
    "$python" -I -S -B "$repo_root/make/bootstrap/acquisition/acquisition_tool/dns.py" \
        --interface "$network_interface" --output "$tmp/resolv.conf"
    setsid "$python" "$repo_root/docker/bound_http_proxy.py" \
        --interface="$network_interface" --resolver-file "$tmp/resolv.conf" \
        --ready-file "$ready_file" </dev/null >/dev/null 2>&1 &
    proxy_pid=$!
    for _ in {1..100}; do
        [[ -s "$ready_file" ]] && break
        kill -0 "$proxy_pid" 2>/dev/null || fail "Network proxy stopped before staging the $target lock."
        sleep 0.05
    done
    [[ -s "$ready_file" ]] || fail "Network proxy did not become ready before staging the $target lock."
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
    proxy_run_arguments=(
        --env "HTTP_PROXY=$proxy_url"
        --env "HTTPS_PROXY=$proxy_url"
        --env "http_proxy=$proxy_url"
        --env "https_proxy=$proxy_url"
        --env "NO_PROXY="
        --env "no_proxy="
        --env "ALL_PROXY="
        --env "all_proxy="
        --env "FTP_PROXY="
        --env "ftp_proxy="
    )
fi
readonly image="nmrpeak-lock-renderer:${repo_digest:0:12}-$target"

engine_active=1
docker build --network "$build_network" "${proxy_build_arguments[@]}" \
    --tag "$image" --file "$context/families/nmrpeak/targets/$target/Dockerfile.lock" \
    "$context" >&2
engine_active=0

"$python" -I -S -B "$repo_root/make/bootstrap/acquisition/acquisition_tool/source_update.py" verify \
    --source-dir "$repo_root/make/bootstrap/acquisition"
source "$repo_root/make/bootstrap/acquisition/acquisition_tool/owner.sh"
engine_active=1
owner_ids=()
identity_status=0
if acquisition_project_ids owner_ids 2 "$NMRPEAK_DOCKER_HOST" "$image" "$tmp/identity-retired" \
    --host-uid "$(id -u)" --host-gid "$(id -g)"; then :; else identity_status=$?; fi
if cmp -s -- "$tmp/identity-retired" <(printf 'retired\n'); then
    engine_active=0
else
    fail "Cannot stage the runner lock: identity probe retirement is unconfirmed; inspect $tmp."
fi
(( identity_status == 0 )) || exit "$identity_status"
printf '%s:%s\n' "${owner_ids[@]}" > "$tmp/container-owner"

readonly rendered="$tmp/requirements.rendered"
engine_active=1
set +e
docker run --rm --network "$run_network" --read-only --cap-drop ALL \
    --security-opt no-new-privileges --pids-limit 64 --cpus 1 --memory 2g \
    --tmpfs /tmp:rw,noexec,nosuid,nodev,size=1g,mode=1777 \
    --tmpfs /out:rw,noexec,nosuid,nodev,size=40m,mode=1777 \
    --user "${owner_ids[0]}:${owner_ids[1]}" \
    "${proxy_run_arguments[@]}" \
    --mount "type=bind,src=$tmp/pyproject.toml,dst=/work/pyproject.toml,readonly" \
    --mount "type=bind,src=$tmp/requirements.seed,dst=/seed/requirements.lock,readonly" \
    --workdir /work "$image" pyproject.toml --group "$target" \
    --custom-compile-command "$canonical_command" --output-file /out/requirements.lock |
    head -c $((16 * 1024 * 1024 + 1)) >"$rendered"
pipeline_status=("${PIPESTATUS[@]}")
set -e
[[ "${pipeline_status[0]}" == 0 ]] || exit "${pipeline_status[0]}"
engine_active=0
[[ "${pipeline_status[1]}" == 0 ]] || fail "cannot capture the staged $target lock within 16 MiB"
check_file "$rendered"
[[ "$(sha256sum -- "$intent" "$lock" "$renderer" "$renderer_ignore" "$compiler")" == "$input_digests" ]] ||
    fail "runner lock inputs changed while staging the $target candidate."
install -m 0600 -- "$rendered" "$run/candidate.lock"
digest=$(sha256sum -- "$run/candidate.lock")
printf '{"candidate":"candidate.lock","sha256":"%s"}\n' "${digest%% *}" > "$run/runner-lock.json"
printf 'Staged %s lock candidate at %s/candidate.lock\n' "$target" "${run%.in-progress}"
