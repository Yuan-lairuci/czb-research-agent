# Docker 一键复现验证记录

> 验证日期：2026-12-18 · 验证环境：Windows 11 + Docker Desktop（BuildKit）· 对应赛项工程分「Docker 复现」

## 验证方法

完全按照 README「快速开始」的命令从零构建启动：

```bash
# 国内网络加速路径（README 已写明，评委默认官方源即可）
REGISTRY=docker.m.daocloud.io/ \
PIP_INDEX=https://mirrors.aliyun.com/pypi/simple/ \
NPM_REGISTRY=https://registry.npmmirror.com \
docker compose up -d --build
```

## 验证结果

| 步骤 | 结果 |
| --- | --- |
| 镜像构建（backend: FastAPI + uvicorn / frontend: Vite + Nginx） | ✅ BUILD_EXIT=0 |
| 容器启动 | ✅ czb-backend Up / czb-frontend Up（0.0.0.0:8080→80） |
| GET /health | ✅ {"status":"ok","version":"0.1.0"} |
| GET /api/library/papers（数据卷挂载生效） | ✅ 返回完整文献库 |
| GET /api/qa/status | ✅ 返回各文献索引块数 |

## 构建容错说明（本次加固）

弱网环境下镜像源/PyPI 镜像下载容易断流（实测 65~80 KB/s 路由上大包随机截断，pip 报 hash mismatch）。本次加固：

- `RUN --mount=type=cache` 挂载 pip/npm 缓存——断流重试与重复构建不再从零下载；
- pip 加 `--retries 10 --timeout 120`，单包截断自动重试。

评委在正常网络下使用官方源直接 `docker compose up --build` 即可，无需任何额外参数。
