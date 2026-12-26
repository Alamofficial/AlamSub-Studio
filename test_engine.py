"""Exercise subtitle timing and export without model weights or a GPU."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from engine import Cancelled, Cue, capture_rate, editor_merge, geometry, save_srt, timestamp


class SubtitleTests(unittest.TestCase):
    def test_profiles_respect_the_source(self):
        for profile, cap in [("fast", 15), ("balanced", 24), ("precision", 30)]:
            self.assertEqual(capture_rate({"rate": 60}, profile), cap)
            self.assertEqual(capture_rate({"rate": 12}, profile), 12)

    def test_crop(self):
        video = {"width": 1920, "height": 1080}
        self.assertEqual(geometry(video, [0, .8, 1, 1])[:4], (1920, 216, 0, 864))
        with self.assertRaises(ValueError):
            geometry(video, [0, .9, 1, .3])

    def test_repeated_text(self):
        cues = [Cue(1.01, 2, "你好", .97, False), Cue(0, 1, "你好", .7, True)]
        self.assertEqual(editor_merge(cues), [Cue(0, 2, "你好", .97, False)])

    def test_rounding(self):
        self.assertEqual(timestamp(3599.9999), "01:00:00,000")
        self.assertEqual(timestamp(-.001), "00:00:00,000")

    def test_export_and_cancel(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "demo.srt"
            cancel = Path(folder) / "stop"
            save_srt([Cue(1.2, 2.34, "你好", .99, False)], path, cancel)
            self.assertEqual(path.read_text(encoding="utf-8"), "1\n00:00:01,200 --> 00:00:02,340\n你好\n\n")
            original = path.read_bytes()
            cancel.touch()
            with self.assertRaises(Cancelled):
                save_srt([], path, cancel)
            self.assertEqual(path.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
