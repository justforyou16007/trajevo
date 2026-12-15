FROM python:3.12-slim
RUN pip install --no-cache-dir -i http://mirrors.tools.huawei.com/pypi/simple/ --trusted-host mirrors.tools.huawei.com aiohttp==3.14.5 pydantic==2.14.2 pyyaml==6.0.3
COPY . /opt/trajevo/trajevo
ENV PYTHONPATH=/opt/trajevo
ENTRYPOINT ["python", "-m", "trajevo.data.gateway", "--config", "/config/gateway.json"]
