#!/usr/bin/env bash
# Run $NK_RELEASE on the data copy $NK_DATA at $NK_PORT. Everything it sends out over HTTP ends in sink.mjs.
D="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
sink="http://127.0.0.1:$((NK_PORT + 1))"
date -u '+%F %T.%3N' > "$NK_DATA.started"
env -i PATH="$PATH" NK_DATA="$NK_DATA" node "$D/sink.mjs" $((NK_PORT + 1)) & S=$!
bash "$D/serve.sh" "$NK_RELEASE" "$NK_DATA_AS" "$NK_PORT" NK_TRIAL="$NK_DATA" http_proxy="$sink" https_proxy="$sink" no_proxy=127.0.0.1,localhost & K=$!
trap 'kill -TERM $K 2>/dev/null; wait $K; kill $S 2>/dev/null; exit 0' TERM INT
wait $K; code=$?; kill $S 2>/dev/null; exit $code
