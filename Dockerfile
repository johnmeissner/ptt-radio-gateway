# syntax=docker/dockerfile:1
# Mesh PTT radio gateway. The protocol core comes from johnmeissner/ptt-custom (the same code as
# the Windows app), pinned by MESH_REF.

FROM debian:trixie-slim AS meshcore
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
ARG MESH_REPO=https://github.com/johnmeissner/ptt-custom
ARG MESH_REF=main
RUN git clone --quiet "$MESH_REPO" /src && git -C /src checkout --quiet "$MESH_REF" \
    && git -C /src rev-parse HEAD > /src/desktop/mesh_ptt/mesh/SOURCE_COMMIT

FROM debian:trixie-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-pip python3-numpy python3-cryptography python3-cffi \
        libopus0 libportaudio2 alsa-utils \
    && pip3 install --break-system-packages --no-cache-dir opuslib==3.0.1 sounddevice==0.5.1 \
    && apt-get purge -y python3-pip && apt-get autoremove -y && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 10001 --gid audio --home /data gateway \
    && mkdir -p /data && chown gateway:audio /data
WORKDIR /app
COPY --from=meshcore /src/desktop/mesh_ptt/mesh /app/mesh
COPY gateway /app/gateway
ARG VERSION=dev
ENV GATEWAY_VERSION=$VERSION DATA_DIR=/data PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
LABEL org.opencontainers.image.source=https://github.com/johnmeissner/ptt-radio-gateway \
      org.opencontainers.image.description="Mesh PTT radio gateway (radio <-> talkgroup)" \
      org.opencontainers.image.licenses=GPL-3.0-or-later
USER gateway
VOLUME /data
ENTRYPOINT ["python3", "-m", "gateway"]
