# syntax=docker/dockerfile:1
# 本地 AiDb + AiKv 联调构建 Dockerfile (对应上游 aikv/Dockerfile; 若上游更新基础镜像或入口需同步)
# 配合 build.sh 使用: 通过 --build-context aidb=<本地 aidb 路径> 注入本地源码 (仅拷贝 Cargo.toml 与 src/)

FROM rust:1.100-bookworm AS deps
WORKDIR /src
ENV CARGO_INCREMENTAL=0
COPY --from=aidb Cargo.toml /aidb/Cargo.toml
COPY --from=aidb src /aidb/src
COPY <<'EOF' .cargo/config.toml
[patch."https://github.com/wiqun/AiDb"]
aidb = { path = "/aidb" }
EOF
COPY Cargo.toml Cargo.lock ./
RUN mkdir src \
    && printf 'fn main() {}\n' > src/main.rs \
    && printf '\n' > src/lib.rs
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    --mount=type=cache,target=/usr/local/cargo/git \
    cargo build --release

FROM deps AS build
COPY build.rs ./
COPY src ./src
# 依赖层产物比源码新时, cargo 会把占位 crate 当成已完成. 先刷新 mtime 再编真实源码.
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    --mount=type=cache,target=/usr/local/cargo/git \
    touch build.rs && find src -type f -exec touch {} + \
    && cargo build --release

FROM debian:bookworm-slim AS runtime
ARG AIKV_GIT_SHA1=00000000
ARG AIDB_GIT_SHA1=00000000
LABEL org.wiqun.aikv.rev="${AIKV_GIT_SHA1}" org.wiqun.aidb.rev="${AIDB_GIT_SHA1}"
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin aikv \
    && mkdir -p /var/lib/aikv \
    && chown aikv:aikv /var/lib/aikv
COPY --from=build /src/target/release/aikv /usr/local/bin/aikv
COPY <<'EOF' /usr/local/bin/docker-entrypoint
#!/bin/sh
set -eu
if [ "$(id -u)" -eq 0 ]; then
    mkdir -p /var/lib/aikv
    aikv_uid="$(id -u aikv)"
    owner="$(stat -c %u /var/lib/aikv)"
    if [ "$owner" != "$aikv_uid" ]; then
        chown aikv:aikv /var/lib/aikv
    fi
    exec runuser -u aikv -- /usr/local/bin/aikv "$@"
fi
exec /usr/local/bin/aikv "$@"
EOF
RUN chmod 755 /usr/local/bin/docker-entrypoint /usr/local/bin/aikv
ENV _RJEM_MALLOC_CONF="thp:never,narenas:4,dirty_decay_ms:500,muzzy_decay_ms:0,background_thread:true"
EXPOSE 6379 16379
ENTRYPOINT ["/usr/local/bin/docker-entrypoint"]
HEALTHCHECK --interval=5s --timeout=3s --start-period=15s --retries=12 \
    CMD bash -c 'echo > /dev/tcp/127.0.0.1/6379'
