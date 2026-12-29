#!/usr/bin/env bash
#
# wait-for-port.sh - Wait for a TCP port to become available
#
# Usage: ./scripts/wait-for-port.sh <port> [timeout_seconds] [service_name] [child_pid]
#
# Arguments:
#   port             - TCP port to wait for (required)
#   timeout_seconds  - Max seconds to wait (default: 60)
#   service_name     - Display name for messages (default: "Service")
#   child_pid        - Optional PID to watch; exit 2 immediately if it dies
#                      before listening, even if another process opens the port
#
# Exit codes:
#   0 - Port is listening
#   1 - Timed out waiting or invalid arguments
#   2 - Watched child_pid exited before listening

PORT="${1:?Usage: wait-for-port.sh <port> [timeout] [service_name] [child_pid]}"
TIMEOUT="${2:-60}"
SERVICE="${3:-Service}"
CHILD_PID="${4:-}"

case "$PORT" in
    ''|*[!0-9]*)
        echo "Port must be a numeric TCP port: $PORT" >&2
        exit 1
        ;;
esac

if [ "$PORT" -lt 1 ] || [ "$PORT" -gt 65535 ]; then
    echo "Port must be between 1 and 65535: $PORT" >&2
    exit 1
fi

if [ -n "$CHILD_PID" ]; then
    case "$CHILD_PID" in
        *[!0-9]*|0*)
            echo "Child PID must be a positive integer: $CHILD_PID" >&2
            exit 1
            ;;
    esac
fi

elapsed=0
interval=1

is_process_alive() {
    local pid="$1"
    if ! kill -0 "$pid" 2>/dev/null; then
        return 1
    fi
    # An exited child that has not been reaped yet is a zombie (Z);
    # `kill -0` still succeeds on zombies on Linux and macOS.
    if [ -r "/proc/$pid/stat" ]; then
        local stat_rest state
        if IFS= read -r stat_rest < "/proc/$pid/stat" 2>/dev/null; then
            stat_rest="${stat_rest##*) }"
            state="${stat_rest%% *}"
            case "$state" in
                Z|X) return 1 ;;
            esac
        elif ! kill -0 "$pid" 2>/dev/null; then
            return 1
        fi
        return 0
    fi
    if command -v ps >/dev/null 2>&1; then
        local ps_state
        ps_state="$(ps -o stat= -p "$pid" 2>/dev/null | tr -d '[:space:]')"
        case "$ps_state" in
            Z*|X*) return 1 ;;
        esac
    fi
    return 0
}

is_port_listening() {
    if command -v powershell.exe >/dev/null 2>&1; then
        if WAIT_FOR_PORT_PORT="$PORT" powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "\$ErrorActionPreference='SilentlyContinue'; \$Port = [int]\$env:WAIT_FOR_PORT_PORT; if (Get-NetTCPConnection -LocalPort \$Port -State Listen) { exit 0 } else { exit 1 }" >/dev/null 2>&1; then
            return 0
        fi
    fi

    if command -v lsof >/dev/null 2>&1; then
        if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN -t >/dev/null 2>&1; then
            return 0
        fi
    fi

    if command -v ss >/dev/null 2>&1; then
        if ss -ltn "( sport = :$PORT )" 2>/dev/null | tail -n +2 | grep -q .; then
            return 0
        fi
    fi

    if command -v netstat >/dev/null 2>&1; then
        if netstat -ltn 2>/dev/null | awk '{print $4}' | grep -Eq "(^|[.:])${PORT}$"; then
            return 0
        fi
    fi

    return 1
}

while true; do
    if [ -n "$CHILD_PID" ] && ! is_process_alive "$CHILD_PID"; then
        printf "\r  %-60s\r" ""   # clear the waiting line
        exit 2
    fi
    if is_port_listening; then
        if [ -n "$CHILD_PID" ] && ! is_process_alive "$CHILD_PID"; then
            printf "\r  %-60s\r" ""   # clear the waiting line
            exit 2
        fi
        break
    fi
    if [ "$elapsed" -ge "$TIMEOUT" ]; then
        echo ""
        echo "✗ $SERVICE failed to start on port $PORT after ${TIMEOUT}s"
        exit 1
    fi
    printf "\r  Waiting for %s on port %s... %ds" "$SERVICE" "$PORT" "$elapsed"
    sleep "$interval"
    elapsed=$((elapsed + interval))
done

printf "\r  %-60s\r" ""   # clear the waiting line
