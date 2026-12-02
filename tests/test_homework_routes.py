import os
import shutil
import sqlite3
import tempfile
import unittest

from fastapi.testclient import TestClient

import app as m


class HomeworkRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="homework_routes_", dir="/tmp/opencode")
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
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _create_homework(self):
        self.client.cookies.set("user_id", "1")
        return self.client.post(
            "/teacher/homework/new",
            data={
                "title": "Туршилтийн даалгавар",
                "description": "Тайлбар",
                "max_score": "10",
                "grade": "10a",
                "check_mode": "recursive",
                "check_type": "tests",
                "test_name": "Тест 1",
                "test_code": "assert True",
            },
        )

    def _homework_row(self):
        db = sqlite3.connect(m.DB_PATH)
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT * FROM homework ORDER BY id DESC LIMIT 1").fetchone()
        db.close()
        return row

    def test_teacher_can_toggle_homework_active_state(self):
        response = self._create_homework()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self._homework_row()["is_active"], 1)

        toggled = self.client.post("/teacher/homework/1/toggle")
        self.assertEqual(toggled.status_code, 302)
        self.assertEqual(self._homework_row()["is_active"], 0)

        self.client.cookies.set("user_id", "2")
        student_page = self.client.get("/student")
        self.assertNotIn("Туршилтийн даалгавар", student_page.text)

        self.client.cookies.set("user_id", "1")
        self.client.post("/teacher/homework/1/toggle")
        self.assertEqual(self._homework_row()["is_active"], 1)

    def test_teacher_can_delete_homework_with_related_rows(self):
        self._create_homework()
        db = sqlite3.connect(m.DB_PATH)
        db.execute(
            "INSERT INTO homework_submissions (homework_id, student_id, code, status) "
            "VALUES (1, 2, 'print(1)', 'done')"
        )
        db.commit()
        db.close()

        response = self.client.post("/teacher/homework/1/delete")
        self.assertEqual(response.status_code, 302)

        db = sqlite3.connect(m.DB_PATH)
        self.assertIsNone(db.execute("SELECT 1 FROM homework WHERE id = 1").fetchone())
        self.assertIsNone(db.execute("SELECT 1 FROM homework_tests WHERE homework_id = 1").fetchone())
        self.assertIsNone(db.execute("SELECT 1 FROM homework_submissions WHERE homework_id = 1").fetchone())
        db.close()

    def test_other_teacher_cannot_delete_homework(self):
        self._create_homework()
        db = sqlite3.connect(m.DB_PATH)
        db.execute(
            "INSERT INTO users (username, password, role, grade, name, surname) "
            "VALUES ('teacher2', 't', 'teacher', NULL, 'Багш', 'Хоёр')"
        )
        db.commit()
        db.close()

        self.client.cookies.set("user_id", "3")
        response = self.client.post("/teacher/homework/1/delete")
        self.assertEqual(response.status_code, 404)
        self.assertIsNotNone(self._homework_row())


if __name__ == "__main__":
    unittest.main()
