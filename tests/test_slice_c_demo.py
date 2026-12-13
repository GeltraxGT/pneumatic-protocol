"""Slice C static checks: web demo present, self-contained, honestly labelled."""
import os
import re
import unittest

ROOT = os.path.join(os.path.dirname(__file__), "..")
DEMO = os.path.join(ROOT, "web", "index.html")
REDIRECT = os.path.join(ROOT, "index.html")


def read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


class SliceCDemoTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.demo = read(DEMO)
        cls.redirect = read(REDIRECT)

    def test_root_redirects_to_web(self):
        self.assertIn('url=web/', self.redirect)
        self.assertIn('href="web/"', self.redirect)

    def test_zero_external_resources(self):
        # No http(s) src/href, no protocol-relative loads, no CSS imports.
        self.assertNotRegex(self.demo, r'(?:src|href)\s*=\s*["\']https?://')
        self.assertNotRegex(self.demo, r'(?:src|href)\s*=\s*["\']//')
        self.assertNotIn("@import", self.demo)
        self.assertNotRegex(self.demo, r'url\(\s*["\']?https?://')
        self.assertNotRegex(self.redirect, r'(?:src|href)\s*=\s*["\']https?://')

    def test_honestly_labelled_simulation(self):
        self.assertIn("In-browser simulation", self.demo)
        self.assertIn("illustrative scale", self.demo)
        self.assertIn("not a measurement", self.demo)

    def test_policies_and_scenarios_present(self):
        for value in ("pneumatic", "pneumatic_priority", "packet"):
            self.assertIn(f'value="{value}"', self.demo)
        for value in ("steady", "contention", "blockage", "mixed"):
            self.assertIn(f'value="{value}"', self.demo)

    def test_counters_loading_keyboard_reduced_motion(self):
        self.assertIn("Counters, in words", self.demo)
        self.assertIn('id="loading"', self.demo)
        self.assertIn("prefers-reduced-motion", self.demo)
        self.assertIn("Reduce motion", self.demo)
        self.assertIn("Keyboard:", self.demo)
        self.assertIn("JAMMED", self.demo)
        self.assertIn("diverter", self.demo.lower())

    def test_no_fabricated_benchmark_claims(self):
        # Demo must not present invented benchmark figures as results.
        self.assertNotRegex(self.demo, re.compile(r"\b\d+(\.\d+)?%\s+faster\b", re.I))
        self.assertIn("benchmark numbers come from the Python core", self.demo)


if __name__ == "__main__":
    unittest.main()
