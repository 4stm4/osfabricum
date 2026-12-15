FROM python:3.13-slim AS runtime-base

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl gcc make bc flex bison \
    libssl-dev libelf-dev libncurses-dev \
    libc6-dev \
    xz-utils bzip2 kmod e2fsprogs \
    && rm -rf /var/lib/apt/lists/*

COPY vendor/ vendor/
RUN pip install --no-cache-dir vendor/*.whl

COPY . .
RUN pip install --no-cache-dir -e ".[dev,postgres]"

RUN mkdir -p /data /var/lib/osfabricum /etc/osfabricum && \
    printf '[database]\nurl = "sqlite+aiosqlite:////data/osfabricum.db"\n' \
    > /etc/osfabricum/osfabricum.toml

# Default: SQLite (overridden by OSFABRICUM_DB_URL in docker-compose)
ENV OSFABRICUM_DB_URL=sqlite+aiosqlite:////data/osfabricum.db
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --retries=5 --start-period=20s \
  CMD curl -fsS http://localhost:8000/readyz || exit 1

CMD ["bash", "/app/docker/start.sh"]

FROM runtime-base AS aosp-repack
RUN apt-get update && apt-get install -y --no-install-recommends \
    android-sdk-libsparse-utils erofs-utils fakeroot openssl unzip zip \
    aapt android-framework-res apksigner default-jdk-headless \
    && rm -rf /var/lib/apt/lists/*
RUN mkdir -p /opt/osfabricum/android \
    && curl -fsSL https://repo.maven.apache.org/maven2/com/google/android/android/4.1.1.4/android-4.1.1.4.jar \
        -o /opt/osfabricum/android/android.jar \
    && curl -fsSL https://storage.googleapis.com/r8-releases/raw/8.3.37/r8lib.jar \
        -o /opt/osfabricum/android/r8.jar \
    && printf '%s\n' \
        '84072541cbb711eff89f7277100ff854929a446dba7ceb1b195c340e0b4fd3cb  /opt/osfabricum/android/android.jar' \
        '59753e70a74f918389cc87f1b7d66b5c0862932559167425708ded159e3de439  /opt/osfabricum/android/r8.jar' \
        | sha256sum -c -
HEALTHCHECK NONE

FROM runtime-base AS runtime
