import shutil
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from app import jobstore


class JobDraftRetryTests(unittest.TestCase):
    def test_failed_job_clones_inputs_and_options(self):
        temp_dir = Path(__file__).parent / ".tmp" / f"draft-retry-{uuid4().hex}"
        temp_dir.mkdir(parents=True)
        try:
            with patch.object(jobstore.settings, "storage_dir", str(temp_dir)):
                source = jobstore.create_job({"mode": "narration", "target_duration": 90})
                source_dir = jobstore.job_dir(source["id"])
                video = source_dir / "input" / "v0_sample.mp4"
                video.write_bytes(b"sample-video")
                source["inputs"]["videos"] = ["input/v0_sample.mp4"]
                source["status"] = "failed"
                jobstore.save(source)

                cloned = jobstore.clone_failed_job(source)

                self.assertNotEqual(cloned["id"], source["id"])
                self.assertEqual(cloned["options"], source["options"])
                self.assertEqual(cloned["inputs"], source["inputs"])
                self.assertEqual(cloned["draft_source_job_id"], source["id"])
                self.assertEqual(
                    (jobstore.job_dir(cloned["id"]) / "input" / "v0_sample.mp4").read_bytes(),
                    b"sample-video",
                )
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_non_failed_job_cannot_be_cloned(self):
        with self.assertRaisesRegex(ValueError, "只有失败任务"):
            jobstore.clone_failed_job({"id": "not-failed", "status": "done"})


if __name__ == "__main__":
    unittest.main()
