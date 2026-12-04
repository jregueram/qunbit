#!/usr/bin/env bash
# Ejecutar en la VM Ubuntu ARM con sudo bash install.sh nombre.dominio correo.
set -euo pipefail

fail() { printf '%s\n' "$*" >&2; exit 1; }
[[ $EUID -eq 0 ]] || fail "Se requiere sudo para instalar los servicios."
[[ $# -ge 1 && $# -le 2 ]] || fail "Uso: sudo bash install.sh nombre.dominio [correo-del-propietario]"
site=$1
owner=${2:-}
dns_label='[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?'
[[ ${#site} -le 253 && $site =~ ^($dns_label\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?$ ]] || fail "Usa un nombre DNS público en minúsculas, sin ruta ni puerto."
[[ -z $owner || $owner =~ ^[^[:space:]@=]+@[^[:space:]@=]+\.[^[:space:]@=]+$ ]] || fail "Correo del propietario inválido."
[[ -s /etc/qunbit/accounts.env || -n $owner ]] || fail "En la primera instalación indica el correo del propietario para habilitar el alta privada."
[[ $(dpkg --print-architecture) == arm64 ]] || fail "La imagen prevista para OCI es Ubuntu ARM64."
source /etc/os-release
[[ $ID == ubuntu && $VERSION_ID == 24.04 ]] || fail "Se requiere Ubuntu 24.04."
cd "$(dirname "$(realpath "$0")")"
[[ -s Dockerfile && -s app/backend/server.py && -s requirements.lock ]] || fail "Extrae primero el paquete privado de servicio completo."
getent ahostsv4 "$site" >/dev/null || fail "El nombre aún no resuelve a IPv4. Configura su registro A con la IP de OCI."
if [[ -f /etc/caddy/Caddyfile ]] && ! head -n 1 /etc/caddy/Caddyfile | grep -Fxq '# Qunbit managed site'; then
    fail "Esta VM ya tiene configuración Caddy ajena. Integra el bloque del proxy en su configuración existente."
fi

stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
sed "s/QUNBIT_HOST/$site/" Caddyfile > "$stage/Caddyfile"
install -d -m 0755 /etc/caddy
# En la primera instalación apt puede poner en marcha su unidad inmediatamente.
if [[ ! -e /etc/caddy/Caddyfile ]]; then
    install -m 0644 "$stage/Caddyfile" /etc/caddy/Caddyfile
fi
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get -o Dpkg::Options::=--force-confold install -y --no-install-recommends docker.io docker-buildx caddy iptables curl ca-certificates
systemctl enable --now docker.service
caddy validate --config "$stage/Caddyfile" --adapter caddyfile

getent passwd qunbit >/dev/null || useradd --system --user-group --home-dir /var/lib/qunbit --no-create-home --shell /usr/sbin/nologin qunbit
run_uid=$(id -u qunbit)
run_gid=$(id -g qunbit)
install -d -m 0700 /etc/qunbit
install -d -m 0700 -o "$run_uid" -g "$run_gid" /var/lib/qunbit
if [[ ! -e /etc/qunbit/accounts.env ]]; then
    install -m 0600 /dev/null /etc/qunbit/accounts.env
    printf 'QUNBIT_OWNER_EMAIL=%s\n' "$owner" > /etc/qunbit/accounts.env
fi
chmod 0600 /etc/qunbit/accounts.env
printf 'QUNBIT_UID=%s\nQUNBIT_GID=%s\nQUNBIT_PUBLIC_ORIGIN=https://%s\n' "$run_uid" "$run_gid" "$site" > "$stage/runtime"

docker build --platform linux/arm64 --tag qunbit-paper:staging .
docker run --rm --network none --read-only --entrypoint python qunbit-paper:staging \
    -c 'from backend.server import runtime; from agents.evidence import archive, snapshot; from paper_trading.v2_engine import Engine; assert archive()["news"] and len(snapshot()) == 511'
if docker image inspect qunbit-paper:local >/dev/null 2>&1; then
    docker tag qunbit-paper:local qunbit-paper:previous
fi
docker tag qunbit-paper:staging qunbit-paper:local
install -m 0600 "$stage/runtime" /etc/qunbit/runtime
install -m 0644 qunbit.service qunbit-web-firewall.service /etc/systemd/system/
install -m 0644 "$stage/Caddyfile" /etc/caddy/Caddyfile
systemctl daemon-reload
systemctl enable qunbit.service qunbit-web-firewall.service caddy.service
systemctl restart qunbit.service
for (( attempt=0; attempt<60; attempt++ )); do
    if curl -fsS --max-time 1 -H "Host: $site" http://127.0.0.1:8765/api/config > "$stage/health" 2>/dev/null; then break; fi
    sleep 1
done
python3 - "$site" "$stage/health" <<'PY'
import json, sys
with open(sys.argv[2]) as stream:
    config = json.load(stream)
if config.get("mode") != "paper" or config.get("origin") != "https://" + sys.argv[1]:
    raise SystemExit("No se pudo verificar el backend. Revisa journalctl -u qunbit.")
PY
systemctl restart qunbit-web-firewall.service caddy.service
printf 'Backend paper verificado. Caddy solicita TLS para https://%s\n' "$site"
curl -fsS --retry 8 --retry-all-errors --retry-delay 3 --max-time 5 \
    --resolve "$site:443:127.0.0.1" "https://$site/api/config" || fail "TLS público pendiente. Revisa DNS y journalctl -u caddy."
printf '\n'
