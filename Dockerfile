# Pinned so an upstream tag change cannot alter an existing build.
ARG VAULTWARDEN_VERSION=1.37.5
ARG VAULTWARDEN_DIGEST=sha256:bbe684a02d6b0db54256ff88eac9754f4519284a7b26314afc241fd7d0918191
FROM vaultwarden/server:${VAULTWARDEN_VERSION}-alpine@${VAULTWARDEN_DIGEST}

ARG TARGETARCH
ARG SUPERCRONIC_VERSION=v0.2.52

ARG SUPERCRONIC_SHA256_amd64=e618162b8c48b42027460defcfebf68349011c99c65e263a9965623a035be48f
ARG SUPERCRONIC_SHA256_arm64=24b5a952bd025cb4d49f900b9c68e3d7c525e155296b08457cb9bc6514be2a1d

ENV HOME=/app \
    XDG_DATA_HOME=/data \
    TZ="Asia/Shanghai" \
    ROCKET_PORT=8081

# Vaultwarden resolves its bundled web-vault relative to this directory.
WORKDIR /

ARG CACHE_BUST=local
RUN set -eu; \
    echo "cache-bust=${CACHE_BUST}"; \
    date -u +%Y-%m-%dT%H:%M:%SZ; \
    case "$TARGETARCH" in \
        amd64) SUPERCRONIC_SHA256="$SUPERCRONIC_SHA256_amd64" ;; \
        arm64) SUPERCRONIC_SHA256="$SUPERCRONIC_SHA256_arm64" ;; \
        *) echo "Unsupported TARGETARCH: $TARGETARCH" >&2; exit 1 ;; \
    esac; \
    # The base is pinned, so installed packages need an explicit upgrade.
    apk --no-cache upgrade; \
    apk add --no-cache \
        bash \
        curl \
        su-exec \
        ca-certificates \
        tzdata \
        caddy \
        restic \
        tini \
        sqlite \
        msmtp \
        mailx; \
    addgroup -S vaultwarden; \
    adduser -S -G vaultwarden -h /app -s /bin/sh vaultwarden; \
    install -o vaultwarden -g vaultwarden -m 600 /dev/null /etc/msmtprc; \
    curl -fsSL --retry 3 --max-time 120 "https://github.com/aptible/supercronic/releases/download/${SUPERCRONIC_VERSION}/supercronic-linux-${TARGETARCH}" \
        -o /usr/local/bin/supercronic; \
    echo "${SUPERCRONIC_SHA256}  /usr/local/bin/supercronic" | sha256sum -c -; \
    chmod +x /usr/local/bin/supercronic; \
    ln -sf /usr/bin/msmtp /usr/bin/sendmail; \
    ln -sf /usr/bin/msmtp /usr/sbin/sendmail

COPY config/crontab \
    config/Caddyfile \
    config/cloudflare_ips.caddy \
    scripts/container/entrypoint.sh \
    scripts/container/services.sh \
    scripts/container/restic.sh \
    /
COPY scripts/container/entrypoint/ /entrypoint/
RUN chmod +x /entrypoint.sh /services.sh /restic.sh

ENTRYPOINT []
CMD ["/entrypoint.sh"]
