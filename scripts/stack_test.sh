#!/usr/bin/env bash
# Start everything in docker-compose.yml, and check that Foreman uses each service.
#
#   scripts/stack_test.sh
#
# A service that is down is replaced by something built in, and the run looks the same. So
# this asks each service what it holds, and not Foreman whether it went well. It has its own
# project name and its own volumes, and removes both. The first time, it downloads several GB.
set -euo pipefail
cd "$(dirname "$0")/.."

switches=$(mktemp)
cat >"$switches" <<'YAML'
services:
  foreman:
    environment:
      FOREMAN_ENABLE_PGVECTOR: "true"
      FOREMAN_ENABLE_GRAPH_STORE: "true"
      FOREMAN_ENABLE_LANGFUSE: "true"
YAML
password=${FOREMAN_LOCAL_PASSWORD:-local-only}
stack() { docker compose --project-name foreman-stack-test --file docker-compose.yml --file "$switches" "$@"; }

cleanup() {
    status=$?
    if [ "$status" -ne 0 ]; then
        stack ps --all || true
        stack logs --tail 40 || true
    fi
    stack down --volumes --timeout 5 >/dev/null 2>&1 || true
    rm -f "$switches"
    exit "$status"
}
trap cleanup EXIT

fail() {
    echo "FAILED: $1" >&2
    exit 1
}
more_than_none() { # more_than_none WHAT COUNT
    [[ "$2" =~ ^[1-9][0-9]*$ ]] || fail "$1: found '$2'"
    echo "ok: $1 ($2)"
}

stack up --build --detach --wait --wait-timeout 300
echo "ok: every service is healthy"

stack exec -T foreman foreman index rebuild
more_than_none "passages in Postgres" "$(stack exec -T postgres \
    psql --username foreman --tuples-only --no-align --command 'SELECT count(*) FROM foreman_local.chunks')"

stack exec -T foreman foreman graph rebuild >/dev/null
more_than_none "parts and orders in Neo4j" "$(stack exec -T neo4j \
    cypher-shell --username neo4j --password "$password" --format plain \
    'MATCH (n:T_local) RETURN count(n)' | tail -n 1)"

ran=$(stack exec -T foreman foreman run --scenario date-slip)
grep -q ESCALATED <<<"$ran" || fail "the late order did not reach a person"
grep -q MO-5001 <<<"$ran" || fail "the graph did not say which production order is late"
echo "ok: a run that asks the graph"

# Traces are sent in the background and stored by a worker, so they arrive a little later.
# The login goes through standard input, so that it is in no argument list and no log.
seen=0
for _ in $(seq 60); do
    seen=$(printf 'user = "%s"\n' "pk-lf-local:sk-lf-$password" | curl --silent --max-time 5 --config - \
        "http://127.0.0.1:${FOREMAN_LANGFUSE_PORT:-3000}/api/public/v2/observations?limit=50" |
        grep -o '"traceId"' | wc -l || true)
    [ "$seen" -eq 0 ] || break
    sleep 2
done
more_than_none "steps of the run in Langfuse" "$seen"

stack exec -T foreman python -c \
    'import urllib.request as u; u.urlopen("http://ollama:11434/api/version", timeout=5).read()' ||
    fail "Foreman cannot reach Ollama"
echo "ok: Ollama answers Foreman"
