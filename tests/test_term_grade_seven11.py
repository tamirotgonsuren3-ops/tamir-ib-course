import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone

from fastapi.testclient import TestClient

import app as m


class TermGradeSeven11Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="term_grade_", dir="/tmp/opencode")
        self.old_db = m.DB_PATH
        m.DB_PATH = os.path.join(self.tmp.name, "test.db")
        m.init_db()
        self.db = sqlite3.connect(m.DB_PATH)
        self.db.row_factory = sqlite3.Row
        self.db.execute(
            "INSERT INTO users (username, password, role, grade, name, surname) "
            "VALUES ('teacher1', 't', 'teacher', NULL, 'Багш', 'Т')"
        )
        self.db.execute(
            "INSERT INTO users (username, password, role, grade, name, surname) "
            "VALUES ('student1', 's', 'student', '10a', 'Сурагч', 'С')"
        )
        self.term = self.db.execute(
            "SELECT id, start_date, end_date FROM academic_terms ORDER BY id LIMIT 1"
        ).fetchone()
        self.grade_id = self.db.execute(
            "SELECT id FROM grades WHERE lower(name) = '10a'"
        ).fetchone()[0]
        self.db.execute(
            "INSERT INTO lessons (title, filename, teacher_id) VALUES ('Нягтлан', 'a.html', 1)"
        )
        self.lesson_id = self.db.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.db.execute(
            "INSERT INTO lesson_grades (lesson_id, grade_id) VALUES (?, ?)",
            (self.lesson_id, self.grade_id),
        )
        start = datetime.strptime(self.term["start_date"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        self.submitted_at = int(start.timestamp()) + 86400
        self.db.commit()
        self.client = TestClient(m.app, follow_redirects=False)

    def tearDown(self):
        self.db.close()
        m.DB_PATH = self.old_db
        self.tmp.cleanup()

    def _add_ib(self, criteria):
        self.db.execute(
            "INSERT INTO ib_exams (title, grade, lesson_id, created_by, created_at) "
            "VALUES ('IB шалгалт', '10a', ?, 1, ?)",
            (self.lesson_id, self.submitted_at),
        )
        exam_id = self.db.execute("SELECT last_insert_rowid()").fetchone()[0]
        total = round(sum(criteria.values()), 1)
        self.db.execute(
            """INSERT INTO ib_exam_submissions
               (exam_id, student_id, status, criteria_json, total_score, ib_score, submitted_at)
               VALUES (?, 2, 'submitted', ?, ?, ?, ?)""",
            (exam_id, json.dumps(criteria), total, round(total / 2, 1), self.submitted_at),
        )
        self.db.commit()

    def _add_seven11(self, criteria):
        self.db.execute(
            """INSERT INTO seven11_exams
               (title, grade, lesson_id, csv_path, correct_json, created_by, created_at, updated_at)
               VALUES ('Seven11 шалгалт', '10a', ?, 'test.csv', '{}', 1, ?, ?)""",
            (self.lesson_id, self.submitted_at, self.submitted_at),
        )
        exam_id = self.db.execute("SELECT last_insert_rowid()").fetchone()[0]
        total = round(sum(criteria.values()), 1)
        self.db.execute(
            """INSERT INTO seven11_submissions
               (exam_id, student_id, status, criteria_json, total_score, ib_score, submitted_at, graded_at)
               VALUES (?, 2, 'graded', ?, ?, ?, ?, ?)""",
            (exam_id, json.dumps(criteria), total, round(total / 4, 1),
             self.submitted_at, self.submitted_at),
        )
        self.db.commit()

    def _breakdown(self):
        return m._term_grade_breakdown(
            self.db, self.term["id"], 2, self.lesson_id, self.grade_id
        )

    def test_ib_and_seven11_are_averaged_into_term_grade(self):
        self._add_ib({"A": 4, "B": 4, "C": 4, "D": 4})
        self._add_seven11({"A": 7, "B": 7, "C": 7, "D": 7})
        result = self._breakdown()
        self.assertEqual(result["ib_exam_count"], 1)
        self.assertEqual(result["seven11_exam_count"], 1)
        self.assertEqual(result["exam_count"], 2)
        for letter in "ABCD":
            self.assertEqual(result["criteria_final"][letter], 4.0)
        self.assertEqual(result["exam_total"], 16.0)
        self.assertEqual(result["final_ib"], 8.0)
        self.assertEqual(result["final_100"], 100.0)
        self.assertEqual(result["ib_component"], {
            "count": 1, "avg_total": 16.0, "ib": 8.0, "final_100": 100.0,
        })
        self.assertEqual(result["seven11_component"], {
            "count": 1, "avg_total": 28.0, "ib": 7.0, "final_100": 100.0,
        })

    def test_seven11_alone_counts_as_a_full_term_exam(self):
        self._add_seven11({"A": 7, "B": 7, "C": 7, "D": 7})
        result = self._breakdown()
        self.assertEqual(result["exam_count"], 1)
        self.assertEqual(result["ib_exam_count"], 0)
        for letter in "ABCD":
            self.assertEqual(result["criteria_final"][letter], 4.0)
        self.assertEqual(result["final_ib"], 8.0)
        self.assertEqual(result["final_100"], 100.0)

    def test_term_grade_pages_show_both_ib_and_100_scores(self):
        self._add_ib({"A": 4, "B": 4, "C": 4, "D": 4})
        self._add_seven11({"A": 7, "B": 7, "C": 7, "D": 7})
        query = (f"term_id={self.term['id']}&grade_id={self.grade_id}"
                 f"&lesson_id={self.lesson_id}")
        self.client.cookies.set("user_id", "1")
        teacher_page = self.client.get(f"/teacher/term-grades?{query}")
        self.assertEqual(teacher_page.status_code, 200)
        self.assertIn("Seven11", teacher_page.text)
        self.assertIn("7.0 / 7", teacher_page.text)
        self.assertIn("8.0 / 8", teacher_page.text)
        self.client.cookies.set("user_id", "2")
        student_page = self.client.get(f"/student/term-grades?term_id={self.term['id']}")
        self.assertEqual(student_page.status_code, 200)
        self.assertIn("7.0 / 7", student_page.text)
        self.assertIn("8.0 / 8", student_page.text)

    def test_old_data_analysis_pages_redirect_to_seven11(self):
        self.client.cookies.set("user_id", "1")
        response = self.client.get("/teacher/data-analysis")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/teacher/seven11", response.headers["location"])
        self.client.cookies.set("user_id", "2")
        response = self.client.get("/student/data-analysis")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/student/seven11", response.headers["location"])


if __name__ == "__main__":
    unittest.main()
