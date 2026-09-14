import shutil
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from app import temp_media


class TempMediaTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).parent / ".tmp" / f"temp-media-{uuid4().hex}"
        self.root.mkdir(parents=True)
        self.media = self.root / "jobs" / "job-1" / "work" / "audio file.mp3"
        self.media.parent.mkdir(parents=True)
        self.media.write_bytes(b"test-media")
        self.temp_cfg = SimpleNamespace(
            provider="server",
            public_base_url="http://example.test:3000",
            signing_secret="a" * 32,
            url_ttl=300,
        )
        self.root_patch = patch.object(temp_media.settings, "storage_dir", str(self.root))
        self.cfg_patch = patch.object(temp_media.settings, "temp_media", self.temp_cfg)
        self.root_patch.start()
        self.cfg_patch.start()

    def tearDown(self):
        self.cfg_patch.stop()
        self.root_patch.stop()
        shutil.rmtree(self.root, ignore_errors=True)

    def test_server_url_resolves_to_original_file(self):
        url = temp_media.server_url(self.media, ttl=120)
        self.assertIn("audio%20file.mp3", url)
        query = dict(part.split("=", 1) for part in url.split("?", 1)[1].split("&"))
        resolved = temp_media.resolve_server_file(
            "jobs/job-1/work/audio file.mp3",
            int(query["expires"]),
            query["signature"],
        )
        self.assertEqual(resolved, self.media.resolve())

    def test_rejects_tampered_or_expired_url(self):
        expires = int(time.time()) + 120
        signature = temp_media._signature("jobs/job-1/work/audio file.mp3", expires)
        with self.assertRaises(PermissionError):
            temp_media.resolve_server_file("jobs/job-1/work/other.mp3", expires, signature)
        with self.assertRaises(PermissionError):
            temp_media.resolve_server_file(
                "jobs/job-1/work/audio file.mp3", int(time.time()) - 1, signature
            )

    def test_rejects_files_outside_storage(self):
        outside = self.root.parent / "outside-media.mp3"
        outside.write_bytes(b"outside")
        try:
            with self.assertRaises(RuntimeError):
                temp_media.server_url(outside)
        finally:
            outside.unlink(missing_ok=True)

    def test_server_provider_does_not_copy_file(self):
        with temp_media.published_urls([self.media], "asr", 120) as urls:
            self.assertEqual(len(urls), 1)
            self.assertTrue(urls[0].startswith("http://example.test:3000/api/internal/media/"))


if __name__ == "__main__":
    unittest.main()
