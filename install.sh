#!/usr/bin/env bash
set -Eeuo pipefail

APP_DIR="/opt/camera-service"
DATA_DIR="/var/lib/camera-service"
SERVICE_USER="camera-service"
SERVICE_FILE="/etc/systemd/system/camera-service.service"
CONFIG_FILE="${APP_DIR}/config.json"

if [[ "${EUID}" -ne 0 ]]; then
  echo "Запустите установщик: sudo bash install.sh"
  exit 1
fi

if [[ ! -r /etc/os-release ]]; then
  echo "Не удалось определить ОС."
  exit 1
fi
. /etc/os-release
if [[ "${ID:-}" != "debian" && "${ID_LIKE:-}" != *debian* ]]; then
  echo "Поддерживаются Debian и Debian-производные системы (например, Raspberry Pi OS)."
  exit 1
fi

if [[ ! -f "camera_service/server.py" ]]; then
  echo "Не найден camera_service/server.py. Запустите установщик из корня репозитория."
  exit 1
fi

echo "== Sprut.hub Camera Service =="
echo "Будет установлен отдельный локальный сервис на 127.0.0.1:8899."
echo "Sprut.hub, Docker и другие службы изменяться не будут."
echo

apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y ffmpeg python3 curl

if ! id "${SERVICE_USER}" >/dev/null 2>&1; then
  useradd --system --user-group --home-dir "${DATA_DIR}" --no-create-home \
    --shell /usr/sbin/nologin "${SERVICE_USER}"
fi

install -d -o root -g "${SERVICE_USER}" -m 0750 "${APP_DIR}"
install -d -o "${SERVICE_USER}" -g "${SERVICE_USER}" -m 0750 \
  "${DATA_DIR}" "${DATA_DIR}/archive" "${DATA_DIR}/tmp"
install -o root -g "${SERVICE_USER}" -m 0640 \
  camera_service/server.py "${APP_DIR}/server.py"
install -d -o root -g "${SERVICE_USER}" -m 0750 "${APP_DIR}/web"
install -o root -g "${SERVICE_USER}" -m 0640 \
  camera_service/web/archive.html "${APP_DIR}/web/archive.html"

if [[ ! -f "${CONFIG_FILE}" ]]; then
  echo "Настройка камер. Укажите адреса RTSP-камер в локальной сети."
  read -r -p "IP-адрес камеры 1 [192.168.1.101]: " CAM1_HOST
  CAM1_HOST="${CAM1_HOST:-192.168.1.101}"
  read -r -p "IP-адрес камеры 2 [192.168.1.102]: " CAM2_HOST
  CAM2_HOST="${CAM2_HOST:-192.168.1.102}"
  read -r -p "Путь RTSP [ /channel=1_stream=0&onvif=0.sdp?real_stream ]: " CAM_PATH
  CAM_PATH="${CAM_PATH:-/channel=1_stream=0&onvif=0.sdp?real_stream}"
  read -r -p "Имя пользователя камер [camera_user]: " CAM_USER
  CAM_USER="${CAM_USER:-camera_user}"
  read -r -s -p "Пароль камер (ввод скрыт): " CAM_PASS
  echo
  if [[ -z "${CAM_PASS}" ]]; then
    echo "Пустой пароль не допускается. Установка остановлена."
    exit 1
  fi
  read -r -s -p "Токен Telegram-бота (ввод скрыт): " TG_TOKEN
  echo
  read -r -p "Telegram chat_id: " TG_CHAT_ID
  if [[ -z "${TG_TOKEN}" || -z "${TG_CHAT_ID}" ]]; then
    echo "Для асинхронной отправки видео нужны токен и chat_id. Установка остановлена."
    exit 1
  fi
  export CAM1_HOST CAM2_HOST CAM_PATH CAM_USER CAM_PASS TG_TOKEN TG_CHAT_ID

  python3 - <<'PY'
import json, os
from pathlib import Path
cfg = {
  "host": "127.0.0.1",
  "port": 8899,
  "archive_dir": "/var/lib/camera-service/archive",
  "temp_dir": "/var/lib/camera-service/tmp",
  "max_archive_mb": 10240,
  "photo_keep_days": 7,
  "video_keep_days": 5,
  "max_video_seconds": 60,
  "default_video_seconds": 15,
  "video_cooldown_seconds": 60,
  "request_timeout_seconds": 90,
  "telegram_timeout_seconds": 180,
  "telegram": {
    "enabled": True,
    "bot_token": os.environ["TG_TOKEN"],
    "chat_id": os.environ["TG_CHAT_ID"]
  },
  "cameras": {
    "1": {"name": "Camera 1", "host": os.environ["CAM1_HOST"],
          "path": os.environ["CAM_PATH"], "username": os.environ["CAM_USER"],
          "password": os.environ["CAM_PASS"]},
    "2": {"name": "Camera 2", "host": os.environ["CAM2_HOST"],
          "path": os.environ["CAM_PATH"], "username": os.environ["CAM_USER"],
          "password": os.environ["CAM_PASS"]}
  }
}
p = Path("/opt/camera-service/config.json")
p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY
  unset CAM_PASS TG_TOKEN
  chown root:"${SERVICE_USER}" "${CONFIG_FILE}"
  chmod 0640 "${CONFIG_FILE}"
else
  echo "Существующий config.json сохранён без изменений. Проверьте секцию telegram, если используете отправку видео."
fi

cat > "${SERVICE_FILE}" <<'UNIT'
[Unit]
Description=Sprut.hub Camera Service
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=camera-service
Group=camera-service
WorkingDirectory=/opt/camera-service
ExecStart=/usr/bin/python3 /opt/camera-service/server.py --config /opt/camera-service/config.json
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/camera-service
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
LockPersonality=true
MemoryDenyWriteExecute=true

[Install]
WantedBy=multi-user.target
UNIT

python3 -m py_compile "${APP_DIR}/server.py"
systemctl daemon-reload
systemctl enable --now camera-service.service

echo
echo "== Проверка =="
systemctl --no-pager --full status camera-service.service || true
if command -v curl >/dev/null 2>&1; then
  echo
  echo "API status:"
  curl --fail --silent --show-error http://127.0.0.1:8899/api/status || true
  echo
fi
echo
echo "Установка завершена."
echo "Конфигурация: ${CONFIG_FILE}"
echo "Архив: ${DATA_DIR}/archive"
echo "Логи: sudo journalctl -u camera-service -f"
echo "Sprut.hub и Docker-контейнеры не перезапускались."
