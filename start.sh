#!/bin/sh
set -e

HTTP_PORT="${HTTP_PORT:-8090}"

# Direct Docker mode (default): single uvicorn serving both / and /admin on HTTP_PORT.
if [ -z "${GATEWAY_SOCKET:-}" ]; then
  exec uvicorn app.main:app --host 0.0.0.0 --port "$HTTP_PORT"
fi

# fnOS Unified Gateway mode:
# - UDS listener serves /admin through fnOS auth gateway (no duplicate watcher thread)
# - TCP listener serves Kindle / and /download/* on HTTP_PORT (blocks /admin* when ENFORCE_GATEWAY_ADMIN=true)
mkdir -p "$(dirname "$GATEWAY_SOCKET")"
rm -f "$GATEWAY_SOCKET"

DISABLE_WATCHER=1 GATEWAY_LISTENER=1   uvicorn app.main:app --uds "$GATEWAY_SOCKET" --no-access-log &
UDS_PID=$!

# Ensure fnOS gateway can connect to the Unix Socket once created
(
  i=0
  while [ ! -S "$GATEWAY_SOCKET" ] && [ "$i" -lt 50 ]; do
    sleep 0.1
    i=$((i + 1))
  done
  if [ -S "$GATEWAY_SOCKET" ]; then
    chmod 666 "$GATEWAY_SOCKET"
  fi
) &

trap 'kill "$UDS_PID" 2>/dev/null || true; rm -f "$GATEWAY_SOCKET"; exit 0' INT TERM

GATEWAY_LISTENER=0   uvicorn app.main:app --host 0.0.0.0 --port "$HTTP_PORT" &
TCP_PID=$!

wait "$TCP_PID"
STATUS=$?
kill "$UDS_PID" 2>/dev/null || true
rm -f "$GATEWAY_SOCKET"
exit "$STATUS"
