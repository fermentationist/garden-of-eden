#!/usr/bin/env bash

# Script to control Gardyn lights
# Usage: light <brightness|on|off>
# "on" sets brightness to 70%, valid brightness range is 4%-100%
# From cron: light sync <level>. garden-api works out what the light should be (schedule,
# override or paused); <level> is used only if garden-api isn't running.

# -e exit immediately 
# -u undefined variables trigger error
# -o exit with first piped failure
set -euo pipefail

# Constants
readonly BRIGHTNESS_DEFAULT=70
readonly BRIGHTNESS_MIN=0
readonly BRIGHTNESS_MAX=100
readonly LIGHT_BY_DEFAULT=true   # Whether to default to 70% brightness on invalid input

RST=$(echo -e '\e[0m')
ITL=$(echo -e '\e[3m')

# Get Garden of Eden path from script location
GOE_PATH=$(realpath "$(dirname "$(readlink -e "${0}")")/..")

# Put the repo root on PYTHONPATH so the driver scripts can `import config`
# regardless of the caller's working directory (cron, systemd, etc.).
export PYTHONPATH="${GOE_PATH}${PYTHONPATH:+:${PYTHONPATH}}"

# garden-api owns the light, and would correct a change made behind its back.
readonly API="${LIGHT_API:-http://127.0.0.1:5000}"
request() { # <path> <json>
    curl -fsS -m 20 -X POST -H "Content-Type: application/json" -d "$2" "${API}$1" >/dev/null 2>&1
}

# Turn off the light
turn_off_light() {
    request /light/off '{}' && return
    "${GOE_PATH}/venv/bin/python" "${GOE_PATH}/app/sensors/light/light.py" --off
}

# Turn on the light with specified brightness
turn_on_light() {
    local brightness="$1"
    request /light/brightness "{\"value\": ${brightness}}" && return
    "${GOE_PATH}/venv/bin/python" "${GOE_PATH}/app/sensors/light/light.py" --on --brightness "${brightness}"
}

# Print usage information
usage() {
    cat << EOF
Usage: light <off|on|${ITL}brightness${RST}>
Brightness value must be ${BRIGHTNESS_MIN}-${BRIGHTNESS_MAX}; "on" defaults to ${BRIGHTNESS_DEFAULT}.
Example: light 65
EOF
}

# Validate brightness
validate_brightness() {
    local brightness="$1"
    if [[ "${brightness}" -ge "${BRIGHTNESS_MIN}" && "${brightness}" -le "${BRIGHTNESS_MAX}" ]]; then
        return 0
    else
        return 1
    fi
}

# Main logic
main() {
    if [[ $# -eq 0 ]]; then
        echo "ERROR: No arguments provided"
        usage
        exit 1
    fi

    local brightness

    case "$1" in
        sync)
            request /light/control '{"action": "sync"}' && exit 0
            # Without garden-api: follow the schedule directly, unless it was paused.
            grep -q '"mode": *"paused"' "${LIGHT_CONTROL_FILE:-$HOME/.garden_light_control.json}" 2>/dev/null && exit 0
            if [[ "${2:-0}" == 0 ]]; then
                "${GOE_PATH}/venv/bin/python" "${GOE_PATH}/app/sensors/light/light.py" --off
            else
                "${GOE_PATH}/venv/bin/python" "${GOE_PATH}/app/sensors/light/light.py" --on --brightness "$2"
            fi
            exit 0
            ;;
        off)
            turn_off_light
            exit 0
            ;;
        on)
            brightness="${BRIGHTNESS_DEFAULT}"
            ;;
        ''|*[!0-9]*)
            echo "ERROR: Unrecognized input format"
            usage
            exit 1
            ;;
        *)
            brightness="$1"
            ;;
    esac

    if validate_brightness "${brightness}"; then
        turn_on_light "${brightness}"
    elif [[ "${LIGHT_BY_DEFAULT}" == true ]]; then
        turn_on_light "${BRIGHTNESS_DEFAULT}"
    else
        echo "ERROR: Brightness must be between ${BRIGHTNESS_MIN}-${BRIGHTNESS_MAX}"
        usage
        exit 1
    fi
}

# Run main function
main "$@"
