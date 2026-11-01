FROM trajevo-runtime:24.04
USER root
COPY events.txt /app/events.txt
RUN chown -R agent:agent /app
USER agent
WORKDIR /app
