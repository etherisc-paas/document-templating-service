#!/usr/bin/env bash
# Smoke test of a built image under the production runtime profile, on a throwaway internal network, with a real Gotenberg:
#   1. start gotenberg + the service with the options the platform renders from service.runtime.yaml
#   2. an authenticated caller turns a .docx template into a PDF; an anonymous caller is rejected
#   3. the full conformance check + assume-breach probe (the same code that gates a production deploy) must be "conformant"
# Usage: deploy/smoke.sh IMAGE   (needs docker, python3 with python-docx and the service-runtime deps: pyyaml, jsonschema)
set -euo pipefail
IMAGE=${1:?image}
HERE=$(cd "$(dirname "$0")" && pwd); ROOT=$(dirname "$HERE")
TOOL="$HERE/service-runtime/service_runtime.py"; MANIFEST="$ROOT/service.runtime.yaml"
GOTENBERG='gotenberg/gotenberg@sha256:53073e798c8ef39ea2187e44cb67bab77894ea2509100b94c4fe3b461f7b2996'
CURL='curlimages/curl@sha256:c1fe1679c34d9784c1b0d1e5f62ac0a79fca01fb6377cdd33e90473c6f9f9a69'
W=$(mktemp -d); NET=document-processor-net; GNET=gotenberg-net   # production topology: own network + the pair network of its dependency
export SERVICE_SECRETS_ROOT="$W/secrets" SERVICE_RUNTIME_NO_DOKKU=1
cleanup() { docker rm -f document-processor.web.1 gotenberg.web.1 verde-app.web.1 >/dev/null 2>&1 || true; docker network rm $NET $GNET >/dev/null 2>&1 || true; rm -rf "$W"; }
trap cleanup EXIT; cleanup; mkdir -p "$W" "$SERVICE_SECRETS_ROOT/document-processor"

TOKEN="smoke-$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')"
printf 'smoke:%s\n' "$(printf %s "$TOKEN" | sha256sum | cut -d' ' -f1)" > "$SERVICE_SECRETS_ROOT/document-processor/caller-tokens"
chmod 755 "$SERVICE_SECRETS_ROOT" "$SERVICE_SECRETS_ROOT/document-processor"; chmod 644 "$SERVICE_SECRETS_ROOT/document-processor/caller-tokens"

python3 "$TOOL" validate "$MANIFEST"
docker network create --internal $NET >/dev/null
docker network create --internal $GNET >/dev/null
docker run -d --name gotenberg.web.1 --network $GNET --network-alias gotenberg.web "$GOTENBERG" >/dev/null
mapfile -t OPTS < <(python3 "$TOOL" docker-args "$MANIFEST")
# shellcheck disable=SC2068
docker run -d --name document-processor.web.1 ${OPTS[@]} \
  -e GOTENBERG_API_URL=http://gotenberg.web:3000 "$IMAGE" >/dev/null
docker network connect --alias document-processor.web $GNET document-processor.web.1   # what the host does through attach-post-create

for i in $(seq 1 60); do
  [ "$(docker inspect -f '{{.State.Health.Status}}' document-processor.web.1)" = healthy ] && break
  [ "$i" = 60 ] && { docker logs document-processor.web.1 | tail -20; echo "service did not become healthy"; exit 1; }; sleep 2
done
for i in $(seq 1 60); do docker run --rm --network $GNET "$CURL" -s -o /dev/null -f http://gotenberg.web:3000/health && break; [ "$i" = 60 ] && { echo "gotenberg not ready"; exit 1; }; sleep 2; done

python3 - "$W/t.docx" <<'PY'
import sys
from docx import Document
d = Document(); d.add_paragraph("Hello {{ name }}, total {{ total }}"); d.save(sys.argv[1])
PY
# the caller container is named like a declared caller so the network-membership check sees an allowed member
docker create --name verde-app.web.1 --network $NET --entrypoint sh "$CURL" -c 'sleep 600' >/dev/null
docker cp "$W/t.docx" verde-app.web.1:/tmp/t.docx; docker start verde-app.web.1 >/dev/null
call() { docker exec verde-app.web.1 curl -s -o "$1" -w '%{http_code}' "${@:2}"; }
URL=http://document-processor.web:8000/api/v1/process-template-document
code=$(call /tmp/out.pdf -H "Authorization: Bearer $TOKEN" -F 'file=@/tmp/t.docx' -F 'data={"name":"World","total":42}' $URL)
[ "$code" = 200 ] || { echo "authenticated render returned $code"; docker exec verde-app.web.1 cat /tmp/out.pdf | head -c 400; exit 1; }
docker exec verde-app.web.1 head -c 4 /tmp/out.pdf | grep -q '%PDF' || { echo "response is not a PDF"; exit 1; }
code=$(call /dev/null -F 'file=@/tmp/t.docx' -F 'data={}' $URL); [ "$code" = 401 ] || { echo "anonymous request returned $code, expected 401"; exit 1; }
echo "render OK (PDF), anonymous rejected"

python3 "$TOOL" verify "$MANIFEST" --container document-processor.web.1 --fast-lane "$ROOT/deploy/fast-lane.yaml" \
  --layers-from-image "$IMAGE" --mode smoke --no-write
