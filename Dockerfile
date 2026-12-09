# syntax=docker/dockerfile:1
# Mesh PTT radio gateway for RadioFoundry radios. The protocol core comes from johnmeissner/ptt-custom (the same
# code as the Windows app), pinned by MESH_REF.

FROM debian:trixie-slim AS meshcore
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
ARG MESH_REPO=https://github.com/johnmeissner/ptt-custom
ARG MESH_REF=main
RUN git clone --quiet "$MESH_REPO" /src && git -C /src checkout --quiet "$MESH_REF" \
    && git -C /src rev-parse HEAD > /src/desktop/mesh_ptt/mesh/SOURCE_COMMIT

FROM debian:trixie-slim
# iproute2 + udhcpc: the radio's USB network adapter; ppp: PPP on the radio's serial port;
# python3-serial: the debug link on the serial port (switching the radio to USB network mode)
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-pip python3-numpy python3-cryptography python3-serial \
        libopus0 iproute2 udhcpc ppp \
    && pip3 install --break-system-packages --no-cache-dir opuslib==3.0.1 \
    && apt-get purge -y python3-pip && apt-get autoremove -y && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /data
WORKDIR /app
COPY --from=meshcore /src/desktop/mesh_ptt/mesh /app/mesh
COPY gateway /app/gateway
COPY udhcpc.script /app/udhcpc.script
RUN chmod +x /app/udhcpc.script
ARG VERSION=dev
ENV GATEWAY_VERSION=$VERSION DATA_DIR=/data PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
LABEL org.opencontainers.image.source=https://github.com/johnmeissner/ptt-radio-gateway \
      org.opencontainers.image.description="Mesh PTT radio gateway (RadioFoundry radio <-> talkgroup)" \
      org.opencontainers.image.licenses=GPL-3.0-or-later
# Runs as root: it configures the radio's network link (NET_ADMIN) and runs pppd.
VOLUME /data
ENTRYPOINT ["python3", "-m", "gateway"]
