# Harness image on Ubuntu 24.04: the ready-made skillsbench base (python3, git, build tools,
# claude-code under /root/.local), plus a non-root user (claude-code refuses
# bypassPermissions as root) and claude / python on the default PATH.
FROM skillsbench-ubuntu-base:cc
RUN cp -L /root/.local/bin/claude /usr/local/bin/claude && chmod 755 /usr/local/bin/claude \
 && (command -v python >/dev/null || ln -s /usr/bin/python3 /usr/local/bin/python) \
 && (id agent >/dev/null 2>&1 || useradd -m -s /bin/bash agent) \
 && mkdir -p /workspace /opt/trajevo && chmod 755 /workspace /opt/trajevo
ENV PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
WORKDIR /workspace
