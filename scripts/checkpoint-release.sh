#!/usr/bin/env bash
# The scientific declaration owner keeps its immutable publication rules.
# The common host operation owns the command, lease, evidence and outcome.
set -euo pipefail
operation=${1:-} runner=${2:-} release=${3:-} archive=${4:-} declaration=${5:-}
case $runner in
    nmrpeak_hf_v1) module=repository_checks.hf_release ;;
    nmrpeak_chf_v1) module=repository_checks.chf_release ;;
    *) printf '%s\n' 'Select the HF or CHF scientific checkpoint release.' >&2; exit 2 ;;
esac
case $operation in
    write) [[ $# == 4 ]] ;;
    check|install) [[ $# == 5 && -n $declaration ]] ;;
    *) printf '%s\n' 'Use release write, check, or install with its archive and declaration.' >&2; exit 2 ;;
esac
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
export PYTHONPATH=$root:${HUB_RELEASE_ROOT:?Run through make}
source "${HUB_RELEASE_ROOT:?Run through make}/tools/container_operation.sh"
lease=()
if [[ $operation == install ]]; then lease=(--exclusive); fi
operation_begin --host "${lease[@]}" "$root" "checkpoint-release-$operation" "$runner/$release" release.json
arguments=("$operation" --runner "$runner" --release "$release" --archive "$archive")
if [[ -n $declaration ]]; then arguments+=(--declaration "$declaration"); fi
if [[ $operation == install ]]; then
    operation_call --controller --effect 'install immutable checkpoint declaration' untimed stdio \
        python3 -B -m "$module" "${arguments[@]}"
    operation_effect_pending=false
else
    operation_call --controller 'admit checkpoint release bytes' untimed stdio \
        bash -c 'trap "" HUP INT TERM; exec "$@"' bash python3 -B -m "$module" "${arguments[@]}"
fi
