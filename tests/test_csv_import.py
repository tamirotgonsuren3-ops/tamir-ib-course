import os
import sqlite3
import tempfile
import unittest

from fastapi.testclient import TestClient

import app as m


class StudentCsvImportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="csv_import_", dir="/tmp/opencode")
        self.old_db = m.DB_PATH
        m.DB_PATH = os.path.join(self.tmp, "test.db")
        m.init_db()
        db = sqlite3.connect(m.DB_PATH)
        db.execute(
            "INSERT INTO users (username, password, role, name, surname) "
            "VALUES ('teacher1', 'teach', 'teacher', 'Багш', 'Т')"
        )
        db.commit()
        db.close()
        self.client = TestClient(m.app, follow_redirects=False)
        self.client.cookies.set("user_id", "1")

    def tearDown(self):
        m.DB_PATH = self.old_db

    def _upload(self, text: str):
        return self.client.post(
            "/teacher/data-transfer/import/students",
            files={"file": ("students.csv", text.encode("utf-8"), "text/csv")},
        )

    def _student(self, code: str):
        db = sqlite3.connect(m.DB_PATH)
        db.row_factory = sqlite3.Row
        row = db.execute(
            "SELECT * FROM users WHERE student_code = ?", (code,)
        ).fetchone()
        db.close()
        return row

    def test_school_csv_registers_students_by_year_group(self):
        csv_text = (
            "Student ID,First Name,Middle Name,Last Name,Preferred Name,Other Name,"
            "E-mail Address,Grade,Programme,Year Group,Gender,Mobile Phone\n"
            "12b-5,А.Гоосэцэн,,овог,,,a.gootsetsen2027@shildeg.edu.mn,"
            "Grade 12,Advanced Placement,2026-12b,,99112233\n"
            "12a-99,Бат,,Болд,,,bat2027@shildeg.edu.mn,"
            "Grade 12,Advanced Placement,2026-8c,Male,\n"
        )
        response = self._upload(csv_text)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Оруулсан/шинэчилсэн: 2", response.text)

        first = self._student("12b-5")
        self.assertIsNotNone(first)
        self.assertEqual(first["username"], "12b-5")
        self.assertEqual(first["grade"], "12b")
        self.assertEqual(first["name"], "А.Гоосэцэн")
        self.assertEqual(first["surname"], "овог")
        self.assertEqual(first["email"], "a.gootsetsen2027@shildeg.edu.mn")
        self.assertEqual(first["phone"], "99112233")
        self.assertEqual(first["password"], "student123")

        # Year Group ангийг тогтооно; Student ID префикс ба Grade талбар зөрж байна.
        second = self._student("12a-99")
        self.assertIsNotNone(second)
        self.assertEqual(second["grade"], "8c")
        self.assertEqual(second["gender"], "Эр")

    def test_invalid_year_group_is_skipped(self):
        csv_text = (
            "Student ID,First Name,Last Name,E-mail Address,Year Group\n"
            "bad-1,Тест,Тест,bad@example.com,2026-13d\n"
        )
        response = self._upload(csv_text)
        self.assertIn("Алгассан: 1", response.text)
        self.assertIn("Year Group", response.text)
        self.assertIsNone(self._student("bad-1"))

    def test_reimport_preserves_blank_optional_fields(self):
        base = (
            "Student ID,First Name,Last Name,E-mail Address,Year Group,Gender,Mobile Phone\n"
            "12b-5,А.Гоосэцэн,овог,a@example.com,2026-12b,Male,99112233\n"
        )
        self._upload(base)
        updated = (
            "Student ID,First Name,Last Name,E-mail Address,Year Group,Gender,Mobile Phone\n"
            "12b-5,А.Гоосэцэн,овог,a@example.com,2026-10a,,\n"
        )
        self._upload(updated)
        row = self._student("12b-5")
        self.assertEqual(row["grade"], "10a")
        self.assertEqual(row["gender"], "Эр")
        self.assertEqual(row["phone"], "99112233")

    def test_legacy_csv_still_supported(self):
        csv_text = (
            "student_code,username,name,surname,grade,email,gender,phone,instagram,password\n"
            "20260001,legacy1,Болд,Бат,10a,legacy@example.com,эрэгтэй,99112233,,secret\n"
        )
        response = self._upload(csv_text)
        self.assertIn("Оруулсан/шинэчилсэн: 1", response.text)
        row = self._student("20260001")
        self.assertIsNotNone(row)
        self.assertEqual(row["username"], "legacy1")
        self.assertEqual(row["grade"], "10a")
        self.assertEqual(row["password"], "secret")

    def test_sample_and_export_use_school_headers(self):
        sample = self.client.get("/teacher/data-transfer/sample/students")
        self.assertEqual(sample.status_code, 200)
        self.assertIn("Year Group", sample.text)
        self.assertIn("2026-12b", sample.text)

        self._upload(
            "Student ID,First Name,Last Name,E-mail Address,Year Group\n"
            "8c-1,Бат,Болд,bat@example.com,2026-8c\n"
        )
        exported = self.client.get("/teacher/data-transfer/export/students")
        self.assertEqual(exported.status_code, 200)
        self.assertIn("Year Group", exported.text)
        self.assertIn("2026-8c", exported.text)


if __name__ == "__main__":
    unittest.main()
