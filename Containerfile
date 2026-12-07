# Starter-Hub: the Day-0 page that wraps central-hub's hosts/rebuild-k8s.sh (central-hub spec 0014, D-0020, D-0067).
# The image holds this repository's server.py and ui.html, and central-hub's hosts/ at one pinned commit
# (CENTRAL_HUB_COMMIT below), fetched at build time and checked. Build from the committed tree:
#   git archive --format=tar HEAD | docker build -f Containerfile -t starter-hub -
# Run (private config read-only; the work folder in memory):
#   docker run --rm --read-only --tmpfs /tmp --tmpfs /run/starter-hub/work:uid=10001,gid=10001,mode=0700 \
#     -p 127.0.0.1:8088:8088 -v <private-config>:/run/starter-hub/config:ro starter-hub
# The image holds no secret: everything private is mounted at run time and never copied into it.

# The python image central-hub's c1 charts pin (hosts/kubernetes/home/c1/apps/hub-mcp/values.yaml): one digest.
FROM docker.io/library/python:3.12.12-slim-bookworm@sha256:593bd06efe90efa80dc4eee3948be7c0fde4134606dd40d8dd8dbcade98e669c AS central-hub

# The central-hub commit this image wraps (D-0067 rule 3): a full 40-character commit, bumped by a pull request here.
ARG CENTRAL_HUB_REPO=https://github.com/jonhill90/central-hub.git
ARG CENTRAL_HUB_COMMIT=8784e25e69214aa80e46707a224c951ad6bbc8c3

RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# Fetch that one commit only, and refuse anything but a full commit or a tree that is not it. central-hub's own copy
# of Starter-Hub (hosts/starter-hub/, until D-0067's removal) is dropped, so only this repository's server runs.
RUN set -eu; \
    printf '%s\n' "$CENTRAL_HUB_COMMIT" | grep -Eqx '[0-9a-f]{40}' \
      || { echo "CENTRAL_HUB_COMMIT must be a full 40-character commit, got '$CENTRAL_HUB_COMMIT'" >&2; exit 1; }; \
    git init -q /src; \
    git -C /src fetch -q --depth 1 "$CENTRAL_HUB_REPO" "$CENTRAL_HUB_COMMIT"; \
    git -C /src -c advice.detachedHead=false checkout -q FETCH_HEAD; \
    head=$(git -C /src rev-parse HEAD); \
    [ "$head" = "$CENTRAL_HUB_COMMIT" ] \
      || { echo "fetched $head, not the pinned $CENTRAL_HUB_COMMIT" >&2; exit 1; }; \
    test -f /src/hosts/rebuild-k8s.sh; \
    rm -rf /src/.git /src/hosts/starter-hub; \
    printf '%s\n' "$CENTRAL_HUB_COMMIT" > /src/hosts/.starter-hub-commit

FROM docker.io/library/python:3.12.12-slim-bookworm@sha256:593bd06efe90efa80dc4eee3948be7c0fde4134606dd40d8dd8dbcade98e669c

ARG TARGETARCH
ARG CENTRAL_HUB_COMMIT=8784e25e69214aa80e46707a224c951ad6bbc8c3
# OpenTofu: the version and amd64 checksum central-hub's role agent_box pins (agent_box_tofu_version,
# agent_box_tofu_sha256); the arm64 checksum is from the same release's tofu_1.13.1_SHA256SUMS. Bump them with the role's.
ARG TOFU_VERSION=1.13.1
ARG TOFU_SHA256_AMD64=8ccbc6f8ee21d2827715f3c6e08a9b3e0209b1e62057c05067ef117e047c1a80
ARG TOFU_SHA256_ARM64=b9614df40575cc3fc10a8a25025b7245d961da279f715ea3efff4ddae8e6938a

LABEL org.central-hub.central-hub-commit="${CENTRAL_HUB_COMMIT}"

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

# The controller's Python packages, as pinned for every controller (central-hub's hosts/ansible/requirements.txt).
COPY --from=central-hub /src/hosts/ansible/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && rm /tmp/requirements.txt

COPY --from=central-hub /src/hosts/ /opt/central-hub/hosts/
COPY server.py ui.html /opt/starter-hub/
# The pinned collections (hosts/ansible/requirements.yml), where ansible.cfg's collections_path looks.
RUN ansible-galaxy collection install -r /opt/central-hub/hosts/ansible/requirements.yml \
      -p /opt/central-hub/hosts/ansible/collections \
 && rm -rf /root/.ansible \
 && useradd --uid 10001 --user-group --no-create-home --home-dir /run/starter-hub/work/home --shell /usr/sbin/nologin starter-hub \
 && mkdir -p /run/starter-hub/config /run/starter-hub/work \
 && chown 10001:10001 /run/starter-hub/work && chmod 0700 /run/starter-hub/work

ENV PYTHONDONTWRITEBYTECODE=1 \
    STARTER_HUB_CENTRAL_HUB_COMMIT="${CENTRAL_HUB_COMMIT}" \
    STARTER_HUB_REPO=/opt/central-hub \
    STARTER_HUB_CONFIG=/run/starter-hub/config \
    STARTER_HUB_WORK=/run/starter-hub/work
WORKDIR /opt/central-hub
USER 10001:10001
EXPOSE 8088
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD ["python3", "-I", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8088/healthz', timeout=4)"]
# 0.0.0.0 inside the container only, so the published 127.0.0.1 port reaches it; that bind needs a token, and auto
# prints a one-time launch URL in the container's log (docker logs).
CMD ["python3", "-I", "/opt/starter-hub/server.py", "--host", "0.0.0.0", "--token", "auto"]
