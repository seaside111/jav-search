# ── JAV Search — Dockerfile ──
FROM --platform=$BUILDPLATFORM golang:1.27.3-bookworm AS javdb-app-build
ARG TARGETOS
ARG TARGETARCH
WORKDIR /src
COPY backend/javdb_native/go.mod backend/javdb_native/go.sum ./
RUN go mod download
COPY backend/javdb_native/main.go backend/javdb_native/captcha.go backend/javdb_native/device.go ./
RUN CGO_ENABLED=0 GOOS=${TARGETOS:-linux} GOARCH=${TARGETARCH:-$(go env GOARCH)} \
    go build -mod=readonly -trimpath -ldflags="-s -w" -o /javdb-app-client .

FROM python:3.11-slim

# Release builds write the Git tag into the image so /api/version always reports
# the same version as the image tag. It is intentionally not a runtime ENV:
# Portainer may retain old container environment variables during a recreate.
ARG JAV_SEARCH_VERSION=1.4.7.10

# 设置工作目录
WORKDIR /app

# 安装依赖
COPY backend/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

# 复制后端代码
COPY backend/ /app/backend/
COPY --from=javdb-app-build /javdb-app-client /app/backend/javdb-app-client
COPY backend/javdb_native/LICENSE.sdk /usr/share/doc/jav-search/javdb-app-sdk.LICENSE

# 复制前端
COPY frontend/ /app/frontend/

# Keep the build version inside the image, without exposing it as a runtime
# environment variable that can be accidentally carried over between updates.
RUN printf '%s' "$JAV_SEARCH_VERSION" > /app/VERSION

# 配置目录（持久化挂载）
RUN mkdir -p /config

# 暴露端口（仅文档用途；host 网络模式下不生效，实际端口由 PORT 决定）
EXPOSE 8085

# 环境变量
ENV CONFIG_DIR=/config
ENV PORT=8085
ENV PYTHONUNBUFFERED=1
# 保证中文日志在任意宿主机环境下都能正常输出，不因编码报错中断流程
ENV PYTHONIOENCODING=utf-8
ENV LANG=C.UTF-8

# 以 backend 为工作目录启动。
# 用 shell 形式让 ${PORT} 生效：compose 里改 PORT 即可换监听端口
# （host 网络模式下多实例并存、避免端口冲突的关键）。
WORKDIR /app/backend
CMD ["sh", "-c", "exec python -m uvicorn main:app --host 0.0.0.0 --port ${PORT:-8085} --no-access-log"]
