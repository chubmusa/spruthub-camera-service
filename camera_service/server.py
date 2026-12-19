#!/usr/bin/env python3
"""Local RTSP camera API and asynchronous Telegram video sender for Sprut.hub."""

import argparse
import json
import logging
import re
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlparse
from urllib.request import Request, urlopen

LOG = logging.getLogger("camera-service")
SAFE_ID = re.compile(r"^[A-Za-z0-9_-]+$")
TASK_ID = re.compile(r"^[a-f0-9]{12}$")
MAX_REQUEST_BYTES = 64 * 1024


def load_config(path):
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    for key in ("host", "port", "archive_dir", "temp_dir", "cameras"):
        if key not in cfg:
            raise ValueError(f"В конфигурации отсутствует {key}")
    if cfg["host"] != "127.0.0.1":
        raise ValueError("По соображениям безопасности host должен быть 127.0.0.1")
    if not isinstance(cfg["cameras"], dict) or not cfg["cameras"]:
        raise ValueError("В конфигурации нет камер")
    for camera_id, cam in cfg["cameras"].items():
        if not SAFE_ID.fullmatch(str(camera_id)):
            raise ValueError("ID камеры может содержать только буквы, цифры, _ и -")
        for key in ("host", "path", "username", "password"):
            if key not in cam:
                raise ValueError(f"Для камеры {camera_id} отсутствует {key}")
    return cfg


class CameraApp:
    def __init__(self, cfg):
        self.cfg = cfg
        self.archive = Path(cfg["archive_dir"])
        self.tmp = Path(cfg["temp_dir"])
        self.archive.mkdir(parents=True, exist_ok=True)
        self.tmp.mkdir(parents=True, exist_ok=True)
        self.locks = {str(k): threading.Lock() for k in cfg["cameras"]}
        self.last_video = {}
        self.cooldown_lock = threading.Lock()
        self.tasks = {}
        self.tasks_lock = threading.Lock()
        self.active_video_tasks = set()

    def camera(self, camera_id):
        camera_id = str(camera_id)
        if not SAFE_ID.fullmatch(camera_id) or camera_id not in self.cfg["cameras"]:
            raise ValueError("Неизвестная камера. Допустимые ID: " + ", ".join(self.cfg["cameras"]))
        return camera_id, self.cfg["cameras"][camera_id]

    def rtsp_url(self, cam):
        user = quote(str(cam["username"]), safe="")
        password = quote(str(cam["password"]), safe="")
        path = str(cam["path"])
        if not path.startswith("/"):
            path = "/" + path
        return f"rtsp://{user}:{password}@{cam['host']}{path}"

    def filename(self, cam, camera_id, suffix):
        stamp = datetime.now().astimezone().strftime("%Y-%m-%d_%H-%M-%S")
        safe_name = re.sub(r"[^A-Za-z0-9_-]", "_", str(cam.get("name", "camera")))
        return self.archive / f"{safe_name}_{camera_id}_{stamp}_{int(time.time() * 1000)}.{suffix}"

    def run_ffmpeg(self, camera_id, cam, output, mode, duration=0):
        url = self.rtsp_url(cam)
        common = [
            "/usr/bin/ffmpeg", "-hide_banner", "-loglevel", "error",
            "-rtsp_transport", "tcp", "-i", url
        ]
        if mode == "photo":
            args = common + ["-an", "-frames:v", "1", "-q:v", "2", "-y", str(output)]
            timeout = int(self.cfg.get("request_timeout_seconds", 90))
        else:
            args = common + [
                "-t", str(duration), "-map", "0:v:0", "-an",
                "-c:v", "copy", "-movflags", "+faststart", "-y", str(output)
            ]
            timeout = duration + 35
        # Не журналируем команду и RTSP URL: в нём находятся учётные данные камеры.
        try:
            result = subprocess.run(
                args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                text=True, timeout=timeout, check=False
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError("Истекло время ожидания ответа камеры")
        if result.returncode != 0 or not output.is_file() or output.stat().st_size == 0:
            output.unlink(missing_ok=True)
            LOG.warning("FFmpeg failed for camera %s (exit %s)", camera_id, result.returncode)
            raise RuntimeError("Не удалось получить медиаданные с камеры")
        return output

    def cleanup(self):
        now = time.time()
        photo_days = int(self.cfg.get("photo_keep_days", 7))
        video_days = int(self.cfg.get("video_keep_days", 5))
        for path in self.archive.iterdir():
            if not path.is_file():
                continue
            age_days = (now - path.stat().st_mtime) / 86400
            keep_days = video_days if path.suffix.lower() == ".mp4" else photo_days
            if age_days > keep_days:
                path.unlink(missing_ok=True)

        limit = int(self.cfg.get("max_archive_mb", 10240)) * 1024 * 1024
        files = [p for p in self.archive.iterdir() if p.is_file()]
        total = sum(p.stat().st_size for p in files)
        if total > limit:
            for path in sorted(files, key=lambda p: p.stat().st_mtime):
                if total <= limit:
                    break
                size = path.stat().st_size
                path.unlink(missing_ok=True)
                total -= size

    def create_media(self, camera_id, kind, duration=0):
        camera_id, cam = self.camera(camera_id)
        lock = self.locks[camera_id]
        if not lock.acquire(blocking=False):
            raise RuntimeError("Для этой камеры уже выполняется запрос")
        try:
            if kind == "video":
                cooldown = int(self.cfg.get("video_cooldown_seconds", 60))
                now = time.time()
                with self.cooldown_lock:
                    last = self.last_video.get(camera_id, 0)
                    if cooldown > 0 and now - last < cooldown:
                        wait = max(1, int(cooldown - (now - last)))
                        raise RuntimeError(f"Антидребезг: повторите запрос через {wait} сек.")
                    self.last_video[camera_id] = now
            suffix = "jpg" if kind == "photo" else "mp4"
            output = self.filename(cam, camera_id, suffix)
            self.run_ffmpeg(camera_id, cam, output, kind, duration)
            self.cleanup()
            return output
        finally:
            lock.release()

    def telegram_config(self):
        cfg = self.cfg.get("telegram", {})
        if not cfg.get("enabled") or not cfg.get("bot_token") or not cfg.get("chat_id"):
            raise RuntimeError("Telegram не настроен: проверьте секцию telegram в config.json")
        return cfg

    def send_telegram_video(self, media_path, caption):
        telegram = self.telegram_config()
        boundary = "----CameraService" + uuid.uuid4().hex
        fields = {
            "chat_id": str(telegram["chat_id"]),
            "caption": str(caption or ""),
            "parse_mode": "HTML",
        }
        chunks = []
        for name, value in fields.items():
            chunks.extend([
                f"--{boundary}\r\n".encode("ascii"),
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("ascii"),
                str(value).encode("utf-8"),
                b"\r\n",
            ])
        filename = media_path.name.replace('"', "_").replace("\\", "_")
        chunks.extend([
            f"--{boundary}\r\n".encode("ascii"),
            f'Content-Disposition: form-data; name="video"; filename="{filename}"\r\n'.encode("utf-8"),
            b"Content-Type: video/mp4\r\n\r\n",
        ])
        with media_path.open("rb") as media_file:
            chunks.append(media_file.read())
        chunks.append(f"\r\n--{boundary}--\r\n".encode("ascii"))
        body = b"".join(chunks)
        url = "https://api.telegram.org/bot" + str(telegram["bot_token"]) + "/sendVideo"
        request = Request(
            url, data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=int(self.cfg.get("telegram_timeout_seconds", 180))) as response:
                result = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            # Не выводим URL исключения: он содержит токен бота.
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            LOG.warning("Telegram API returned HTTP %s", exc.code)
            raise RuntimeError(f"Telegram API отклонил видео (HTTP {exc.code}): {detail}")
        except URLError as exc:
            LOG.warning("Telegram API connection failed: %s", type(exc.reason).__name__)
            raise RuntimeError("Не удалось подключиться к Telegram API")
        except Exception:
            LOG.exception("Telegram upload failed")
            raise RuntimeError("Ошибка отправки видео в Telegram")

        if not result.get("ok"):
            description = str(result.get("description", "Telegram API error"))[:300]
            raise RuntimeError(description)
        return result.get("result", {}).get("message_id")

    def update_task(self, task_id, **updates):
        with self.tasks_lock:
            task = self.tasks.get(task_id)
            if task is None:
                return None
            task.update(updates)
            task["updated_at"] = int(time.time())
            return dict(task)

    def get_task(self, task_id):
        with self.tasks_lock:
            task = self.tasks.get(task_id)
            return dict(task) if task else None

    def start_video_task(self, camera_id, duration, caption):
        camera_id, _ = self.camera(camera_id)
        maximum = int(self.cfg.get("max_video_seconds", 60))
        if duration < 3 or duration > maximum:
            raise ValueError(f"Длительность видео должна быть от 3 до {maximum} секунд")
        self.telegram_config()
        with self.tasks_lock:
            if camera_id in self.active_video_tasks:
                raise RuntimeError("Для этой камеры уже выполняется отправка видео")
            self.active_video_tasks.add(camera_id)
            task_id = uuid.uuid4().hex[:12]
            now = int(time.time())
            task = {
                "task_id": task_id,
                "camera_id": camera_id,
                "status": "queued",
                "caption": str(caption or ""),
                "created_at": now,
                "updated_at": now,
            }
            self.tasks[task_id] = task
            # Не позволяем словарю задач бесконечно расти.
            for old_id in list(self.tasks)[:-200]:
                if self.tasks[old_id].get("status") in ("completed", "failed"):
                    self.tasks.pop(old_id, None)

        worker = threading.Thread(
            target=self.video_task_worker,
            args=(task_id, camera_id, duration, str(caption or "")),
            name=f"camera-video-{camera_id}-{task_id}",
            daemon=True,
        )
        try:
            worker.start()
        except Exception:
            with self.tasks_lock:
                self.active_video_tasks.discard(camera_id)
            self.update_task(task_id, status="failed", error="Не удалось запустить фоновую задачу")
            raise
        return dict(task)

    def video_task_worker(self, task_id, camera_id, duration, caption):
        try:
            self.update_task(task_id, status="generating")
            media = self.create_media(camera_id, "video", duration)
            self.update_task(task_id, status="sending", file_size=media.stat().st_size)
            message_id = self.send_telegram_video(media, caption)
            self.update_task(
                task_id, status="completed", telegram_message_id=message_id,
                file_size=media.stat().st_size,
            )
            LOG.info("Telegram video task %s completed for camera %s", task_id, camera_id)
        except Exception as exc:
            message = str(exc)[:500] or "Неизвестная ошибка"
            self.update_task(task_id, status="failed", error=message)
            LOG.warning("Telegram video task %s failed for camera %s: %s", task_id, camera_id, message)
        finally:
            with self.tasks_lock:
                self.active_video_tasks.discard(camera_id)

    def status(self):
        usage = shutil.disk_usage(self.archive)
        files = [p for p in self.archive.iterdir() if p.is_file()]
        return {
            "ok": True,
            "service": "camera-service",
            "cameras": [
                {"id": str(camera_id), "name": cam.get("name", f"Camera {camera_id}"),
                 "host": cam["host"], "configured": bool(cam.get("username"))}
                for camera_id, cam in self.cfg["cameras"].items()
            ],
            "telegram_enabled": bool(self.cfg.get("telegram", {}).get("enabled")),
            "archive": {
                "path": str(self.archive),
                "files": len(files),
                "size_mb": round(sum(p.stat().st_size for p in files) / 1048576, 2),
                "limit_mb": int(self.cfg.get("max_archive_mb", 10240)),
                "free_disk_gb": round(usage.free / 1073741824, 2),
            },
        }


class Handler(BaseHTTPRequestHandler):
    server_version = "SprutHubCamera/1.1"

    def log_message(self, fmt, *args):
        # Не журналируем URL/query string, где могут оказаться чувствительные данные.
        LOG.info("%s %s", self.client_address[0], self.command)

    def is_local(self):
        return self.client_address[0] in ("127.0.0.1", "::1")

    def send_json(self, status, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self.is_local():
            self.send_json(403, {"ok": False, "error": "Local access only"})
            return
        parsed = urlparse(self.path)
        if parsed.path == "/api/status":
            self.send_json(200, self.server.app.status())
            return
        if parsed.path == "/api/cameras":
            self.send_json(200, {"ok": True, "cameras": self.server.app.status()["cameras"]})
            return

        task_match = re.fullmatch(r"/api/tasks/([a-f0-9]{12})", parsed.path)
        if task_match:
            task = self.server.app.get_task(task_match.group(1))
            if task is None:
                self.send_json(404, {"ok": False, "error": "Task not found"})
            else:
                self.send_json(200, {"ok": True, "task": task})
            return

        match = re.fullmatch(r"/api/camera/([A-Za-z0-9_-]+)/(photo|video)", parsed.path)
        if not match:
            self.send_json(404, {"ok": False, "error": "Not found"})
            return
        camera_id, kind = match.groups()
        query = parse_qs(parsed.query)
        try:
            if kind == "video":
                raw = query.get("duration", [str(self.server.app.cfg.get("default_video_seconds", 15))])[0]
                duration = int(raw)
                maximum = int(self.server.app.cfg.get("max_video_seconds", 60))
                if duration < 3 or duration > maximum:
                    raise ValueError(f"Длительность видео должна быть от 3 до {maximum} секунд")
            else:
                duration = 0
            media = self.server.app.create_media(camera_id, kind, duration)
            content_type = "image/jpeg" if kind == "photo" else "video/mp4"
            body_size = media.stat().st_size
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(body_size))
            self.send_header("Content-Disposition", f'attachment; filename="{media.name}"')
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with media.open("rb") as f:
                shutil.copyfileobj(f, self.wfile)
        except ValueError as exc:
            self.send_json(400, {"ok": False, "error": str(exc)})
        except RuntimeError as exc:
            self.send_json(409, {"ok": False, "error": str(exc)})
        except Exception:
            LOG.exception("Request failed for camera %s", camera_id)
            self.send_json(500, {"ok": False, "error": "Внутренняя ошибка сервиса"})

    def do_POST(self):
        if not self.is_local():
            self.send_json(403, {"ok": False, "error": "Local access only"})
            return
        if urlparse(self.path).path != "/api/telegram/video":
            self.send_json(404, {"ok": False, "error": "Not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > MAX_REQUEST_BYTES:
                raise ValueError("Некорректный размер запроса")
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("Ожидался JSON-объект")
            camera_id = str(payload.get("camera_id", "1"))
            duration = int(payload.get("duration", self.server.app.cfg.get("default_video_seconds", 15)))
            caption = str(payload.get("caption", ""))
            task = self.server.app.start_video_task(camera_id, duration, caption)
            self.send_json(202, {"ok": True, "task": task})
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.send_json(400, {"ok": False, "error": "Некорректный JSON"})
        except ValueError as exc:
            self.send_json(400, {"ok": False, "error": str(exc)})
        except RuntimeError as exc:
            self.send_json(409, {"ok": False, "error": str(exc)})
        except Exception:
            LOG.exception("Failed to queue Telegram video task")
            self.send_json(500, {"ok": False, "error": "Не удалось запустить задачу"})


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = load_config(args.config)
    app = CameraApp(cfg)
    server = Server((cfg["host"], int(cfg["port"])), Handler)
    server.app = app
    LOG.info("Camera Service listening on %s:%s", cfg["host"], cfg["port"])
    server.serve_forever()


if __name__ == "__main__":
    main()
