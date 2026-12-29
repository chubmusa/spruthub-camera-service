#!/usr/bin/env python3
"""Read-only local web interface for the Camera Service media archive."""
import argparse
import json
import logging
import re
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
import shutil

LOG = logging.getLogger("camera-archive-web")
SAFE_FILENAME = re.compile(r"[A-Za-z0-9_.-]{1,255}")


class ArchiveApp:
    def __init__(self, config):
        self.archive = Path(config["archive_dir"])
        self.cameras = config["cameras"]
        if not self.archive.is_dir():
            raise ValueError("Каталог архива не существует или недоступен")

    def archive_items(self, camera_id=None, media_type="all", limit=100, offset=0):
        if camera_id is not None:
            camera_id = str(camera_id)
            if camera_id not in self.cameras:
                raise ValueError("Неизвестная камера")
        if media_type not in ("all", "video", "photo"):
            raise ValueError("Некорректный тип файла")

        items = []
        camera_ids = sorted(self.cameras, key=len, reverse=True)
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
                (cid for cid in camera_ids if f"_{cid}_" in path.stem), None
            )
            if camera_id is not None and found_camera != camera_id:
                continue
            stat = path.stat()
            cam = self.cameras.get(found_camera, {})
            items.append({
                "filename": path.name,
                "camera_id": found_camera,
                "camera_name": cam.get("name", "Неизвестная камера"),
                "media_type": kind,
                "size_bytes": stat.st_size,
                "modified_at": datetime.fromtimestamp(
                    stat.st_mtime
                ).astimezone().isoformat(),
                "url": "/api/archive/file/" + path.name,
            })

        items.sort(key=lambda item: item["modified_at"], reverse=True)
        return {
            "ok": True,
            "items": items[offset:offset + limit],
            "total": len(items),
            "limit": limit,
            "offset": offset,
        }

    def archive_file(self, filename):
        if not SAFE_FILENAME.fullmatch(filename):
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
        files = [p for p in self.archive.iterdir() if p.is_file() and not p.is_symlink()]
        return {
            "ok": True,
            "service": "camera-archive-web",
            "cameras": [
                {"id": str(cid), "name": cam.get("name", f"Camera {cid}")}
                for cid, cam in self.cameras.items()
            ],
            "archive": {
                "files": len(files),
                "size_mb": round(sum(p.stat().st_size for p in files) / 1048576, 2),
                "free_disk_gb": round(usage.free / 1073741824, 2),
            },
        }


class Handler(BaseHTTPRequestHandler):
    server_version = "SprutHubArchive/1.0"

    def log_message(self, fmt, *args):
        LOG.info("%s %s", self.client_address[0], self.command)

    def send_json(self, status, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def send_archive_media(self, media):
        size = media.stat().st_size
        content_type = "video/mp4" if media.suffix.lower() == ".mp4" else "image/jpeg"
        start, end, status = 0, size - 1, 200
        range_header = self.headers.get("Range")
        if range_header:
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
            if not match or (not match.group(1) and not match.group(2)) or size == 0:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if match.group(1):
                start = int(match.group(1))
                end = int(match.group(2)) if match.group(2) else size - 1
            else:
                suffix_length = int(match.group(2))
                if suffix_length == 0:
                    start = size
                else:
                    start = max(0, size - suffix_length)
            if start >= size or end < start:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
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
            try:
                body = self.server.web_root.joinpath("archive.html").read_bytes()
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

        file_match = re.fullmatch(r"/api/archive/file/([A-Za-z0-9_.-]{1,255})", parsed.path)
        if file_match:
            media = self.server.app.archive_file(file_match.group(1))
            if media is None:
                self.send_json(404, {"ok": False, "error": "Файл не найден"})
            else:
                self.send_archive_media(media)
            return

        if parsed.path == "/api/archive":
            query = parse_qs(parsed.query)
            try:
                camera_id = query.get("camera_id", [None])[0] or None
                media_type = query.get("type", ["all"])[0]
                limit = min(200, max(1, int(query.get("limit", ["100"])[0])))
                offset = max(0, int(query.get("offset", ["0"])[0]))
                self.send_json(200, self.server.app.archive_items(
                    camera_id, media_type, limit, offset
                ))
            except ValueError as exc:
                self.send_json(400, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/status":
            self.send_json(200, self.server.app.status())
            return
        self.send_json(404, {"ok": False, "error": "Not found"})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--web-root", required=True)
    parser.add_argument("--port", type=int, default=8898)
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        raise ValueError("Порт должен быть в диапазоне 1024–65535")
    with open(args.config, "r", encoding="utf-8") as source:
        config = json.load(source)
    app = ArchiveApp(config)
    httpd = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    httpd.app = app
    httpd.web_root = Path(args.web_root)
    LOG.info("Archive web listening on 127.0.0.1:%s", args.port)
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    main()
