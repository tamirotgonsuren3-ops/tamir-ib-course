import json
import os
import shutil
import sqlite3
import tempfile
import unittest

from fastapi.testclient import TestClient

import app as m
from seven11_engine import field_specs


class Seven11RouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="seven11_routes_", dir="/tmp/opencode")
        self.old_db, self.old_upload = m.DB_PATH, m.UPLOAD_SEVEN11
        m.DB_PATH = os.path.join(self.tmp, "test.db")
        m.UPLOAD_SEVEN11 = os.path.join(self.tmp, "seven11")
        os.makedirs(m.UPLOAD_SEVEN11, exist_ok=True)
        m.init_db()
        db = sqlite3.connect(m.DB_PATH)
        db.execute(
            "INSERT INTO users (username, password, role, grade, name, surname) "
            "VALUES ('teacher1', 't', 'teacher', NULL, 'Багш', 'Т')"
        )
        db.execute(
            "INSERT INTO users (username, password, role, grade, name, surname) "
            "VALUES ('student1', 's', 'student', '10a', 'Сурагч', 'С')"
        )
        db.commit()
        db.close()
        self.client = TestClient(m.app, follow_redirects=False)

    def tearDown(self):
        m.DB_PATH, m.UPLOAD_SEVEN11 = self.old_db, self.old_upload
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _row(self, table, exam_id=1):
        db = sqlite3.connect(m.DB_PATH)
        db.row_factory = sqlite3.Row
        row = db.execute(f"SELECT * FROM {table} WHERE id = ?", (exam_id,)).fetchone()
        db.close()
        return row

    def _create(self, mistakes=2, allow_script=True):
        self.client.cookies.set("user_id", "1")
        data = {
            "title": "Seven11 шинжилгээ", "description": "Туршилт", "grade": "",
            "lesson_id": "0", "branch_count": "2", "company_count": "2",
            "product_count": "2", "row_count": "500", "price_min": "100000",
            "price_max": "100000", "tax_rate": "15",
            "mistakes_allowed": str(mistakes), "time_limit_minutes": "60",
        }
        if allow_script:
            data["allow_script"] = "on"
        return self.client.post("/teacher/seven11", data=data)

    def _perfect_answers(self, exam_id=1):
        exam = self._row("seven11_exams", exam_id)
        correct = json.loads(exam["correct_json"])
        return {spec["key"]: str(spec["correct"]) for spec in field_specs(correct)}

    def test_teacher_create_stores_answer_data_and_script_toggle(self):
        response = self._create()
        self.assertEqual(response.status_code, 302)
        exam = self._row("seven11_exams")
        correct = json.loads(exam["correct_json"])
        self.assertEqual(exam["company_count"], 2)
        self.assertEqual(len(correct["units"]), 2)
        self.assertTrue(os.path.exists(os.path.join(m.UPLOAD_SEVEN11, exam["csv_path"])))

        detail = self.client.get("/teacher/seven11/1")
        self.assertEqual(detail.status_code, 200)
        self.assertIn(str(correct["revenue"][0][0]), detail.text)
        self.assertIn("calculate_sample.py", detail.text)

        toggled = self.client.post("/teacher/seven11/1/toggle-script")
        self.assertEqual(toggled.status_code, 302)
        self.assertEqual(self._row("seven11_exams")["allow_script"], 0)
        self.client.cookies.set("user_id", "2")
        blocked = self.client.get("/seven11/1/download/script")
        self.assertEqual(blocked.status_code, 403)

    def test_student_does_not_see_correct_values_and_can_finish(self):
        self._create()
        exam = self._row("seven11_exams")
        correct = json.loads(exam["correct_json"])
        self.client.cookies.set("user_id", "2")
        page = self.client.get("/student/seven11/1")
        self.assertEqual(page.status_code, 200)
        self.assertIn('name="units_0_0"', page.text)
        self.assertIn("calculate_sample.py", page.text)
        self.assertNotIn(str(correct["revenue"][0][0]), page.text)

        self.assertEqual(self.client.get("/seven11/1/download/csv").status_code, 200)
        self.assertEqual(self.client.get("/seven11/1/download/script").status_code, 200)
        response = self.client.post("/student/seven11/1/submit", data=self._perfect_answers())
        self.assertEqual(response.status_code, 302)
        self.assertIn("/result", response.headers["location"])

        result = self.client.get("/student/seven11/1/result")
        self.assertIn("32 / 32", result.text)
        self.assertIn("8 / 8", result.text)
        self.assertIn(str(correct["tax_total"]), result.text)
        sub = self._row("seven11_submissions")
        self.assertEqual(sub["status"], "graded")
        self.assertTrue(json.loads(sub["downloads_json"])["script"])

    def test_wrong_attempt_is_correctable_and_reports_integers_only(self):
        self._create(mistakes=2)
        self.client.cookies.set("user_id", "2")
        self.client.get("/student/seven11/1")
        self.client.get("/seven11/1/download/csv")
        self.client.get("/seven11/1/download/script")
        answers = self._perfect_answers()
        answers["units_0_0"] = "1"
        answers["revenue_0_0"] = "3.5"
        response = self.client.post("/student/seven11/1/submit", data=answers)
        self.assertEqual(response.status_code, 302)
        self.assertIn("checked=1", response.headers["location"])
        self.assertEqual(self._row("seven11_submissions")["wrong_count"], 1)

        checked = self.client.get("/student/seven11/1?checked=1")
        self.assertIn("талбар буруу байна", checked.text)
        self.assertIn("Зөвхөн бүхэл тоо", checked.text)

        final = self.client.post("/student/seven11/1/submit", data=self._perfect_answers())
        self.assertEqual(final.status_code, 302)
        sub = self._row("seven11_submissions")
        self.assertEqual(sub["status"], "graded")
        self.assertEqual(sub["best_accuracy"], 100)
        self.assertEqual(sub["total_score"], 32)

    def test_zero_mistakes_finalizes_after_first_wrong_attempt(self):
        self._create(mistakes=0)
        self.client.cookies.set("user_id", "2")
        self.client.get("/student/seven11/1")
        answers = self._perfect_answers()
        answers["tax_total"] = "1"
        response = self.client.post("/student/seven11/1/submit", data=answers)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/result", response.headers["location"])
        sub = self._row("seven11_submissions")
        self.assertEqual(sub["status"], "graded")
        self.assertLess(sub["total_score"], 32)


if __name__ == "__main__":
    unittest.main()
