# Hardened service image (service-container-runtime spec, SC-B01..B05, SC-B11). The runtime flags (read-only rootfs, caps, limits,
# networks) are applied by the platform from service.runtime.yaml; this image has to WORK under them: non-root, no writes outside
# the declared tmpfs, bytecode precompiled, no build toolchain.
# Base pinned by digest; Dependabot proposes digest bumps weekly (.github/dependabot.yml).
FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/tmp

WORKDIR /code

# OS security fixes that the pinned base image does not carry yet (weekly rebuild + scan keep this current)
RUN apt-get update && apt-get -y --no-install-recommends upgrade && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-warn-script-location -r requirements.txt \
 && groupadd --gid 10001 app \
 && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin app \
 && mkdir -p /code/temp

# Only what the service needs: no tests, fixtures, docs, examples. Code is owned by root and not writable by the service user.
COPY main.py core.py template_policy.py utils.py security.py scratch.py isolation.py isolated_worker.py zygote.py ./
COPY models ./models
COPY services ./services
RUN python -m compileall -q /code

ARG REVISION=unknown
ARG SOURCE=https://github.com/etherisc-paas/document-templating-service
LABEL org.opencontainers.image.source="${SOURCE}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.title="document-processor" \
      io.etherisc.service-runtime="service-runtime/v1" \
      io.etherisc.tcb.boundary="untrusted"

USER 10001:10001
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health-check', timeout=4).status == 200 else 1)"]

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
