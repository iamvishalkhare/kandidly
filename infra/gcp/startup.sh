#!/usr/bin/env bash
# VM startup script (runs as root on every boot; idempotent). Turns a stock Ubuntu
# image into a Kandidly host. Installed by infra/gcp/setup.sh.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

if ! docker compose version >/dev/null 2>&1; then
  apt-get update
  apt-get install -y ca-certificates curl git cron
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  # shellcheck disable=SC1091
  . /etc/os-release
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $VERSION_CODENAME stable" \
    >/etc/apt/sources.list.d/docker.list
  apt-get update
  apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi

# Container logs would otherwise grow until the disk is full.
if [[ ! -f /etc/docker/daemon.json ]]; then
  echo '{"log-driver":"json-file","log-opts":{"max-size":"50m","max-file":"5"}}' >/etc/docker/daemon.json
  systemctl restart docker
fi

# Headroom for image builds, which run next to the live stack.
if [[ ! -f /swapfile ]]; then
  fallocate -l 4G /swapfile && chmod 600 /swapfile && mkswap /swapfile
  echo '/swapfile none swap sw 0 0' >>/etc/fstab
fi
swapon -a

[[ -d /opt/kandidly/.git ]] || git clone https://github.com/iamvishalkhare/kandidly.git /opt/kandidly

# Nightly logical backup, kept 14 days. The disk itself is snapshotted daily.
install -m 0700 -d /opt/kandidly-backups
cat >/etc/cron.d/kandidly-backup <<'CRON'
15 21 * * * root cd /opt/kandidly/infra && f=/opt/kandidly-backups/kandidly-$(date +\%F).dump && docker compose -f compose.prod.yml exec -T postgres sh -c 'pg_dump -Fc -U "$POSTGRES_USER" "$POSTGRES_DB"' > "$f.tmp" && mv "$f.tmp" "$f" && find /opt/kandidly-backups -name '*.dump' -mtime +14 -delete
CRON
touch /var/lib/kandidly-ready
