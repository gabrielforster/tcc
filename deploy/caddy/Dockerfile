# caddy-l4 lets one :443 carry HTTPS and TURN/TLS, split by SNI, for networks that block UDP.
ARG CADDY_VERSION=2.11.9

FROM caddy:${CADDY_VERSION}-builder AS build
RUN xcaddy build --with github.com/mholt/caddy-l4@v0.1.2

FROM caddy:${CADDY_VERSION}-alpine
COPY --from=build /usr/bin/caddy /usr/bin/caddy

# Non-root (Trivy DS-0002). COPY drops the file capability, so set it again.
# UID 10002 matches the host directory deploy.sh creates for /data.
RUN apk add --no-cache libcap \
    && setcap cap_net_bind_service=+ep /usr/bin/caddy \
    && addgroup -S -g 10002 caddy \
    && adduser -S -D -H -u 10002 -G caddy caddy \
    && chown -R caddy:caddy /data /config
USER caddy
