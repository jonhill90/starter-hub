# Starter-Hub: the Day-0 page that wraps hosts/rebuild-k8s.sh (docs/specs/0014-starter-hub-day0-bootstrap-container.md).
# Build from the committed tree only, so no git-ignored private file (a filled inventory, tfvars, state) can enter it:
#   git archive --format=tar HEAD | docker build -f hosts/starter-hub/Containerfile \
#     --build-arg CENTRAL_HUB_COMMIT="$(git rev-parse HEAD)" -t starter-hub -
# Run (private config read-only; the work folder in memory):
#   docker run --rm --read-only --tmpfs /tmp --tmpfs /run/starter-hub/work:uid=10001,gid=10001,mode=0700 \
#     -p 127.0.0.1:8088:8088 -v <private-config>:/run/starter-hub/config:ro starter-hub
# The image holds no secret: everything private is mounted at run time and never copied into it.

# The python image the c1 charts pin (hosts/kubernetes/home/c1/apps/hub-mcp/values.yaml): one register row, one digest.
FROM docker.io/library/python:3.12.12-slim-bookworm@sha256:593bd06efe90efa80dc4eee3948be7c0fde4134606dd40d8dd8dbcade98e669c

ARG TARGETARCH
ARG CENTRAL_HUB_COMMIT=unknown
# OpenTofu: the version and amd64 checksum role agent_box pins (agent_box_tofu_version, agent_box_tofu_sha256); the
# arm64 checksum is from the same release's tofu_1.13.1_SHA256SUMS. Bump them with the role's.
ARG TOFU_VERSION=1.13.1
ARG TOFU_SHA256_AMD64=8ccbc6f8ee21d2827715f3c6e08a9b3e0209b1e62057c05067ef117e047c1a80
ARG TOFU_SHA256_ARM64=b9614df40575cc3fc10a8a25025b7245d961da279f715ea3efff4ddae8e6938a

# ssh for Ansible, git so a mounted checkout can name its own commit, curl for rebuild-k8s.sh's Proxmox calls (its
# --fit too) and the connection check. Debian's packages, from the base image's sources.
RUN apt-get update \
 && apt-get install -y --no-install-recommends openssh-client git curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*

RUN set -eu; \
    arch="${TARGETARCH:-amd64}"; \
    case "$arch" in amd64) sum="$TOFU_SHA256_AMD64" ;; arm64) sum="$TOFU_SHA256_ARM64" ;; \
      *) echo "no pinned OpenTofu checksum for $arch" >&2; exit 1 ;; esac; \
    python3 -I -c 'import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], "/tmp/tofu.zip")' \
      "https://github.com/opentofu/opentofu/releases/download/v${TOFU_VERSION}/tofu_${TOFU_VERSION}_linux_${arch}.zip"; \
    echo "$sum  /tmp/tofu.zip" | sha256sum -c -; \
    python3 -I -c 'import zipfile; zipfile.ZipFile("/tmp/tofu.zip").extract("tofu", "/usr/local/bin")'; \
    chmod 0755 /usr/local/bin/tofu; rm /tmp/tofu.zip; tofu version

# The controller's Python packages, as pinned for every controller (hosts/ansible/requirements.txt).
COPY hosts/ansible/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && rm /tmp/requirements.txt

COPY hosts/ /opt/central-hub/hosts/
# The pinned collections (hosts/ansible/requirements.yml), where ansible.cfg's collections_path looks.
RUN ansible-galaxy collection install -r /opt/central-hub/hosts/ansible/requirements.yml \
      -p /opt/central-hub/hosts/ansible/collections \
 && rm -rf /root/.ansible \
 && printf '%s\n' "$CENTRAL_HUB_COMMIT" > /opt/central-hub/.starter-hub-commit \
 && useradd --uid 10001 --user-group --no-create-home --home-dir /run/starter-hub/work/home --shell /usr/sbin/nologin starter-hub \
 && mkdir -p /run/starter-hub/config /run/starter-hub/work \
 && chown 10001:10001 /run/starter-hub/work && chmod 0700 /run/starter-hub/work

ENV PYTHONDONTWRITEBYTECODE=1 \
    STARTER_HUB_CONFIG=/run/starter-hub/config \
    STARTER_HUB_WORK=/run/starter-hub/work
WORKDIR /opt/central-hub
USER 10001:10001
EXPOSE 8088
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD ["python3", "-I", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8088/healthz', timeout=4)"]
# 0.0.0.0 inside the container only, so the published 127.0.0.1 port reaches it; that bind needs a token, and auto
# prints a one-time launch URL in the container's log (docker logs).
CMD ["python3", "-I", "/opt/central-hub/hosts/starter-hub/server.py", "--host", "0.0.0.0", "--token", "auto"]
