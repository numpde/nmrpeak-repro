#!/usr/bin/env bash
set -euo pipefail

fail() { printf '%s\n' "$*" >&2; exit 2; }
[[ $# -eq 3 ]] || fail "usage: container-test.sh <repository-root> <image> <lane>"
readonly repo_root="$1" image="$2" lane="$3"
source "$repo_root/scripts/image-operation-lock.sh"
hold_image_operation_lock "$repo_root"
readonly test_uid="$(id -u)" test_gid="$(id -g)"
[[ "$test_uid" != 0 && "$test_gid" != 0 && "$test_uid" != 65532 ]] ||
    fail "containerized tests require a non-root user distinct from provider UID 65532"
[[ "${NMRPEAK_DOCKER_HOST:-}" =~ ^unix:///[^[:space:]]+$ ]] || fail 'Run container tests through make with a selected local Unix-socket context.'

readonly bundle="$repo_root/make/bootstrap/acquisition"
readonly pattern="${NMRPEAK_TEST_PATTERN:-}"
if [[ -n $pattern ]]; then
    case "$lane" in
        unit|contract|integration|repository) ;;
        *) fail 'TEST_PATTERN selects a subset only in unit, contract, integration or repository lanes.' ;;
    esac
fi
python3 -I -S -B "$bundle/acquisition_tool/source_update.py" verify --source-dir "$bundle"
source "$bundle/tools/inference_native.sh"
source "$bundle/acquisition_tool/owner.sh"
work=(python3 -B "$bundle/tools/work.py" --root "$repo_root")
host_test=(env "PYTHONPATH=$repo_root" python3 -B -m make.test)
run= scope_started=false
inference_retirement_confirmed=true
finish() {
    local status=$1 publication=0
    trap - EXIT
    if [[ -n $run ]]; then
        if [[ $inference_retirement_confirmed == true ]] && {
            ! "$scope_started" || {
                [[ -f $run/inputs/retired && ! -L $run/inputs/retired ]] \
                    && cmp -s "$run/inputs/retired" <(printf 'retired\n')
            }
        }; then
            if [[ $status == 0 ]]; then
                "${work[@]}" complete "$run" || publication=$?
            else
                "${work[@]}" fail "$run" --exit-status "$status" || publication=$?
            fi
            if [[ $publication == 0 ]]; then
                local terminal_run=${run%.in-progress}
                [[ $status == 0 ]] || terminal_run+=.failed
                printf 'Test evidence: %s\n' "$terminal_run"
            fi
        else
            printf 'Test retirement is unconfirmed; inputs remain at %s.\n' "$run" >&2
            [[ $status != 0 ]] || status=1
        fi
    fi
    [[ $status != 0 ]] || status=$publication
    exit "$status"
}
trap 'finish $?' EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
revision=$(git -C "$repo_root" rev-parse --verify HEAD)
run=$("${work[@]}" begin --operation test --profile "$lane" --engine "$NMRPEAK_DOCKER_HOST" \
    --revision "$revision" --output tests.json)
printf 'Test lane %s; pattern %s; evidence %s\n' "$lane" "${pattern:-test_*.py}" "$run"
# Local capture can launch Git and Compose rendering. Ignore forwarded signals
# until this synchronous tree joins; then stop before any worker is dispatched.
# The source-only snapshot must remain readable by the selected container UID;
# the native owner's private umask still applies to its own control receipts.
capture_status=0
controller_native 'capture offline test inputs' untimed stdio \
    bash -c 'trap "" HUP INT TERM; umask 022; exec "$@"' bash \
    "${host_test[@]}" capture "$repo_root" "$run" "$image" "$NMRPEAK_DOCKER_HOST" \
    > "$run/logs/capture.log" 2>&1 || capture_status=$?
if [[ $inference_cancellation_status != 0 ]]; then exit "$inference_cancellation_status"; fi
[[ $capture_status == 0 ]] || exit "$capture_status"
[[ $inference_retirement_confirmed == true ]] || exit 1
case_number=0
run_test() {
    local entrypoint=$1 worker_status=0 caller
    shift
    case_number=$((case_number + 1))
    caller="$run/inputs/case-$case_number.yml"
    "${host_test[@]}" case "$run" "$caller" "$entrypoint" "$@"
    acquisition_compose_worker offline worker_status "$caller" worker-offline
    return "$worker_status"
}
run_unittest() { run_test '' "/workspace/tests/$1" --top-level /workspace --pattern "${pattern:-test_*.py}"; }
run_model() {
    run_test '' /workspace/tests/model_behavior --top-level /workspace \
        --pattern test_run_interpreter.py
    run_test python -P -B \
        /workspace/tests/model_behavior/run_interpreter.py --lane hf --list
    run_test python -P -B \
        /workspace/tests/model_behavior/run_interpreter.py --lane chf --list
}
run_cases() {
scope_started=true
case "$lane" in
    unit|contract|integration|repository) run_unittest "$lane" ;;
    provider-image) run_test '' /workspace/tests/repository --top-level /workspace --pattern test_nmrpeak_provider_image.py ;;
    benchmark) run_test '' /workspace/tests/unit --top-level /workspace --pattern test_benchmark.py ;;
    benchmark-image) run_test '' /workspace/tests/repository --top-level /workspace --pattern test_benchmark_image.py ;;
    bound-proxy) run_test '' /workspace/tests/repository --top-level /workspace --pattern test_bound_http_proxy.py ;;
    image-wheel-report) run_test '' /workspace/tests/repository --top-level /workspace --pattern test_image_wheel_report.py ;;
    operator-uid) run_test '' /workspace/tests/repository --top-level /workspace --pattern test_operator_container_uid.py ;;
    wheelhouse-tool) run_test '' /workspace/tests/repository --top-level /workspace --pattern test_wheelhouse_tool_asset.py ;;
    model-behavior-fixtures) run_model ;;
    all)
        run_unittest unit
        run_unittest contract
        run_unittest integration
        run_model
        run_unittest repository
        ;;
    *) fail "unknown test lane: $lane" ;;
esac
}
acquisition_scope --endpoint "$NMRPEAK_DOCKER_HOST" --bootstrap-image "$image" \
    --retired-receipt "$run/inputs/retired" -- run_cases > "$run/logs/tests.log" 2>&1
