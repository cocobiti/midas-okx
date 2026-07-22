#!/usr/bin/env bash
set -Eeuo pipefail

if [[ ${EUID} -ne 0 ]]; then
  echo "Run with sudo: sudo bash deploy/install_okx.sh"
  exit 1
fi

SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET_DIR="${MIDAS_OKX_DIR:-/opt/midas-okx}"
APP_USER="${MIDAS_OKX_USER:-ubuntu}"

id "${APP_USER}" >/dev/null
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y python3-venv rsync

install -d -o "${APP_USER}" -g "${APP_USER}" "${TARGET_DIR}"
if [[ "${SOURCE_DIR}" != "${TARGET_DIR}" ]]; then
  rsync -a --delete \
    --exclude .git --exclude .env --exclude .venv --exclude venv \
    --exclude logs --exclude data \
    "${SOURCE_DIR}/" "${TARGET_DIR}/"
fi
install -d -o "${APP_USER}" -g "${APP_USER}" "${TARGET_DIR}/logs" "${TARGET_DIR}/data"

if [[ ! -f "${TARGET_DIR}/.env" ]]; then
  install -m 600 -o "${APP_USER}" -g "${APP_USER}" "${TARGET_DIR}/.env.example" "${TARGET_DIR}/.env"
  echo "Created ${TARGET_DIR}/.env. Fill demo credentials, then rerun this installer."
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
  midas-okx.service \
  midas-okx-healthcheck.service \
  midas-okx-healthcheck.timer \
  midas-okx-auto-sync.service \
  midas-okx-auto-sync.timer; do
  install -m 644 "${TARGET_DIR}/deploy/${unit}" "/etc/systemd/system/${unit}"
done
install -m 644 "${TARGET_DIR}/deploy/midas.logrotate" "/etc/logrotate.d/midas-okx"

systemctl daemon-reload
systemctl enable --now midas-okx.service midas-okx-healthcheck.timer midas-okx-auto-sync.timer
systemctl restart midas-okx.service
echo "Midas OKX installed. Check: systemctl status midas-okx midas-okx-healthcheck.timer"
