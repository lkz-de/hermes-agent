#!/usr/bin/env bash
# Start release $NK_RELEASE on the data copy $NK_DATA at $NK_PORT, with a fake model and a fake Signal server.
# $NK_DATA_AS is where the gateway sees that copy: Hermes stores the path of its home with every chat.
D="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
mkdir -p "$NK_DATA/../home"
rm -f "$NK_DATA.service"
cd "$NK_RELEASE" || exit 1
PY="$NK_RELEASE/.venv/bin/python"
E=(env -i HOME="$NK_DATA/../home" PATH="$PATH" LANG=C.UTF-8 TZ="${TZ:-UTC}")
fakes() { "${E[@]}" HERMES_HOME="$NK_DATA" "$PY" "$D/fakes.py" "$NK_PORT" & F=$!; }
fakes
trap 'kill $O $F 2>/dev/null; exit 0' TERM INT
# First without the service: a command then has to start a gateway of its own, with whatever Hermes keeps in the data
"$PY" "$D/one_off.py" "${E[@]}" HERMES_HOME="$NK_DATA_AS" "$PY" hermes & O=$!
wait $O; code=$?; kill $F; wait $F 2>/dev/null
[ $code = 0 ] || exit 1
touch "$NK_DATA.service"     # from here on the probe talks to the service, not to that other gateway
fakes       # new ones: the old Signal server would hand the next message to the gateway that has gone
"${E[@]}" HERMES_HOME="$NK_DATA_AS" "$PY" hermes gateway run & G=$!
trap 'kill -TERM $G 2>/dev/null; wait $G; kill $F 2>/dev/null; exit 0' TERM INT
wait $G; code=$?; kill $F 2>/dev/null; exit $code
