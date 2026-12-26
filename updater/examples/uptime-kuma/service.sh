#!/usr/bin/env bash
# service.sh start|stop: the live service without systemd. With systemd, let a unit run serve.sh instead
# and keep the line that writes live.started.
D="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
pidfile="$NK_STATE/live.pid"
case "$1" in
start)
  date -u '+%F %T.%3N' > "$NK_STATE/live.started"
  setsid bash "$D/serve.sh" "$(readlink -f "$NK_APP")" "$NK_LIVE_DATA" "${KUMA_PORT:-3001}" \
    >> "$NK_STATE/live.log" 2>&1 < /dev/null & echo $! > "$pidfile" ;;
stop)
  pid="$(cat "$pidfile" 2>/dev/null)"; [ -n "$pid" ] || exit 0
  # Kuma renames its process, so look for its data folder instead of its command line
  grep -qzxF "NK_DATA=$NK_LIVE_DATA" "/proc/$pid/environ" 2>/dev/null || { rm -f "$pidfile"; exit 0; }
  kill -TERM "$pid"
  for _ in $(seq 400); do kill -0 "$pid" 2>/dev/null || break; sleep 0.1; done   # Kuma itself gives up after 30 s
  kill -KILL "$pid" 2>/dev/null; rm -f "$pidfile"; true ;;
esac
