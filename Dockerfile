# zenspector: production image (API + OTLP receiver + dashboard + CLI).
#
#   docker build -t zenspector:0.3.0 --build-arg EXTRAS="server,openai,azure" .
#   docker run -p 8080:8080 -v $PWD/deploy/examples:/etc/zenspector:ro -v zenspector-data:/data zenspector:0.3.0
#
# EXTRAS picks the integrations baked into the image (see pyproject.toml), so
# an AWS-only deployment carries no Azure or Google SDKs.
#
# Supply chain (docs/supply-chain.md): CI scans this image with Trivy, records
# an SBOM with syft, and on release tags signs it with cosign and attaches SLSA
# provenance. VERSION / VCS_REF / SOURCE_URL fill the OCI labels below; the
# release workflow passes them, local builds may leave them empty.

ARG PYTHON_VERSION=3.12

FROM python:${PYTHON_VERSION}-slim AS build
ARG EXTRAS="server,openai"
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /src
COPY pyproject.toml ZENSPECTOR.md LICENSE ./
COPY zenspector ./zenspector
# pip is only needed to build the venv: remove it from the runtime venv so the
# image carries no package installer (smaller attack surface, fewer CVEs).
RUN python -m venv /opt/zenspector \
 && /opt/zenspector/bin/pip install --upgrade pip \
 && /opt/zenspector/bin/pip install ".[${EXTRAS}]" \
 && /opt/zenspector/bin/python -m pip uninstall --yes pip

FROM python:${PYTHON_VERSION}-slim
ARG VERSION=""
ARG VCS_REF=""
ARG SOURCE_URL=""
LABEL org.opencontainers.image.title="zenspector" \
      org.opencontainers.image.description="Vendor-neutral evaluation platform for AI agents" \
      org.opencontainers.image.licenses="LicenseRef-Proprietary" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.source="${SOURCE_URL}"
ENV PATH=/opt/zenspector/bin:$PATH \
    PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONUTF8=1 \
    ZENSPECTOR_AUDIT_LOG=/data/audit/audit.jsonl
# Pick up Debian security fixes published after the base image was built, and
# drop the base image's own pip (the app runs from /opt/zenspector, which has none).
RUN apt-get update \
 && apt-get upgrade --yes --no-install-recommends \
 && rm -rf /var/lib/apt/lists/* \
 && PIP_ROOT_USER_ACTION=ignore python -m pip uninstall --yes pip \
 && groupadd --system --gid 10001 zenspector \
 && useradd --system --uid 10001 --gid zenspector --home-dir /data --shell /usr/sbin/nologin zenspector \
 && mkdir -p /data /etc/zenspector && chown zenspector:zenspector /data
COPY --from=build /opt/zenspector /opt/zenspector
USER 10001:10001
WORKDIR /data
VOLUME ["/data"]
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=4).status == 200 else 1)"
ENTRYPOINT ["zenspector"]
CMD ["serve", "--config", "/etc/zenspector/server.yaml", "--host", "0.0.0.0", "--port", "8080"]
