# Built once, shared by the harness evaluation container and Harbor solver, reference and verifier containers.
FROM node:22.16.0-bookworm-slim AS node
FROM ubuntu:24.04@sha256:c4a8d5503dfb2a3eb8ab5f807da5bc69a85730fb49b5cfca2330194ebcc41c7b
ENV DEBIAN_FRONTEND=noninteractive \
    DISABLE_AUTOUPDATER=1 DISABLE_UPDATES=1 \
    PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
COPY --from=node /usr/local/ /usr/local/
RUN apt-get update && apt-get install -y --no-install-recommends \
      python3 python3-pip python3-venv git build-essential curl ca-certificates \
      sudo ripgrep jq unzip zip less procps tmux \
    && rm -rf /var/lib/apt/lists/*
ARG CLAUDE_CODE_VERSION=2.1.201
ARG CODEX_VERSION=0.164.0
RUN npm install -g --include=optional \
      "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" "@openai/codex@${CODEX_VERSION}" \
    && npm cache clean --force \
    && claude --version && codex --version
RUN python3 -m pip install --no-cache-dir --break-system-packages harbor-rewardkit==0.2.3 \
    && ln -s /usr/bin/python3 /usr/local/bin/python \
    && useradd -m -s /bin/bash agent \
    && useradd -m -s /usr/sbin/nologin mcp \
    && mkdir -p /workspace /work /opt/trajevo/launch \
    && chmod 755 /workspace /opt/trajevo /opt/trajevo/launch \
    && chown agent:agent /work
# Harbor 0.25's ACP bridge invokes npm even for installed adapters. Keep its
# exact pins and cache available in a writable prefix for non-root task users.
ENV NPM_CONFIG_PREFIX=/opt/trajevo/npm-agent \
    NPM_CONFIG_CACHE=/opt/trajevo/npm-cache \
    NPM_CONFIG_PREFER_OFFLINE=true \
    PATH=/opt/trajevo/npm-agent/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
RUN npm install -g acpx@0.11.2 @zed-industries/claude-code-acp@0.16.2 @agentclientprotocol/codex-acp@1.12.0 \
    && chown -R agent:agent /opt/trajevo/npm-agent /opt/trajevo/npm-cache
WORKDIR /app
