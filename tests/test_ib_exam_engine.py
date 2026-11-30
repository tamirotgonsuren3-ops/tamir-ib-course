import unittest

from ib_exam_engine import (
    check_translation,
    dictation_points,
    find_urls,
    score_ib_exam,
)


class IbExamScoringTests(unittest.TestCase):
    def test_all_four_sections_earn_four_points(self):
        result = score_ib_exam(
            sources_text="Odoo docs — https://www.odoo.com/documentation/",
            creative_files=[{"filename": "stock.xlsx"}],
            english_text="Inventory tracks stock levels.",
            mongolian_text="Агуулахын үлдэгдлийг хянадаг.",
            typed_text="Odoo inventory",
            typed_keys=15,
        )
        self.assertEqual(result["criteria"], {"A": 4, "B": 4, "C": 4, "D": 4})
        self.assertEqual(result["total_score"], 16)
        self.assertEqual(result["ib_score"], 8.0)

    def test_invalid_sources_and_files_score_zero(self):
        result = score_ib_exam(
            sources_text="no urls here",
            creative_files=[{"filename": "virus.exe"}],
            typed_text="abcd",
            typed_keys=4,
        )
        self.assertEqual(result["criteria"], {"A": 0, "B": 0, "C": 0, "D": 4})

    def test_translation_needs_both_boxes(self):
        result = score_ib_exam(english_text="Hello", mongolian_text="")
        self.assertEqual(result["criteria"]["C"], 0)
        self.assertIn("монгол орчуулга", result["feedback"]["C"])

    def test_paste_suspicion_is_advisory_only(self):
        result = score_ib_exam(typed_text="abcdefgh", typed_keys=1)
        self.assertEqual(result["criteria"]["D"], 4)
        self.assertIn("paste_suspected", result["feedback"])

    def test_url_extraction_ignores_trailing_punctuation(self):
        self.assertEqual(
            find_urls("https://ibo.org/myp, http://example.com/path)"),
            ["https://ibo.org/myp", "http://example.com/path"],
        )

    def test_translation_fallback_never_raises(self):
        result = check_translation("Hello world", "Сайн байна уу")
        self.assertIn(result["mode"], {"google", "gemini", "deepseek", "heuristic"})
        self.assertTrue(result["note"])

    def test_dictation_accuracy_bands(self):
        expected = "Odoo inventory tracks stock levels and reports"
        cases = [
            (expected, 4),
            ("Odoo inventory tracks stock levels and report", 4),
            ("Odoo inventory tracks stock levels", 3),
            ("Odoo inventory tracks stock", 2),
            ("Odoo inventory track", 1),
            ("Odoo", 0),
            ("", 0),
        ]
        for typed, points in cases:
            with self.subTest(typed=typed):
                outcome = dictation_points(expected, typed)
                self.assertEqual(outcome["points"], points)
                self.assertGreaterEqual(outcome["accuracy"], 0)
                self.assertLessEqual(outcome["accuracy"], 100)

    def test_score_uses_dictation_percentage_when_reference_exists(self):
        result = score_ib_exam(
            expected_text="Odoo inventory tracks stock levels and reports",
            typed_text="Odoo inventory tracks stock",
        )
        self.assertEqual(result["criteria"]["D"], 2)
        self.assertIn("dictation_match", result["feedback"])
        self.assertEqual(result["feedback"]["dictation_match"]["points"], 2)
        self.assertGreaterEqual(result["feedback"]["dictation_match"]["accuracy"], 60)

    def test_creative_text_can_earn_b_points(self):
        result = score_ib_exam(creative_text="Би Odoo тайлангийн жишээ бэлдлээ.")
        self.assertEqual(result["criteria"]["B"], 4)
        self.assertIn("бичсэн тайлбар", result["feedback"]["B"])

    def test_dictation_without_reference_keeps_legacy_score(self):
        result = score_ib_exam(typed_text="Odoo inventory")
        self.assertEqual(result["criteria"]["D"], 4)
        self.assertIsNone(result["feedback"]["dictation_match"]["accuracy"])


if __name__ == "__main__":
    unittest.main()
