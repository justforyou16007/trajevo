FROM trajevo-runtime:24.04
USER root
WORKDIR /app
COPY orders.csv /app/orders.csv
RUN chown agent:agent /app
USER agent
