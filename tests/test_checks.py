import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from checks.engine import run_all  # noqa: E402

SAMPLES = HERE.parent / "samples"


def failed(name, level=None):
    _, results = run_all(SAMPLES / name)
    return {r.id for r in results if not r.ok and (level is None or r.level == level)}


class Checks(unittest.TestCase):
    def test_good_dashboard_has_no_findings(self):
        self.assertEqual(failed("good_dashboard"), set())

    def test_good_app_has_no_findings(self):
        self.assertEqual(failed("good_app"), set())

    def test_bad_dashboard_blocks_on_expected_checks(self):
        self.assertEqual(failed("bad_dashboard", "error"), {"C01", "C03", "C04", "C05", "C06", "D02", "D03", "D05", "D06"})
        self.assertEqual(failed("bad_dashboard", "warn"), {"D04"})

    def test_bad_app_blocks_on_expected_checks(self):
        self.assertEqual(failed("bad_app", "error"), {"C03", "C04", "C05", "A01", "A03"})
        self.assertEqual(failed("bad_app", "warn"), {"A02", "A04"})


if __name__ == "__main__":
    unittest.main()
