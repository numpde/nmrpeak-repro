#!/usr/bin/env bash
# Select one available interface without assuming the host's default route.

select_network_interface() {
    local input_origin=${NMRPEAK_NETWORK_INTERFACE_INPUT_ORIGIN-} supplied_value=
    if [[ $input_origin == 'command line' || $input_origin == resolved ]]; then
        supplied_value=${NMRPEAK_NETWORK_INTERFACE_INPUT-}
        if [[ $input_origin == resolved && -z $supplied_value ]]; then
            printf '%s\n' 'Cannot acquire artifacts: the parent did not supply its selected NETWORK_INTERFACE.' >&2
            return 2
        fi
    elif [[ -n $input_origin && $input_origin != undefined ]]; then
        printf '%s\n' 'NETWORK_INTERFACE must be supplied on the make command line or chosen interactively.' >&2
        return 2
    fi
    NETWORK_INTERFACE_SELECTED=$(
        local root
        root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P) || exit "$?"
        source "$root/make/bootstrap/acquisition/tools/operator.sh" "$root" || exit "$?"
        choose_network_interface "$supplied_value" "$input_origin"
    ) || return "$?"
    export NETWORK_INTERFACE_SELECTED
}

require_local_docker() {
    [[ "${NMRPEAK_DOCKER_HOST:-}" =~ ^unix:///[^[:space:]]+$ ]] || {
        printf '%s\n' 'Run this Docker operation through make with a selected local Unix-socket context.' >&2
        return 2
    }
}
