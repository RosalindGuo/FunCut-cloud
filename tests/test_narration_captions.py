import unittest
from pathlib import Path
from unittest.mock import patch

from app.stages import render, tts


class NarrationCaptionTests(unittest.TestCase):
    def test_srt_keeps_exact_tts_text_without_pre_wrapping(self):
        text = "The long-searched cure was finally found, but her life was still in danger."
        lines = [{"text": text, "duration": 6.4}]
        path = Path("captions.srt")
        with patch.object(Path, "write_text") as write_text:
            tts._write_srt(lines, path, "en-US")
        written = write_text.call_args.args[0]

        self.assertIn(text, written)
        self.assertNotIn("long-\nsearched", written)
        self.assertEqual(lines[0]["subtitle_start"], 0.0)
        self.assertEqual(lines[0]["subtitle_end"], 6.4)

    def test_ass_pages_have_at_most_three_lines_and_preserve_every_word(self):
        text = (
            "Trapped in a marriage contract after only one day, Elena tries to annul it, "
            "but he sets a brutal condition: give him her body tonight and they can end it."
        )
        src = Path("captions.srt")
        dst = Path("captions.ass")
        raw = f"1\n00:00:00,000 --> 00:00:09,840\n{text}\n"
        with (
            patch.object(Path, "read_text", return_value=raw),
            patch.object(Path, "write_text") as write_text,
        ):
            render._srt_to_ass(src, dst, "middle", {"w": 1080, "h": 1920}, "medium")
        ass = write_text.call_args.args[0]
        dialogue_lines = [line for line in ass.splitlines() if line.startswith("Dialogue:")]

        self.assertGreater(len(dialogue_lines), 1)
        rendered_pages = [line.split(",", 9)[-1] for line in dialogue_lines]
        self.assertTrue(all(page.count(r"\N") <= 2 for page in rendered_pages))
        reconstructed = " ".join(page.replace(r"\N", " ") for page in rendered_pages)
        self.assertEqual(reconstructed, text)
        self.assertIn("0:00:00.00", dialogue_lines[0])
        self.assertIn("0:00:09.84", dialogue_lines[-1])


if __name__ == "__main__":
    unittest.main()
