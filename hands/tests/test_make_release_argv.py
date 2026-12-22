"""brain/skills/own-model/embryo/make_release.py: exactly RUN_DIR BUNDLE_DIR,
so a stray --dry-run cannot build (and clear) a real bundle."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "brain" / "skills" / "own-model" / "embryo" / "make_release.py"


class ArgumentCountTest(unittest.TestCase):
    def run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            capture_output=True,
            text=True,
            cwd=REPO,
        )

    def test_extra_argument_is_refused_and_bundle_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "bundle"
            bundle.mkdir()
            sentinel = bundle / "loss.csv"
            sentinel.write_text("keep me\n")
            result = self.run_cli(str(Path(tmp) / "run"), str(bundle), "--dry-run")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("usage: make_release.py RUN_DIR BUNDLE_DIR", result.stderr)
            self.assertEqual(sentinel.read_text(), "keep me\n")

    def test_missing_argument_is_usage_not_traceback(self) -> None:
        result = self.run_cli("only-run-dir")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("usage: make_release.py RUN_DIR BUNDLE_DIR", result.stderr)
        self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
