import unittest

from ib_exam_engine import (
    check_translation,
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


if __name__ == "__main__":
    unittest.main()
