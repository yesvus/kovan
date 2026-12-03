"""Run-fix outcome text must treat dumps as data, not content (#2170)."""

import subprocess
import tempfile
import unittest
from pathlib import Path

if __package__:
    from .test_kovan_run_fix import SCRIPT, KovanRunFixFixture
else:
    from test_kovan_run_fix import SCRIPT, KovanRunFixFixture


class KovanRunFixOutcomeTextTest(KovanRunFixFixture):
    def test_safe_excerpt_treats_nul_line_as_dump_content(self):
        source = SCRIPT.read_text(encoding="utf-8")
        start = source.index("safe_excerpt() {")
        function = source[start:source.index("\n}\n", start) + 3]
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary.md"
            summary.write_bytes(b"env\n\0\nhunter2\n\nvisible-after-dump\n")
            result = subprocess.run(
                ["bash", "-c", function + '\nsafe_excerpt "$1" summary', "_", str(summary)],
                capture_output=True, text=True,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("hunter2", result.stdout)
        self.assertIn("visible-after-dump", result.stdout)


if __name__ == "__main__":
    unittest.main()
