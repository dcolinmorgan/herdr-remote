#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
CONFIG_DIR="${HERDR_CONFIG_DIR:-$HOME/.config/herdr-remote}"
CONFIG_FILE="$CONFIG_DIR/config.env"
SECRETS_FILE="$CONFIG_DIR/secrets.env"

RELAY_PID=""
TUNNEL_PID=""
STOPPED_BY_SIGNAL=0

cleanup() {
    local status=$?
    trap - INT TERM EXIT
    echo ""
    echo "Shutting down..."
    if [ -n "$TUNNEL_PID" ]; then
        kill "$TUNNEL_PID" 2>/dev/null || true
        wait "$TUNNEL_PID" 2>/dev/null || true
    fi
    if [ -n "$RELAY_PID" ]; then
        kill "$RELAY_PID" 2>/dev/null || true
        wait "$RELAY_PID" 2>/dev/null || true
    fi
    echo "Done."
    if [ "$STOPPED_BY_SIGNAL" -eq 1 ]; then
        exit 0
    fi
    exit "$status"
}

on_signal() {
    STOPPED_BY_SIGNAL=1
    exit 0
}

trap on_signal INT TERM
trap cleanup EXIT

# Load saved config and secrets without overriding explicit caller env vars
load_env_defaults() {
    local file="$1"
    [ -f "$file" ] || return 0
    local line key val
    while IFS= read -r line || [ -n "$line" ]; do
        case "$line" in
            ""|\#*) continue ;;
            *=*)
                key="${line%%=*}"
                val="${line#*=}"
                key="${key#"${key%%[![:space:]]*}"}"
                key="${key%"${key##*[![:space:]]}"}"
                case "$key" in
                    [A-Za-z_][A-Za-z0-9_]*)
                        if [ -z "${!key+x}" ]; then
                            export "$key=$val"
                        fi
                        ;;
                esac
                ;;
        esac
    done < "$file"
}

load_env_defaults "$CONFIG_FILE"
load_env_defaults "$SECRETS_FILE"

WS_PORT="${HERDR_RELAY_PORT:-8375}"
RELAY_HOST="${HERDR_RELAY_HOST:-127.0.0.1}"
TUNNEL_MODE="$(printf '%s' "${HERDR_TUNNEL_MODE:-none}" | tr '[:upper:]' '[:lower:]')"
LOG_DIR="${HERDR_LOG_DIR:-$CONFIG_DIR/logs}"

case "$TUNNEL_MODE" in
    temp|named|none) ;;
    *)
        echo "Error: Unsupported HERDR_TUNNEL_MODE '$TUNNEL_MODE'. Expected temp, named, or none." >&2
        exit 1
        ;;
esac

NORM_HOST="$(printf '%s' "$RELAY_HOST" | tr -d '[]' | tr '[:upper:]' '[:lower:]')"
REQUIRES_AUTH=0
case "$NORM_HOST" in
    127.0.0.1|::1|localhost) ;;
    *) REQUIRES_AUTH=1 ;;
esac
if [ "$TUNNEL_MODE" != "none" ]; then
    REQUIRES_AUTH=1
fi
if [ "$REQUIRES_AUTH" -eq 1 ] && [ -z "${HERDR_RELAY_TOKEN:-}" ]; then
    echo "Error: HERDR_RELAY_TOKEN is required for LAN binding or tunnel access." >&2
    exit 1
fi

echo "herdr-remote relay"
echo ""

# 1. Start relay and wait until it accepts TCP connections (or exits)
echo "Starting relay on $RELAY_HOST:$WS_PORT..."
uv run "$SCRIPT_DIR/herdr_relay.py" &
RELAY_PID=$!

PROBE_HOST="$NORM_HOST"
case "$PROBE_HOST" in
    0.0.0.0) PROBE_HOST="127.0.0.1" ;;
    ::) PROBE_HOST="::1" ;;
esac

PORT_READY=0
for _i in $(seq 1 40); do
    if ! kill -0 "$RELAY_PID" 2>/dev/null; then
        RELAY_STATUS=0
        wait "$RELAY_PID" || RELAY_STATUS=$?
        RELAY_PID=""
        echo "Error: Relay exited during startup (status $RELAY_STATUS). Check if port $WS_PORT is in use:" >&2
        echo "  lsof -iTCP:$WS_PORT" >&2
        exit "${RELAY_STATUS:-1}"
    fi
    if python3 - "$PROBE_HOST" "$WS_PORT" <<'PY' >/dev/null 2>&1
import socket, sys
host, port = sys.argv[1], int(sys.argv[2])
with socket.create_connection((host, port), timeout=0.2):
    pass
PY
    then
        PORT_READY=1
        break
    fi
    sleep 0.25
done

if [ "$PORT_READY" -ne 1 ]; then
    echo "Error: Relay did not bind $PROBE_HOST:$WS_PORT within 10s." >&2
    exit 1
fi
echo "Relay running (pid $RELAY_PID)"

# 2. Start tunnel (when explicitly requested)
if [ "$TUNNEL_MODE" = "none" ]; then
    echo "Tunnel disabled (set HERDR_TUNNEL_MODE=temp and HERDR_RELAY_TOKEN to publish a quick tunnel)."
elif command -v cloudflared >/dev/null 2>&1; then
    mkdir -p "$LOG_DIR"
    chmod 700 "$LOG_DIR" 2>/dev/null || true
    TUNNEL_LOG="$LOG_DIR/tunnel-foreground.log"
    : > "$TUNNEL_LOG"
    chmod 600 "$TUNNEL_LOG" 2>/dev/null || true

    if [ "$TUNNEL_MODE" = "named" ] && [ -n "${HERDR_TUNNEL_NAME:-}" ]; then
        echo "Starting named tunnel ($HERDR_TUNNEL_NAME)..."
        CF_CONFIG="$HOME/.cloudflared/config-herdr.yml"
        if [ -f "$CF_CONFIG" ]; then
            cloudflared tunnel --config "$CF_CONFIG" run "$HERDR_TUNNEL_NAME" >"$TUNNEL_LOG" 2>&1 &
            TUNNEL_PID=$!
        else
            echo "Warning: Tunnel config not found at $CF_CONFIG"
            echo "Run install-service.sh to configure the named tunnel."
            echo "Falling back to temp tunnel..."
            TUNNEL_MODE="temp"
        fi
    fi

    if [ "$TUNNEL_MODE" = "temp" ]; then
        echo "Starting temp tunnel..."
        cloudflared tunnel --url "http://localhost:$WS_PORT" >"$TUNNEL_LOG" 2>&1 &
        TUNNEL_PID=$!
        TUNNEL_URL=""
        for _i in $(seq 1 24); do
            if ! kill -0 "$TUNNEL_PID" 2>/dev/null; then
                echo "Warning: Tunnel failed to start. Relay still running locally."
                TUNNEL_PID=""
                break
            fi
            TUNNEL_URL=$(grep -Eo 'https://[A-Za-z0-9.-]+\.trycloudflare\.com' "$TUNNEL_LOG" 2>/dev/null | head -n 1 || true)
            if [ -n "$TUNNEL_URL" ]; then
                echo "Tunnel URL: $TUNNEL_URL"
                break
            fi
            sleep 0.25
        done
        if [ -n "$TUNNEL_PID" ] && [ -z "$TUNNEL_URL" ]; then
            echo "Tunnel starting; check URL in $TUNNEL_LOG"
        fi
    fi
else
    echo "Error: cloudflared not found, cannot start $TUNNEL_MODE tunnel." >&2
    exit 1
fi

echo ""
echo "Ready. Press Ctrl+C to stop."
echo ""

# Wait for relay (primary process) and propagate its exit status
RELAY_EXIT=0
wait "$RELAY_PID" || RELAY_EXIT=$?
RELAY_PID=""
exit "$RELAY_EXIT"
