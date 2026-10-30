# Harness image on Ubuntu 24.04: the ready-made skillsbench base (python3, git, build tools,
# claude-code under /root/.local), plus a non-root user `agent` (claude-code refuses
# bypassPermissions as root), and a user `mcp` that owns the MCP servers' data: the agent starts
# servers only through the root-owned launcher, so it can reach their data only through tools.
FROM skillsbench-ubuntu-base:cc
RUN apt-get update && apt-get install -y --no-install-recommends sudo && rm -rf /var/lib/apt/lists/*
RUN cp -L /root/.local/bin/claude /usr/local/bin/claude && chmod 755 /usr/local/bin/claude \
 && (command -v python >/dev/null || ln -s /usr/bin/python3 /usr/local/bin/python) \
 && (id agent >/dev/null 2>&1 || useradd -m -s /bin/bash agent) \
 && (id mcp >/dev/null 2>&1 || useradd -m -s /usr/sbin/nologin mcp) \
 && mkdir -p /workspace /opt/trajevo/launch && chmod 755 /workspace /opt/trajevo /opt/trajevo/launch
COPY trajevo-mcp /usr/local/bin/trajevo-mcp
RUN chmod 755 /usr/local/bin/trajevo-mcp \
 && echo 'agent ALL=(mcp) NOPASSWD: /usr/local/bin/trajevo-mcp' > /etc/sudoers.d/trajevo-mcp \
 && chmod 440 /etc/sudoers.d/trajevo-mcp
ENV PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
WORKDIR /workspace
