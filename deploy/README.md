# Build, release and runtime profile of document-processor

This service is an **untrusted-input** service (it renders templates from users) and runs under the platform's service-container
runtime profile (spec `service-container-runtime`, repo `etherisc-paas/security`, `docs/service-container-hardening`).

## What happens on every change

| Step | Where | What it guarantees |
|---|---|---|
| `gate` (every PR and push) | `.github/workflows/ci.yml` | Manifest valid; hardening and sandbox tests; image builds; **smoke test** runs the image with exactly the options the platform renders from `service.runtime.yaml`, on an internal network with a real Gotenberg, renders a PDF as an authenticated caller, rejects an anonymous one, and passes the full conformance check and assume-breach probe; Trivy fails on fixable High/Critical; SBOM stored |
| `publish` (push to `develop`, weekly) | same file | The image that passed the gate is pushed to GHCR (`ghcr.io/etherisc-paas/document-templating-service/document-processor:sha-<commit>`) |
| `deploy` (after publish) | same file, environment `verde-2` | Ships that image to the host through a restricted deploy identity. The host re-validates the manifest, checks image id and layers against the CI build, applies the profile, deploys, runs conformance + probe, and **rolls back to the last verified image** if anything fails |
| daily `service-runtime-verify@document-processor` | host (systemd timer) | Detects drift or a newly stale dependency; alerts through the journal (and ntfy when configured) |
| weekly schedule | `ci.yml` | Rebuilds from `develop`: picks up base-image and OS fixes without a code change; new advisories fail `gate` |
| Dependabot | `.github/dependabot.yml` | Weekly PRs for pip, the base image digest and Actions |

## Files

* `service.runtime.yaml`: the runtime manifest (what varies: callers, scratch space, limits, secrets). Changing it changes the runtime posture; reviewed via CODEOWNERS.
* `deploy/fast-lane.yaml`: advisory floors for libraries that parse or render attacker-influenced content. The probe fails a deploy below a floor.
* `deploy/service-runtime/`: **vendored** copy of the tool from `etherisc-paas/security` (`scripts/service-runtime`). Do not edit; see `VENDORED.txt`. The host refuses a deploy whose tool hash differs from its installed copy, so a tool change goes: change it there, `vendor.sh`, `install-host.sh`.
* `deploy/smoke.sh`, `deploy/make-bundle.sh`: used by CI; both can be run locally with Docker.

## Operating it

* **Add or rotate a caller token:** on the host `python3 /usr/local/lib/service-runtime/service_runtime.py caller document-processor <app>`; it stores only the hash for the service and sets `DOCUMENT_PROCESSOR_TOKEN` in the caller's environment (restart the caller to pick it up). The service reloads the hash file without restart.
* **Add a caller:** add it to `network.callers` in `service.runtime.yaml` (reviewed), merge, then create its token.
* **Rollback by hand:** `dokku git:from-image document-processor service-runtime/document-processor:<commit12>-<imageid12>` (images are kept for the last deploys).
* **Rotate the deploy key:** generate a new key, `install-host.sh` in the security repo with the new public key, update the environment secret `DEPLOY_SSH_KEY`.
* **Reports:** `/var/log/service-runtime/document-processor/` (`latest.json`, one file per run).
