"""brain/skills/own-model/embryo/train.py: no arguments, so a stray
--dry-run cannot start a real training run that writes to OUT."""

import subprocess
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "brain" / "skills" / "own-model" / "embryo" / "train.py"


class ArgumentCountTest(unittest.TestCase):
    def test_extra_argument_is_refused_before_training(self) -> None:
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--dry-run"],
            capture_output=True,
            text=True,
            cwd=REPO,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "usage: train.py (no arguments; configure via environment)",
            result.stderr,
        )
        self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
