#!/usr/bin/env bash
# Pousse l'IP publique courante vers DuckDNS. Silencieux si non configuré.
set -euo pipefail

set -a
. /etc/aclib.env
set +a

if [ -z "${DUCKDNS_DOMAIN:-}" ] || [ -z "${DUCKDNS_TOKEN:-}" ]; then
  exit 0
fi

curl -fsS --max-time 10 \
  "https://www.duckdns.org/update?domains=${DUCKDNS_DOMAIN}&token=${DUCKDNS_TOKEN}&ip=" \
  >/dev/null
