# The same pinned tools as solver/verifier; only the author command is added.
FROM trajevo-runtime:24.04
COPY trajevo_env.py /usr/local/bin/trajevo-env
RUN chmod 755 /usr/local/bin/trajevo-env
WORKDIR /work
