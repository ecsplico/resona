#!/usr/bin/env bash
# Smoke test of a hub image (packages/api/Dockerfile): private German speech as MP3
# from the baked Piper voice, in a container run like the Coolify one (read-only
# root, tmpfs /tmp, no capabilities, UID 1000, /data volume).
#
#   scripts/smoke_hub_speech.sh <image>
#
# Checks: POST /v1/audio/speech {private: true, response_format: mp3} → 200
# audio/mpeg with MPEG audio frames; engine=chatterbox (not in the image) → 503;
# GET /v1/engines lists piper as the only local speech engine; no torch.
set -euo pipefail

IMAGE="${1:?usage: smoke_hub_speech.sh <image>}"
PORT="${PORT:-17000}"
NAME="resona-hub-smoke-$$"
VOLUME="$NAME-data"
OUT="$(mktemp -d)"
URL="http://127.0.0.1:$PORT"

cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then docker logs "$NAME" 2>&1 | tail -40 || true; fi
  docker rm -f "$NAME" >/dev/null 2>&1 || true
  docker volume rm "$VOLUME" >/dev/null 2>&1 || true
  rm -rf "$OUT"
}
trap cleanup EXIT

fail() { echo "FAIL: $*" >&2; exit 1; }

docker volume create "$VOLUME" >/dev/null
docker run -d --name "$NAME" --read-only --tmpfs /tmp --cap-drop ALL \
  --security-opt no-new-privileges -v "$VOLUME:/data" -p "127.0.0.1:$PORT:7000" "$IMAGE" >/dev/null

for _ in $(seq 1 60); do
  curl -fsS "$URL/ready" >/dev/null 2>&1 && break
  sleep 1
done
curl -fsS "$URL/ready" >/dev/null || fail "hub not ready after 60 s"

docker exec "$NAME" python -c "import importlib.util as u, sys; sys.exit('torch importable' if u.find_spec('torch') else 0)" \
  || fail "torch in the hub image"
docker exec "$NAME" resona-admin organization create smoke >/dev/null
TOKEN="$(docker exec "$NAME" resona-admin credential issue --organization smoke --role client 2>/dev/null \
  | sed -n 's/^token: //p')"
[ -n "$TOKEN" ] || fail "no client token"

speech() {  # speech <json body> <output file> → prints the HTTP status
  curl -sS -o "$2" -D "$OUT/headers" -w '%{http_code}' -H "Authorization: Bearer $TOKEN" \
    -H 'Content-Type: application/json' -d "$1" "$URL/v1/audio/speech"
}

status="$(speech '{"input": "Hallo Welt, das ist ein Test der Sprachausgabe.", "private": true, "response_format": "mp3"}' "$OUT/speech.mp3")"
[ "$status" = 200 ] || fail "speech mp3: HTTP $status: $(head -c 300 "$OUT/speech.mp3")"
grep -qi '^content-type: audio/mpeg' "$OUT/headers" || fail "speech mp3: $(grep -i '^content-type' "$OUT/headers")"
size="$(wc -c < "$OUT/speech.mp3")"
[ "$size" -gt 10000 ] || fail "speech mp3: only $size bytes"
magic="$(head -c 2 "$OUT/speech.mp3" | od -An -tx1 | tr -d ' \n')"
case "$magic" in fff3|fffb|fff2|4944) ;; *) fail "speech mp3: no MPEG audio frame (starts $magic)" ;; esac
echo "ok: private mp3 speech, $size bytes"

status="$(speech '{"input": "Hallo", "private": true, "engine": "chatterbox"}' "$OUT/chatterbox.json")"
[ "$status" = 503 ] || fail "engine=chatterbox: HTTP $status, expected 503: $(cat "$OUT/chatterbox.json")"
echo "ok: engine=chatterbox is 503"

curl -fsS -H "Authorization: Bearer $TOKEN" "$URL/v1/engines" > "$OUT/engines.json"
local_speech="$(python3 -c 'import json, sys; print(",".join(e["name"] for e in json.load(open(sys.argv[1]))["engines"] if e["job_kind"] == "speech" and e["kind"] == "local-tts"))' "$OUT/engines.json")"
[ "$local_speech" = piper ] || fail "local speech engines listed: '$local_speech', expected piper"
echo "ok: /v1/engines lists piper as the local speech engine"
