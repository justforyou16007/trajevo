# The shared direction environment: where a direction session collects material and writes
# tasks. Ubuntu 24.04 (skillsbench base: python3, pip, git, build tools, claude-code) plus the
# tools real files need (office, PDF, OCR, media), the python data stack, codex, and the
# trajevo-env command. The session runs as the non-root user "agent". Building needs the network.
FROM skillsbench-ubuntu-base:cc
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
      sudo curl wget jq ripgrep unzip zip p7zip-full file less procps \
      poppler-utils tesseract-ocr ffmpeg libreoffice-calc libreoffice-writer libreoffice-impress \
      nodejs npm \
 && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir --break-system-packages \
      python-pptx xlrd pyarrow h5py astropy networkx rapidfuzz chardet pyyaml requests \
 || pip install --no-cache-dir python-pptx xlrd pyarrow h5py astropy networkx rapidfuzz chardet pyyaml requests
RUN npm install -g @openai/codex && npm cache clean --force
RUN cp -L /root/.local/bin/claude /usr/local/bin/claude && chmod 755 /usr/local/bin/claude \
 && (command -v python >/dev/null || ln -s /usr/bin/python3 /usr/local/bin/python) \
 && (id agent >/dev/null 2>&1 || useradd -m -s /bin/bash agent) \
 && mkdir -p /work && chown agent:agent /work
COPY trajevo_env.py /usr/local/bin/trajevo-env
RUN chmod 755 /usr/local/bin/trajevo-env
ENV PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
WORKDIR /work
