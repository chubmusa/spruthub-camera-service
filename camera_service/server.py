#!/usr/bin/env python3
import argparse
import json
import logging
import mimetypes
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, quote
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
import uuid

LOG = logging.getLogger("camera-service")
SAFE_ID = re.compile(r"^[A-Za-z0-9_-]+$")


def load_config(path):
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    for key in ("host", "port", "archive_dir", "temp_dir", "cameras"):
        if key not in cfg:
            raise ValueError(f"В конфигурации отсутствует {key}")
    if cfg["host"] != "127.0.0.1":
        raise ValueError("По соображениям безопасности host должен быть 127.0.0.1")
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
        self.active_video_tasks = {}

    def update_task(self, task_id, **values):
        with self.tasks_lock:
            task = self.tasks.get(task_id)
            if task:
                task.update(values)
                task["updated_at"] = datetime.now().astimezone().isoformat()

    def start_video_task(self, camera_id, duration, caption):
        camera_id, cam = self.camera(camera_id)
        maximum = int(self.cfg.get("max_video_seconds", 60))
        if duration < 3 or duration > maximum:
            raise ValueError(
                f"Длительность видео должна быть от 3 до {maximum} секунд"
            )

        with self.tasks_lock:
            if camera_id in self.active_video_tasks:
                raise RuntimeError("Для этой камеры уже выполняется задача")

            task_id = uuid.uuid4().hex[:12]
            now = datetime.now().astimezone().isoformat()
            self.tasks[task_id] = {
                "task_id": task_id,
                "camera_id": camera_id,
                "camera_name": cam.get("name", f"Camera {camera_id}"),
                "status": "queued",
                "created_at": now,
                "updated_at": now
            }
            self.active_video_tasks[camera_id] = task_id

        thread = threading.Thread(
            target=self.video_task_worker,
            args=(task_id, camera_id, duration, caption),
            daemon=True
        )
        thread.start()
        return dict(self.tasks[task_id])

    def send_telegram_video(self, media, caption):
        telegram = self.cfg.get("telegram", {})
        if not telegram.get("enabled"):
            raise RuntimeError("Telegram отключён в конфигурации")

        token = telegram.get("bot_token")
        chat_id = telegram.get("chat_id")
        if not token or not chat_id:
            raise RuntimeError("Не настроены параметры Telegram")

        boundary = "----CameraService" + uuid.uuid4().hex
        chunks = []

        def field(name, value):
            chunks.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n'
                f"\r\n{value}\r\n".encode("utf-8")
            )

        field("chat_id", str(chat_id))
        if caption:
            field("caption", str(caption)[:1024])

        filename = media.name
        chunks.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="video"; filename="{filename}"\r\n'
            "Content-Type: video/mp4\r\n"
            "\r\n".encode("utf-8")
        )
        chunks.append(media.read_bytes())
        chunks.append(f"\r\n--{boundary}--\r\n".encode("ascii"))
        body = b"".join(chunks)

        url = f"https://api.telegram.org/bot{token}/sendVideo"
        request = Request(
            url,
            data=body,
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Content-Length": str(len(body))
            },
            method="POST"
        )

        timeout = int(telegram.get("timeout_seconds", 120))
        try:
            with urlopen(request, timeout=timeout) as response:
                result = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            try:
                result = json.loads(exc.read().decode("utf-8"))
                message = result.get("description", "Ошибка Telegram API")
            except Exception:
                message = "Telegram вернул HTTP-ошибку"
            raise RuntimeError(message)
        except Exception as exc:
            LOG.warning(
                "Telegram request failed (%s)",
                type(exc).__name__
            )
            raise RuntimeError("Не удалось связаться с Telegram API")

        if not result.get("ok"):
            raise RuntimeError(
                result.get("description", "Telegram отклонил отправку")
            )

        return result

    def video_task_worker(self, task_id, camera_id, duration, caption):
        try:
            self.update_task(task_id, status="generating")
            media = self.create_media(camera_id, "video", duration)

            self.update_task(
                task_id,
                status="uploading",
                file_size=media.stat().st_size
            )

            result = self.send_telegram_video(media, caption)
            message = result.get("result", {})

            self.update_task(
                task_id,
                status="completed",
                telegram_message_id=message.get("message_id"),
                file_size=media.stat().st_size
            )
            LOG.info("Video task %s completed for camera %s", task_id, camera_id)

        except Exception as exc:
            error = str(exc)[:300]
            self.update_task(
                task_id,
                status="failed",
                error=error
            )
            LOG.warning(
                "Video task %s failed (%s)",
                task_id,
                type(exc).__name__
            )
        finally:
            with self.tasks_lock:
                if self.active_video_tasks.get(camera_id) == task_id:
                    self.active_video_tasks.pop(camera_id, None)

    def get_task(self, task_id):
        with self.tasks_lock:
            task = self.tasks.get(task_id)
            return dict(task) if task else None

    def camera(self, camera_id):
        camera_id = str(camera_id)
        if not SAFE_ID.fullmatch(camera_id) or camera_id not in self.cfg["cameras"]:
            raise ValueError("Неизвестная камера. Допустимы ID: " + ", ".join(self.cfg["cameras"]))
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
        # Не выводим команду или URL в журнал: в URL находятся учётные данные камеры.
        try:
            result = subprocess.run(args, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE, text=True,
                                    timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            raise RuntimeError("Истекло время ожидания ответа камеры")
        if result.returncode != 0 or not output.is_file() or output.stat().st_size == 0:
            try:
                output.unlink(missing_ok=True)
            except OSError:
                pass
            detail = (result.stderr or "").strip().splitlines()
            # FFmpeg может включить RTSP URL в диагностический текст — не возвращаем его клиенту.
            LOG.warning("FFmpeg failed for camera %s (exit %s)", camera_id, result.returncode)
            raise RuntimeError("Не удалось получить медиаданные с камеры")
        return output

    def cleanup(self):
        now = time.time()
        photo_days = int(self.cfg.get("photo_keep_days", 7))
        video_days = int(self.cfg.get("video_keep_days", 5))
        for p in self.archive.iterdir():
            if not p.is_file():
                continue
            age_days = (now - p.stat().st_mtime) / 86400
            keep = video_days if p.suffix.lower() == ".mp4" else photo_days
            if age_days > keep:
                p.unlink(missing_ok=True)

        limit = int(self.cfg.get("max_archive_mb", 10240)) * 1024 * 1024
        files = [p for p in self.archive.iterdir() if p.is_file()]
        total = sum(p.stat().st_size for p in files)
        if total > limit:
            for p in sorted(files, key=lambda x: x.stat().st_mtime):
                if total <= limit:
                    break
                size = p.stat().st_size
                p.unlink(missing_ok=True)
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

    def archive_items(self, camera_id=None, media_type="all", limit=100, offset=0):
        if camera_id is not None:
            camera_id = str(camera_id)
            if camera_id not in self.cfg["cameras"]:
                raise ValueError("Неизвестная камера")
        if media_type not in ("all", "video", "photo"):
            raise ValueError("Некорректный тип файла")

        items = []
        camera_ids = sorted(self.cfg["cameras"], key=len, reverse=True)
        for path in self.archive.iterdir():
            if path.is_symlink() or not path.is_file():
                continue
            suffix = path.suffix.lower()
            if suffix not in (".mp4", ".jpg", ".jpeg"):
                continue
            kind = "video" if suffix == ".mp4" else "photo"
            if media_type != "all" and kind != media_type:
                continue
            found_camera = next(
                (cid for cid in camera_ids if f"_{cid}_" in path.stem),
                None
            )
            if camera_id is not None and found_camera != camera_id:
                continue
            stat = path.stat()
            cam = self.cfg["cameras"].get(found_camera, {})
            items.append({
                "filename": path.name,
                "camera_id": found_camera,
                "camera_name": cam.get("name", "Неизвестная камера"),
                "media_type": kind,
                "size_bytes": stat.st_size,
                "modified_at": datetime.fromtimestamp(
                    stat.st_mtime
                ).astimezone().isoformat(),
                "url": "/api/archive/file/" + path.name
            })

        items.sort(key=lambda item: item["modified_at"], reverse=True)
        total = len(items)
        return {
            "ok": True,
            "items": items[offset:offset + limit],
            "total": total,
            "limit": limit,
            "offset": offset
        }

    def archive_file(self, filename):
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,255}", filename):
            return None
        path = self.archive / filename
        if path.is_symlink() or not path.is_file():
            return None
        if path.parent.resolve() != self.archive.resolve():
            return None
        if path.suffix.lower() not in (".mp4", ".jpg", ".jpeg"):
            return None
        return path

    def status(self):
        usage = shutil.disk_usage(self.archive)
        files = [p for p in self.archive.iterdir() if p.is_file()]
        return {
            "ok": True,
            "service": "camera-service",
            "cameras": [
                {"id": str(cid), "name": cam.get("name", f"Camera {cid}"),
                 "host": cam["host"], "configured": bool(cam.get("username"))}
                for cid, cam in self.cfg["cameras"].items()
            ],
            "archive": {
                "path": str(self.archive),
                "files": len(files),
                "size_mb": round(sum(p.stat().st_size for p in files) / 1048576, 2),
                "limit_mb": int(self.cfg.get("max_archive_mb", 10240)),
                "free_disk_gb": round(usage.free / 1073741824, 2)
            }
        }


class Handler(BaseHTTPRequestHandler):
    server_version = "SprutHubCamera/1.0"

    def log_message(self, fmt, *args):
        # Не записываем query string и потенциальные чувствительные данные.
        LOG.info("%s %s", self.client_address[0], self.command)

    def send_json(self, status, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_archive_media(self, media):
        size = media.stat().st_size
        content_type = (
            "video/mp4" if media.suffix.lower() == ".mp4" else "image/jpeg"
        )
        start, end, status = 0, size - 1, 200
        range_header = self.headers.get("Range")
        if range_header:
            match = re.fullmatch(r"bytes=(\\d*)-(\\d*)", range_header.strip())
            if not match or (not match.group(1) and not match.group(2)):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            if match.group(1):
                start = int(match.group(1))
                end = int(match.group(2)) if match.group(2) else size - 1
            else:
                length = int(match.group(2))
                start = max(0, size - length)
            if start >= size or end < start:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            end = min(end, size - 1)
            status = 206

        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Content-Disposition", f'inline; filename="{media.name}"')
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "private, no-store")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with media.open("rb") as source:
            source.seek(start)
            remaining = length
            while remaining:
                chunk = source.read(min(65536, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def do_GET(self):
        if self.client_address[0] not in ("127.0.0.1", "::1"):
            self.send_json(403, {"ok": False, "error": "Local access only"})
            return
        parsed = urlparse(self.path)
        if parsed.path == "/":
            page = Path(__file__).parent / "web" / "archive.html"
            try:
                body = page.read_bytes()
            except OSError:
                self.send_json(500, {"ok": False, "error": "Веб-интерфейс не установлен"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                "script-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                "media-src 'self'; connect-src 'self'; object-src 'none'; "
                "base-uri 'none'; frame-ancestors 'none'"
            )
            self.end_headers()
            self.wfile.write(body)
            return

        archive_match = re.fullmatch(
            r"/api/archive/file/([A-Za-z0-9_.-]{1,255})", parsed.path
        )
        if archive_match:
            media = self.server.app.archive_file(archive_match.group(1))
            if media is None:
                self.send_json(404, {"ok": False, "error": "Файл не найден"})
                return
            self.send_archive_media(media)
            return

        if parsed.path == "/api/archive":
            query = parse_qs(parsed.query)
            try:
                camera_id = query.get("camera_id", [None])[0] or None
                media_type = query.get("type", ["all"])[0]
                limit = min(200, max(1, int(query.get("limit", ["100"])[0])))
                offset = max(0, int(query.get("offset", ["0"])[0]))
                result = self.server.app.archive_items(
                    camera_id, media_type, limit, offset
                )
                self.send_json(200, result)
            except ValueError as exc:
                self.send_json(400, {"ok": False, "error": str(exc)})
            return

        task_match = re.fullmatch(r"/api/tasks/([a-f0-9]{12})", parsed.path)
        if task_match:
            task = self.server.app.get_task(task_match.group(1))
            if task is None:
                self.send_json(404, {"ok": False, "error": "Задача не найдена"})
            else:
                self.send_json(200, {"ok": True, "task": task})
            return

        if parsed.path == "/api/status":
            self.send_json(200, self.server.app.status())
            return
        if parsed.path == "/api/cameras":
            self.send_json(200, {"ok": True, "cameras": self.server.app.status()["cameras"]})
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
        except ValueError as e:
            self.send_json(400, {"ok": False, "error": str(e)})
        except RuntimeError as e:
            self.send_json(409, {"ok": False, "error": str(e)})
        except Exception:
            LOG.exception("Request failed for camera %s", camera_id)
            self.send_json(500, {"ok": False, "error": "Внутренняя ошибка сервиса"})

    def do_POST(self):
        if self.client_address[0] not in ("127.0.0.1", "::1"):
            self.send_json(403, {"ok": False, "error": "Local access only"})
            return

        parsed = urlparse(self.path)
        if parsed.path != "/api/telegram/video":
            self.send_json(404, {"ok": False, "error": "Not found"})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 16384:
                raise ValueError("Некорректный размер запроса")

            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            camera_id = str(payload.get("camera_id", ""))
            duration = int(payload.get("duration", 10))
            caption = str(payload.get("caption", ""))

            task = self.server.app.start_video_task(
                camera_id, duration, caption
            )
            self.send_json(202, {
                "ok": True,
                "message": "Задача отправлена в обработку",
                "task": task
            })

        except ValueError as exc:
            self.send_json(400, {"ok": False, "error": str(exc)})
        except RuntimeError as exc:
            self.send_json(409, {"ok": False, "error": str(exc)})
        except Exception:
            LOG.exception("Failed to start Telegram video task")
            self.send_json(500, {
                "ok": False,
                "error": "Внутренняя ошибка сервиса"
            })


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
