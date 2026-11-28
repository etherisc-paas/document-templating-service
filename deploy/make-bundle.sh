#!/usr/bin/env bash
# Build the deploy bundle (tar on stdout-compatible file): image.tar + manifest + fast-lane floors + meta.json.
# The host verifies: bundle is for this service, image id and layers match the CI build, tool version matches, manifest is valid.
# Usage: deploy/make-bundle.sh IMAGE_TAR OUT.tar     (needs docker; IMAGE_TAR is the CI-built `docker save` of document-processor:ci)
set -euo pipefail
IMAGE_TAR=${1:?image tar}; OUT=${2:?out}
HERE=$(cd "$(dirname "$0")" && pwd); ROOT=$(dirname "$HERE")
docker load -i "$IMAGE_TAR" >/dev/null
W=$(mktemp -d); trap 'rm -rf "$W"' EXIT
python3 - "$W/meta.json" <<PY
import hashlib, json, subprocess, sys, os
ins = json.loads(subprocess.check_output(["docker", "image", "inspect", "document-processor:ci"]))[0]
h = hashlib.sha256()
for p in ("$HERE/service-runtime/service_runtime.py", "$HERE/service-runtime/service-runtime.schema.json"):
    h.update(open(p, "rb").read())
json.dump({
    "service": "document-processor", "git_sha": os.environ["GITHUB_SHA"], "image_ref": "document-processor:ci", "layers": ins["RootFS"]["Layers"],
    "tool_sha256": h.hexdigest(), "run_url": os.environ.get("RUN_URL", ""),
}, open(sys.argv[1], "w"))
PY
cp "$IMAGE_TAR" "$W/image.tar"; cp "$ROOT/service.runtime.yaml" "$W/manifest.yaml"; cp "$HERE/fast-lane.yaml" "$W/fast-lane.yaml"
tar -C "$W" -cf "$OUT" meta.json manifest.yaml fast-lane.yaml image.tar
