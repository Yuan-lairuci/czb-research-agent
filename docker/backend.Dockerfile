# 后端镜像：FastAPI + uvicorn（Python 3.11）
# 构建参数（国内网络加速，评委默认官方源即可）：
#   REGISTRY=镜像仓库前缀，如 docker.1ms.run/
#   PIP_INDEX=PyPI 镜像，如 https://mirrors.aliyun.com/pypi/simple/
ARG REGISTRY=
FROM ${REGISTRY}python:3.11-slim

WORKDIR /srv/app

ARG PIP_INDEX=https://pypi.org/simple

COPY backend/requirements*.txt ./
# pip 缓存挂载：弱网下断流重试/重复构建不从零下载；--retries 提高重试次数
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --retries 10 --timeout 120 -i ${PIP_INDEX} $(for f in requirements*.txt; do echo -r "$f"; done)

COPY backend/ ./

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
