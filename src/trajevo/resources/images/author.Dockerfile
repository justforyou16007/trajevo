FROM ghcr.io/getpaseo/paseo@sha256:2a370238230689406d7123e44b218ede221fd77dd23200a18672ed03873682b0
USER root
COPY --from=ghcr.io/astral-sh/uv:0.9.7 /uv /usr/local/bin/uv
ENV UV_TOOL_BIN_DIR=/usr/local/bin UV_TOOL_DIR=/opt/uv-tools UV_PYTHON_INSTALL_DIR=/opt/uv-python
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-pip python3-venv git ripgrep jq procps curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN python3 -m pip install --break-system-packages --no-cache-dir 'pypdf>=4'
RUN uv tool install --python 3.13 harbor==0.25.0 \
    && uv tool install --python 3.13 harbor-rewardkit==0.2.3
RUN npm install -g @anthropic-ai/claude-code@2.1.201 @openai/codex@0.164.0 acpx@0.21.1
COPY resources/tools/submit.py /usr/local/bin/trajevo-task
COPY agents/notes.py /usr/local/bin/trajevo-notes
COPY resources/skills /opt/trajevo/skills
RUN chmod +x /usr/local/bin/trajevo-task /usr/local/bin/trajevo-notes
