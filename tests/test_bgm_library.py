import unittest
from unittest.mock import Mock, patch

from app import bgm_library


class BgmLibraryTests(unittest.TestCase):
    def test_repository_manifest_only_exposes_real_audio(self):
        library = bgm_library.list_tracks()
        self.assertEqual(52, len(library["tracks"]))
        self.assertTrue(library["last_verified"])
        self.assertTrue(all(track["available"] for track in library["tracks"]))
        self.assertTrue(all(track["license_url"] for track in library["tracks"]))

    def test_invalid_missing_and_duplicate_tracks_are_skipped(self):
        data = {
            "license_url": "https://example.com/license",
            "categories": [{"id": "common", "name": "Common"}],
            "tracks": [
                {"id": "valid", "category": "common", "file": "valid.mp3"},
                {"id": "valid", "category": "common", "file": "valid.mp3"},
                {"id": "missing", "category": "common", "file": "missing.mp3"},
                {"id": "unsafe", "category": "common", "file": "../unsafe.mp3"},
                {"id": "wrong-category", "category": "other", "file": "valid.mp3"},
            ],
        }

        def fake_track_path(rel_path):
            if rel_path == "../unsafe.mp3":
                raise ValueError("invalid bgm path")
            return Mock(is_file=Mock(return_value=rel_path != "missing.mp3"))

        with patch.object(bgm_library, "_read_manifest", return_value=data), patch.object(
            bgm_library, "_safe_track_path", side_effect=fake_track_path
        ):
            tracks = bgm_library.list_tracks()["tracks"]
        self.assertEqual(["valid"], [track["id"] for track in tracks])


if __name__ == "__main__":
    unittest.main()
