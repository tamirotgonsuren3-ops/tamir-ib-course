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
            "INSERT INTO users (username, password, role, grade, name, surname, email) "
            "VALUES ('teacher1', 't', 'teacher', NULL, 'Багш', 'Т', 'teacher@test.mn')"
        )
        self.db.execute(
            "INSERT INTO users (username, password, role, grade, name, surname, email) "
            "VALUES ('student1', 's', 'student', '10a', 'Сурагч', 'С', 'student@test.mn')"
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
        self.date = datetime.fromtimestamp(self.submitted_at, timezone.utc).strftime("%Y-%m-%d")
        self.db.commit()
        self.client = TestClient(m.app, follow_redirects=False)

    def tearDown(self):
        self.db.close()
        m.DB_PATH = self.old_db
        self.tmp.cleanup()

    def _add_ib(self, criteria):
        self.db.execute(
            "INSERT INTO ib_exams (title, grade, lesson_id, created_by, created_at) "
            "VALUES ('Бичих шалгалт', '10a', ?, 1, ?)",
            (self.lesson_id, self.submitted_at),
        )
        exam_id = self.db.execute("SELECT last_insert_rowid()").fetchone()[0]
        total = sum(criteria.values())
        self.db.execute(
            """INSERT INTO ib_exam_submissions
               (exam_id, student_id, status, criteria_json, total_score, ib_score, submitted_at)
               VALUES (?, 2, 'submitted', ?, ?, ?, ?)""",
            (exam_id, json.dumps(criteria), total, total // 4, self.submitted_at),
        )
        self.db.commit()

    def _add_seven11(self, criteria):
        self.db.execute(
            """INSERT INTO seven11_exams
               (title, grade, lesson_id, csv_path, correct_json, created_by, created_at, updated_at)
               VALUES ('Дата анализ шалгалт', '10a', ?, 'test.csv', '{}', 1, ?, ?)""",
            (self.lesson_id, self.submitted_at, self.submitted_at),
        )
        exam_id = self.db.execute("SELECT last_insert_rowid()").fetchone()[0]
        total = sum(criteria.values())
        self.db.execute(
            """INSERT INTO seven11_submissions
               (exam_id, student_id, status, criteria_json, total_score, ib_score, submitted_at, graded_at)
               VALUES (?, 2, 'graded', ?, ?, ?, ?, ?)""",
            (exam_id, json.dumps(criteria), total, total // 4,
             self.submitted_at, self.submitted_at),
        )
        self.db.commit()

    def _add_record(self, delta, period=2, note="Тайлбар"):
        self.db.execute(
            """INSERT INTO discipline_records
               (student_id, grade, date, note, score_delta, source, period, created_by, created_at)
               VALUES (2, '10a', ?, ?, ?, 'manual', ?, 1, ?)""",
            (self.date, note, delta, period, self.submitted_at),
        )
        self.db.commit()

    def _add_override(self, criteria, total, mark, final_100, note=""):
        self.db.execute(
            """INSERT INTO term_grade_overrides
               (term_id, student_id, lesson_id, final_100, ib_score, criteria_total,
                criteria_a, criteria_b, criteria_c, criteria_d,
                activity_a, activity_b, activity_c, activity_d, note, updated_by, updated_at)
               VALUES (?, 2, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0, ?, 1, ?)""",
            (self.term["id"], self.lesson_id, final_100, mark, total,
             criteria["A"], criteria["B"], criteria["C"], criteria["D"],
             note, self.submitted_at),
        )
        self.db.commit()

    def _breakdown(self):
        return m._term_grade_breakdown(
            self.db, self.term["id"], 2, self.lesson_id, self.grade_id
        )

    def test_term_grade_uses_best_exam_not_average(self):
        self._add_ib({"A": 4, "B": 6, "C": 6, "D": 7})
        self._add_ib({"A": 6, "B": 6, "C": 6, "D": 7})
        result = self._breakdown()
        self.assertEqual(result["exam_count"], 2)
        self.assertEqual(result["criteria_best"], {"A": 6, "B": 6, "C": 6, "D": 7})
        self.assertEqual(result["criteria_avg"], {"A": 6, "B": 6, "C": 6, "D": 7})
        self.assertEqual(result["best_exam_total"], 25)
        self.assertEqual(result["criteria_total"], 25)
        self.assertEqual(result["final_mark"], 6)
        self.assertEqual(result["final_100"], 86)
        for letter in "ABCD":
            self.assertIsInstance(result["criteria_final"][letter], int)

    def test_best_exam_is_picked_across_exam_types(self):
        self._add_ib({"A": 8, "B": 8, "C": 8, "D": 8})
        self._add_seven11({"A": 4, "B": 4, "C": 4, "D": 4})
        result = self._breakdown()
        self.assertEqual(result["best_exam_kind"], "ib")
        self.assertEqual(result["criteria_final"], {"A": 8, "B": 8, "C": 8, "D": 8})
        self.assertEqual(result["criteria_total"], 32)

    def test_activity_points_fill_lowest_criteria_first_with_cap(self):
        self._add_ib({"A": 5, "B": 6, "C": 6, "D": 7})
        self._add_record(5)
        result = self._breakdown()
        self.assertEqual(result["activity_additions"], {"A": 3, "B": 2, "C": 0, "D": 0})
        self.assertEqual(result["criteria_final"], {"A": 8, "B": 8, "C": 6, "D": 7})
        self.assertEqual(result["criteria_total"], 29)
        self.assertEqual(result["final_mark"], 7)
        self.assertEqual(result["final_100"], 100)

    def test_written_and_data_analysis_exams_have_equal_weight(self):
        self._add_ib({"A": 8, "B": 8, "C": 8, "D": 8})
        self._add_seven11({"A": 8, "B": 8, "C": 8, "D": 8})
        result = self._breakdown()
        self.assertEqual(result["ib_exam_count"], 1)
        self.assertEqual(result["seven11_exam_count"], 1)
        self.assertEqual(result["criteria_final"], {"A": 8, "B": 8, "C": 8, "D": 8})
        self.assertEqual(result["criteria_total"], 32)
        self.assertEqual(result["final_mark"], 7)
        self.assertEqual(result["final_100"], 100)

    def test_bands_and_hundred_conversion(self):
        bands = {5: 1, 6: 2, 9: 2, 10: 3, 14: 3, 15: 4, 18: 4, 19: 5,
                 23: 5, 24: 6, 27: 6, 28: 7, 32: 7, 0: 0}
        for total, mark in bands.items():
            with self.subTest(total=total):
                self.assertEqual(m.midterm_mark(total), mark)
        self.assertEqual([m.mark_to_100(i) for i in range(1, 8)], [14, 29, 43, 57, 71, 86, 100])

    def test_teacher_can_override_every_part(self):
        self._add_ib({"A": 8, "B": 8, "C": 8, "D": 8})
        self.client.cookies.set("user_id", "1")
        response = self.client.post("/teacher/term-grades", data={
            "term_id": self.term["id"], "grade_id": self.grade_id,
            "lesson_id": self.lesson_id,
            "crit_A_2": "5", "crit_B_2": "6", "crit_C_2": "6", "crit_D_2": "7",
            "act_A_2": "3", "act_B_2": "2", "act_C_2": "0", "act_D_2": "0",
            "total_2": "29", "mark_2": "7", "final_2": "100", "note_2": "Гараар зассан",
        })
        self.assertEqual(response.status_code, 302)
        result = self._breakdown()
        self.assertTrue(result["overridden"])
        self.assertEqual(result["criteria_final"], {"A": 5, "B": 6, "C": 6, "D": 7})
        self.assertEqual(result["activity_additions"], {"A": 3, "B": 2, "C": 0, "D": 0})
        self.assertEqual(result["criteria_total"], 29)
        self.assertEqual(result["final_mark"], 7)
        self.assertEqual(result["final_100"], 100)
        self.assertEqual(result["override_note"], "Гараар зассан")

    def test_legacy_average_snapshot_is_ignored_in_favor_of_best_exam(self):
        self._add_ib({"A": 4, "B": 4, "C": 4, "D": 4})
        self._add_ib({"A": 8, "B": 8, "C": 8, "D": 8})
        self._add_override({"A": 6, "B": 6, "C": 6, "D": 6}, 24, 6, 86)
        result = self._breakdown()
        self.assertTrue(result["legacy_override_ignored"])
        self.assertEqual(result["criteria_final"], {"A": 8, "B": 8, "C": 8, "D": 8})
        self.assertEqual(result["final_100"], 100)

    def test_legacy_stale_totals_are_recalculated_from_edited_criteria(self):
        self._add_ib({"A": 0, "B": 8, "C": 8, "D": 0})
        self._add_override({"A": 8, "B": 8, "C": 8, "D": 0}, 16, 4, 57)
        result = self._breakdown()
        self.assertTrue(result["override_derived_stale"])
        self.assertEqual(result["criteria_total"], 24)
        self.assertEqual(result["final_mark"], 6)
        self.assertEqual(result["final_100"], 86)

    def test_editing_criteria_recalculates_term_grade(self):
        self._add_ib({"A": 4, "B": 4, "C": 4, "D": 4})
        self.client.cookies.set("user_id", "1")
        response = self.client.post("/teacher/term-grades", data={
            "term_id": self.term["id"], "grade_id": self.grade_id,
            "lesson_id": self.lesson_id,
            "crit_A_2": "8", "crit_B_2": "8", "crit_C_2": "8", "crit_D_2": "8",
            "final_2": "",
        })
        self.assertEqual(response.status_code, 302)
        result = self._breakdown()
        self.assertEqual(result["criteria_total"], 32)
        self.assertEqual(result["final_mark"], 7)
        self.assertEqual(result["final_100"], 100)
        row = self.db.execute(
            "SELECT * FROM term_grade_overrides WHERE term_id = ? AND student_id = 2 AND lesson_id = ?",
            (self.term["id"], self.lesson_id),
        ).fetchone()
        self.assertIsNone(row["criteria_total"])
        self.assertIsNone(row["ib_score"])
        self.assertIsNone(row["final_100"])

    def test_untouched_students_do_not_get_frozen_overrides(self):
        self._add_ib({"A": 4, "B": 4, "C": 4, "D": 4})
        self.client.cookies.set("user_id", "1")
        self.client.post("/teacher/term-grades", data={
            "term_id": self.term["id"], "grade_id": self.grade_id,
            "lesson_id": self.lesson_id,
            "crit_A_2": "4", "crit_B_2": "4", "crit_C_2": "4", "crit_D_2": "4",
            "act_A_2": "0", "act_B_2": "0", "act_C_2": "0", "act_D_2": "0",
            "total_2": "16", "mark_2": "4", "final_2": "57", "note_2": "",
        })
        count = self.db.execute("SELECT COUNT(*) FROM term_grade_overrides").fetchone()[0]
        self.assertEqual(count, 0)

    def test_student_name_links_to_calendar_with_both_signs(self):
        self._add_ib({"A": 5, "B": 6, "C": 6, "D": 7})
        self._add_record(3, period=2, note="Идэвхтэй")
        self._add_record(-2, period=4, note="Хоцорсон")
        query = (f"term_id={self.term['id']}&grade_id={self.grade_id}"
                 f"&lesson_id={self.lesson_id}")
        self.client.cookies.set("user_id", "1")
        page = self.client.get(f"/teacher/term-grades?{query}")
        self.assertEqual(page.status_code, 200)
        self.assertIn(f"student_id=2", page.text)
        self.assertIn("улаанаар 3 идэвх", page.text)
        calendar = self.client.get(
            f"/teacher/timetable?term_id={self.term['id']}&grade_id={self.grade_id}&student_id=2"
        )
        self.assertEqual(calendar.status_code, 200)
        self.assertIn("+3 идэвх", calendar.text)
        self.assertIn("−2 хасалт", calendar.text)
        self.assertIn("Идэвхтэй", calendar.text)
        self.assertIn("Хоцорсон", calendar.text)

    def test_pages_show_three_outputs_and_red_activity(self):
        self._add_seven11({"A": 5, "B": 6, "C": 6, "D": 7})
        self._add_record(5)
        query = (f"term_id={self.term['id']}&grade_id={self.grade_id}"
                 f"&lesson_id={self.lesson_id}")
        self.client.cookies.set("user_id", "1")
        teacher_page = self.client.get(f"/teacher/term-grades?{query}")
        self.assertEqual(teacher_page.status_code, 200)
        self.assertIn("Дата анализ", teacher_page.text)
        self.assertIn("Бичих шалгалт", teacher_page.text)
        self.assertIn("criteria_total", teacher_page.text)
        self.assertIn("улаанаар 3 идэвх", teacher_page.text)
        self.client.cookies.set("user_id", "2")
        student_page = self.client.get(f"/student/term-grades?term_id={self.term['id']}")
        self.assertEqual(student_page.status_code, 200)
        self.assertIn("IB-Midterm-mark", student_page.text)
        self.assertIn("улаанаар 3 идэвх", student_page.text)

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
