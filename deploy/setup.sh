#!/usr/bin/env bash
# ACLib — provision Ubuntu (Oracle Cloud Always Free) + Caddy + DuckDNS
# usage: sudo bash deploy/setup.sh <sous-domaine-duckdns>
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "root requis : sudo bash deploy/setup.sh <sous-domaine-duckdns>" >&2
  exit 1
fi

SUB="${1:-}"
if [ -z "$SUB" ]; then
  echo "usage: sudo bash deploy/setup.sh <sous-domaine-duckdns>" >&2
  exit 1
fi
DOMAIN="${SUB}.duckdns.org"
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y python3 curl gnupg rsync ca-certificates ufw

# dépôt officiel Caddy (TLS auto, SSE-friendly)
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
  | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
  > /etc/apt/sources.list.d/caddy-stable.list
apt-get update
apt-get install -y caddy

# utilisateur système + dossiers
id -u aclib >/dev/null 2>&1 || useradd --system --home /opt/aclib --shell /usr/sbin/nologin aclib
install -d -o aclib -g aclib /opt/aclib /var/lib/aclib

# copie du projet (le python embarqué Windows et la db locale restent dehors)
rsync -a --delete \
  --exclude '.git' --exclude '__pycache__' --exclude 'python' \
  --exclude 'data' --exclude 'probe_*.py' --exclude '*.ico' \
  --exclude 'run.bat' --exclude 'deals.db*' \
  "$SRC"/ /opt/aclib/
chown -R aclib:aclib /opt/aclib

# fichier d'environnement + mot de passe généré à la première installation
if [ ! -f /etc/aclib.env ]; then
  PASS="$(head -c 18 /dev/urandom | base64 | tr -d '=+/' | cut -c1-20)"
  install -m 0640 -g aclib "$SRC/deploy/aclib.env.example" /etc/aclib.env
  sed -i "s|^ACLIB_PASS=.*|ACLIB_PASS=${PASS}|" /etc/aclib.env
  echo "login généré -> killywilly / ${PASS}"
fi

install -m 0644 "$SRC/deploy/aclib.service" /etc/systemd/system/aclib.service
sed "s/__DOMAIN__/${DOMAIN}/" "$SRC/deploy/Caddyfile" > /etc/caddy/Caddyfile
install -m 0755 "$SRC/deploy/duckdns.sh" /usr/local/bin/aclib-duckdns
cat >/etc/cron.d/aclib-duckdns <<'CRON'
*/5 * * * * root /usr/local/bin/aclib-duckdns >/dev/null 2>&1
CRON

# pare-feu (OpenSSH d'abord, sinon lockout)
ufw allow OpenSSH
ufw allow 80/tcp
ufw allow 443/tcp
ufw --force enable

systemctl daemon-reload
systemctl enable --now aclib
systemctl enable --now caddy
systemctl reload caddy || systemctl restart caddy

USER_LOGIN="$(grep '^ACLIB_USER=' /etc/aclib.env | cut -d= -f2)"
echo
echo "ACLib -> https://${DOMAIN}"
echo "login  -> ${USER_LOGIN} (mot de passe dans /etc/aclib.env)"
echo "Oracle -> ouvre ingress 80/443 dans la security list du VCN, sinon rien ne passe."
echo "DuckDNS -> renseigne DUCKDNS_DOMAIN=${SUB} et DUCKDNS_TOKEN=<token> dans /etc/aclib.env"
