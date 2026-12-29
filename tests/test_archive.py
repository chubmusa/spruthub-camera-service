import importlib.util
import json
import threading
from urllib.request import Request, urlopen
from urllib.error import HTTPError
import tempfile
import unittest
from pathlib import Path

MODULE_PATH = Path(__file__).parents[1] / "camera_service" / "archive_web.py"
SPEC = importlib.util.spec_from_file_location("camera_service_server", MODULE_PATH)
server = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(server)


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.archive = self.root / "archive"
        self.cfg = {
            "archive_dir": str(self.archive),
            "temp_dir": str(self.root / "tmp"),
            "cameras": {
                "1": {"name": "Коммунарка", "host": "192.0.2.1"},
                "2": {"name": "Вторая", "host": "192.0.2.2"},
            },
        }
        self.archive.mkdir(parents=True)\n        self.app = server.ArchiveApp(self.cfg)

    def tearDown(self):
        self.temp.cleanup()

    def touch(self, name, content=b"media"):
        path = self.archive / name
        path.write_bytes(content)
        return path

    def test_lists_supported_media_and_detects_camera(self):
        self.touch("Kom_1_2026-12-29_12-00-00_123.mp4")
        self.touch("Other_2_2026-12-29_12-01-00_456.jpg")
        self.touch("notes.txt")
        result = self.app.archive_items()
        self.assertEqual(result["total"], 2)
        self.assertEqual({x["camera_id"] for x in result["items"]}, {"1", "2"})
        self.assertEqual({x["media_type"] for x in result["items"]}, {"video", "photo"})

    def test_filters_by_camera_and_type_and_paginates(self):
        self.touch("Kom_1_2026-12-29_12-00-00_123.mp4")
        self.touch("Kom_1_2026-12-29_12-01-00_456.jpg")
        self.touch("Other_2_2026-12-29_12-02-00_789.mp4")
        result = self.app.archive_items("1", "photo", limit=1, offset=0)
        self.assertEqual(result["total"], 1)
        self.assertEqual(len(result["items"]), 1)
        self.assertEqual(result["items"][0]["camera_id"], "1")
        self.assertEqual(result["items"][0]["media_type"], "photo")

    def test_rejects_unknown_camera_and_media_type(self):
        with self.assertRaises(ValueError):
            self.app.archive_items("999")
        with self.assertRaises(ValueError):
            self.app.archive_items(media_type="audio")

    def test_archive_file_rejects_traversal_and_unsupported_files(self):
        self.touch("valid_1_2026-12-29_12-00-00_123.mp4")
        self.touch("secret.txt")
        self.assertIsNone(self.app.archive_file("../secret.txt"))
        self.assertIsNone(self.app.archive_file("secret.txt"))
        self.assertIsNotNone(self.app.archive_file("valid_1_2026-12-29_12-00-00_123.mp4"))

    def test_archive_file_rejects_symlinks(self):
        target = self.touch("real_1_2026-12-29_12-00-00_123.mp4")
        link = self.archive / "linked_1_2026-12-29_12-00-01_123.mp4"
        link.symlink_to(target)
        self.assertIsNone(self.app.archive_file(link.name))
        self.assertEqual(self.app.archive_items()["total"], 1)

    def test_status_contains_ui_statistics_and_cameras(self):
        self.touch("Kom_1_2026-12-29_12-00-00_123.mp4")
        status = self.app.status()
        self.assertEqual(len(status["cameras"]), 2)
        self.assertEqual(status["archive"]["files"], 1)
        self.assertIn("free_disk_gb", status["archive"])


    def start_http(self):
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        httpd.app = self.app
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return f"http://127.0.0.1:{httpd.server_port}"

    def test_http_archive_route_returns_json_items(self):
        self.touch("Kom_1_2026-12-29_12-00-00_123.mp4")
        base = self.start_http()
        with urlopen(base + "/api/archive?camera_id=1&type=video") as response:
            payload = json.loads(response.read())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["items"][0]["camera_id"], "1")

    def test_http_media_route_supports_video_byte_ranges(self):
        media = self.touch("Kom_1_2026-12-29_12-00-00_123.mp4", b"0123456789")
        base = self.start_http()
        request = Request(base + "/api/archive/file/" + media.name,
                          headers={"Range": "bytes=2-5"})
        with urlopen(request) as response:
            self.assertEqual(response.status, 206)
            self.assertEqual(response.headers["Content-Range"], "bytes 2-5/10")
            self.assertEqual(response.read(), b"2345")

    def test_http_media_route_rejects_unsatisfiable_range(self):
        media = self.touch("Kom_1_2026-12-29_12-00-00_123.mp4", b"0123456789")
        base = self.start_http()
        request = Request(base + "/api/archive/file/" + media.name,
                          headers={"Range": "bytes=99-"})
        with self.assertRaises(HTTPError) as error:
            urlopen(request)
        self.assertEqual(error.exception.code, 416)
        self.assertEqual(error.exception.headers["Content-Range"], "bytes */10")


if __name__ == "__main__":
    unittest.main()
