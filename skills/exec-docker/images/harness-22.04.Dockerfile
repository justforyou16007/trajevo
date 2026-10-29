# Harness image on Ubuntu 22.04: plain ubuntu plus the tools agents expect, the claude-code
# binary taken from the skillsbench base, and a non-root user (claude-code refuses
# bypassPermissions as root). Building needs network access; running does not.
FROM skillsbench-ubuntu-base:cc AS claude
RUN cp -L /root/.local/bin/claude /claude

FROM ubuntu:22.04
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-pip python3-venv python-is-python3 git curl \
    ca-certificates ripgrep less procps \
 && rm -rf /var/lib/apt/lists/*
COPY --from=claude /claude /usr/local/bin/claude
RUN chmod 755 /usr/local/bin/claude \
 && useradd -m -s /bin/bash agent \
 && mkdir -p /workspace /opt/trajevo && chmod 755 /workspace /opt/trajevo
WORKDIR /workspace
