FROM trajevo-runtime:24.04
USER root
COPY options.json /app/options.json
RUN chown -R agent:agent /app
USER agent
WORKDIR /app
