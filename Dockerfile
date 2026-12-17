# syntax=docker/dockerfile:1
# 默认使用国内镜像源；境外构建或走内部仓库时用 --build-arg 覆盖，例如：
#   --build-arg BASE_IMAGE=python:3.12-slim --build-arg NODE_IMAGE=node:22-bookworm-slim \
#   --build-arg PIP_INDEX_URL=https://pypi.org/simple
# 镜像自带与桌面端一致的运行时：Chromium、git、node 22、python 3.12、rg、uv。
# 不需要浏览器时加 --build-arg INSTALL_CHROMIUM=false。
ARG BASE_IMAGE=docker.m.daocloud.io/library/python:3.12-slim
ARG NODE_IMAGE=docker.m.daocloud.io/library/node:22-bookworm-slim
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
ARG APT_MIRROR=mirrors.tuna.tsinghua.edu.cn
ARG PLAYWRIGHT_DOWNLOAD_HOST=https://cdn.npmmirror.com/binaries/playwright

FROM ${NODE_IMAGE} AS node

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
ARG INSTALL_CHROMIUM=true
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/extensions \
    TAIYIFLOW_WORKER_CONFIG=/config/worker.yml \
    PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers \
    PLAYWRIGHT_DOWNLOAD_HOST=${PLAYWRIGHT_DOWNLOAD_HOST}
# 桌面端同款运行时。curl 供 healthcheck 在容器内探测 /health（slim 基础镜像默认不含）。
# debian.sources 是 DEB822 格式，换源只需替换主机名。
RUN sed -i "s|deb.debian.org|${APT_MIRROR}|g; s|security.debian.org|${APT_MIRROR}|g" \
        /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
        curl git ripgrep libstdc++6 libatomic1 \
    && rm -rf /var/lib/apt/lists/*
# node 22 取自官方 node 镜像的 /usr/local（与基础镜像的 python 目录没有同名文件），
# libstdc++6、libatomic1 是这个二进制的运行依赖。
COPY --from=node /usr/local/ /usr/local/
RUN groupadd --gid 10001 taiyiflow \
    && useradd --uid 10001 --gid taiyiflow --no-create-home \
       --home-dir /var/lib/taiyiflow/worker --shell /usr/sbin/nologin taiyiflow \
    && mkdir -p /config /extensions /var/lib/taiyiflow/worker /var/lib/taiyiflow/state \
       /var/lib/taiyiflow-credentials /opt/pw-browsers \
    && chown -R taiyiflow:taiyiflow /var/lib/taiyiflow /var/lib/taiyiflow-credentials
COPY --from=build /dist/ /tmp/pkg/
# pip needs the real wheel filename; $(ls) expands to the single wheel built above.
# INSTALL_CHROMIUM=true（默认）时多装 browser extra 和 Playwright 自带的 Chromium（系统依赖经 apt 安装），运行期不会联网下载。
# uv 与 pip 装进同一位置，uvx 一并可用。
RUN extras=worker \
    && if [ "$INSTALL_CHROMIUM" = "true" ]; then extras=worker,browser; fi \
    && python -m pip install --no-cache-dir --disable-pip-version-check \
        "/tmp/pkg/$(ls /tmp/pkg)[$extras]" uv \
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
