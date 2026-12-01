import csv
import io
import os
import subprocess
import sys
import tempfile
import unittest

from seven11_engine import (
    DEFAULTS,
    build_sample_script,
    criteria_from,
    d_points,
    field_specs,
    generate_exam_data,
    normalize_answer,
    normalize_params,
    score_answers,
)


class Seven11EngineTests(unittest.TestCase):
    def test_generation_is_deterministic_and_matches_3000_rows(self):
        params = normalize_params()
        first = generate_exam_data(params, exam_id=7)
        second = generate_exam_data(params, exam_id=7)
        self.assertEqual(first, second)
        rows = list(csv.DictReader(io.StringIO(first["csv_text"])))
        self.assertEqual(len(rows), 3000)
        self.assertEqual(first["correct"]["total_revenue"],
                         sum(int(row["Revenue"]) for row in rows))
        self.assertEqual(first["correct"]["tax_total"],
                         int(round(first["correct"]["total_revenue"] * 15 / 100)))

    def test_different_exam_id_changes_dataset(self):
        params = normalize_params()
        self.assertNotEqual(
            generate_exam_data(params, 1)["csv_text"],
            generate_exam_data(params, 2)["csv_text"],
        )

    def test_parameter_variation_changes_shape(self):
        params = normalize_params({
            "branch_count": 3, "company_count": 2, "product_count": 2,
            "row_count": 500, "price_min": 100, "price_max": 100, "tax_rate": 20,
        })
        data = generate_exam_data(params, 1)
        correct = data["correct"]
        self.assertEqual(correct["prices"], [100, 100])
        self.assertEqual(len(correct["units"]), 2)
        self.assertEqual(len(correct["units"][0]), 2)
        self.assertEqual(correct["tax_total"], correct["total_revenue"] * 20 // 100)
        self.assertEqual(len(field_specs(correct)), 2 * 2 * 2 + 1 + 6)

    def test_only_integers_accepted(self):
        self.assertEqual(normalize_answer(" 1 234 "), 1234)
        self.assertEqual(normalize_answer("12.5"), None)
        self.assertEqual(normalize_answer("abc"), None)
        self.assertEqual(normalize_answer(""), None)
        self.assertEqual(normalize_answer("3", "choice"), 3)

    def test_score_against_precomputed_answers(self):
        data = generate_exam_data(normalize_params(), 3)
        correct = data["correct"]
        specs = field_specs(correct)
        perfect = {spec["key"]: str(spec["correct"]) for spec in specs}
        result = score_answers(perfect, correct)
        self.assertTrue(result["all_correct"])
        self.assertEqual(result["accuracy"], 100)

        partial = dict(perfect)
        partial[specs[0]["key"]] = "999999"
        partial[specs[1]["key"]] = "3.5"
        flawed = score_answers(partial, correct)
        self.assertFalse(flawed["all_correct"])
        self.assertEqual(flawed["wrong_fields"], [specs[0]["key"], specs[1]["key"]])
        self.assertIn(specs[1]["key"], flawed["invalid_fields"])
        self.assertLess(flawed["accuracy"], 100)

    def test_d_score_bands(self):
        cases = [
            (14, 0), (15, 1), (34, 1), (35, 2), (49, 2), (50, 3),
            (60, 3), (61, 4), (71, 4), (72, 5), (83, 5), (84, 6),
            (92, 6), (93, 7), (96, 7), (97, 8), (100, 8),
        ]
        for accuracy, expected in cases:
            with self.subTest(accuracy=accuracy):
                self.assertEqual(d_points(accuracy), expected)

    def test_criteria_use_downloads_and_best_accuracy(self):
        data = generate_exam_data(normalize_params(), 4)
        correct = data["correct"]
        perfect = {spec["key"]: spec["correct"] for spec in field_specs(correct)}
        final = score_answers(perfect, correct)
        result = criteria_from(final, 100, {"csv": True, "script": True}, True)
        self.assertEqual(result["criteria"], {"A": 8, "B": 8, "C": 8, "D": 8})
        self.assertEqual(result["total_score"], 32)
        self.assertEqual(result["ib_score"], 8)
        self.assertEqual(result["final_100"], 100)

        blocked = criteria_from(final, 100, {"csv": True, "script": True}, False)
        self.assertEqual(blocked["criteria"]["B"], 8)  # CSV alone is enough
        self.assertEqual(criteria_from(final, 60, {}, True)["criteria"]["B"], 0)
        self.assertEqual(criteria_from(final, 0, {}, True, attempts_made=0)["criteria"]["D"], 0)

    def test_sample_script_is_valid_python(self):
        data = generate_exam_data(normalize_params(), 5)
        script = build_sample_script(data["correct"])
        compile(script, "calculate_sample.py", "exec")
        self.assertIn("TAX_RATE = 15", script)

    def test_sample_script_prints_company_product_units_and_revenue(self):
        data = generate_exam_data(normalize_params(), 6)
        correct = data["correct"]
        with tempfile.TemporaryDirectory(prefix="seven11_script_", dir="/tmp/opencode") as tmp:
            csv_path = os.path.join(tmp, "sales.csv")
            with open(csv_path, "w", encoding="utf-8") as handle:
                handle.write(data["csv_text"])
            script = build_sample_script(correct, csv_filename="sales.csv")
            self.assertIn("import pandas as pd", script)
            self.assertIn('groupby(["Company", "Product"])', script)
            script_path = os.path.join(tmp, "calculate_sample.py")
            with open(script_path, "w", encoding="utf-8") as handle:
                handle.write(script)
            proc = subprocess.run(
                [sys.executable, script_path], cwd=tmp,
                capture_output=True, text=True, timeout=60,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        pieces_part, revenue_part = proc.stdout.split("Company x product — revenue (₮):", 1)
        revenue_part = revenue_part.split("Sold pieces table:", 1)[0]
        for ci, company in enumerate(correct["companies"]):
            for pi, product in enumerate(correct["products"]):
                with self.subTest(company=company, product=product):
                    self.assertIn(
                        f"  {company} | {product}: {correct['units'][ci][pi]}",
                        pieces_part,
                    )
                    self.assertIn(
                        f"  {company} | {product}: {correct['revenue'][ci][pi]}",
                        revenue_part,
                    )


if __name__ == "__main__":
    unittest.main()
