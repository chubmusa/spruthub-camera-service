# Sprut.hub Camera Service

Локальный сервис для Raspberry Pi / Debian, который получает фото и видео с RTSP IP-камер и связывает их с глобальным сценарием Sprut.hub и Telegram Bot API.

## Возможности

- Получение JPEG-снимка с камеры через FFmpeg.
- Запись MP4 без перекодирования видео (`-c:v copy`), без звука.
- Отправка текста и фото напрямую из глобального сценария Sprut.hub.
- Асинхронная отправка видео: Sprut.hub ставит задачу через `POST /api/telegram/video`, а Camera Service записывает ролик и отправляет его ботом в Telegram.
- Проверка статуса фоновой задачи через `GET /api/tasks/{task_id}`.
- Локальное хранение архива с очисткой по сроку и лимиту размера.
- Отдельный системный пользователь без root-доступа.
- HTTP доступен только на `127.0.0.1:8899`; запросы не с loopback отклоняются.
- Не требует Docker, Node-RED или WirenBoard.

## Совместимость

Целевая среда — Debian 12 / Raspberry Pi OS Bookworm, ARM64 (в том числе Raspberry Pi 4). Нужны `python3`, `ffmpeg` и доступ к RTSP-камерам и `api.telegram.org`.

> **Важно:** этот репозиторий содержит чистый установочный комплект. Перед заменой уже работающего экземпляра сделайте резервную копию `/opt/camera-service` и сравните конфигурацию. Установщик сохраняет существующий `config.json`, но устанавливает файл серверной программы из репозитория.

## Состав проекта

```text
.
├── camera_service/
│   └── server.py              # HTTP API и фоновые задачи отправки видео
├── config.example.json        # пример конфигурации без секретов
├── install.sh                 # установка и создание systemd-службы
├── spruthub_global.js         # глобальный сценарий Sprut.hub
├── SECURITY.md                # правила безопасной настройки
└── README.md
```

## Установка на Raspberry Pi

Скачайте репозиторий или распакуйте архив на Raspberry Pi, затем из корня проекта выполните:

```bash
chmod +x install.sh
sudo ./install.sh
```

Установщик:

1. Проверяет, что ОС — Debian или Debian-производная.
2. Устанавливает `ffmpeg`, `python3` и `curl`.
3. Создаёт системного пользователя `camera-service`.
4. Устанавливает сервер в `/opt/camera-service`.
5. Если конфигурация ещё не существует, спрашивает IP-адреса камер, RTSP path, логин и пароль камер, токен Telegram-бота и `chat_id`.
6. Выдаёт конфигурации права `root:camera-service` и `0640`.
7. Создаёт и запускает `camera-service.service`.

Существующий `config.json` сохраняется без перезаписи. При обновлении кода вручную замените `/opt/camera-service/server.py`, проверьте синтаксис и перезапустите только Camera Service:

```bash
sudo python3 -m py_compile /opt/camera-service/server.py
sudo systemctl restart camera-service
```

### Конфигурация

Файл `/opt/camera-service/config.json` содержит:

- `host`, `port` — адрес и порт локального API. `host` должен оставаться `127.0.0.1`.
- `cameras` — имена, IP-адреса, RTSP path, логины и пароли камер.
- `telegram.enabled`, `telegram.bot_token`, `telegram.chat_id` — отправка видео самим Camera Service.
- `max_archive_mb` — лимит архива (10240 = 10 ГБ).
- `photo_keep_days`, `video_keep_days` — сроки хранения фото и видео.
- `max_video_seconds`, `default_video_seconds`, `video_cooldown_seconds` — ограничения видео.
- `onvif_video` — независимый источник событий движения для запуска фоновой видеозадачи Camera Service.

### ONVIF motion → Telegram video

ONVIF-видеотриггер работает независимо от Sprut.hub и распознавания лиц. При переходе события `RuleEngine/CellMotionDetector/Motion` в `IsMotion=true` сервис ставит обычную фоновую задачу `start_video_task()`. Запись выполняется существующим FFmpeg pipeline, а отправка — существующим Telegram Bot API методом Camera Service.

Пример отдельного блока конфигурации:

```json
"onvif_video": {
  "enabled": true,
  "cameras": ["2"],
  "port": 8899,
  "realm": "XMSoft",
  "event_path": "/onvif/event_service",
  "duration_seconds": 10,
  "cooldown_seconds": 300,
  "caption": "",
  "pull_timeout_seconds": 10,
  "message_limit": 10,
  "subscription_refresh_seconds": 140,
  "request_timeout_seconds": 15
}
```

- По умолчанию функция выключена (`enabled: false`); включайте её только для камер с проверенным ONVIF Events PullPoint.
- `cameras` — список ID камер из `cameras`; для ONVIF нужны RTSP и ONVIF учётные данные в конфигурации камеры.
- `duration_seconds` — длительность ролика, по умолчанию 10 секунд.
- `cooldown_seconds` — отдельный антидребезг ONVIF-триггера, по умолчанию 300 секунд.
- `port`, `realm`, `event_path` — параметры ONVIF устройства. Для ряда камер XMSoft используется realm `XMSoft`.
- Для ONVIF используется отдельный `cooldown_seconds`; при этом общий `video_cooldown_seconds` не применяется к ONVIF-задачам. Блокировка активной видеозадачи продолжает предотвращать параллельную запись на одной камере.
- ONVIF-триггер не вызывает распознавание лиц и не меняет сценарии Sprut.hub для других камер.

Не публикуйте `config.json`. Файл содержит пароли камер и токен Telegram-бота.

## Настройка глобального сценария Sprut.hub

1. Откройте редактор глобальных сценариев Sprut.hub.
2. Создайте отдельный сценарий, например `Camera Telegram`.
3. Скопируйте содержимое `spruthub_global.js`.
4. В начале файла замените `PASTE_TELEGRAM_BOT_TOKEN_HERE` и `PASTE_TELEGRAM_CHAT_ID_HERE` на свои значения. Используйте тот же токен и `chat_id`, которые указаны в `config.json` Camera Service.
5. Проверьте `cameraService`. При установке на том же Raspberry Pi оставьте `http://127.0.0.1:8899`.
6. Сохраните сценарий и нажмите «Выполнить» (Play), чтобы функции появились в памяти Sprut.hub.

Не помещайте заполненный `spruthub_global.js` в публичный Git-репозиторий. Публикуйте только шаблон с placeholders.

## Использование из других сценариев

### Совместимость с уже созданными сценариями

В ранее настроенных глобальных сценариях Sprut.hub функции могли быть объявлены с позиционными параметрами. Для такой версии используйте именно эти вызовы (ID камеры — число, не строка):

Фото:

```javascript
global.sendCameraPhotoToTelegram(
    1,
    "📸 Входная дверь"
);
```

Видео (пример — 15 секунд):

```javascript
global.sendCameraVideoToTelegram(
    2,
    15,
    "🎥 Камера во дворе"
);
```

В таком варианте дополнительные настройки вроде `notify` и `cooldown` могут быть недоступны: их поведение задаётся внутри установленной глобальной функции.

### API актуального файла spruthub_global.js

Последняя версия файла в этом репозитории поддерживает оба формата — позиционный и объектный.

Позиционный формат (совместим с прежними сценариями):

```javascript
global.sendCameraPhotoToTelegram(1, "📸 Входная дверь");
global.sendCameraVideoToTelegram(1, 15, "🎥 Входная дверь");
```

Объектный формат (поддерживает дополнительные параметры):

```javascript
global.sendCameraPhotoToTelegram({
    camera_id: "1",
    caption: "📸 Входная дверь",
    notify: true
});

global.sendCameraVideoToTelegram({
    camera_id: "2",
    duration: 15,
    caption: "🎥 Камера во дворе",
    cooldown: 15
});
```

Текст:

```javascript
global.cameraTelegramText("Движение у входной двери", { notify: true });
```

После замены глобального сценария его нужно сохранить и нажать «Выполнить» (Play), чтобы обновлённые функции загрузились в память Sprut.hub.

Параметры:

- `camera_id` — ID камеры из `config.json` (`1`, `2` и т. д.).
- `duration` — длительность видео от 3 до 60 секунд.
- `caption` — подпись Telegram; поддерживается HTML-разметка.
- `notify` — включить/отключить уведомление для текста и фото.
- `cooldown` — локальный антидребезг в глобальном сценарии; дополнительно действует серверный интервал `video_cooldown_seconds`.

Для асинхронной отправки видео `chat_id` задаётся в конфигурации Camera Service. Для отправки в несколько разных чатов можно адаптировать backend или создать отдельные экземпляры сервиса с отдельными конфигурациями.

## Тестирование

Проверить службу и API:

```bash
systemctl is-active camera-service
curl -sS http://127.0.0.1:8899/api/status | python3 -m json.tool
curl -sS http://127.0.0.1:8899/api/cameras | python3 -m json.tool
```

Получить фото в файл:

```bash
curl -f http://127.0.0.1:8899/api/camera/1/photo -o /tmp/camera1.jpg
file /tmp/camera1.jpg
```

Поставить видео в очередь напрямую через API:

```bash
curl -sS -X POST http://127.0.0.1:8899/api/telegram/video \
  -H 'Content-Type: application/json' \
  -d '{"camera_id":"1","duration":10,"caption":"Тестовое видео"}'
```

Ответ `202 Accepted` означает, что задача принята в очередь, а не что ролик уже доставлен. В ответе будет `task.task_id`. Проверить статус:

```bash
curl -sS http://127.0.0.1:8899/api/tasks/TASK_ID | python3 -m json.tool
```

Статусы задачи: `queued`, `generating`, `uploading`, `completed`, `failed`. Данные задач хранятся в памяти и очищаются при перезапуске процесса. Временные отметки `created_at` и `updated_at` возвращаются в ISO 8601 с локальным часовым поясом.

В редакторе глобального сценария можно выполнить по отдельности:

```javascript
global.cameraTelegramTest();
global.cameraTelegramPhotoTest(1);
global.cameraTelegramVideoTest(1);
```

## API

| Метод | URL | Назначение |
|---|---|---|
| `GET` | `/api/status` | Состояние сервиса, камер и архива |
| `GET` | `/api/cameras` | Список камер |
| `GET` | `/api/camera/{id}/photo` | Получить JPEG |
| `GET` | `/api/camera/{id}/video?duration=15` | Получить MP4 напрямую (синхронный endpoint для локальных тестов) |
| `POST` | `/api/telegram/video` | Поставить видео в асинхронную задачу отправки Telegram |
| `GET` | `/api/tasks/{task_id}` | Получить состояние задачи |

## Журналы и управление

```bash
sudo systemctl status camera-service --no-pager
sudo journalctl -u camera-service -n 100 --no-pager
sudo journalctl -u camera-service -f
sudo systemctl restart camera-service
sudo systemctl stop camera-service
sudo systemctl start camera-service
```

Команды управляют только Camera Service. Сценарии Sprut.hub, Docker и другие службы не перезапускаются.

## Безопасность

- API привязан к `127.0.0.1`, а не ко всему LAN.
- Все HTTP-запросы проверяются на loopback-источник.
- Сервис работает от `camera-service`, не от root.
- Конфигурация доступна root и группе сервиса (`0640`).
- Не журналируются RTSP URL и Telegram URL с токеном.
- Не коммитьте `config.json`, заполненный глобальный сценарий, RTSP URL с учётными данными, экспорт Sprut.hub с настоящим токеном или логи, где могли остаться секреты.
- Если токен попал в публичный репозиторий, отзовите его через BotFather и выпустите новый.

## Удаление

Остановить и отключить службу:

```bash
sudo systemctl disable --now camera-service.service
sudo rm -f /etc/systemd/system/camera-service.service
sudo systemctl daemon-reload
```

После проверки можно вручную удалить `/opt/camera-service` и `/var/lib/camera-service`. Удаление данных не включено в установщик.
