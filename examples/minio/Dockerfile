FROM debian:bookworm-slim AS download
ARG TARGETARCH
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl && rm -rf /var/lib/apt/lists/*
# Match the fixture version across both CI architectures. The release assets
# and their published digests come from github.com/minio/minio/releases.
RUN set -eu; \
    release=RELEASE.2025-04-22T22-12-26Z; \
    case "${TARGETARCH}" in \
        amd64) hash=53e2a2cb16c5366ea6fbbc479c19ddb4c6a0948273e752f740fb1fbf27bb817c ;; \
        arm64) hash=6c2f3142c94240206123177f4ba1e360daa5d1e0a4962e90757ef4f92c3ab57c ;; \
        *) echo "Unsupported MinIO fixture architecture: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl --fail --silent --show-error --location --retry 3 --max-time 120 \
        "https://github.com/minio/minio/releases/download/${release}/minio.linux-${TARGETARCH}.${release}" -o /minio; \
    echo "${hash}  /minio" | sha256sum -c -; \
    chmod 755 /minio

FROM debian:bookworm-slim
COPY --from=download /minio /usr/local/bin/minio
ENTRYPOINT ["/usr/local/bin/minio"]
