import io
import os
import sqlite3
import tempfile
import unittest

import cv2
import numpy as np
from fastapi.testclient import TestClient

import app as m


class ProfileAndFaceLoginTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="profile_auth_", dir="/tmp/opencode")
        self.old_db = m.DB_PATH
        self.old_photos = m.UPLOAD_PHOTOS
        m.DB_PATH = os.path.join(self.tmp, "test.db")
        m.UPLOAD_PHOTOS = os.path.join(self.tmp, "photos")
        os.makedirs(m.UPLOAD_PHOTOS, exist_ok=True)
        m.init_db()
        db = sqlite3.connect(m.DB_PATH)
        db.execute(
            "INSERT INTO users (username, password, role, grade, name, surname, student_code, email) "
            "VALUES ('teacher1', 'teach', 'teacher', NULL, 'Багш', 'Т', NULL, 'teacher1@example.com')"
        )
        db.execute(
            "INSERT INTO users (username, password, role, grade, name, surname, student_code, email) "
            "VALUES ('student1', 'oldpass', 'student', '10a', 'Сурагч', 'С', 'ST-1', 'student1@example.com')"
        )
        db.commit()
        db.close()
        self.client = TestClient(m.app, follow_redirects=False)

    def tearDown(self):
        m.DB_PATH = self.old_db
        m.UPLOAD_PHOTOS = self.old_photos

    def _teacher_client(self):
        self.client.cookies.set("user_id", "1")
        return self.client

    def test_pages_require_login(self):
        self.assertIn(self.client.get("/student/profile").status_code, (302, 307))
        self.assertIn(self.client.get("/teacher/students").status_code, (302, 307))
        self.assertEqual(self.client.get("/face-login").status_code, 200)

    def test_student_can_login_with_email(self):
        for identifier in ("student1@example.com", "Student1@Example.com"):
            self.client.cookies.clear()
            response = self.client.post(
                "/login", data={"username": identifier, "password": "oldpass"}
            )
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.headers["location"], "/")
            self.assertEqual(self.client.cookies.get("user_id"), "2")

    def test_student_can_login_with_email_form_field(self):
        response = self.client.post(
            "/login", data={"email": "student1@example.com", "password": "oldpass"}
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["location"], "/")
        self.assertEqual(self.client.cookies.get("user_id"), "2")

    def test_student_can_login_with_non_ascii_email_case_insensitive(self):
        db = sqlite3.connect(m.DB_PATH)
        db.execute(
            "INSERT INTO users (username, password, role, grade, name, surname, student_code, email) "
            "VALUES ('student2', 'unitpass', 'student', '10a', 'Сурагч', 'Х', 'ST-2', 'tserЭн@example.com')"
        )
        db.commit()
        db.close()
        response = self.client.post(
            "/login", data={"username": "tserэн@example.com", "password": "unitpass"}
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["location"], "/")
        self.assertIsNotNone(self.client.cookies.get("user_id"))

    def test_email_login_requires_correct_password(self):
        response = self.client.post(
            "/login", data={"username": "student1@example.com", "password": "wrong"}
        )
        self.assertIn("error=1", response.headers["location"])
        self.assertIsNone(self.client.cookies.get("user_id"))

    def test_teacher_email_login_not_allowed_but_username_still_works(self):
        response = self.client.post(
            "/login", data={"username": "teacher1@example.com", "password": "teach"}
        )
        self.assertIn("error=1", response.headers["location"])
        response = self.client.post(
            "/login", data={"username": "teacher1", "password": "teach"}
        )
        self.assertEqual(response.headers["location"], "/")
        self.assertEqual(self.client.cookies.get("user_id"), "1")

    def test_teacher_can_reset_student_password(self):
        self._teacher_client()
        response = self.client.post(
            "/teacher/students/2/password",
            data={"new_password": "newpass", "confirm_password": "newpass"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn("updated=password", response.headers["location"])
        self.client.cookies.clear()
        self.assertEqual(
            self.client.post("/login", data={"username": "student1", "password": "oldpass"}).status_code,
            302,
        )
        self.assertIn("error=1", self.client.post(
            "/login", data={"username": "student1", "password": "oldpass"}
        ).headers["location"])
        response = self.client.post(
            "/login", data={"username": "student1", "password": "newpass"}
        )
        self.assertEqual(response.status_code, 302)
        self.assertNotIn("error", response.headers["location"])

    def test_teacher_student_list_shows_email(self):
        page = self._teacher_client().get("/teacher/students")
        self.assertEqual(page.status_code, 200)
        self.assertIn("student1@example.com", page.text)
        self.assertIn("Имэйл", page.text)

    def test_student_can_change_own_password(self):
        self.client.cookies.set("user_id", "2")
        response = self.client.post("/student/profile/password", data={
            "current_password": "oldpass",
            "new_password": "myself123",
            "confirm_password": "myself123",
        })
        self.assertEqual(response.status_code, 302)
        self.assertIn("password_saved=1", response.headers["location"])
        self.client.cookies.clear()
        self.assertIn("error=1", self.client.post(
            "/login", data={"username": "student1@example.com", "password": "oldpass"}
        ).headers["location"])
        login = self.client.post(
            "/login", data={"username": "student1@example.com", "password": "myself123"}
        )
        self.assertEqual(login.headers["location"], "/")
        self.assertEqual(self.client.cookies.get("user_id"), "2")

    def test_password_reset_requires_matching_fields(self):
        self._teacher_client()
        response = self.client.post(
            "/teacher/students/2/password",
            data={"new_password": "abc", "confirm_password": "xyz"},
        )
        self.assertIn("error=password", response.headers["location"])

    def test_train_face_without_photo_reports_error(self):
        self._teacher_client()
        response = self.client.post("/teacher/students/2/train-face")
        self.assertIn("error=no_photo", response.headers["location"])

    def test_profile_photo_upload_rejects_blank_image(self):
        self.client.cookies.set("user_id", "2")
        ok, encoded = cv2.imencode(".jpg", np.zeros((64, 64, 3), dtype=np.uint8))
        self.assertTrue(ok)
        response = self.client.post(
            "/student/profile/photo",
            files={"photo": ("blank.jpg", encoded.tobytes(), "image/jpeg")},
        )
        self.assertIn("error=no_face", response.headers["location"])

    def test_profile_photo_upload_without_model_still_saves(self):
        original = m.face_auth_available
        m.face_auth_available = lambda: False
        try:
            self.client.cookies.set("user_id", "2")
            ok, encoded = cv2.imencode(".jpg", np.zeros((64, 64, 3), dtype=np.uint8))
            self.assertTrue(ok)
            response = self.client.post(
                "/student/profile/photo",
                files={"photo": ("portrait.jpg", encoded.tobytes(), "image/jpeg")},
            )
            self.assertIn("saved=1", response.headers["location"])
            db = sqlite3.connect(m.DB_PATH)
            photo = db.execute("SELECT photo_path FROM users WHERE id = 2").fetchone()[0]
            db.close()
            self.assertTrue(photo and os.path.isfile(os.path.join(m.UPLOAD_PHOTOS, photo)))
        finally:
            m.face_auth_available = original

    def test_face_login_without_enrollment_fails(self):
        ok, encoded = cv2.imencode(".jpg", np.zeros((64, 64, 3), dtype=np.uint8))
        self.assertTrue(ok)
        import base64
        data_url = "data:image/jpeg;base64," + base64.b64encode(encoded.tobytes()).decode("ascii")
        response = self.client.post("/login/face", data={"image": data_url})
        self.assertIn("error=nomatch", response.headers["location"])


if __name__ == "__main__":
    unittest.main()
