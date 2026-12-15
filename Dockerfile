# syntax=docker/dockerfile:1
# Override when docker.io is not reachable, e.g. --build-arg BASE_IMAGE=docker.m.daocloud.io/library/python:3.12-slim
ARG BASE_IMAGE=python:3.12-slim

FROM ${BASE_IMAGE} AS build
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src/ src/
RUN python -m pip install --no-cache-dir --disable-pip-version-check build \
    && python -m build --wheel --outdir /dist

FROM ${BASE_IMAGE}
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/extensions \
    TAIYIFLOW_WORKER_CONFIG=/config/worker.yml
# 心跳检测依赖 curl（BUILD.yaml 的 healthcheck 在容器内发起 HTTP 探测 /health）。
# python:3.12-slim 基于 debian slim，默认不含 curl；--no-install-recommends + 清理列表控制镜像体积。
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*
RUN groupadd --gid 10001 taiyiflow \
    && useradd --uid 10001 --gid taiyiflow --no-create-home \
       --home-dir /var/lib/taiyiflow/worker --shell /usr/sbin/nologin taiyiflow \
    && mkdir -p /config /extensions /var/lib/taiyiflow/worker /var/lib/taiyiflow/state \
    && chown -R taiyiflow:taiyiflow /var/lib/taiyiflow
COPY --from=build /dist/ /tmp/pkg/
# pip needs the real wheel filename; $(ls) expands to the single wheel built above.
RUN python -m pip install --no-cache-dir --disable-pip-version-check \
        "/tmp/pkg/$(ls /tmp/pkg)[worker]" \
    && rm -rf /tmp/pkg
COPY deploy/worker.yml /config/worker.yml
USER taiyiflow
# worker.yml sets health_check.host: 0.0.0.0 so that a published port reaches the endpoint.
EXPOSE 8081
VOLUME ["/var/lib/taiyiflow/worker", "/var/lib/taiyiflow/state"]
STOPSIGNAL SIGTERM
ENTRYPOINT ["taiyiagent-worker"]
