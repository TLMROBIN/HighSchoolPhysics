import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class DesignSystemTests(unittest.TestCase):
    def test_design_system_document_covers_tokens_components_and_pdf(self):
        doc = ROOT / "docs/product-design/highschoolphysics-design-system.md"
        self.assertTrue(doc.exists())
        text = doc.read_text(encoding="utf-8")

        self.assertIn("# HighSchoolPhysics Visual Design System", text)
        self.assertIn("## Design Tokens", text)
        self.assertIn("## Component Inventory", text)
        self.assertIn("## Production Operations Screens", text)
        self.assertIn("## Print And PDF Rules", text)

    def test_css_exposes_reusable_tokens_and_production_components(self):
        css = (ROOT / "highschoolphysics/assets/app.css").read_text(
            encoding="utf-8"
        )

        for token in (
            "--color-primary",
            "--space-4",
            "--radius-card",
            "--shadow-card",
            "--focus-ring",
        ):
            self.assertIn(token, css)
        for selector in (
            ".status-chip",
            ".provider-ops-panel",
            ".sso-settings-panel",
            ".pdf-export-panel",
            ".job-timeline",
            ".pdf-preview-panel",
            ".site-footer",
            ".site-footer-repo",
            "@media print",
        ):
            self.assertIn(selector, css)

    def test_trial_notice_styles_and_versioned_assets(self):
        student_css = (ROOT / "highschoolphysics/assets/student-learning.css").read_text(
            encoding="utf-8"
        )
        for selector in (
            ".trial-notice",
            ".trial-badge",
            ".trial-notice-sep",
            ".trial-notice-text",
            ".campus-return-bar",
            "@media print",
        ):
            self.assertIn(selector, student_css)
        trial_block = student_css.split("/* Trial-edition subtle notice", 1)[1]
        self.assertNotIn("gap:", trial_block, "Keep trial-notice flex rules Chrome 80/83 safe without flex gap")

        server_py = (ROOT / "highschoolphysics/server.py").read_text(encoding="utf-8")
        integration_py = (ROOT / "highschoolphysics/integration.py").read_text(encoding="utf-8")
        student_py = (ROOT / "highschoolphysics/student_learning.py").read_text(encoding="utf-8")
        self.assertEqual(server_py.count("campus-navigation.js?v=integration-v141-7"), 2)
        self.assertNotIn("campus-navigation.js?v=integration-v141-6", server_py)
        self.assertIn("campus-navigation.js?v=integration-v141-7", integration_py)
        self.assertIn("student-learning.css?v=challenge-v2", integration_py)
        self.assertEqual(student_py.count("student-learning.css?v=challenge-v2"), 2)
        self.assertEqual(student_py.count("student-learning.js?v=challenge-v3"), 2)


if __name__ == "__main__":
    unittest.main()
