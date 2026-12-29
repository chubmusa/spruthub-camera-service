#!/usr/bin/env bash
set -Eeuo pipefail

APP_DIR="/opt/camera-archive-web"
CONFIG_FILE="/opt/camera-service/config.json"
SERVICE_USER="camera-service"
UNIT_FILE="/etc/systemd/system/camera-archive-web.service"

if [[ "${EUID}" -ne 0 ]]; then
  echo "Запустите установщик: sudo bash install-archive-web.sh"
  exit 1
fi

if ! id "${SERVICE_USER}" >/dev/null 2>&1; then
  echo "Не найден системный пользователь ${SERVICE_USER}. Сначала должен быть установлен Camera Service."
  exit 1
fi
if [[ ! -r "${CONFIG_FILE}" ]]; then
  echo "Не удаётся прочитать ${CONFIG_FILE}. Существующий Camera Service не изменён."
  exit 1
fi
if [[ ! -f "camera_service/archive_web.py" || ! -f "camera_service/web/archive.html" ]]; then
  echo "Не найдены файлы веб-архива. Запустите скрипт из корня репозитория."
  exit 1
fi

python3 - <<'PY'
import json
from pathlib import Path
cfg = json.loads(Path("/opt/camera-service/config.json").read_text(encoding="utf-8"))
archive = Path(cfg["archive_dir"])
if not archive.is_dir():
    raise SystemExit("Каталог архива из config.json не существует.")
PY

install -d -o root -g "${SERVICE_USER}" -m 0750 "${APP_DIR}" "${APP_DIR}/web"
install -o root -g "${SERVICE_USER}" -m 0640 camera_service/archive_web.py "${APP_DIR}/archive_web.py"
install -o root -g "${SERVICE_USER}" -m 0640 camera_service/web/archive.html "${APP_DIR}/web/archive.html"
install -o root -g root -m 0644 systemd/camera-archive-web.service "${UNIT_FILE}"

systemctl daemon-reload
systemctl enable --now camera-archive-web.service
systemctl --no-pager --full status camera-archive-web.service

echo
echo "Архив доступен локально на http://127.0.0.1:8898/"
echo "Для просмотра с компьютера используйте SSH-туннель:"
echo "ssh -L 8898:127.0.0.1:8898 pi@IP_RASPBERRY"
