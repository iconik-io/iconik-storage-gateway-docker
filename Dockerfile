# syntax=docker/dockerfile:1
ARG UBUNTU_RELEASE=noble
FROM ubuntu:${UBUNTU_RELEASE}
ARG UBUNTU_RELEASE
LABEL org.opencontainers.image.authors="iconik Media AB <info@iconik.io>" \
      org.opencontainers.image.source="https://github.com/iconik-io/iconik-storage-gateway-docker"

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && \
    apt-get install -y ca-certificates wget locales \
        ffmpeg imagemagick poppler-utils ghostscript dcraw libimage-exiftool-perl \
        binutils librsvg2-bin python3 python3-venv && \
    rm -rf /var/lib/apt/lists/* && \
    localedef -i en_US -c -f UTF-8 -A /usr/share/locale/locale.alias en_US.UTF-8
ENV LANG=en_US.utf8

# The ISG package, from the iconik apt repository: REPO_BASE (the development builds are in
# https://packages.iconik.io/dev/deb/ubuntu), ISG_VERSION pins a version (e.g. 4.1.9-24noble).
# A .deb put into packages/ (a build that is not published yet) is installed instead, the latest
# one of the release and the architecture of the image.
ARG REPO_BASE=https://packages.iconik.io/deb/ubuntu
ARG ISG_VERSION=
RUN --mount=type=bind,source=packages,target=/tmp/packages \
    set -eu; \
    deb=$(ls /tmp/packages/iconik-storage-gateway_*"${UBUNTU_RELEASE}_$(dpkg --print-architecture)".deb \
        2>/dev/null | sort -V | tail -n 1); \
    if [ -n "$deb" ]; then \
        echo "Installing $deb"; \
        apt-get update; \
        apt-get install -y "$deb"; \
    else \
        install -d -m 0755 /etc/apt/keyrings; \
        wget -qO /etc/apt/keyrings/iconik.asc \
            "${REPO_BASE}/dists/${UBUNTU_RELEASE}/iconik_package_repos_pub.asc"; \
        echo "deb [signed-by=/etc/apt/keyrings/iconik.asc] ${REPO_BASE} ./${UBUNTU_RELEASE} main" \
            > /etc/apt/sources.list.d/iconik.list; \
        apt-get update; \
        apt-get install -y "iconik-storage-gateway${ISG_VERSION:+=${ISG_VERSION}}"; \
    fi; \
    rm -rf /var/lib/apt/lists/*

# The setup tool of the Local S3 test kit (local-s3-kit/), with the boto3 version of ISG, so its
# checks of the S3 server behave like the gateway
ARG BOTO3_VERSION=1.44.0
RUN python3 -m venv /opt/isg-kit/venv && \
    /opt/isg-kit/venv/bin/pip install --no-cache-dir "boto3==${BOTO3_VERSION}"
COPY --chmod=0755 isg_setup.py /usr/local/bin/isg-setup
COPY --chmod=0755 docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

VOLUME /var/iconik/iconik_storage_gateway/data
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["isg"]
