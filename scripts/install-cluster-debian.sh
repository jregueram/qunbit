#!/bin/bash
set -euo pipefail
if [ "$(id -u)" -eq 0 ]; then
  echo "Ejecuta como tu usuario de GNOME, sin sudo delante del instalador."
  exit 1
fi
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP="$HOME/.local/share/qunbit-compute"
UNIT="$HOME/.config/systemd/user"
mkdir -p "$APP" "$UNIT" "$HOME/.local/share/applications"
sudo apt-get update
sudo apt-get install -y python3 python3-psutil python3-tk ca-certificates
install -m 644 "$HERE/risk_kernel.py" "$HERE/quant_kernel.py" "$APP/"
install -m 644 "$HERE/cluster_node.py" "$APP/cluster_node.py"
install -m 644 "$HERE/cluster_status.py" "$APP/cluster_status.py"
cat > "$UNIT/qunbit-compute.service" <<'EOF'
[Unit]
Description=Qunbit Compute - nodo auxiliar
After=network-online.target
[Service]
Type=simple
ExecStart=/usr/bin/python3 %h/.local/share/qunbit-compute/cluster_node.py run
Restart=on-failure
RestartSec=15s
NoNewPrivileges=true
PrivateTmp=true
UMask=0077
MemoryHigh=80%
MemoryMax=87%
CPUWeight=80
[Install]
WantedBy=default.target
EOF
cat > "$HOME/.local/share/applications/qunbit-compute.desktop" <<EOF
[Desktop Entry]
Name=Qunbit Compute
Comment=Estado del nodo de calculo
Exec=/usr/bin/python3 "$APP/cluster_status.py"
Icon=utilities-system-monitor
Type=Application
Terminal=false
Categories=System;Monitor;
EOF
if [ ! -f "$HOME/.config/qunbit-compute/node.json" ]; then
  echo "Abre el centro de control de Qunbit en el ZBook y genera un codigo en perfil Dedicado."
  read -r -p "Origen HTTPS privado de Qunbit (sin ruta): " ORIGIN
  read -r -p "Nombre del nodo [EliteBook]: " NAME
  /usr/bin/python3 "$APP/cluster_node.py" pair "$ORIGIN" --name "${NAME:-EliteBook}"
fi
sudo loginctl enable-linger "$(id -un)"
systemctl --user daemon-reload
systemctl --user enable --now qunbit-compute.service
echo "Nodo instalado. Abre Qunbit Compute desde Actividades o ejecuta:"
echo "systemctl --user status qunbit-compute.service"
