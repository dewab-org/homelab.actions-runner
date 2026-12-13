# syntax=docker/dockerfile:1.7

ARG RUNNER_IMAGE=ghcr.io/actions/actions-runner:latest

FROM debian:bookworm-slim AS hashicorp-builder

ARG PACKER_VERSION=1.14.2
ARG TERRAFORM_VERSION=1.14.6
# Vault CLI: every in-cluster workflow that reads a secret used to download
# this per job (helmfile-apply in homelab.k8s-workloads, and the image publish
# pipelines). Baking it in removes an external download from every run.
# Keep it on the Vault server's version (2.2.2 on 2026-11-25): 1.17.3, copied
# from the old per-job download, carried 3 fixable critical findings.
ARG VAULT_VERSION=2.2.2
# buildctl drives the in-cluster BuildKit daemon
# (homelab.k8s-workloads/buildkit). Keep this in step with that chart's
# appVersion: client and daemon are not guaranteed compatible across a wide
# version gap.
ARG BUILDKIT_VERSION=v0.35.1

COPY scripts/install-hashicorp-release.sh /usr/local/bin/install-hashicorp-release.sh

RUN chmod 0755 /usr/local/bin/install-hashicorp-release.sh \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        unzip \
    && rm -rf /var/lib/apt/lists/*

RUN /usr/local/bin/install-hashicorp-release.sh packer "${PACKER_VERSION}" \
    && /usr/local/bin/install-hashicorp-release.sh terraform "${TERRAFORM_VERSION}" \
    && /usr/local/bin/install-hashicorp-release.sh vault "${VAULT_VERSION}"

# buildctl is not a HashiCorp release, so it does not go through that script.
ARG TARGETARCH
RUN set -eux; \
    arch="${TARGETARCH:-amd64}"; \
    curl -fsSL -o /tmp/buildkit.tgz \
      "https://github.com/moby/buildkit/releases/download/${BUILDKIT_VERSION}/buildkit-${BUILDKIT_VERSION}.linux-${arch}.tar.gz"; \
    tar -xzf /tmp/buildkit.tgz -C /tmp bin/buildctl; \
    install -m 0755 /tmp/bin/buildctl /usr/local/bin/buildctl; \
    rm -rf /tmp/buildkit.tgz /tmp/bin; \
    /usr/local/bin/buildctl --version

FROM ${RUNNER_IMAGE}

USER root

ARG DEBIAN_FRONTEND=noninteractive
ARG PACKER_VERSION=1.14.2
ARG TERRAFORM_VERSION=1.14.6
# ansible-core 2.21: the newest line that runs on this image's Python 3.12
# (2.22 needs 3.13 on the controller; the AWX EE runs 2.22). 2.21 still
# supports Python 3.9 targets (EL9); EL10 and Ubuntu 24.04 are 3.12. The 2.15
# pin dated from EL8 targets (Python 3.6), retired 2026-12-10; 2.15 is itself
# end of life.
ARG ANSIBLE_CORE_VERSION=2.21.7
ARG VAULT_VERSION=2.2.2
ARG BUILDKIT_VERSION=v0.35.1

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PATH=/opt/ansible/bin:${PATH}

COPY --from=hashicorp-builder /usr/local/bin/packer /usr/local/bin/packer
COPY --from=hashicorp-builder /usr/local/bin/terraform /usr/local/bin/terraform
COPY --from=hashicorp-builder /usr/local/bin/vault /usr/local/bin/vault
COPY --from=hashicorp-builder /usr/local/bin/buildctl /usr/local/bin/buildctl

# Drop npm from every Node the runner bundles (node24 and node24_alpine since
# runner 2.339.0 retired node20). JavaScript actions run with the node binary under
# externals/; npm there is never on PATH and never invoked. Its vendored
# node-tar keeps collecting findings: tar 6.2.1 (critical) in Node 20's npm in
# 2026-11, then 22 highs fixed only in tar 8 (2026-12) in Node 24's npm 7.5.22,
# which the newest npm still bundles. The check fails the build if any
# node-tar is left anywhere under externals, so a runner release that adds
# one back is caught here and not by a scan in the cluster.
RUN set -eu; \
    for n in /home/runner/externals/node*; do \
      rm -rf "$n/lib/node_modules/npm" "$n/lib/node_modules/corepack" \
             "$n/bin/npm" "$n/bin/npx" "$n/bin/corepack"; \
    done; \
    /home/runner/externals/node24/bin/node --version; \
    left="$(find /home/runner/externals -path '*node_modules/tar/package.json')"; \
    if [ -n "$left" ]; then echo "node-tar still present: $left" >&2; exit 1; fi

# Remove Docker Engine. The scale set runs containerMode: kubernetes: job
# containers are pods started by the k8s hooks under /home/runner/k8s*, there
# is no Docker daemon, and builds go through buildctl to the in-cluster
# BuildKit. The upstream image still bundles Docker's static binaries
# (dockerd, containerd, runc, ctr, the docker CLI, buildx), whose Go
# dependencies carried ~15 high findings on 2026-12-13. The check fails the
# build if any come back.
RUN set -eu; \
    rm -f /usr/bin/docker /usr/bin/dockerd /usr/bin/docker-init /usr/bin/docker-proxy \
          /usr/bin/containerd /usr/bin/containerd-shim-runc-v2 /usr/bin/ctr /usr/bin/runc; \
    rm -rf /usr/local/lib/docker/cli-plugins /usr/libexec/docker/cli-plugins; \
    for b in docker dockerd containerd ctr runc; do \
      if command -v "$b" >/dev/null; then echo "$b still on PATH" >&2; exit 1; fi; \
    done; \
    test -f /home/runner/k8s/index.js

# upgrade: the runner base image is rebuilt with its Ubuntu packages as of
# its release, and fixed libc/dbus updates land later.
# hadolint ignore=DL3005
RUN apt-get update \
    && apt-get -y upgrade \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        git \
        jq \
        openssh-client \
        python3 \
        python3-pip \
        python3-venv \
        rsync \
        sshpass \
        uidmap \
        unzip \
        xorriso \
        zip \
    && rm -rf /var/lib/apt/lists/*

RUN python3 -m venv /opt/ansible \
    && /opt/ansible/bin/pip install --upgrade pip setuptools wheel \
    && /opt/ansible/bin/pip install "ansible-core==${ANSIBLE_CORE_VERSION}" \
    && /opt/ansible/bin/ansible --version \
    && /opt/ansible/bin/ansible-galaxy --version

RUN --mount=type=secret,id=homelab_ca,dst=/run/secrets/homelab_ca \
    install -m 0644 /run/secrets/homelab_ca /usr/local/share/ca-certificates/homelab-ca.crt \
    && update-ca-certificates

USER runner
