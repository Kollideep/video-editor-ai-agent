"""Quick checks of the cutting rules. No video, internet or AI key needed.

Run from the project folder:  .venv\\Scripts\\python.exe -m unittest discover tests
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from shorts import edits  # noqa: E402


def cut(start, end, speed=1):
    return {"start": start, "end": end, "label": "x", "speed": speed}


class CutTests(unittest.TestCase):
    def test_touching_cuts_are_joined(self):
        self.assertEqual(edits.joined([cut(0, 5), cut(5, 9), cut(12, 14)]), [cut(0, 9), cut(12, 14)])

    def test_cuts_with_different_speed_stay_separate(self):
        self.assertEqual(len(edits.joined([cut(0, 5), cut(5, 9, speed=0.5)])), 2)

    def test_cuts_stay_inside_the_video(self):
        cuts = edits.clean_cuts([cut(-3, 5), cut(9, 9.1), cut(410, 999)], 420)
        self.assertEqual([(c["start"], c["end"]) for c in cuts], [(0, 5), (410, 420)])

    def test_slow_motion_makes_the_video_longer(self):
        self.assertEqual(edits.length([cut(0, 10, speed=0.5)]), 20)

    def test_times_are_read_correctly(self):
        self.assertEqual(edits._clock("26:50"), 1610)
        self.assertEqual(edits._clock("0:26:50.5"), 1610.5)


if __name__ == "__main__":
    unittest.main()
