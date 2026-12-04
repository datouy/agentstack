#!/usr/bin/env bash
set -euo pipefail

# Replay-only OS boundary. The cassette and source tree are read-only; the
# isolated copy and evidence are written under the caller-provided output dir.
if [ "$#" -lt 4 ]; then
  echo "usage: $0 <image> <workspace> <cassette> <out> -- <agent command...>" >&2
  exit 2
fi

image=$1
workspace=$(cd "$2" && pwd)
cassette=$(cd "$(dirname "$3")" && pwd)/$(basename "$3")
mkdir -p "$4"
out=$(cd "$4" && pwd)
shift 4
if [ "${1:-}" = "--" ]; then shift; fi
if [ "$#" -eq 0 ]; then
  echo "missing agent command after --" >&2
  exit 2
fi

script_dir=$(cd "$(dirname "$0")" && pwd)
repo_root=$(cd "$script_dir/../.." && pwd)

exec docker run --rm --network none \
  -e PYTHONPATH=/opt/replaykit \
  -v "$workspace:/input:ro" \
  -v "$cassette:/cassette.json:ro" \
  -v "$out:/evidence" \
  -v "$repo_root/packages/replaykit/src:/opt/replaykit:ro" \
  "$image" \
  python -m replaykit run \
    --cassette /cassette.json --out /evidence --cwd /input --isolate \
    -- "$@"
