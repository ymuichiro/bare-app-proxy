# No secrets or cloud accounts are required by this build.
FROM node:22.16.0-bookworm-slim AS frontend
WORKDIR /source/examples/frontend
COPY examples/frontend/package.json examples/frontend/package-lock.json ./
RUN npm ci
COPY examples/frontend/ ./
COPY public/vendor/notelligent-ui/notelligent-ui.css /source/public/vendor/notelligent-ui/notelligent-ui.css
COPY vendor/notelligent-ui/notelligent-ui.mjs vendor/notelligent-ui/notelligent-ui.d.mts vendor/notelligent-ui/SHA256SUMS /source/vendor/notelligent-ui/
RUN npm test && npm run build

FROM rust:1.94.1-bookworm AS builder
RUN apt-get update && apt-get install -y --no-install-recommends cmake pkg-config libssl-dev clang && rm -rf /var/lib/apt/lists/*
WORKDIR /source
COPY Cargo.toml Cargo.lock rust-toolchain.toml ./
COPY .cargo/ .cargo/
COPY vendor/h2/ vendor/h2/
COPY vendor/openidconnect/ vendor/openidconnect/
COPY vendor/pingora-core/ vendor/pingora-core/
COPY vendor/pingora-proxy/ vendor/pingora-proxy/
COPY src/ src/
COPY public/index.html public/entry.css /source/public/
COPY public/vendor/notelligent-ui/notelligent-ui.css /source/public/vendor/notelligent-ui/notelligent-ui.css
COPY config/demo.azure.toml config/
# Keep test and compiler intermediates out of the builder layer. The registry
# remains available for the offline license inventory below.
RUN set -eu; \
    export CARGO_TARGET_DIR=/tmp/bap-cargo-target; \
    CARGO_PROFILE_TEST_DEBUG=0 CARGO_INCREMENTAL=0 cargo test --locked; \
    rm -rf "$CARGO_TARGET_DIR"; \
    cargo build --release --locked; \
    install -D "$CARGO_TARGET_DIR/release/bare-app-proxy" /source/target/release/bare-app-proxy; \
    rm -rf "$CARGO_TARGET_DIR"
RUN cargo metadata --locked --offline --format-version 1 \
    --filter-platform "$(rustc -vV | sed -n 's/^host: //p')" > /source/cargo-metadata.json

FROM --platform=$BUILDPLATFORM python:3.13-slim-bookworm AS rust-notices
COPY scripts/collect-rust-notices.py /collect-rust-notices.py
COPY scripts/rust-notices/ /license-overrides/
RUN --mount=from=builder,source=/source,target=/source \
    --mount=from=builder,source=/usr/local/cargo/registry/src,target=/usr/local/cargo/registry/src \
    python3 /collect-rust-notices.py /source/cargo-metadata.json /license-overrides /notices

FROM ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd AS runtime-base
# Include Ubuntu security updates for the packages inherited from the base image.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends ca-certificates libssl3t64 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --no-create-home --user-group bareapp
# Copy the prepared root filesystem so the unused base-image supervisor is absent from every shipped layer.
RUN rm -f /usr/bin/pebble

FROM scratch AS proxy
COPY --from=runtime-base / /
ENV PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
# Bound glibc arena growth for concurrent streaming in small containers.
ENV MALLOC_ARENA_MAX=2
WORKDIR /app
COPY --from=builder /source/target/release/bare-app-proxy /usr/local/bin/bare-app-proxy
COPY --from=builder /source/Cargo.lock /app/build/Cargo.lock
COPY LICENSE /app/build/licenses/bare-app-proxy.txt
COPY vendor/h2/LICENSE /app/build/licenses/h2.txt
COPY vendor/pingora-core/LICENSE /app/build/licenses/pingora-core.txt
COPY vendor/pingora-proxy/LICENSE /app/build/licenses/pingora-proxy.txt
COPY --from=rust-notices /notices/ /app/build/licenses/rust/
COPY vendor/notelligent-ui/README.md vendor/notelligent-ui/SHA256SUMS /app/build/licenses/notelligent-ui/
COPY public/index.html public/entry.css /app/public/
COPY public/vendor/notelligent-ui/notelligent-ui.css /app/public/vendor/notelligent-ui/notelligent-ui.css
USER 10001:10001
EXPOSE 8080 9443
STOPSIGNAL SIGTERM
ENTRYPOINT ["bare-app-proxy"]
CMD ["--config", "/app/config.toml"]

FROM proxy AS demo
USER root
RUN apt-get update && apt-get install -y --no-install-recommends curl && rm -rf /var/lib/apt/lists/*
COPY --from=frontend /source/examples/frontend/dist/ /app/public/
USER 10001:10001
