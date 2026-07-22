#!/usr/bin/env bash
set -Eeuo pipefail

if [[ ${EUID} -ne 0 ]]; then
  echo "Run with sudo: sudo bash deploy/install.sh"
  exit 1
fi

SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET_DIR="${MIDAS_DIR:-/opt/midas}"
APP_USER="${MIDAS_USER:-ubuntu}"

id "${APP_USER}" >/dev/null
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y python3-venv rsync xvfb

install -d -o "${APP_USER}" -g "${APP_USER}" "${TARGET_DIR}"
if [[ "${SOURCE_DIR}" != "${TARGET_DIR}" ]]; then
  rsync -a --delete \
    --exclude .git --exclude .env --exclude config/strategy.live.yaml \
    --exclude venv --exclude logs --exclude data \
    "${SOURCE_DIR}/" "${TARGET_DIR}/"
fi
install -d -o "${APP_USER}" -g "${APP_USER}" "${TARGET_DIR}/logs" "${TARGET_DIR}/data"

if [[ ! -f "${TARGET_DIR}/.env" ]]; then
  install -m 600 -o "${APP_USER}" -g "${APP_USER}" "${TARGET_DIR}/.env.example" "${TARGET_DIR}/.env"
  echo "Created ${TARGET_DIR}/.env. Fill its secrets, then run this installer again."
  exit 2
fi
chmod 600 "${TARGET_DIR}/.env"
chown "${APP_USER}:${APP_USER}" "${TARGET_DIR}/.env"

if [[ ! -x "${TARGET_DIR}/venv/bin/python" ]]; then
  sudo -u "${APP_USER}" python3 -m venv "${TARGET_DIR}/venv"
fi
sudo -u "${APP_USER}" "${TARGET_DIR}/venv/bin/python" -m pip install --upgrade pip
sudo -u "${APP_USER}" "${TARGET_DIR}/venv/bin/python" -m pip install -r "${TARGET_DIR}/requirements.txt"
sudo -u "${APP_USER}" env PYTHONPATH="${TARGET_DIR}" \
  "${TARGET_DIR}/venv/bin/python" -m unittest discover -s "${TARGET_DIR}/tests" -v

for unit in \
  midas.service \
  midas-healthcheck.service \
  midas-healthcheck.timer \
  midas-auto-sync.service \
  midas-auto-sync.timer; do
  install -m 644 "${TARGET_DIR}/deploy/${unit}" "/etc/systemd/system/${unit}"
done

install -m 644 "${TARGET_DIR}/deploy/midas.logrotate" /etc/logrotate.d/midas

if [[ -x /opt/ibc/gatewaystart_v2.sh ]]; then
  install -m 644 "${TARGET_DIR}/deploy/xvfb.service" /etc/systemd/system/xvfb.service
  install -m 644 "${TARGET_DIR}/deploy/ibgateway.service" /etc/systemd/system/ibgateway.service
  systemctl enable --now xvfb.service ibgateway.service
else
  echo "IB Gateway/IBC not found at /opt/ibc; install it before starting Midas."
fi

if [[ -f "/home/${APP_USER}/ibc/config.ini" ]]; then
  chmod 600 "/home/${APP_USER}/ibc/config.ini"
  chown "${APP_USER}:${APP_USER}" "/home/${APP_USER}/ibc/config.ini"
fi

systemctl daemon-reload
systemctl enable --now midas.service midas-healthcheck.timer midas-auto-sync.timer
systemctl restart midas.service
echo "Midas installed. Check: systemctl status midas ibgateway midas-healthcheck.timer midas-auto-sync.timer"
