"""A flag is an emoji opener too, and tidy() takes an emoji opener off.

A country flag is two regional indicators (U+1F1E6..U+1F1FF), below the
range tidy() already knew, and a subdivision flag (England, Scotland,
Wales) is a black flag carrying tag characters: taking the black flag
alone left the invisible tags standing at the front of the line.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "brain" / "skills" / "own-model" / "embryo"))

import clean  # noqa: E402


class FlagOpener(unittest.TestCase):
    def test_a_country_flag_opener_is_tidied_off(self):
        self.assertEqual(clean.tidy("\U0001F1FA\U0001F1F8 the rack is hot"), "the rack is hot")
        self.assertEqual(clean.tidy("\U0001F1EE\U0001F1F3\U0001F604 the rack is hot"), "the rack is hot")

    def test_a_subdivision_flag_opener_is_tidied_whole(self):
        england = "\U0001F3F4\U000E0067\U000E0062\U000E0065\U000E006E\U000E0067\U000E007F"
        self.assertEqual(clean.tidy(f"{england} the rack is hot"), "the rack is hot")

    def test_a_lone_regional_indicator_is_not_a_flag(self):
        self.assertEqual(clean.tidy("\U0001F1FA the rack is hot"), "\U0001F1FA the rack is hot")


if __name__ == "__main__":
    unittest.main()
