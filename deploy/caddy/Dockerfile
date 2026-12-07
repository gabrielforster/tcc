ARG CADDY_VERSION=2.11.9

FROM caddy:${CADDY_VERSION}-alpine

# Non-root (Trivy DS-0002); the image's binary already carries cap_net_bind_service.
# UID 10002 matches the host directory deploy.sh creates for /data.
RUN addgroup -S -g 10002 caddy \
    && adduser -S -D -H -u 10002 -G caddy caddy \
    && chown -R caddy:caddy /data /config
USER caddy
