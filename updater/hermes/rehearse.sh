#!/usr/bin/env bash
# Start release $NK_RELEASE on the data copy $NK_DATA at $NK_PORT, with a fake model and a fake Signal server.
# $NK_DATA_AS is where the gateway sees that copy: Hermes stores the path of its home with every chat.
D="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
mkdir -p "$NK_DATA/../home"
cd "$NK_RELEASE" || exit 1
PY="$NK_RELEASE/.venv/bin/python"
E=(env -i HOME="$NK_DATA/../home" PATH="$PATH" LANG=C.UTF-8 TZ="${TZ:-UTC}")
"${E[@]}" HERMES_HOME="$NK_DATA" "$PY" "$D/fakes.py" "$NK_PORT" & F=$!
"${E[@]}" HERMES_HOME="$NK_DATA_AS" "$PY" hermes gateway run & G=$!
trap 'kill -TERM $G 2>/dev/null; wait $G; kill $F 2>/dev/null; exit 0' TERM INT
wait $G; code=$?; kill $F 2>/dev/null; exit $code
