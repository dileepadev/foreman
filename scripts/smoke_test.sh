#!/usr/bin/env bash
# Start an image the way it will be run, and check that it works and that it is locked.
#
#   scripts/smoke_test.sh foreman:local
set -euo pipefail

image=${1:?usage: smoke_test.sh IMAGE}
name="foreman-smoke-$$"
url=""

cleanup() {
    status=$?
    if [ "$status" -ne 0 ]; then docker logs --tail 50 "$name" 2>&1 || true; fi
    docker rm --force --volumes "$name" >/dev/null 2>&1 || true
    exit "$status"
}
trap cleanup EXIT

fail() {
    echo "FAILED: $1" >&2
    exit 1
}

# Nothing may be written outside the volume, and no extra rights may be gained.
docker run --detach --name "$name" --pull never --read-only --tmpfs /tmp \
    --cap-drop ALL --security-opt no-new-privileges --publish 127.0.0.1::8000 "$image" >/dev/null
url="http://$(docker port "$name" 8000/tcp | head -n 1)"

for _ in $(seq 60); do
    if curl --silent --fail --max-time 2 "$url/health" >/dev/null; then break; fi
    sleep 0.5
done
curl --silent --fail --max-time 2 "$url/health" >/dev/null || fail "it did not become healthy"
echo "ok: healthy"

[ "$(docker exec "$name" id -u)" != 0 ] || fail "it runs as root"
echo "ok: not root"

order='{"po_number": "PO-1001", "confirmation_id": "C-1001"}'
post() { # post [extra curl arguments]; prints the status code
    curl --silent --max-time 30 --output /dev/null --write-out '%{http_code}' \
        --header 'content-type: application/json' --data "$order" "$@" "$url/runs"
}

[ "$(post)" = 401 ] || fail "a caller without a key was let in"
echo "ok: no key, no entry"

# The key goes through standard input, so that it is in no argument list and no log.
key=$(docker exec "$name" foreman keys create smoke --role buyer | grep -oE 'fmn_[A-Za-z0-9_-]+' | head -n 1)
[ -n "$key" ] || fail "no key was made"
code=$(printf 'header = "Authorization: Bearer %s"\n' "$key" | post --config -)
[ "$code" = 202 ] || fail "a run with a key answered $code"
echo "ok: a run with a key ($code)"

ran=$(docker exec "$name" foreman run --scenario happy-path)
grep -q COMPLETED <<<"$ran" || fail "the scenario did not complete"
docker exec "$name" foreman audit verify || fail "the audit log does not add up"
echo "ok: a run completes and the audit log holds"
