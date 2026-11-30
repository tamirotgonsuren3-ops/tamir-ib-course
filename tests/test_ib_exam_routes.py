import os
import sqlite3
import tempfile
import unittest

from fastapi.testclient import TestClient

import app as m


class IbExamRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ib_exam_routes_", dir="/tmp/opencode")
        self.old_db = m.DB_PATH
        m.DB_PATH = os.path.join(self.tmp, "test.db")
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
        m.DB_PATH = self.old_db

    def _exam_row(self):
        db = sqlite3.connect(m.DB_PATH)
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT * FROM ib_exams ORDER BY id DESC LIMIT 1").fetchone()
        db.close()
        return row

    def _create_exam(self, b_no_paste: bool):
        self.client.cookies.set("user_id", "1")
        data = {
            "title": "Хурдан бичих шалгалт",
            "description": "Туршилт",
            "grade": "",
            "lesson_id": "0",
            "time_limit_minutes": "30",
            "dictation_text": "Odoo inventory tracks stock levels and reports",
            "translation_check": "",
            "b_no_paste": "on" if b_no_paste else "",
        }
        if not b_no_paste:
            data.pop("b_no_paste")
        return self.client.post("/teacher/ib-exam", data=data)

    def test_teacher_can_toggle_b_paste_mode(self):
        response = self._create_exam(True)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self._exam_row()["b_no_paste"], 1)

        detail = self.client.get("/teacher/ib-exam/1")
        self.assertIn("B: copy/paste ХААГДСАН", detail.text)

        toggled = self.client.post("/teacher/ib-exam/1/toggle-b-paste")
        self.assertEqual(toggled.status_code, 302)
        self.assertEqual(self._exam_row()["b_no_paste"], 0)
        self.assertIn("B: copy/paste хаах", self.client.get("/teacher/ib-exam/1").text)

        self.client.post("/teacher/ib-exam/1/toggle-b-paste")
        self.assertEqual(self._exam_row()["b_no_paste"], 1)

    def test_student_page_has_type_only_mode_and_big_paste_alert(self):
        self._create_exam(True)
        self.client.cookies.set("user_id", "2")
        page = self.client.get("/student/ib-exam/1")
        self.assertEqual(page.status_code, 200)
        self.assertIn('name="creative_text"', page.text)
        self.assertIn("var bNoPaste = true", page.text)
        self.assertIn("ХУУЛЖ БУУЛГАХ ХОРИГЛОГДСОН", page.text)
        self.assertIn("60–69% → 1", page.text)

    def test_submission_scores_dictation_percentage(self):
        self._create_exam(True)
        self.client.cookies.set("user_id", "2")
        self.client.get("/student/ib-exam/1")
        response = self.client.post(
            "/student/ib-exam/1/submit",
            data={
                "sources": "https://www.odoo.com/documentation/",
                "creative_text": "Би Odoo тайлангийн жишээ бэлдлээ.",
                "english_source": "Inventory tracks stock.",
                "mongolian_translation": "Агуулахын үлдэгдлийг хянадаг.",
                "typed_text": "Odoo inventory tracks stock",
                "typed_keys": "20",
                "timed_out": "0",
            },
        )
        self.assertEqual(response.status_code, 302)
        result = self.client.get("/student/ib-exam/1/result")
        self.assertEqual(result.status_code, 200)
        self.assertIn("74.0%", result.text)
        self.assertIn("2/4", result.text)
        self.assertIn("Би Odoo тайлангийн жишээ бэлдлээ.", result.text)


if __name__ == "__main__":
    unittest.main()
