# Harness image on Ubuntu 22.04: plain ubuntu plus the tools agents expect, the claude-code
# binary taken from the skillsbench base, a non-root user `agent` (claude-code refuses
# bypassPermissions as root), and a user `mcp` that owns the MCP servers' data (the agent starts
# servers only through the root-owned launcher). Building needs network access; running does not.
FROM skillsbench-ubuntu-base:cc AS claude
RUN cp -L /root/.local/bin/claude /claude

FROM ubuntu:22.04
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-pip python3-venv python-is-python3 git curl \
    ca-certificates ripgrep less procps sudo \
 && rm -rf /var/lib/apt/lists/*
COPY --from=claude /claude /usr/local/bin/claude
COPY trajevo-mcp /usr/local/bin/trajevo-mcp
RUN chmod 755 /usr/local/bin/claude /usr/local/bin/trajevo-mcp \
 && useradd -m -s /bin/bash agent \
 && useradd -m -s /usr/sbin/nologin mcp \
 && echo 'agent ALL=(mcp) NOPASSWD: /usr/local/bin/trajevo-mcp' > /etc/sudoers.d/trajevo-mcp \
 && chmod 440 /etc/sudoers.d/trajevo-mcp \
 && mkdir -p /workspace /opt/trajevo/launch && chmod 755 /workspace /opt/trajevo /opt/trajevo/launch
WORKDIR /workspace
