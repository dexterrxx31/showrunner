#!/usr/bin/env bash
set -euo pipefail

base_url=${1:-http://127.0.0.1:8000}
workdir=$(mktemp -d)
trap 'rm -rf "$workdir"' EXIT
curl --fail --silent --show-error --retry 30 --retry-all-errors --retry-delay 2 "$base_url/health"
ffmpeg -v error -f lavfi -i testsrc2=size=320x240:rate=25 \
  -f lavfi -i sine=frequency=440:sample_rate=48000 -t 6 \
  -c:v libx264 -preset ultrafast -c:a aac "$workdir/source.mp4"
job=$(curl --fail --silent --show-error -F 'title=Compose smoke' \
  -F "file=@$workdir/source.mp4" "$base_url/ingest" | python3 -c 'import json, sys; print(json.load(sys.stdin)["job_id"])')
status=pending
for attempt in $(seq 1 60); do
  job_response=$(curl --fail --silent --show-error "$base_url/ingest/$job")
  status=$(python3 -c 'import json, sys; print(json.load(sys.stdin)["status"])' <<< "$job_response")
  case $status in
    done) break ;;
    error) echo "$job_response" >&2; exit 1 ;;
  esac
  sleep 2
done
test "$status" = done
asset=$(python3 -c 'import json, sys; print(json.load(sys.stdin)["asset_id"])' <<< "$job_response")
segment=
for attempt in $(seq 1 30); do
  playlist=$(curl --fail --silent --show-error "$base_url/channel/demo/playlist.m3u8")
  segment=$(awk -v prefix="/segments/$asset/" 'index($0, prefix) == 1 { print; exit }' <<< "$playlist")
  if [[ -n $segment ]]; then break; fi
  sleep 2
done
test -n "$segment"
curl --fail --silent --show-error "$base_url$segment" --output "$workdir/segment.ts"
ffmpeg -v error -xerror -i "$workdir/segment.ts" -map 0:v:0 -frames:v 1 -f null -
printf '\nDecoded a segment from ingest job %s\n' "$job"
