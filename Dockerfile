FROM tailscale/tailscale:stable AS tailscale

FROM python:3.14-slim
WORKDIR /app
# Only started when TAILSCALE=1, see entrypoint.sh
COPY --from=tailscale /usr/local/bin/tailscale /usr/local/bin/tailscaled /usr/local/bin/
COPY --chmod=755 entrypoint.sh .
COPY marcopolo.py .
COPY web web
CMD ["/app/entrypoint.sh"]
