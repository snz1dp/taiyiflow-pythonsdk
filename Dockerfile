# syntax=docker/dockerfile:1
# 默认使用国内镜像源；境外构建或走内部仓库时用 --build-arg 覆盖，例如：
#   --build-arg BASE_IMAGE=python:3.12-slim --build-arg PIP_INDEX_URL=https://pypi.org/simple
# 需要无头浏览器时加 --build-arg INSTALL_CHROMIUM=true（与 Java SDK 一致），默认不带。
ARG BASE_IMAGE=docker.m.daocloud.io/library/python:3.12-slim
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
ARG APT_MIRROR=mirrors.tuna.tsinghua.edu.cn
ARG PLAYWRIGHT_DOWNLOAD_HOST=https://cdn.npmmirror.com/binaries/playwright

FROM ${BASE_IMAGE} AS build
ARG PIP_INDEX_URL
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src/ src/
RUN python -m pip install --no-cache-dir --disable-pip-version-check build \
    && python -m build --wheel --outdir /dist

FROM ${BASE_IMAGE}
ARG PIP_INDEX_URL
ARG APT_MIRROR
ARG PLAYWRIGHT_DOWNLOAD_HOST
ARG INSTALL_CHROMIUM=false
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/extensions \
    TAIYIFLOW_WORKER_CONFIG=/config/worker.yml \
    PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers \
    PLAYWRIGHT_DOWNLOAD_HOST=${PLAYWRIGHT_DOWNLOAD_HOST}
# 心跳检测依赖 curl（BUILD.yaml 的 healthcheck 在容器内发起 HTTP 探测 /health）。
# python:3.12-slim 基于 debian slim，默认不含 curl；--no-install-recommends + 清理列表控制镜像体积。
# debian.sources 是 DEB822 格式，换源只需替换主机名。
RUN sed -i "s|deb.debian.org|${APT_MIRROR}|g; s|security.debian.org|${APT_MIRROR}|g" \
        /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*
RUN groupadd --gid 10001 taiyiflow \
    && useradd --uid 10001 --gid taiyiflow --no-create-home \
       --home-dir /var/lib/taiyiflow/worker --shell /usr/sbin/nologin taiyiflow \
    && mkdir -p /config /extensions /var/lib/taiyiflow/worker /var/lib/taiyiflow/state \
       /var/lib/taiyiflow-credentials /opt/pw-browsers \
    && chown -R taiyiflow:taiyiflow /var/lib/taiyiflow /var/lib/taiyiflow-credentials
COPY --from=build /dist/ /tmp/pkg/
# pip needs the real wheel filename; $(ls) expands to the single wheel built above.
# INSTALL_CHROMIUM=true 时多装 browser extra 和 Playwright 自带的 Chromium（系统依赖经 apt 安装），运行期不会联网下载。
RUN extras=worker \
    && if [ "$INSTALL_CHROMIUM" = "true" ]; then extras=worker,browser; fi \
    && python -m pip install --no-cache-dir --disable-pip-version-check \
        "/tmp/pkg/$(ls /tmp/pkg)[$extras]" \
    && if [ "$INSTALL_CHROMIUM" = "true" ]; then \
         python -m playwright install --with-deps chromium \
         && chown -R taiyiflow:taiyiflow /opt/pw-browsers; \
       fi \
    && rm -rf /tmp/pkg
COPY deploy/worker.yml /config/worker.yml
USER taiyiflow
# worker.yml sets health_check.host: 0.0.0.0 so that a published port reaches the endpoint.
EXPOSE 8081
VOLUME ["/var/lib/taiyiflow/worker", "/var/lib/taiyiflow/state"]
STOPSIGNAL SIGTERM
ENTRYPOINT ["taiyiagent-worker"]
