FROM trajevo-runtime:24.04
USER root
COPY server.py /srv/server.py
RUN mkdir -p /state
CMD ["python3", "/srv/server.py"]
