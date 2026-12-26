#!/usr/bin/env bash
# serve.sh <release> <data folder> <port> [NAME=value ...]: run Uptime Kuma in the foreground with a clean environment.
release="$1" data="$2" port="$3"; shift 3
cd "$release" || exit 1
# NK_DATA stays in the environment: Nightkeep finds leftover processes of a rehearsal by it
exec env -i HOME="$HOME" PATH="$PATH" LANG=C.UTF-8 TZ="${TZ:-UTC}" NK_DATA="$data" "$@" \
  node --import=tsx server/server.js --data-dir="$data/" --host=127.0.0.1 --port="$port"
