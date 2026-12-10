FROM ubuntu:24.04 AS builder

ARG ROCKSDB_VERSION=v11.14.0

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    cmake \
    g++ \
    git \
    libgflags-dev \
    liblz4-dev \
    libsnappy-dev \
    libzstd-dev \
    make \
    zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src
RUN git clone --depth 1 --branch "${ROCKSDB_VERSION}" https://github.com/meta/rocksdb.git

WORKDIR /src/rocksdb/build
RUN cmake .. \
    -DCMAKE_BUILD_TYPE=Release \
    -DWITH_GFLAGS=ON \
    -DWITH_LZ4=ON \
    -DWITH_SNAPPY=ON \
    -DWITH_ZSTD=ON \
    -DWITH_ZLIB=ON \
    -DWITH_TESTS=OFF \
    -DWITH_TOOLS=ON \
    -DROCKSDB_BUILD_SHARED=OFF \
    -DPORTABLE=1 \
    && cmake --build . --target db_bench -j"$(nproc)"

FROM ubuntu:24.04
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgflags2.2 \
    liblz4-1 \
    libsnappy1v5 \
    libzstd1 \
    zlib1g \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /src/rocksdb/build/db_bench /usr/local/bin/db_bench
ENTRYPOINT ["/usr/local/bin/db_bench"]
