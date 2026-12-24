#!/bin/sh
# TAILSCALE=1: this container joins the tailnet on its own, without touching the host.
if [ "$TAILSCALE" = 1 ]; then
  mkdir -p /data/tailscale
  # Without tailscaled the app is cut off, so stop it too and let Docker restart the container.
  (tailscaled --statedir=/data/tailscale; kill $$) &
  # Retries until tailscaled is ready. Without a key, it prints a login link and waits.
  (until tailscale up --reset --accept-dns=false --netfilter-mode=off --hostname="marcopolo-$(uname -n)" \
    ${TS_AUTHKEY:+--auth-key="$TS_AUTHKEY"} $TS_EXTRA_ARGS; do sleep 3; done) &
fi
exec python -u /app/marcopolo.py /data
