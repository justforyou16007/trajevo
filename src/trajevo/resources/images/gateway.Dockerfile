FROM python:3.12-slim
RUN pip install --no-cache-dir aiohttp==3.14.5 pydantic==2.14.2 pyyaml==6.0.3
COPY . /opt/trajevo/trajevo
ENV PYTHONPATH=/opt/trajevo
ENTRYPOINT ["python", "-m", "trajevo.data.gateway", "--config", "/config/gateway.json"]
