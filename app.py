import calendar
import csv
import io
import math
import os
import console_utils  # noqa: F401 - configures UTF-8 console output on Windows
import json
import re
import sqlite3
import shutil
import threading
import time
import uuid
from datetime import datetime, date, timedelta
from typing import Optional
from fastapi import FastAPI, Request, Form, File, UploadFile, Depends, HTTPException, status
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from quiz_engine import generate_quiz, score_quiz
from homework_engine import (
    grade_submission,
    grade_fixed_answer,
    clamp_score,
    DEFAULT_MAX_SCORE,
)
import homework_ai
from ib_exam_engine import (
    ALLOWED_CREATIVE_EXTENSIONS,
    CRITERIA as IB_EXAM_CRITERIA,
    IMAGE_EXTENSIONS as IB_IMAGE_EXTENSIONS,
    score_ib_exam,
)
from seven11_engine import (
    build_sample_script,
    criteria_from,
    field_specs,
    generate_exam_data,
    normalize_params,
    score_answers,
)
from face_auth import (
    available as face_auth_available,
    decode_data_url as decode_face_data_url,
    enroll_from_bytes as enroll_faces_from_bytes,
    verify_image as verify_face_image,
)

app = FastAPI(title="Shildeg exam")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_LESSONS = os.path.join(BASE_DIR, "uploads", "lessons")
UPLOAD_IMAGES = os.path.join(BASE_DIR, "uploads", "quiz_images")
UPLOAD_PHOTOS = os.path.join(BASE_DIR, "uploads", "photos")
UPLOAD_CSV = os.path.join(BASE_DIR, "uploads", "data_analysis", "csv")
UPLOAD_DOCX = os.path.join(BASE_DIR, "uploads", "data_analysis", "documents")
UPLOAD_DISCIPLINE = os.path.join(BASE_DIR, "uploads", "discipline")
UPLOAD_IB_EXAM_IMAGE = os.path.join(BASE_DIR, "uploads", "ib_exam", "prompts")
UPLOAD_IB_EXAM_FILES = os.path.join(BASE_DIR, "uploads", "ib_exam", "creative")
UPLOAD_SEVEN11 = os.path.join(BASE_DIR, "uploads", "seven11", "data")
for _upload_dir in (UPLOAD_LESSONS, UPLOAD_IMAGES, UPLOAD_PHOTOS, UPLOAD_CSV, UPLOAD_DOCX,
                    UPLOAD_DISCIPLINE, UPLOAD_IB_EXAM_IMAGE, UPLOAD_IB_EXAM_FILES,
                    UPLOAD_SEVEN11):
    os.makedirs(_upload_dir, exist_ok=True)

templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))

GRADE_OPTIONS = [f"{g}{s}" for g in range(1, 13) for s in ("a", "b", "c")]


def parse_grade(grade: str):
    m = re.fullmatch(r"(\d{1,2})([abc])", (grade or "").strip().lower())
    if not m:
        return None
    n = int(m.group(1))
    if n < 1 or n > 12:
        return None
    return (n, m.group(2))


CRITERION_MAX = 8  # every criterion is an integer 0-8
IB_EXAM_MAX_TOTAL = CRITERION_MAX * 4  # 4 criteria x 8 points = 32
MIDTERM_BANDS = ((5, 1), (9, 2), (14, 3), (18, 4), (23, 5), (27, 6), (32, 7))


def ib_to_100(total_score) -> int:
    """Legacy IB 0-8 -> integer 0-100."""
    try:
        return int(round(float(total_score) / 8.0 * 100.0))
    except (TypeError, ValueError):
        return 0


def ib_exam_to_100(total_score) -> int:
    """A written exam total (0-32) -> integer percentage."""
    try:
        return int(round(float(total_score) / IB_EXAM_MAX_TOTAL * 100.0))
    except (TypeError, ValueError):
        return 0


def midterm_mark(criteria_total) -> int:
    """criteria_total 1-5->1, 6-9->2, 10-14->3, 15-18->4, 19-23->5, 24-27->6, 28-32->7."""
    try:
        total = int(round(float(criteria_total)))
    except (TypeError, ValueError):
        return 0
    if total <= 0:
        return 0
    for upper, mark in MIDTERM_BANDS:
        if total <= upper:
            return mark
    return 7


def mark_to_100(mark) -> int:
    """IB-Midterm-mark 1-7 -> integer 0-100 (mark / 7 * 100)."""
    try:
        return int(round(float(mark) / 7.0 * 100.0))
    except (TypeError, ValueError):
        return 0


def distribute_activity(base: dict, points) -> dict[str, int]:
    """Spread activity points over A-D, lowest criterion first (A->D tie-break).

    Each criterion is filled up to the cap of 8 before the next one is used.
    Example: base A5 B6 C6 D7 with 5 points -> A8 B8 C6 D7.
    """
    additions = {letter: 0 for letter in CRITERION_LETTERS}
    try:
        remaining = max(0, int(points))
    except (TypeError, ValueError):
        return additions
    ordered = sorted(
        CRITERION_LETTERS,
        key=lambda letter: (int(base.get(letter, 0) or 0), CRITERION_LETTERS.index(letter)),
    )
    for letter in ordered:
        if remaining <= 0:
            break
        room = max(0, CRITERION_MAX - int(base.get(letter, 0) or 0))
        add = min(room, remaining)
        if add:
            additions[letter] = add
            remaining -= add
    return additions


def ts_to_datetime(value):
    try:
        return datetime.fromtimestamp(int(value)).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError):
        return ""


templates.env.globals["ib_to_100"] = ib_to_100
templates.env.globals["ib_exam_to_100"] = ib_exam_to_100
templates.env.globals["grade_options"] = GRADE_OPTIONS
templates.env.filters["datetime"] = ts_to_datetime

WEEKDAY_NAMES = ("Даваа", "Мягмар", "Лхагва", "Пүрэв", "Баасан", "Бямба", "Ням")
CRITERION_LETTERS = ("A", "B", "C", "D")


def _round1(value) -> float:
    try:
        return round(float(value), 1)
    except (TypeError, ValueError):
        return 0.0


def _parse_int(value, default: int = 0, minimum: int = 0, maximum: int = 100000) -> int:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, number))


def _form_score(form, name: str, maximum: int) -> tuple[bool, Optional[int]]:
    """(present, value) for a submitted score. A blank value means "reset" (None)."""
    if name not in form:
        return False, None
    raw = str(form.get(name) or "").strip()
    if not raw:
        return True, None
    return True, _parse_int(raw, 0, 0, maximum)


def _safe_upload_name(original, prefix: str, allowed: set[str]) -> str | None:
    name = os.path.basename((original or "").replace("\\", "/"))
    ext = os.path.splitext(name)[1].lower()
    if ext not in allowed:
        return None
    return f"{prefix}_{uuid.uuid4().hex}{ext}"


def _is_upload(value) -> bool:
    return hasattr(value, "filename") and hasattr(value, "file")


def _save_discipline_photo(upload) -> str | None:
    if not _is_upload(upload) or not getattr(upload, "filename", ""):
        return None
    safe = _safe_upload_name(upload.filename, "discipline", {".jpg", ".jpeg", ".png", ".webp", ".gif"})
    if not safe:
        return None
    path = os.path.join(UPLOAD_DISCIPLINE, safe)
    with open(path, "wb") as buf:
        shutil.copyfileobj(upload.file, buf)
    return safe


def _remove_discipline_photo(filename: str | None):
    if not filename:
        return
    try:
        os.remove(os.path.join(UPLOAD_DISCIPLINE, os.path.basename(str(filename))))
    except OSError:
        pass


def _save_ib_exam_upload(upload, prefix: str, directory: str, allowed: set[str],
                         max_bytes: int = 15 * 1024 * 1024) -> tuple[str, str] | None:
    """Save a validated upload; return (safe_name, original_name)."""
    if not _is_upload(upload) or not getattr(upload, "filename", ""):
        return None
    safe = _safe_upload_name(upload.filename, prefix, allowed)
    if not safe:
        return None
    content = upload.file.read(max_bytes + 1)
    if not content or len(content) > max_bytes:
        return None
    with open(os.path.join(directory, safe), "wb") as buf:
        buf.write(content)
    return safe, os.path.basename(upload.filename.replace("\\", "/"))


def _load_json_object(value, default: dict | None = None) -> dict:
    try:
        data = json.loads(value or "{}")
        return data if isinstance(data, dict) else (default or {})
    except (TypeError, ValueError):
        return default or {}


templates.env.globals["from_json"] = _load_json_object
templates.env.filters["from_json"] = _load_json_object


def _parse_date(value: str | None):
    try:
        return datetime.strptime((value or "").strip()[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def _weeks_between(start_date: str, end_date: str) -> int:
    start, end = _parse_date(start_date), _parse_date(end_date)
    if not start or not end or end < start:
        return 0
    return max(1, math.ceil(((end - start).days + 1) / 7))


def _default_school_year() -> tuple[str, int]:
    today = date.today()
    start_year = today.year if today.month >= 9 else today.year - 1
    return f"{start_year}-{start_year + 1}", start_year


# --- CSV IMPORT / EXPORT HELPERS ---
def _csv_response(filename: str, rows: list[list]) -> Response:
    buf = io.StringIO()
    csv.writer(buf).writerows(rows)
    return Response(
        content="\ufeff" + buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _csv_dicts(text: str) -> list[dict]:
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    return [
        {(k or "").strip(): (v or "").strip() for k, v in row.items() if k}
        for row in reader
    ]


def _csv_row_lower(row: dict) -> dict:
    """CSV гарчгийг жижиг үсэгт оруулж, сургуулийн/хуучин форматыг хоёуланг танина."""
    return {str(k or "").strip().lower(): str(v or "").strip() for k, v in row.items() if k}


def _school_csv_grade(value: str):
    """Year Group (жишээ нь 2026-12b) -> ангийн нэр (12b)."""
    match = re.fullmatch(r"\d{4}-(\d{1,2}[a-z])", (value or "").strip().lower())
    if not match:
        return None
    grade = match.group(1)
    return grade if parse_grade(grade) else None


def _csv_gender(value: str) -> str:
    raw = (value or "").strip()
    return {"male": "Эр", "female": "Эм", "m": "Эр", "f": "Эм",
            "эрэгтэй": "Эр", "эмэгтэй": "Эм"}.get(raw.lower(), raw)


# --- DATABASE SETUP (SQLite) ---
DB_PATH = os.path.join(BASE_DIR, "edupath.db")


def _ensure_columns(c: sqlite3.Cursor, table: str, columns: dict[str, str]):
    existing = {row[1] for row in c.execute(f"PRAGMA table_info({table})").fetchall()}
    for name, col_def in columns.items():
        if name not in existing:
            c.execute(f"ALTER TABLE {table} ADD COLUMN {col_def}")


def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    # Хэрэглэгчид (Багш / Сурагч)
    c.execute('''CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT UNIQUE,
        password TEXT,
        role TEXT,
        gemini_api_key TEXT,
        deepseek_api_key TEXT
    )''')
    _ensure_columns(c, "users", {
        "deepseek_api_key": "deepseek_api_key TEXT",
        "grade": "grade TEXT",
        "name": "name TEXT",
        "surname": "surname TEXT",
        "student_code": "student_code TEXT",
        "email": "email TEXT",
        "gender": "gender TEXT",
        "phone": "phone TEXT",
        "instagram": "instagram TEXT",
        "photo_path": "photo_path TEXT",
    })
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_student_code ON users(student_code) WHERE student_code IS NOT NULL")
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email ON users(email) WHERE email IS NOT NULL")
    # Царай таних сургалтын векторууд (зураг биш, зөвхөн SFace онцлог)
    c.execute('''CREATE TABLE IF NOT EXISTS face_encodings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        student_id INTEGER NOT NULL,
        encoding BLOB NOT NULL,
        photo_path TEXT,
        created_at INTEGER
    )''')
    c.execute("CREATE INDEX IF NOT EXISTS idx_face_encodings_student ON face_encodings(student_id)")
    # Хичээлүүд (lesson.html)
    c.execute('''CREATE TABLE IF NOT EXISTS lessons (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT,
        filename TEXT,
        teacher_id INTEGER
    )''')
    # Шалгалтууд
    c.execute('''CREATE TABLE IF NOT EXISTS quizzes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        lesson_id INTEGER,
        title TEXT,
        questions_json TEXT,
        image_path TEXT,
        created_by INTEGER
    )''')
    _ensure_columns(c, "quizzes", {
        "is_active": "is_active INTEGER DEFAULT 1",
        "time_limit_minutes": "time_limit_minutes INTEGER",
    })
    c.execute("UPDATE quizzes SET is_active = 1 WHERE is_active IS NULL")
    c.execute('''CREATE TABLE IF NOT EXISTS quiz_attempts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        quiz_id INTEGER NOT NULL,
        student_id INTEGER NOT NULL,
        started_at INTEGER NOT NULL,
        submitted_at INTEGER,
        UNIQUE(quiz_id, student_id)
    )''')
    # Сурагчийн хариултууд ба IB үнэлгээ
    c.execute('''CREATE TABLE IF NOT EXISTS submissions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        quiz_id INTEGER,
        student_id INTEGER,
        responses_json TEXT,
        evaluation_json TEXT,
        total_score INTEGER
    )''')
    # Гэрийн даалгавар
    c.execute('''CREATE TABLE IF NOT EXISTS homework (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        description TEXT,
        starter_code TEXT,
        max_score INTEGER DEFAULT 10,
        due_date TEXT,
        grade TEXT,
        check_mode TEXT DEFAULT 'recursive',
        check_type TEXT DEFAULT 'tests',
        fixed_answer TEXT,
        created_by INTEGER,
        created_at INTEGER,
        is_active INTEGER DEFAULT 1
    )''')
    _ensure_columns(c, "homework", {
        "check_type": "check_type TEXT DEFAULT 'tests'",
        "fixed_answer": "fixed_answer TEXT",
        "source_url": "source_url TEXT",
        "ib_criteria_json": "ib_criteria_json TEXT",
        "source_excerpt": "source_excerpt TEXT",
        "ai_meta_json": "ai_meta_json TEXT",
    })
    c.execute("UPDATE homework SET check_type = 'tests' WHERE check_type IS NULL OR check_type = ''")
    c.execute('''CREATE TABLE IF NOT EXISTS homework_tests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        homework_id INTEGER NOT NULL,
        name TEXT,
        test_code TEXT NOT NULL
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS homework_submissions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        homework_id INTEGER NOT NULL,
        student_id INTEGER NOT NULL,
        code TEXT,
        status TEXT DEFAULT 'pending',
        score INTEGER,
        max_score INTEGER,
        explanation TEXT,
        test_results_json TEXT,
        submitted_at INTEGER,
        checked_at INTEGER,
        UNIQUE(homework_id, student_id)
    )''')
    _ensure_columns(c, "homework_submissions", {
        "criteria_scores_json": "criteria_scores_json TEXT",
    })
    # Ирц, сахилга бат, урамшуулал
    c.execute('''CREATE TABLE IF NOT EXISTS attendance_config (
        grade TEXT PRIMARY KEY,
        present_score INTEGER DEFAULT 2,
        late_score INTEGER DEFAULT 1,
        absent_score INTEGER DEFAULT 0,
        updated_at INTEGER
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS attendance_records (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        student_id INTEGER NOT NULL,
        grade TEXT,
        date TEXT NOT NULL,
        status TEXT NOT NULL,
        score INTEGER DEFAULT 0,
        note TEXT,
        created_by INTEGER,
        created_at INTEGER,
        UNIQUE(student_id, date)
    )''')
    c.execute(
        "CREATE INDEX IF NOT EXISTS idx_attendance_date_grade ON attendance_records(date, grade)"
    )
    c.execute('''CREATE TABLE IF NOT EXISTS discipline_records (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        student_id INTEGER NOT NULL,
        grade TEXT,
        date TEXT NOT NULL,
        note TEXT,
        score_delta INTEGER NOT NULL DEFAULT 0,
        source TEXT DEFAULT 'manual',
        created_by INTEGER,
        created_at INTEGER
    )''')
    _ensure_columns(c, "discipline_records", {
        "photo_path": "photo_path TEXT",
        "period": "period INTEGER",
    })
    c.execute(
        "CREATE INDEX IF NOT EXISTS idx_discipline_student_date ON discipline_records(student_id, date)"
    )

    # --- Анги, улирал, хичээл, IB Unit Plan, хуваарь, улирлын үнэлгээ ---
    c.execute('''CREATE TABLE IF NOT EXISTS grades (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        level INTEGER NOT NULL,
        section TEXT NOT NULL,
        is_active INTEGER NOT NULL DEFAULT 1,
        created_at INTEGER
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS academic_terms (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        school_year TEXT NOT NULL,
        start_date TEXT NOT NULL,
        end_date TEXT NOT NULL,
        weeks INTEGER NOT NULL DEFAULT 6,
        is_active INTEGER NOT NULL DEFAULT 1,
        created_at INTEGER
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS ib_unit_plans (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        lesson_id INTEGER NOT NULL,
        title TEXT NOT NULL,
        unit_code TEXT,
        description TEXT,
        atl_skills TEXT,
        max_score INTEGER NOT NULL DEFAULT 8,
        created_by INTEGER,
        created_at INTEGER
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS lesson_teachers (
        lesson_id INTEGER NOT NULL,
        teacher_id INTEGER NOT NULL,
        PRIMARY KEY (lesson_id, teacher_id)
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS lesson_grades (
        lesson_id INTEGER NOT NULL,
        grade_id INTEGER NOT NULL,
        PRIMARY KEY (lesson_id, grade_id)
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS lesson_timetables (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        term_id INTEGER NOT NULL,
        lesson_id INTEGER NOT NULL,
        grade_id INTEGER NOT NULL,
        teacher_id INTEGER,
        weekday INTEGER NOT NULL,
        period INTEGER NOT NULL,
        room TEXT,
        created_at INTEGER,
        UNIQUE(term_id, grade_id, weekday, period)
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS term_attendance_config (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        term_id INTEGER NOT NULL,
        grade_id INTEGER NOT NULL,
        lesson_id INTEGER NOT NULL DEFAULT 0,
        total_points INTEGER NOT NULL DEFAULT 30,
        atl_skill TEXT NOT NULL DEFAULT 'self-management',
        updated_at INTEGER,
        UNIQUE(term_id, grade_id, lesson_id)
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS lesson_sessions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        term_id INTEGER NOT NULL,
        lesson_id INTEGER NOT NULL,
        grade_id INTEGER NOT NULL,
        date TEXT NOT NULL,
        topic TEXT,
        created_by INTEGER,
        created_at INTEGER,
        UNIQUE(term_id, lesson_id, grade_id, date)
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS attendance_marks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id INTEGER NOT NULL,
        student_id INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'present',
        points REAL NOT NULL DEFAULT 0,
        note TEXT,
        UNIQUE(session_id, student_id)
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS criteria_scores (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id INTEGER NOT NULL,
        student_id INTEGER NOT NULL,
        unit_plan_id INTEGER,
        criterion TEXT NOT NULL,
        score REAL NOT NULL DEFAULT 0,
        note TEXT,
        updated_by INTEGER,
        updated_at INTEGER,
        UNIQUE(session_id, student_id, criterion)
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS lesson_conduct_records (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id INTEGER NOT NULL,
        student_id INTEGER NOT NULL,
        points REAL NOT NULL DEFAULT 0,
        note TEXT,
        created_by INTEGER,
        created_at INTEGER
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS data_analysis_assignments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        term_id INTEGER NOT NULL,
        lesson_id INTEGER NOT NULL,
        grade_id INTEGER NOT NULL,
        unit_plan_id INTEGER,
        title TEXT NOT NULL,
        description TEXT,
        max_score INTEGER NOT NULL DEFAULT 20,
        csv_path TEXT,
        due_date TEXT,
        provider TEXT NOT NULL DEFAULT 'gemini',
        model TEXT,
        created_by INTEGER,
        created_at INTEGER,
        is_active INTEGER NOT NULL DEFAULT 1
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS data_analysis_submissions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        assignment_id INTEGER NOT NULL,
        student_id INTEGER NOT NULL,
        docx_path TEXT NOT NULL,
        file_name TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        score REAL,
        ib_score REAL,
        criteria_json TEXT,
        feedback TEXT,
        error TEXT,
        submitted_at INTEGER,
        graded_at INTEGER,
        UNIQUE(assignment_id, student_id)
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS term_grade_overrides (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        term_id INTEGER NOT NULL,
        student_id INTEGER NOT NULL,
        lesson_id INTEGER NOT NULL DEFAULT 0,
        final_100 INTEGER,
        ib_score INTEGER,
        criteria_total INTEGER,
        criteria_a INTEGER,
        criteria_b INTEGER,
        criteria_c INTEGER,
        criteria_d INTEGER,
        activity_a INTEGER,
        activity_b INTEGER,
        activity_c INTEGER,
        activity_d INTEGER,
        note TEXT,
        updated_by INTEGER,
        updated_at INTEGER,
        UNIQUE(term_id, student_id, lesson_id)
    )''')
    _ensure_columns(c, "term_grade_overrides", {
        "criteria_total": "criteria_total INTEGER",
        "criteria_a": "criteria_a INTEGER",
        "criteria_b": "criteria_b INTEGER",
        "criteria_c": "criteria_c INTEGER",
        "criteria_d": "criteria_d INTEGER",
        "activity_a": "activity_a INTEGER",
        "activity_b": "activity_b INTEGER",
        "activity_c": "activity_c INTEGER",
        "activity_d": "activity_d INTEGER",
    })
    # Бичих шалгалт (4 хэсэг, A-D шалгуур тус бүр 8 оноо)
    c.execute('''CREATE TABLE IF NOT EXISTS ib_exams (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        description TEXT,
        grade TEXT,
        lesson_id INTEGER,
        prompt_image_path TEXT,
        dictation_text TEXT,
        time_limit_minutes INTEGER NOT NULL DEFAULT 30,
        translation_check INTEGER NOT NULL DEFAULT 0,
        b_no_paste INTEGER NOT NULL DEFAULT 0,
        allow_retake INTEGER NOT NULL DEFAULT 0,
        is_active INTEGER NOT NULL DEFAULT 1,
        created_by INTEGER,
        created_at INTEGER,
        updated_at INTEGER
    )''')
    _ensure_columns(c, "ib_exams", {
        "b_no_paste": "b_no_paste INTEGER NOT NULL DEFAULT 0",
        "allow_retake": "allow_retake INTEGER NOT NULL DEFAULT 0",
    })
    c.execute('''CREATE TABLE IF NOT EXISTS ib_exam_submissions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        exam_id INTEGER NOT NULL,
        student_id INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'in_progress',
        answers_json TEXT NOT NULL DEFAULT '{}',
        criteria_json TEXT,
        total_score INTEGER,
        ib_score REAL,
        feedback_json TEXT,
        started_at INTEGER,
        submitted_at INTEGER,
        timed_out INTEGER NOT NULL DEFAULT 0,
        manual_note TEXT,
        graded_at INTEGER,
        UNIQUE(exam_id, student_id)
    )''')
    # Seven11 борлуулалтын өгөгдлийн шинжилгээ — зөв хариултыг үүсгэх үед хадгална.
    c.execute('''CREATE TABLE IF NOT EXISTS seven11_exams (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        description TEXT,
        grade TEXT,
        lesson_id INTEGER,
        branch_count INTEGER NOT NULL DEFAULT 8,
        company_count INTEGER NOT NULL DEFAULT 4,
        product_count INTEGER NOT NULL DEFAULT 4,
        row_count INTEGER NOT NULL DEFAULT 3000,
        price_min INTEGER NOT NULL DEFAULT 5000,
        price_max INTEGER NOT NULL DEFAULT 50000,
        tax_rate INTEGER NOT NULL DEFAULT 15,
        mistakes_allowed INTEGER NOT NULL DEFAULT 2,
        time_limit_minutes INTEGER NOT NULL DEFAULT 60,
        allow_script INTEGER NOT NULL DEFAULT 1,
        csv_path TEXT,
        correct_json TEXT NOT NULL DEFAULT '{}',
        is_active INTEGER NOT NULL DEFAULT 1,
        created_by INTEGER,
        created_at INTEGER,
        updated_at INTEGER
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS seven11_submissions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        exam_id INTEGER NOT NULL,
        student_id INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'in_progress',
        answers_json TEXT NOT NULL DEFAULT '{}',
        attempts_json TEXT NOT NULL DEFAULT '[]',
        wrong_count INTEGER NOT NULL DEFAULT 0,
        best_accuracy INTEGER NOT NULL DEFAULT 0,
        downloads_json TEXT NOT NULL DEFAULT '{}',
        criteria_json TEXT,
        total_score INTEGER,
        ib_score REAL,
        feedback_json TEXT,
        started_at INTEGER,
        submitted_at INTEGER,
        graded_at INTEGER,
        UNIQUE(exam_id, student_id)
    )''')
    _ensure_columns(c, "seven11_exams", {
        "allow_script": "allow_script INTEGER NOT NULL DEFAULT 1",
        "correct_json": "correct_json TEXT NOT NULL DEFAULT '{}'",
    })
    for index_sql in (
        "CREATE INDEX IF NOT EXISTS idx_seven11_sub_exam ON seven11_submissions(exam_id)",
        "CREATE INDEX IF NOT EXISTS idx_ib_exam_submissions_exam ON ib_exam_submissions(exam_id)",
        "CREATE INDEX IF NOT EXISTS idx_lesson_timetables_term ON lesson_timetables(term_id)",
        "CREATE INDEX IF NOT EXISTS idx_lesson_sessions_term ON lesson_sessions(term_id, lesson_id, grade_id)",
        "CREATE INDEX IF NOT EXISTS idx_attendance_marks_session ON attendance_marks(session_id)",
        "CREATE INDEX IF NOT EXISTS idx_criteria_scores_session ON criteria_scores(session_id, student_id)",
        "CREATE INDEX IF NOT EXISTS idx_da_submissions_assignment ON data_analysis_submissions(assignment_id)",
    ):
        c.execute(index_sql)

    now = int(time.time())
    for level in range(1, 13):
        for section in ("a", "b", "c"):
            c.execute(
                "INSERT OR IGNORE INTO grades (name, level, section, is_active, created_at) VALUES (?, ?, ?, 1, ?)",
                (f"{level}{section}", level, section, now),
            )
    c.execute("SELECT COUNT(*) FROM academic_terms")
    if c.fetchone()[0] == 0:
        school_year, start_year = _default_school_year()
        default_terms = (
            ("1-р улирал", f"{start_year}-09-01", f"{start_year}-10-31"),
            ("2-р улирал", f"{start_year}-11-01", f"{start_year}-12-31"),
            ("3-р улирал", f"{start_year+1}-01-10", f"{start_year+1}-03-15"),
            ("4-р улирал", f"{start_year+1}-03-16", f"{start_year+1}-05-31"),
        )
        for name, start, end in default_terms:
            c.execute(
                "INSERT INTO academic_terms (name, school_year, start_date, end_date, weeks, is_active, created_at) VALUES (?, ?, ?, ?, ?, 1, ?)",
                (name, school_year, start, end, _weeks_between(start, end), now),
            )
    # Students can log in immediately with the shared default password and then
    # change it themselves; only untouched legacy defaults are migrated.
    c.execute(
        """UPDATE users SET password = 'user123'
           WHERE role = 'student' AND (password = 'student123' OR password IS NULL OR password = '')"""
    )
    conn.commit()
    conn.close()

init_db()

def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()

# --- AUTH HELPERS (Cookie-based session) ---
def get_current_user(request: Request, db: sqlite3.Connection = Depends(get_db)):
    user_id = request.cookies.get("user_id")
    if not user_id:
        return None
    c = db.cursor()
    c.execute("SELECT * FROM users WHERE id = ?", (user_id,))
    return c.fetchone()


# --- IB TERM GRADING HELPERS ---
def _all_grades(db: sqlite3.Connection) -> list[dict]:
    return [dict(row) for row in db.execute(
        "SELECT * FROM grades ORDER BY level, section"
    ).fetchall()]


def _all_terms(db: sqlite3.Connection) -> list[dict]:
    return [dict(row) for row in db.execute(
        "SELECT * FROM academic_terms ORDER BY start_date, id"
    ).fetchall()]


def _grade_name(db: sqlite3.Connection, grade_id: int) -> str:
    row = db.execute("SELECT name FROM grades WHERE id = ?", (grade_id,)).fetchone()
    return row["name"] if row else ""


def _grade_id_by_name(db: sqlite3.Connection, name: str) -> Optional[int]:
    row = db.execute("SELECT id FROM grades WHERE lower(name) = lower(?)", (name or "",)).fetchone()
    return row["id"] if row else None


def _students_for_grade_name(db: sqlite3.Connection, name: str) -> list[dict]:
    return [dict(row) for row in db.execute(
        "SELECT * FROM users WHERE role = 'student' AND lower(grade) = lower(?) ORDER BY surname, name, id",
        (name or "",),
    ).fetchall()]


def _visible_lessons_for_student(db: sqlite3.Connection, grade_name: str) -> list[dict]:
    return [dict(row) for row in db.execute(
        """SELECT l.* FROM lessons l
           WHERE EXISTS (
               SELECT 1 FROM lesson_grades lg JOIN grades g ON g.id = lg.grade_id
               WHERE lg.lesson_id = l.id AND lower(g.name) = lower(?)
           )
           OR NOT EXISTS (SELECT 1 FROM lesson_grades lg WHERE lg.lesson_id = l.id)
           ORDER BY l.id DESC""",
        (grade_name or "",),
    ).fetchall()]


def _attendance_setting(db: sqlite3.Connection, term_id: int, grade_id: int,
                        lesson_id: int = 0) -> dict:
    row = db.execute(
        """SELECT * FROM term_attendance_config
           WHERE term_id = ? AND grade_id = ? AND lesson_id = ?""",
        (term_id, grade_id, lesson_id),
    ).fetchone()
    if not row and lesson_id:
        row = db.execute(
            """SELECT * FROM term_attendance_config
               WHERE term_id = ? AND grade_id = ? AND lesson_id = 0""",
            (term_id, grade_id),
        ).fetchone()
    term = db.execute("SELECT weeks FROM academic_terms WHERE id = ?", (term_id,)).fetchone()
    weeks = max(1, int(term["weeks"] if term else 1))
    total = max(1, int(row["total_points"] if row else 30))
    return {
        "total_points": total,
        "atl_skill": (row["atl_skill"] if row else "self-management") or "self-management",
        "weeks": weeks,
        "per_day": round(total / weeks, 2),
        "ib_per_day": round(total / weeks / total * 8, 2),
        "configured": bool(row),
    }


def _session_ids(db: sqlite3.Connection, term_id: int, lesson_id: int, grade_id: int) -> list[int]:
    return [row["id"] for row in db.execute(
        "SELECT id FROM lesson_sessions WHERE term_id = ? AND lesson_id = ? AND grade_id = ?",
        (term_id, lesson_id, grade_id),
    ).fetchall()]


def _term_grade_breakdown(db: sqlite3.Connection, term_id: int, student_id: int,
                          lesson_id: int, grade_id: int, apply_override: bool = True) -> dict:
    """Term grade built from the term's written and data-analysis exams.

    Every exam criterion is an integer 0-8. The exam with the highest total
    score becomes the term's base criteria (the best exam, not the average).
    Discipline deductions come off D; activity points (positive discipline
    records) are then spread over A-D, lowest criterion first with an
    alphabetical tie-break, capped at 8. Outputs: criteria_total (0-32),
    IB-Midterm-mark (1-7 bands), and that mark converted to an integer 0-100
    score.

    ``apply_override=False`` returns the automatically computed grade only,
    ignoring any teacher override. Legacy overrides created by the old
    average-every-exam save flow are detected and ignored/repaired here.
    """
    term = db.execute("SELECT start_date, end_date FROM academic_terms WHERE id = ?", (term_id,)).fetchone()
    term_start = (term["start_date"] if term else "") or "0000-01-01"
    term_end = (term["end_date"] if term else "") or "9999-12-31"
    grade_name = _grade_name(db, grade_id)

    exam_rows = db.execute(
        """SELECT e.id AS exam_id, e.title, s.criteria_json, s.total_score, s.ib_score
           FROM ib_exam_submissions s
           JOIN ib_exams e ON e.id = s.exam_id
           WHERE s.student_id = ?
             AND s.status IN ('submitted', 'graded')
             AND s.submitted_at IS NOT NULL
             AND date(s.submitted_at, 'unixepoch') >= ? AND date(s.submitted_at, 'unixepoch') <= ?
             AND (e.lesson_id IS NULL OR e.lesson_id = 0 OR e.lesson_id = ?)
             AND (e.grade IS NULL OR e.grade = '' OR lower(e.grade) = lower(?))
           ORDER BY s.submitted_at, s.id""",
        (student_id, term_start, term_end, lesson_id, grade_name),
    ).fetchall()

    exams = []
    for row in exam_rows:
        saved = _load_json_object(row["criteria_json"])
        per_exam = {}
        for letter in CRITERION_LETTERS:
            try:
                points = max(0, min(CRITERION_MAX, int(round(float(saved.get(letter, 0) or 0)))))
            except (TypeError, ValueError):
                points = 0
            per_exam[letter] = points
        exams.append({
            "id": row["exam_id"], "title": row["title"], "kind": "ib",
            "criteria": per_exam, "total": sum(per_exam.values()),
        })

    seven11_rows = db.execute(
        """SELECT e.id AS exam_id, e.title, s.criteria_json, s.total_score, s.ib_score
           FROM seven11_submissions s
           JOIN seven11_exams e ON e.id = s.exam_id
           WHERE s.student_id = ?
             AND s.status = 'graded'
             AND s.submitted_at IS NOT NULL
             AND date(s.submitted_at, 'unixepoch') >= ? AND date(s.submitted_at, 'unixepoch') <= ?
             AND (e.lesson_id IS NULL OR e.lesson_id = 0 OR e.lesson_id = ?)
             AND (e.grade IS NULL OR e.grade = '' OR lower(e.grade) = lower(?))
           ORDER BY s.submitted_at, s.id""",
        (student_id, term_start, term_end, lesson_id, grade_name),
    ).fetchall()
    seven11_exams = []
    for row in seven11_rows:
        saved = _load_json_object(row["criteria_json"])
        per_exam = {}
        for letter in CRITERION_LETTERS:
            try:
                points = max(0, min(CRITERION_MAX, int(round(float(saved.get(letter, 0) or 0)))))
            except (TypeError, ValueError):
                points = 0
            per_exam[letter] = points
        total_score = sum(per_exam.values())
        mark = midterm_mark(total_score)
        seven11_exams.append({
            "id": row["exam_id"], "title": row["title"], "kind": "seven11",
            "criteria": per_exam, "total": total_score,
            "ib": mark, "final_100": mark_to_100(mark),
        })

    ib_exam_count = len(exams)
    seven11_exam_count = len(seven11_exams)
    exam_count = ib_exam_count + seven11_exam_count
    # The term grade comes from the best exam (highest criteria_total), not the average.
    ib_best = max(exams, key=lambda e: e["total"]) if exams else None
    seven11_best = max(seven11_exams, key=lambda e: e["total"]) if seven11_exams else None
    best_candidates = [exam for exam in (ib_best, seven11_best) if exam]
    best_exam = max(best_candidates, key=lambda e: e["total"]) if best_candidates else None
    criteria_best = (
        dict(best_exam["criteria"]) if best_exam
        else {letter: 0 for letter in CRITERION_LETTERS}
    )
    criteria_avg = dict(criteria_best)
    ib_avg_total = int(round(sum(e["total"] for e in exams) / ib_exam_count)) if ib_exam_count else 0
    seven11_avg_total = (int(round(sum(e["total"] for e in seven11_exams) / seven11_exam_count))
                         if seven11_exam_count else 0)
    ib_best_total = ib_best["total"] if ib_best else 0
    seven11_best_total = seven11_best["total"] if seven11_best else 0
    ib_component = {
        "count": ib_exam_count, "avg_total": ib_avg_total, "best_total": ib_best_total,
        "ib": midterm_mark(ib_best_total), "final_100": mark_to_100(midterm_mark(ib_best_total)),
        "best_title": ib_best["title"] if ib_best else "",
    }
    seven11_component = {
        "count": seven11_exam_count, "avg_total": seven11_avg_total,
        "best_total": seven11_best_total,
        "ib": midterm_mark(seven11_best_total),
        "final_100": mark_to_100(midterm_mark(seven11_best_total)),
        "best_title": seven11_best["title"] if seven11_best else "",
    }

    # Old versions saved the averaged term grade as a full override on every save.
    # Keep the old average around so those legacy rows can be detected and repaired.
    all_exams = exams + seven11_exams
    legacy_criteria = {
        letter: (int(round(sum(e["criteria"][letter] for e in all_exams) / exam_count))
                 if exam_count else 0)
        for letter in CRITERION_LETTERS
    }
    legacy_total = sum(legacy_criteria.values())
    legacy_mark = midterm_mark(legacy_total)
    legacy_100 = mark_to_100(legacy_mark)

    # Discipline evidence inside the term. Attendance-generated records are excluded.
    evidence_rows = db.execute(
        """SELECT dr.*, u.name AS student_name, u.surname AS student_surname,
                  t.name AS teacher_name, t.surname AS teacher_surname
           FROM discipline_records dr
           JOIN users u ON u.id = dr.student_id
           LEFT JOIN users t ON t.id = dr.created_by
           WHERE dr.student_id = ? AND lower(COALESCE(dr.grade, '')) = lower(?)
             AND dr.date >= ? AND dr.date <= ?
             AND COALESCE(dr.source, '') != 'attendance'
           ORDER BY dr.date, dr.id""",
        (student_id, grade_name, term_start, term_end),
    ).fetchall()
    evidence = [dict(row) for row in evidence_rows]
    penalty_raw = sum(abs(int(row["score_delta"] or 0)) for row in evidence_rows
                      if int(row["score_delta"] or 0) < 0)
    activity_raw = sum(int(row["score_delta"] or 0) for row in evidence_rows
                       if int(row["score_delta"] or 0) > 0)

    sessions = _session_ids(db, term_id, lesson_id, grade_id)
    placeholders = ",".join("?" for _ in sessions) or "NULL"
    conduct_points = db.execute(
        f"SELECT COALESCE(SUM(points), 0) FROM lesson_conduct_records "
        f"WHERE session_id IN ({placeholders}) AND student_id = ?",
        (*sessions, student_id),
    ).fetchone()[0] or 0
    conduct_points = _round1(conduct_points)
    d_deduction = min(CRITERION_MAX, int(penalty_raw + max(0, -conduct_points)))
    activity_points = int(activity_raw + max(0, conduct_points))

    d_before = criteria_best["D"]
    base = dict(criteria_avg)
    base["D"] = max(0, d_before - d_deduction)
    activity_additions = distribute_activity(base, activity_points)
    criteria_final = {
        letter: base[letter] + activity_additions[letter] for letter in CRITERION_LETTERS
    }
    criteria_total = sum(criteria_final.values())
    computed_mark = midterm_mark(criteria_total)
    computed_100 = mark_to_100(computed_mark)

    override = None
    if apply_override:
        row = db.execute(
            "SELECT * FROM term_grade_overrides WHERE term_id = ? AND student_id = ? AND lesson_id = ?",
            (term_id, student_id, lesson_id),
        ).fetchone()
        override = dict(row) if row else None
    overridden = False
    override_note = ""
    legacy_override_ignored = False
    override_derived_stale = False
    if override:
        note = (override["note"] or "").strip()
        crit_columns = {
            letter: override[f"criteria_{letter.lower()}"] for letter in CRITERION_LETTERS
        }
        act_columns = {
            letter: override[f"activity_{letter.lower()}"] for letter in CRITERION_LETTERS
        }
        derived_columns = (
            override["criteria_total"], override["ib_score"], override["final_100"]
        )
        fully_set = (
            exam_count > 0 and not note
            and all(value is not None for value in crit_columns.values())
            and all(value is not None for value in act_columns.values())
            and all(value is not None for value in derived_columns)
        )
        if fully_set:
            crit = {letter: int(crit_columns[letter]) for letter in CRITERION_LETTERS}
            stored_total, stored_mark, stored_100 = (int(value) for value in derived_columns)
            matches_legacy = all(
                crit[letter] == legacy_criteria[letter] for letter in CRITERION_LETTERS
            )
            derived_consistent = (
                stored_total == sum(crit.values())
                and stored_mark == midterm_mark(stored_total)
                and stored_100 == mark_to_100(stored_mark)
            )
            derived_is_legacy = (
                stored_total == legacy_total
                and stored_mark == legacy_mark
                and stored_100 == legacy_100
            )
            if matches_legacy and derived_consistent:
                # Pure snapshot of the old averaged grade: ignore it.
                override = None
                legacy_override_ignored = True
            elif not matches_legacy and derived_is_legacy:
                # Only criteria were edited previously; stored total/mark/100 are
                # stale auto values, so recalculate them from the criteria.
                override["criteria_total"] = None
                override["ib_score"] = None
                override["final_100"] = None
                override_derived_stale = True
        if override:
            override_note = (override["note"] or "")
            for letter in CRITERION_LETTERS:
                value = override[f"criteria_{letter.lower()}"]
                if value is not None:
                    criteria_final[letter] = max(0, min(CRITERION_MAX, int(value)))
                    overridden = True
                extra = override[f"activity_{letter.lower()}"]
                if extra is not None:
                    activity_additions[letter] = max(0, min(CRITERION_MAX, int(extra)))
                    overridden = True
            if override["criteria_total"] is not None:
                criteria_total = max(0, min(IB_EXAM_MAX_TOTAL, int(override["criteria_total"])))
                overridden = True
            else:
                criteria_total = sum(criteria_final.values())
            if override["ib_score"] is not None:
                final_mark = max(0, min(7, int(override["ib_score"])))
                overridden = True
            else:
                final_mark = midterm_mark(criteria_total)
            if override["final_100"] is not None:
                final_100 = max(0, min(100, int(override["final_100"])))
                overridden = True
            else:
                final_100 = mark_to_100(final_mark)
    if override is None:
        final_mark, final_100 = computed_mark, computed_100

    return {
        "sessions": len(sessions),
        "exam_count": exam_count,
        "exams": exams,
        "ib_exam_count": ib_exam_count,
        "seven11_exam_count": seven11_exam_count,
        "ib_component": ib_component,
        "seven11_component": seven11_component,
        "seven11_exams": seven11_exams,
        "best_exam": best_exam,
        "best_exam_id": best_exam["id"] if best_exam else None,
        "best_exam_title": best_exam["title"] if best_exam else "",
        "best_exam_total": best_exam["total"] if best_exam else 0,
        "best_exam_kind": best_exam["kind"] if best_exam else "",
        "criteria_avg": criteria_avg,
        "criteria_best": criteria_best,
        "criteria_base": base,
        "criteria_final": criteria_final,
        "activity_additions": activity_additions,
        "activity_total": sum(activity_additions.values()),
        "criteria_letters": CRITERION_LETTERS,
        "criterion_max": CRITERION_MAX,
        "d_before": d_before,
        "d_deduction": d_deduction,
        "d_bonus": activity_points,
        "d_adjust": base["D"] - d_before,
        "activity_points": activity_points,
        "conduct_points": conduct_points,
        "penalty_records": evidence,
        "criteria_total": criteria_total,
        "exam_total": criteria_total,
        "computed_mark": computed_mark,
        "computed_100": computed_100,
        "exam_100": computed_100,
        "exam_ib": computed_mark,
        "final_mark": final_mark,
        "final_ib": final_mark,
        "final_100": final_100,
        "overridden": overridden,
        "override_note": override_note,
        "legacy_override_ignored": legacy_override_ignored,
        "override_derived_stale": override_derived_stale,
    }


def _generate_sessions(db: sqlite3.Connection, term_id: int, created_by: int) -> int:
    term = db.execute("SELECT * FROM academic_terms WHERE id = ?", (term_id,)).fetchone()
    if not term:
        return 0
    start, end = _parse_date(term["start_date"]), _parse_date(term["end_date"])
    if not start or not end or end < start:
        return 0
    slots = db.execute(
        "SELECT * FROM lesson_timetables WHERE term_id = ? ORDER BY id", (term_id,)
    ).fetchall()
    created = 0
    for slot in slots:
        offset = (int(slot["weekday"]) - start.weekday()) % 7
        first = start + timedelta(days=offset)
        current = first
        while current <= end:
            cur = current.isoformat()
            exists = db.execute(
                """SELECT 1 FROM lesson_sessions
                   WHERE term_id = ? AND lesson_id = ? AND grade_id = ? AND date = ?""",
                (term_id, slot["lesson_id"], slot["grade_id"], cur),
            ).fetchone()
            if not exists:
                db.execute(
                    """INSERT INTO lesson_sessions
                       (term_id, lesson_id, grade_id, date, topic, created_by, created_at)
                       VALUES (?, ?, ?, ?, NULL, ?, ?)""",
                    (term_id, slot["lesson_id"], slot["grade_id"], cur, created_by, int(time.time())),
                )
                created += 1
            current += timedelta(days=7)
    db.commit()
    return created


# --- ROUTES ---

@app.get("/", response_class=HTMLResponse)
def index(request: Request, user: dict = Depends(get_current_user)):
    if not user:
        return RedirectResponse(url="/login")
    if user["role"] == "teacher":
        return RedirectResponse(url="/teacher")
    return RedirectResponse(url="/student")

@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return templates.TemplateResponse(request=request, name="login.html")

@app.post("/register")
async def register(
    grade: str = Form(...),
    name: str = Form(...),
    surname: str = Form(...),
    student_code: str = Form(...),
    email: str = Form(...),
    gender: str = Form(...),
    phone: str = Form(...),
    instagram: str = Form(""),
    password: str = Form(...),
    photo: UploadFile = File(...),
    db: sqlite3.Connection = Depends(get_db),
):
    grade_norm = (grade or "").strip().lower()
    if not parse_grade(grade_norm):
        return RedirectResponse(url="/login?error=invalid_grade", status_code=status.HTTP_302_FOUND)
    name = name.strip()
    surname = surname.strip()
    student_code = student_code.strip()
    email = email.strip().lower()
    gender = gender.strip()
    phone = phone.strip()
    instagram = (instagram or "").strip()
    if not all([name, surname, student_code, email, gender, phone, password]):
        return RedirectResponse(url="/login?error=missing_fields", status_code=status.HTTP_302_FOUND)
    if not photo or not photo.filename:
        return RedirectResponse(url="/login?error=photo_required", status_code=status.HTTP_302_FOUND)

    ext = os.path.splitext(photo.filename)[1].lower()
    if ext not in {".jpg", ".jpeg", ".png", ".webp"}:
        return RedirectResponse(url="/login?error=invalid_photo", status_code=status.HTTP_302_FOUND)
    safe_photo = f"{uuid.uuid4().hex}{ext}"
    photo_path = os.path.join(UPLOAD_PHOTOS, safe_photo)
    with open(photo_path, "wb") as buf:
        shutil.copyfileobj(photo.file, buf)

    c = db.cursor()
    try:
        c.execute(
            """INSERT INTO users (username, password, role, grade, name, surname, student_code, email, gender, phone, instagram, photo_path)
               VALUES (?, ?, 'student', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (student_code, password, grade_norm, name, surname, student_code, email, gender, phone, instagram or None, safe_photo),
        )
        db.commit()
    except sqlite3.IntegrityError:
        try:
            os.remove(photo_path)
        except OSError:
            pass
        return RedirectResponse(url="/login?error=exists", status_code=status.HTTP_302_FOUND)
    return RedirectResponse(url="/login?registered=1", status_code=status.HTTP_302_FOUND)


@app.post("/register/teacher")
def register_teacher(
    username: str = Form(...),
    password: str = Form(...),
    db: sqlite3.Connection = Depends(get_db),
):
    c = db.cursor()
    try:
        c.execute("INSERT INTO users (username, password, role) VALUES (?, ?, 'teacher')", (username.strip(), password))
        db.commit()
    except sqlite3.IntegrityError:
        return RedirectResponse(url="/login?error=exists", status_code=status.HTTP_302_FOUND)
    return RedirectResponse(url="/login?registered=1", status_code=status.HTTP_302_FOUND)

@app.post("/login")
def login(
    username: str = Form(""),
    password: str = Form(...),
    email: str = Form(""),
    db: sqlite3.Connection = Depends(get_db)
):
    identifier = (username or email or "").strip()
    c = db.cursor()
    c.execute("SELECT * FROM users WHERE username = ? AND password = ?", (identifier, password))
    user = c.fetchone()
    # Сурагчид имэйл хаягаар (мөн нэр/кодоор) нэвтрэх боломжтой.
    # SQLite-ийн lower() зөвхөн ASCII-г буулгадаг тул таарлыг Python дээр хийнэ.
    if not user and identifier:
        needle = identifier.casefold()
        for row in c.execute(
            "SELECT * FROM users WHERE password = ? AND role = 'student'", (password,)
        ).fetchall():
            candidates = (
                (row["email"] or "").strip().casefold(),
                (row["username"] or "").strip().casefold(),
                (row["student_code"] or "").strip().casefold(),
            )
            if needle in candidates:
                user = row
                break
    if not user:
        return RedirectResponse(url="/login?error=1", status_code=status.HTTP_302_FOUND)
    response = RedirectResponse(url="/", status_code=status.HTTP_302_FOUND)
    response.set_cookie(key="user_id", value=str(user["id"]), httponly=True)
    return response

@app.get("/logout")
def logout():
    response = RedirectResponse(url="/login")
    response.delete_cookie("user_id")
    return response


# --- PROFILE PHOTO, TEACHER PASSWORD RESET, FACE LOGIN ---

def _train_student_face(db: sqlite3.Connection, student_id: int) -> tuple[bool, str]:
    """(Re)build face features for one student from their profile photo."""
    if not face_auth_available():
        return False, "unavailable"
    row = db.execute(
        "SELECT photo_path FROM users WHERE id = ? AND role = 'student'", (student_id,)
    ).fetchone()
    if not row:
        return False, "missing"
    photo = row["photo_path"] or ""
    if not photo:
        return False, "no_photo"
    path = os.path.join(UPLOAD_PHOTOS, os.path.basename(photo))
    if not os.path.isfile(path):
        return False, "no_photo"
    with open(path, "rb") as buf:
        features = enroll_faces_from_bytes(buf.read())
    if not features:
        return False, "face_not_found"
    if len(features) > 1:
        return False, "multiple_faces"
    db.execute("DELETE FROM face_encodings WHERE student_id = ?", (student_id,))
    db.execute(
        """INSERT INTO face_encodings (student_id, encoding, photo_path, created_at)
           VALUES (?, ?, ?, ?)""",
        (student_id, features[0], photo, int(time.time())),
    )
    db.commit()
    return True, "ok"


@app.get("/student/profile", response_class=HTMLResponse)
def student_profile_page(request: Request, user: dict = Depends(get_current_user),
                         db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "student":
        return RedirectResponse("/login")
    trained = db.execute(
        "SELECT COUNT(*) FROM face_encodings WHERE student_id = ?", (user["id"],)
    ).fetchone()[0]
    return templates.TemplateResponse(
        request=request,
        name="student_profile.html",
        context={
            "user": user,
            "trained_count": trained,
            "face_ready": face_auth_available(),
        },
    )


@app.post("/student/profile/photo")
async def student_profile_photo(photo: UploadFile = File(...),
                                user: dict = Depends(get_current_user),
                                db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "student":
        raise HTTPException(status_code=403)
    safe = _safe_upload_name(getattr(photo, "filename", ""), "profile",
                             {".jpg", ".jpeg", ".png", ".webp"})
    if not safe:
        return RedirectResponse("/student/profile?error=invalid_photo", status_code=302)
    content = photo.file.read(8 * 1024 * 1024 + 1)
    if not content or len(content) > 8 * 1024 * 1024:
        return RedirectResponse("/student/profile?error=invalid_photo", status_code=302)
    if face_auth_available() and len(enroll_faces_from_bytes(content)) != 1:
        # The photo must contain exactly one clear face for camera login.
        return RedirectResponse("/student/profile?error=no_face", status_code=302)

    path = os.path.join(UPLOAD_PHOTOS, safe)
    with open(path, "wb") as buf:
        buf.write(content)
    old_photo = user["photo_path"]
    db.execute("UPDATE users SET photo_path = ? WHERE id = ?", (safe, user["id"]))
    db.execute("DELETE FROM face_encodings WHERE student_id = ?", (user["id"],))
    db.commit()
    if old_photo and old_photo != safe and "/" not in old_photo and "\\" not in old_photo:
        try:
            os.remove(os.path.join(UPLOAD_PHOTOS, old_photo))
        except OSError:
            pass
    return RedirectResponse("/student/profile?saved=1", status_code=302)


@app.post("/student/profile/password")
async def student_profile_password(request: Request, user: dict = Depends(get_current_user),
                                   db: sqlite3.Connection = Depends(get_db)):
    """Let a student replace the shared default password without teacher help."""
    if not user or user["role"] != "student":
        raise HTTPException(status_code=403)
    form = await request.form()
    current = str(form.get("current_password") or "")
    new_password = str(form.get("new_password") or "").strip()
    confirm = str(form.get("confirm_password") or "").strip()
    if current != (user["password"] or ""):
        return RedirectResponse("/student/profile?error=password_current", status_code=302)
    if len(new_password) < 4 or new_password != confirm:
        return RedirectResponse("/student/profile?error=password", status_code=302)
    db.execute("UPDATE users SET password = ? WHERE id = ?", (new_password, user["id"]))
    db.commit()
    return RedirectResponse("/student/profile?password_saved=1", status_code=302)


@app.get("/teacher/students", response_class=HTMLResponse)
def teacher_students_page(request: Request, grade: str = "",
                          user: dict = Depends(get_current_user),
                          db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    grade = (grade or "").strip().lower()
    rows = db.execute(
        """SELECT id, username, grade, name, surname, student_code, email, photo_path
           FROM users WHERE role = 'student'
           ORDER BY grade, name, surname, id"""
    ).fetchall()
    students = []
    for row in rows:
        item = dict(row)
        if grade and (item["grade"] or "").lower() != grade:
            continue
        item["trained_count"] = db.execute(
            "SELECT COUNT(*) FROM face_encodings WHERE student_id = ?", (item["id"],)
        ).fetchone()[0]
        students.append(item)
    grades = sorted({(row["grade"] or "") for row in rows if row["grade"]})
    return templates.TemplateResponse(
        request=request,
        name="teacher_students.html",
        context={
            "user": user,
            "students": students,
            "grades": grades,
            "selected_grade": grade,
            "face_ready": face_auth_available(),
        },
    )


@app.post("/teacher/students/{student_id}/password")
async def teacher_student_password(student_id: int, request: Request,
                                   user: dict = Depends(get_current_user),
                                   db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    if not db.execute("SELECT 1 FROM users WHERE id = ? AND role = 'student'",
                      (student_id,)).fetchone():
        raise HTTPException(status_code=404)
    form = await request.form()
    new_password = str(form.get("new_password") or "").strip()
    confirm = str(form.get("confirm_password") or "").strip()
    if len(new_password) < 4 or new_password != confirm:
        return RedirectResponse("/teacher/students?error=password", status_code=302)
    db.execute("UPDATE users SET password = ? WHERE id = ?", (new_password, student_id))
    db.commit()
    return RedirectResponse("/teacher/students?updated=password", status_code=302)


@app.post("/teacher/students/{student_id}/train-face")
def teacher_student_train_face(student_id: int, user: dict = Depends(get_current_user),
                               db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    ok, reason = _train_student_face(db, student_id)
    query = "?trained=1" if ok else f"?error={reason}"
    return RedirectResponse("/teacher/students" + query, status_code=302)


@app.post("/teacher/students/train-faces")
def teacher_students_train_all(user: dict = Depends(get_current_user),
                               db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    ids = [row[0] for row in db.execute("SELECT id FROM users WHERE role = 'student'")]
    ok = 0
    for student_id in ids:
        success, _ = _train_student_face(db, student_id)
        ok += int(success)
    return RedirectResponse(
        f"/teacher/students?trained=all&ok={ok}&failed={len(ids) - ok}", status_code=302
    )


@app.get("/face-login", response_class=HTMLResponse)
def face_login_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="face_login.html",
        context={"face_ready": face_auth_available()},
    )


@app.post("/login/face")
async def face_login(image: str = Form(...), db: sqlite3.Connection = Depends(get_db)):
    """Camera login for students whose face was trained by a teacher."""
    raw = decode_face_data_url(image)
    if not raw:
        return RedirectResponse("/face-login?error=invalid", status_code=302)
    rows = db.execute(
        """SELECT fe.student_id, fe.encoding FROM face_encodings fe
           JOIN users u ON u.id = fe.student_id WHERE u.role = 'student'"""
    ).fetchall()
    blobs = [row["encoding"] for row in rows]
    match = verify_face_image(raw, blobs) if blobs else None
    if match is None:
        return RedirectResponse("/face-login?error=nomatch", status_code=302)
    user_id = rows[match[0]]["student_id"]
    response = RedirectResponse(url="/", status_code=status.HTTP_302_FOUND)
    response.set_cookie(key="user_id", value=str(user_id), httponly=True)
    return response


# --- TEACHER DASHBOARD ---

@app.get("/teacher", response_class=HTMLResponse)
def teacher_dashboard(request: Request, user: dict = Depends(get_current_user), db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    c = db.cursor()
    c.execute("SELECT * FROM lessons WHERE teacher_id = ?", (user["id"],))
    lessons = c.fetchall()
    c.execute("SELECT * FROM lessons ORDER BY id DESC")
    published_lessons = c.fetchall()
    c.execute("SELECT quizzes.*, lessons.title as lesson_title, COALESCE(quizzes.is_active, 1) as is_active FROM quizzes JOIN lessons ON quizzes.lesson_id = lessons.id ORDER BY quizzes.id DESC")
    quizzes = c.fetchall()
    ib_exams = [dict(row) for row in c.execute(
        """SELECT e.*, l.title AS lesson_title,
                  (SELECT COUNT(*) FROM ib_exam_submissions s WHERE s.exam_id = e.id) AS submission_count
           FROM ib_exams e LEFT JOIN lessons l ON l.id = e.lesson_id ORDER BY e.id DESC"""
    ).fetchall()]
    seven11_exams = [dict(row) for row in c.execute(
        """SELECT e.*, l.title AS lesson_title,
                  (SELECT COUNT(*) FROM seven11_submissions s WHERE s.exam_id = e.id) AS submission_count
           FROM seven11_exams e LEFT JOIN lessons l ON l.id = e.lesson_id ORDER BY e.id DESC"""
    ).fetchall()]
    # return templates.TemplateResponse( request=request, name="teacher.html")
    return templates.TemplateResponse(
        request=request, 
        name="teacher.html", 
        context={
            "user": user,
            "lessons": lessons,
            "published_lessons": published_lessons,
            "quizzes": quizzes,
            "ib_exams": ib_exams,
            "seven11_exams": seven11_exams,
        }
    )


@app.post("/teacher/api-key")
def update_api_key(
    api_key: str = Form(""),
    deepseek_api_key: str = Form(""),
    user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db)
):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    c = db.cursor()
    c.execute(
        "UPDATE users SET gemini_api_key = ?, deepseek_api_key = ? WHERE id = ?",
        (api_key.strip(), deepseek_api_key.strip(), user["id"])
    )
    db.commit()
    return RedirectResponse("/teacher?apikey_updated=1", status_code=status.HTTP_302_FOUND)

@app.post("/teacher/upload-lesson")
async def upload_lesson(
    title: str = Form(...),
    file: UploadFile = File(...),
    user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db)
):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    
    original_filename = os.path.basename((file.filename or "").replace("\\", "/"))
    extension = os.path.splitext(original_filename)[1].lower()
    if extension not in {".html", ".htm"}:
        raise HTTPException(status_code=400, detail="Зөвхөн .html эсвэл .htm файл оруулна уу.")

    safe_filename = f"{user['id']}_{uuid.uuid4().hex}{extension}"
    file_path = os.path.join(UPLOAD_LESSONS, safe_filename)
    with open(file_path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)
    
    c = db.cursor()
    c.execute("INSERT INTO lessons (title, filename, teacher_id) VALUES (?, ?, ?)", (title, safe_filename, user["id"]))
    db.commit()
    return RedirectResponse("/teacher?lesson_uploaded=1", status_code=status.HTTP_302_FOUND)

@app.post("/teacher/create-quiz")
def create_quiz_with_gemini(
    lesson_id: int = Form(...),
    quiz_title: str = Form(...),
    prompt: str = Form(...),
    provider: str = Form("gemini"),
    model: str = Form(""),
    time_limit_minutes: Optional[str] = Form(None),
    image: Optional[UploadFile] = File(None),
    user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db)
):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    provider_keys = {
        "gemini": user["gemini_api_key"],
        "deepseek": user["deepseek_api_key"],
        "ollama": None,
    }
    if provider not in provider_keys:
        return RedirectResponse("/teacher?error=unsupported_provider", status_code=status.HTTP_302_FOUND)
    if provider != "ollama" and not provider_keys[provider]:
        return RedirectResponse(f"/teacher?error=missing_{provider}_key", status_code=status.HTTP_302_FOUND)
    if image and image.filename and provider != "gemini":
        return RedirectResponse("/teacher?error=image_requires_gemini", status_code=status.HTTP_302_FOUND)

    image_saved_path = None
    image_path = None
    if image and image.filename:
        extension = os.path.splitext(image.filename)[1].lower()
        safe_img_name = f"quiz_{user['id']}_{uuid.uuid4().hex}{extension}"
        img_dest = os.path.join(UPLOAD_IMAGES, safe_img_name)
        with open(img_dest, "wb") as buf:
            shutil.copyfileobj(image.file, buf)
        image_saved_path = safe_img_name
        image_path = img_dest

    try:
        parsed_quiz = generate_quiz(
            provider=provider,
            prompt=prompt,
            title=quiz_title,
            api_key=provider_keys[provider],
            model=model.strip() or None,
            image_path=image_path,
        )
    except Exception as e:
        print(f"Quiz generation error ({provider}):", e)
        return RedirectResponse("/teacher?error=generation_failed", status_code=status.HTTP_302_FOUND)

    tl = None
    if time_limit_minutes is not None and str(time_limit_minutes).strip():
        try:
            tl = int(str(time_limit_minutes).strip())
            if tl < 1 or tl > 600:
                tl = None
        except ValueError:
            tl = None

    c = db.cursor()
    c.execute(
        "INSERT INTO quizzes (lesson_id, title, questions_json, image_path, created_by, is_active, time_limit_minutes) VALUES (?, ?, ?, ?, ?, 1, ?)",
        (lesson_id, quiz_title, json.dumps(parsed_quiz.model_dump()), image_saved_path, user["id"], tl)
    )
    db.commit()
    return RedirectResponse("/teacher?quiz_created=1", status_code=status.HTTP_302_FOUND)


@app.post("/teacher/quiz/{quiz_id}/toggle")
def toggle_quiz(
    quiz_id: int,
    user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    c = db.cursor()
    c.execute("SELECT COALESCE(is_active, 1) FROM quizzes WHERE id = ?", (quiz_id,))
    row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404)
    new_state = 0 if row[0] else 1
    c.execute("UPDATE quizzes SET is_active = ? WHERE id = ?", (new_state, quiz_id))
    db.commit()
    return RedirectResponse("/teacher", status_code=status.HTTP_302_FOUND)


@app.get("/scores", response_class=HTMLResponse)
def scores_page(user: dict = Depends(get_current_user)):
    """Legacy 'Дүн' page — merged into the single term-grade page."""
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    return RedirectResponse("/teacher/term-grades", status_code=status.HTTP_302_FOUND)


@app.post("/teacher/students/{student_id}/edit")
async def teacher_student_edit(student_id: int, request: Request,
                               user: dict = Depends(get_current_user),
                               db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    if not db.execute("SELECT 1 FROM users WHERE id = ? AND role = 'student'", (student_id,)).fetchone():
        raise HTTPException(status_code=404)
    form = await request.form()
    grade = str(form.get("grade") or "").strip().lower()
    if not parse_grade(grade):
        return RedirectResponse("/teacher/term-grades?error=invalid_grade", status_code=status.HTTP_302_FOUND)
    values = {
        "username": str(form.get("username") or "").strip(),
        "student_code": str(form.get("student_code") or "").strip(),
        "name": str(form.get("name") or "").strip(),
        "surname": str(form.get("surname") or "").strip(),
        "grade": grade,
        "email": str(form.get("email") or "").strip().lower(),
        "gender": str(form.get("gender") or "").strip(),
        "phone": str(form.get("phone") or "").strip(),
        "instagram": str(form.get("instagram") or "").strip() or None,
    }
    required = [values["username"], values["student_code"], values["name"], values["surname"],
                values["grade"], values["email"], values["gender"], values["phone"]]
    if not all(required):
        return RedirectResponse("/teacher/term-grades?error=missing_fields", status_code=status.HTTP_302_FOUND)
    password = str(form.get("password") or "").strip()
    assignments = ", ".join(f"{key} = ?" for key in values)
    params = [*values.values()]
    if password:
        assignments += ", password = ?"
        params.append(password)
    params.append(student_id)
    try:
        db.execute(f"UPDATE users SET {assignments} WHERE id = ?", params)
        db.commit()
    except sqlite3.IntegrityError:
        return RedirectResponse("/teacher/term-grades?error=exists", status_code=status.HTTP_302_FOUND)
    return RedirectResponse("/teacher/term-grades?updated=1", status_code=status.HTTP_302_FOUND)


@app.post("/teacher/submissions/{submission_id}/edit")
def teacher_submission_edit(
    submission_id: int, total_score: str = Form(...), user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    db.execute("UPDATE submissions SET total_score = ? WHERE id = ?",
               (_parse_int(total_score, 0, 0, 8), submission_id))
    db.commit()
    return RedirectResponse("/teacher/term-grades?updated=1", status_code=status.HTTP_302_FOUND)


# --- HOMEWORK HELPERS ---

def _get_homework(db: sqlite3.Connection, homework_id: int):
    c = db.cursor()
    c.execute("SELECT * FROM homework WHERE id = ?", (homework_id,))
    return c.fetchone()


def _student_can_view_homework(homework, user: dict) -> bool:
    if not homework or not homework["is_active"]:
        return False
    target_grade = (homework["grade"] or "").strip().lower()
    if target_grade and target_grade != (user["grade"] or "").strip().lower():
        return False
    return True


# --- ATTENDANCE / DISCIPLINE HELPERS ---

DEFAULT_ATTENDANCE_CONFIG = {
    "present_score": 2,
    "late_score": 1,
    "absent_score": 0,
}


def _today_str() -> str:
    return date.today().isoformat()


def _normalize_date(value: Optional[str]) -> Optional[str]:
    try:
        return datetime.strptime(str(value or "").strip(), "%Y-%m-%d").date().isoformat()
    except (TypeError, ValueError):
        return None


def _grades_with_students(db: sqlite3.Connection) -> list[str]:
    c = db.cursor()
    c.execute(
        "SELECT DISTINCT grade FROM users WHERE role = 'student' AND grade IS NOT NULL AND grade <> ''"
    )
    grades = [row[0] for row in c.fetchall()]
    return sorted(grades, key=lambda grade: parse_grade(grade) or (99, grade))


def _resolve_grade(db: sqlite3.Connection, grade: Optional[str]) -> str:
    grades = _grades_with_students(db)
    requested = (grade or "").strip().lower()
    if requested in grades:
        return requested
    return grades[0] if grades else ""


def _teacher_students(db: sqlite3.Connection, grade: str) -> list[dict]:
    c = db.cursor()
    c.execute(
        "SELECT * FROM users WHERE role = 'student' AND grade = ? ORDER BY surname, name",
        (grade,),
    )
    return [dict(row) for row in c.fetchall()]


def _get_attendance_config(db: sqlite3.Connection, grade: str) -> dict:
    c = db.cursor()
    c.execute("SELECT * FROM attendance_config WHERE grade = ?", (grade,))
    row = c.fetchone()
    if row:
        return dict(row)
    return {"grade": grade, **DEFAULT_ATTENDANCE_CONFIG}


def _clamp_delta(value, low: int = -100, high: int = 100) -> int:
    try:
        number = int(round(float(value)))
    except (TypeError, ValueError):
        return 0
    return max(low, min(high, number))


def _student_score_summary(db: sqlite3.Connection, student_id: int) -> dict:
    c = db.cursor()
    c.execute(
        "SELECT COALESCE(SUM(score), 0) FROM homework_submissions WHERE student_id = ? AND status = 'done'",
        (student_id,),
    )
    homework_total = c.fetchone()[0] or 0
    c.execute(
        "SELECT COALESCE(SUM(score), 0) FROM attendance_records WHERE student_id = ?",
        (student_id,),
    )
    attendance_total = c.fetchone()[0] or 0
    c.execute(
        "SELECT COALESCE(SUM(score_delta), 0) FROM discipline_records WHERE student_id = ?",
        (student_id,),
    )
    discipline_total = c.fetchone()[0] or 0
    return {
        "homework": int(homework_total),
        "attendance": int(attendance_total),
        "discipline": int(discipline_total),
        "total": int(homework_total) + int(attendance_total) + int(discipline_total),
    }


def _grade_and_store(db: sqlite3.Connection, submission_id: int):
    c = db.cursor()
    c.execute(
        """
        SELECT hs.*, h.description, h.max_score as homework_max_score,
               h.check_type, h.fixed_answer
        FROM homework_submissions hs
        JOIN homework h ON h.id = hs.homework_id
        WHERE hs.id = ?
        """,
        (submission_id,),
    )
    sub = c.fetchone()
    if not sub:
        return
    c.execute(
        "SELECT name, test_code FROM homework_tests WHERE homework_id = ? ORDER BY id",
        (sub["homework_id"],),
    )
    tests = [dict(row) for row in c.fetchall()]
    max_score = int(sub["homework_max_score"] or sub["max_score"] or DEFAULT_MAX_SCORE)
    if (sub["check_type"] or "tests") == "fixed":
        result = grade_fixed_answer(
            answer=sub["code"] or "",
            expected=sub["fixed_answer"] or "",
            max_score=max_score,
            description=sub["description"] or "",
        )
    else:
        result = grade_submission(
            code=sub["code"] or "",
            tests=tests,
            description=sub["description"] or "",
            max_score=max_score,
            use_ai=True,
        )
    c.execute(
        """UPDATE homework_submissions
           SET status = ?, score = ?, max_score = ?, explanation = ?, test_results_json = ?, checked_at = ?
           WHERE id = ?""",
        (
            result["status"],
            result["score"],
            max_score,
            result["explanation"],
            json.dumps(result.get("test_results") or {}, ensure_ascii=False),
            int(time.time()),
            submission_id,
        ),
    )
    db.commit()


def _grade_in_background(submission_id: int):
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        _grade_and_store(conn, submission_id)
    except Exception as exc:
        try:
            conn.execute(
                "UPDATE homework_submissions SET status = 'error', explanation = ?, checked_at = ? WHERE id = ?",
                (f"Шалгах үед алдаа гарлаа: {exc}", int(time.time()), submission_id),
            )
            conn.commit()
        except Exception:
            pass
    finally:
        conn.close()


def _safe_json_loads(value, default):
    try:
        if value is None or value == "":
            return default
        if isinstance(value, (dict, list)):
            return value
        return json.loads(value)
    except Exception:
        return default


def _normalize_homework_ib(raw) -> dict:
    default = {
        "A": {"name": "Criterion A: Knowing and understanding", "task_focus": "", "descriptor": ""},
        "B": {"name": "Criterion B: Inquiring and designing", "task_focus": "", "descriptor": ""},
        "C": {"name": "Criterion C: Processing and evaluating", "task_focus": "", "descriptor": ""},
        "D": {"name": "Criterion D: Reflecting and communicating", "task_focus": "", "descriptor": ""},
    }
    data = _safe_json_loads(raw, {})
    if not isinstance(data, dict):
        return default
    out = {}
    for k, meta in default.items():
        v = data.get(k) or data.get(k.lower()) or {}
        if isinstance(v, str):
            v = {"descriptor": v}
        if not isinstance(v, dict):
            v = {}
        out[k] = {
            "name": str(v.get("name") or meta["name"]),
            "task_focus": str(v.get("task_focus") or v.get("focus") or ""),
            "descriptor": str(v.get("descriptor") or v.get("description") or ""),
        }
    return out


def _parse_homework_form(form) -> tuple[Optional[dict], Optional[str]]:
    title = str(form.get("title") or "").strip()
    if not title:
        return None, "title"
    try:
        max_score = int(str(form.get("max_score") or DEFAULT_MAX_SCORE).strip())
    except ValueError:
        max_score = DEFAULT_MAX_SCORE
    max_score = max(1, min(100, max_score))
    check_mode = str(form.get("check_mode") or "recursive").strip().lower()
    if check_mode not in {"recursive", "queue"}:
        check_mode = "recursive"
    check_type = str(form.get("check_type") or "tests").strip().lower()
    if check_type not in {"tests", "fixed"}:
        check_type = "tests"
    fixed_answer = str(form.get("fixed_answer") or "").strip()
    if check_type == "fixed" and not fixed_answer:
        return None, "fixed"
    if check_type != "fixed":
        fixed_answer = None
    source_url = str(form.get("source_url") or "").strip() or None
    ib_criteria = _normalize_homework_ib(form.get("ib_criteria_json"))
    # keep only if any content provided; but storing default structure is fine and useful for IB homework
    ib_criteria_json = json.dumps(ib_criteria, ensure_ascii=False)
    source_excerpt = str(form.get("source_excerpt") or "").strip() or None
    ai_meta_json = str(form.get("ai_meta_json") or "").strip() or None
    return {
        "title": title,
        "description": str(form.get("description") or "").strip(),
        "starter_code": str(form.get("starter_code") or ""),
        "max_score": max_score,
        "due_date": str(form.get("due_date") or "").strip() or None,
        "grade": str(form.get("grade") or "").strip().lower() or None,
        "check_mode": check_mode,
        "check_type": check_type,
        "fixed_answer": fixed_answer,
        "source_url": source_url,
        "ib_criteria_json": ib_criteria_json,
        "source_excerpt": source_excerpt,
        "ai_meta_json": ai_meta_json,
    }, None


def _save_homework_tests(c: sqlite3.Cursor, homework_id: int, form) -> None:
    c.execute("DELETE FROM homework_tests WHERE homework_id = ?", (homework_id,))
    names = form.getlist("test_name")
    codes = form.getlist("test_code")
    for index, raw_code in enumerate(codes, start=1):
        test_code = str(raw_code or "").strip()
        if not test_code:
            continue
        raw_name = names[index - 1] if index - 1 < len(names) else ""
        test_name = str(raw_name or "").strip() or f"Тест {index}"
        c.execute(
            "INSERT INTO homework_tests (homework_id, name, test_code) VALUES (?, ?, ?)",
            (homework_id, test_name, test_code),
        )


# --- TEACHER HOMEWORK ---


# --- HOMEWORK AI: extract content, generate with tests + IB criteria, memory ---

@app.post("/teacher/homework/extract-source")
async def teacher_homework_extract_source(
    request: Request,
    user: dict = Depends(get_current_user),
):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    form = await request.form()
    url = str(form.get("url") or form.get("source_url") or "").strip()
    result = homework_ai.extract_text_from_url(url)
    return result


@app.post("/teacher/homework/ai-generate")
async def teacher_homework_ai_generate(
    request: Request,
    user: dict = Depends(get_current_user),
):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    form = await request.form()
    topic = str(form.get("topic") or form.get("title") or "").strip()
    if not topic:
        raise HTTPException(status_code=400, detail="Сэдэв/тайлбар (topic) оруулна уу.")
    source_url = str(form.get("source_url") or form.get("url") or "").strip()
    source_content = str(form.get("source_content") or "").strip()
    grade = str(form.get("grade") or "").strip().lower()
    provider = str(form.get("provider") or "").strip().lower()
    model = str(form.get("model") or "").strip()

    if not provider:
        if user.get("gemini_api_key"):
            provider = "gemini"
        elif user.get("deepseek_api_key"):
            provider = "deepseek"
        else:
            provider = "ollama"

    api_key = None
    if provider == "gemini":
        api_key = user.get("gemini_api_key")
    elif provider == "deepseek":
        api_key = user.get("deepseek_api_key")

    try:
        generated = homework_ai.generate_homework_ai(
            provider=provider,
            api_key=api_key,
            model=model or None,
            topic=topic,
            grade=grade,
            source_url=source_url,
            source_content=source_content,
            use_memory=True,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    try:
        homework_ai.append_memory({
            "teacher_id": user["id"],
            "topic": topic[:300],
            "source_url": source_url[:500],
            "title": generated.get("title", "")[:200],
            "grade": grade,
            "test_count": len(generated.get("tests") or []),
            "ib_criteria_keys": list((generated.get("ib_criteria") or {}).keys()),
            "notes": (generated.get("teacher_notes") or "")[:300],
            "provider": provider,
        })
    except Exception:
        pass

    generated["source_url"] = source_url
    if source_content:
        generated["source_excerpt"] = source_content[:4000]
    generated["ai_meta"] = {"provider": provider, "model": model or "", "used_memory": True}
    return generated

@app.get("/teacher/homework", response_class=HTMLResponse)
def teacher_homework_page(
    request: Request,
    user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    c = db.cursor()
    c.execute(
        """
        SELECT h.*,
               (SELECT COUNT(*) FROM homework_submissions hs WHERE hs.homework_id = h.id) AS submission_count,
               (SELECT COUNT(*) FROM homework_submissions hs WHERE hs.homework_id = h.id AND hs.status = 'done') AS graded_count
        FROM homework h
        WHERE h.created_by = ?
        ORDER BY h.id DESC
        """,
        (user["id"],),
    )
    homeworks = [dict(row) for row in c.fetchall()]
    return templates.TemplateResponse(
        request=request,
        name="teacher_homework.html",
        context={"user": user, "homeworks": homeworks},
    )


@app.get("/teacher/homework/new", response_class=HTMLResponse)
def teacher_homework_new_page(
    request: Request,
    user: dict = Depends(get_current_user),
):
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    default_ib = _normalize_homework_ib(None)
    return templates.TemplateResponse(
        request=request,
        name="teacher_homework_new.html",
        context={
            "user": user,
            "default_ib_criteria": default_ib,
            "default_ib_criteria_json": json.dumps(default_ib, ensure_ascii=False),
        },
    )


@app.post("/teacher/homework/new")
async def teacher_homework_create(
    request: Request,
    user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    form = await request.form()
    data, error = _parse_homework_form(form)
    if error:
        return RedirectResponse(f"/teacher/homework/new?error={error}", status_code=status.HTTP_302_FOUND)

    c = db.cursor()
    c.execute(
        """INSERT INTO homework
           (title, description, starter_code, max_score, due_date, grade, check_mode, check_type, fixed_answer,
            source_url, ib_criteria_json, source_excerpt, ai_meta_json, created_by, created_at, is_active)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)""",
        (
            data["title"],
            data["description"],
            data["starter_code"],
            data["max_score"],
            data["due_date"],
            data["grade"],
            data["check_mode"],
            data["check_type"],
            data["fixed_answer"],
            data.get("source_url"),
            data.get("ib_criteria_json"),
            data.get("source_excerpt"),
            data.get("ai_meta_json"),
            user["id"],
            int(time.time()),
        ),
    )
    homework_id = c.lastrowid
    if data["check_type"] == "tests":
        _save_homework_tests(c, homework_id, form)
    db.commit()
    return RedirectResponse(f"/teacher/homework/{homework_id}?created=1", status_code=status.HTTP_302_FOUND)


@app.get("/teacher/homework/{homework_id}", response_class=HTMLResponse)
def teacher_homework_detail(
    homework_id: int,
    request: Request,
    user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    homework = _get_homework(db, homework_id)
    if not homework or homework["created_by"] != user["id"]:
        raise HTTPException(status_code=404)
    c = db.cursor()
    c.execute("SELECT * FROM homework_tests WHERE homework_id = ? ORDER BY id", (homework_id,))
    tests = [dict(row) for row in c.fetchall()]
    c.execute(
        """
        SELECT hs.*, u.name, u.surname, u.username, u.grade, u.photo_path
        FROM homework_submissions hs
        JOIN users u ON u.id = hs.student_id
        WHERE hs.homework_id = ?
        ORDER BY u.surname, u.name
        """,
        (homework_id,),
    )
    submissions = [dict(row) for row in c.fetchall()]
    sub_map = {row["student_id"]: row for row in submissions}

    if (homework["grade"] or "").strip():
        c.execute(
            "SELECT * FROM users WHERE role = 'student' AND grade = ? ORDER BY surname, name",
            (homework["grade"],),
        )
    else:
        c.execute("SELECT * FROM users WHERE role = 'student' ORDER BY grade, surname, name")
    students = [dict(row) for row in c.fetchall()]
    hw = dict(homework)
    hw["ib_criteria"] = _normalize_homework_ib(homework["ib_criteria_json"] if "ib_criteria_json" in homework.keys() else None)
    return templates.TemplateResponse(
        request=request,
        name="teacher_homework_detail.html",
        context={
            "user": user,
            "homework": hw,
            "tests": tests,
            "students": students,
            "submissions": submissions,
            "sub_map": sub_map,
        },
    )


@app.get("/teacher/homework/{homework_id}/edit", response_class=HTMLResponse)
def teacher_homework_edit_page(
    homework_id: int,
    request: Request,
    user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    homework = _get_homework(db, homework_id)
    if not homework or homework["created_by"] != user["id"]:
        raise HTTPException(status_code=404)
    c = db.cursor()
    c.execute("SELECT * FROM homework_tests WHERE homework_id = ? ORDER BY id", (homework_id,))
    tests = [dict(row) for row in c.fetchall()]
    hw = dict(homework)
    hw["ib_criteria"] = _normalize_homework_ib(homework["ib_criteria_json"] if "ib_criteria_json" in homework.keys() else None)
    return templates.TemplateResponse(
        request=request,
        name="teacher_homework_edit.html",
        context={
            "user": user,
            "homework": hw,
            "tests": tests,
            "ib_criteria_json": json.dumps(hw["ib_criteria"], ensure_ascii=False),
        },
    )


@app.post("/teacher/homework/{homework_id}/edit")
async def teacher_homework_update(
    homework_id: int,
    request: Request,
    user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    homework = _get_homework(db, homework_id)
    if not homework or homework["created_by"] != user["id"]:
        raise HTTPException(status_code=404)
    form = await request.form()
    data, error = _parse_homework_form(form)
    if error:
        return RedirectResponse(
            f"/teacher/homework/{homework_id}/edit?error={error}",
            status_code=status.HTTP_302_FOUND,
        )

    c = db.cursor()
    c.execute(
        """UPDATE homework
           SET title = ?, description = ?, starter_code = ?, max_score = ?, due_date = ?, grade = ?,
               check_mode = ?, check_type = ?, fixed_answer = ?,
               source_url = ?, ib_criteria_json = ?, source_excerpt = ?, ai_meta_json = ?
           WHERE id = ?""",
        (
            data["title"],
            data["description"],
            data["starter_code"],
            data["max_score"],
            data["due_date"],
            data["grade"],
            data["check_mode"],
            data["check_type"],
            data["fixed_answer"],
            data.get("source_url"),
            data.get("ib_criteria_json"),
            data.get("source_excerpt"),
            data.get("ai_meta_json"),
            homework_id,
        ),
    )
    if data["check_type"] == "tests":
        _save_homework_tests(c, homework_id, form)
    else:
        c.execute("DELETE FROM homework_tests WHERE homework_id = ?", (homework_id,))
    db.commit()
    return RedirectResponse(
        f"/teacher/homework/{homework_id}?updated=1",
        status_code=status.HTTP_302_FOUND,
    )


@app.post("/teacher/homework/{homework_id}/toggle")
def teacher_homework_toggle(
    homework_id: int,
    request: Request,
    user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    homework = _get_homework(db, homework_id)
    if not homework or homework["created_by"] != user["id"]:
        raise HTTPException(status_code=404)
    new_state = 0 if homework["is_active"] else 1
    db.execute("UPDATE homework SET is_active = ? WHERE id = ?", (new_state, homework_id))
    db.commit()
    referer = request.headers.get("referer", "")
    if f"/teacher/homework/{homework_id}" in referer:
        return RedirectResponse(f"/teacher/homework/{homework_id}?toggled=1", status_code=status.HTTP_302_FOUND)
    return RedirectResponse("/teacher/homework?toggled=1", status_code=status.HTTP_302_FOUND)


@app.post("/teacher/homework/{homework_id}/delete")
def teacher_homework_delete(
    homework_id: int,
    user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    homework = _get_homework(db, homework_id)
    if not homework or homework["created_by"] != user["id"]:
        raise HTTPException(status_code=404)
    db.execute("DELETE FROM homework_tests WHERE homework_id = ?", (homework_id,))
    db.execute("DELETE FROM homework_submissions WHERE homework_id = ?", (homework_id,))
    db.execute("DELETE FROM homework WHERE id = ?", (homework_id,))
    db.commit()
    return RedirectResponse("/teacher/homework?deleted=1", status_code=status.HTTP_302_FOUND)


@app.get("/teacher/homework/{homework_id}/submission/{submission_id}", response_class=HTMLResponse)
def teacher_homework_submission(
    homework_id: int,
    submission_id: int,
    request: Request,
    user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    homework = _get_homework(db, homework_id)
    if not homework or homework["created_by"] != user["id"]:
        raise HTTPException(status_code=404)
    c = db.cursor()
    c.execute(
        """
        SELECT hs.*, u.name, u.surname, u.username, u.grade, u.photo_path
        FROM homework_submissions hs
        JOIN users u ON u.id = hs.student_id
        WHERE hs.id = ? AND hs.homework_id = ?
        """,
        (submission_id, homework_id),
    )
    submission = c.fetchone()
    if not submission:
        raise HTTPException(status_code=404)
    try:
        test_results = json.loads(submission["test_results_json"] or "{}")
    except Exception:
        test_results = {}
    hw = dict(homework)
    hw["ib_criteria"] = _normalize_homework_ib(homework["ib_criteria_json"] if "ib_criteria_json" in homework.keys() else None)
    sub = dict(submission)
    sub["criteria_scores"] = _safe_json_loads(sub.get("criteria_scores_json"), None)
    return templates.TemplateResponse(
        request=request,
        name="homework_result.html",
        context={
            "user": user,
            "homework": hw,
            "submission": sub,
            "test_results": test_results,
            "is_teacher": True,
        },
    )


@app.post("/teacher/homework/{homework_id}/submission/{submission_id}/grade")
def teacher_homework_manual_grade(
    homework_id: int,
    submission_id: int,
    score: int = Form(...),
    explanation: str = Form(""),
    user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    homework = _get_homework(db, homework_id)
    if not homework or homework["created_by"] != user["id"]:
        raise HTTPException(status_code=404)
    max_score = int(homework["max_score"] or DEFAULT_MAX_SCORE)
    final_score = clamp_score(score, max_score)
    c = db.cursor()
    c.execute(
        """UPDATE homework_submissions
           SET score = ?, max_score = ?, status = 'done', explanation = ?, checked_at = ?
           WHERE id = ? AND homework_id = ?""",
        (final_score, max_score, explanation.strip(), int(time.time()), submission_id, homework_id),
    )
    db.commit()
    return RedirectResponse(
        f"/teacher/homework/{homework_id}/submission/{submission_id}",
        status_code=status.HTTP_302_FOUND,
    )


# --- TEACHER ATTENDANCE / DISCIPLINE / SCORING ---

@app.get("/teacher/attendance", response_class=HTMLResponse)
def teacher_attendance_page(
    request: Request,
    user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    grades = _grades_with_students(db)
    grade = _resolve_grade(db, request.query_params.get("grade"))
    selected_date = _normalize_date(request.query_params.get("date")) or _today_str()
    students = _teacher_students(db, grade) if grade else []
    config = _get_attendance_config(db, grade) if grade else dict(DEFAULT_ATTENDANCE_CONFIG)

    records = {}
    bonuses = {}
    if grade:
        c = db.cursor()
        c.execute(
            "SELECT * FROM attendance_records WHERE grade = ? AND date = ?",
            (grade, selected_date),
        )
        records = {row["student_id"]: dict(row) for row in c.fetchall()}
        c.execute(
            "SELECT * FROM discipline_records WHERE grade = ? AND date = ? AND source = 'attendance'",
            (grade, selected_date),
        )
        bonuses = {row["student_id"]: row["score_delta"] for row in c.fetchall()}

    return templates.TemplateResponse(
        request=request,
        name="teacher_attendance.html",
        context={
            "user": user,
            "grades": grades,
            "grade": grade,
            "selected_date": selected_date,
            "students": students,
            "config": config,
            "records": records,
            "bonuses": bonuses,
        },
    )


@app.post("/teacher/attendance")
async def teacher_attendance_save(
    request: Request,
    user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    form = await request.form()
    grades = _grades_with_students(db)
    grade = _resolve_grade(db, str(form.get("grade") or ""))
    selected_date = _normalize_date(form.get("date"))
    if not grade or not selected_date or grade not in grades:
        return RedirectResponse("/teacher/attendance?error=invalid", status_code=status.HTTP_302_FOUND)

    config = _get_attendance_config(db, grade)
    score_map = {
        "present": int(config.get("present_score") or 0),
        "late": int(config.get("late_score") or 0),
        "absent": int(config.get("absent_score") or 0),
    }
    students = _teacher_students(db, grade)
    now = int(time.time())
    c = db.cursor()
    for student in students:
        status_value = str(form.get(f"status_{student['id']}") or "").strip().lower()
        if status_value not in score_map:
            continue
        c.execute(
            """INSERT INTO attendance_records
               (student_id, grade, date, status, score, created_by, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(student_id, date) DO UPDATE SET
                 grade = excluded.grade,
                 status = excluded.status,
                 score = excluded.score,
                 created_by = excluded.created_by,
                 created_at = excluded.created_at""",
            (student["id"], grade, selected_date, status_value, score_map[status_value], user["id"], now),
        )

        c.execute(
            "DELETE FROM discipline_records WHERE student_id = ? AND date = ? AND source = 'attendance'",
            (student["id"], selected_date),
        )
        bonus = _clamp_delta(form.get(f"bonus_{student['id']}"), -100, 100)
        if bonus:
            c.execute(
                """INSERT INTO discipline_records
                   (student_id, grade, date, note, score_delta, source, created_by, created_at)
                   VALUES (?, ?, ?, ?, ?, 'attendance', ?, ?)""",
                (student["id"], grade, selected_date, "Хичээлд идэвхтэй оролцсон", bonus, user["id"], now),
            )
    db.commit()
    return RedirectResponse(
        f"/teacher/attendance?grade={grade}&date={selected_date}&saved=1",
        status_code=status.HTTP_302_FOUND,
    )


@app.get("/teacher/attendance-settings", response_class=HTMLResponse)
def teacher_attendance_settings_page(
    request: Request,
    user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    grades = _grades_with_students(db)
    grade = _resolve_grade(db, request.query_params.get("grade"))
    config = _get_attendance_config(db, grade) if grade else dict(DEFAULT_ATTENDANCE_CONFIG)
    return templates.TemplateResponse(
        request=request,
        name="teacher_attendance_settings.html",
        context={"user": user, "grades": grades, "grade": grade, "config": config},
    )


@app.post("/teacher/attendance-settings")
async def teacher_attendance_settings_save(
    request: Request,
    user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    form = await request.form()
    grade = _resolve_grade(db, str(form.get("grade") or ""))
    if not grade:
        return RedirectResponse("/teacher/attendance-settings?error=grade", status_code=status.HTTP_302_FOUND)
    present_score = _clamp_delta(form.get("present_score"), -100, 100)
    late_score = _clamp_delta(form.get("late_score"), -100, 100)
    absent_score = _clamp_delta(form.get("absent_score"), -100, 100)
    c = db.cursor()
    c.execute(
        """INSERT INTO attendance_config (grade, present_score, late_score, absent_score, updated_at)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(grade) DO UPDATE SET
             present_score = excluded.present_score,
             late_score = excluded.late_score,
             absent_score = excluded.absent_score,
             updated_at = excluded.updated_at""",
        (grade, present_score, late_score, absent_score, int(time.time())),
    )
    db.commit()
    return RedirectResponse(
        f"/teacher/attendance-settings?grade={grade}&saved=1",
        status_code=status.HTTP_302_FOUND,
    )


@app.get("/teacher/discipline", response_class=HTMLResponse)
def teacher_discipline_page(
    request: Request,
    user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    grades = _grades_with_students(db)
    grade = _resolve_grade(db, request.query_params.get("grade"))
    selected_date = _normalize_date(request.query_params.get("date")) or _today_str()
    students = _teacher_students(db, grade) if grade else []
    c = db.cursor()
    c.execute(
        """
        SELECT dr.*, u.name, u.surname, u.username,
               t.name AS teacher_name, t.surname AS teacher_surname
        FROM discipline_records dr
        JOIN users u ON u.id = dr.student_id
        LEFT JOIN users t ON t.id = dr.created_by
        WHERE dr.grade = ?
        ORDER BY dr.date DESC, dr.id DESC
        LIMIT 60
        """,
        (grade,),
    )
    recent = [dict(row) for row in c.fetchall()]
    return templates.TemplateResponse(
        request=request,
        name="teacher_discipline.html",
        context={
            "user": user,
            "grades": grades,
            "grade": grade,
            "selected_date": selected_date,
            "students": students,
            "recent": recent,
            "periods": list(range(1, 9)),
        },
    )


@app.post("/teacher/discipline")
async def teacher_discipline_save(
    request: Request,
    user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    form = await request.form()
    grade = _resolve_grade(db, str(form.get("grade") or ""))
    selected_date = _normalize_date(form.get("date"))
    try:
        student_id = int(str(form.get("student_id") or "").strip())
    except ValueError:
        student_id = 0
    delta = _clamp_delta(form.get("score_delta"), -100, 100)
    note = str(form.get("note") or "").strip()
    period = _parse_int(form.get("period"), 0, 0, 8)
    photo_upload = form.get("photo")
    has_photo = _is_upload(photo_upload) and bool(getattr(photo_upload, "filename", ""))
    if not grade or not selected_date or not student_id or delta == 0:
        return RedirectResponse(
            f"/teacher/discipline?grade={grade}&date={selected_date or _today_str()}&error=invalid",
            status_code=status.HTTP_302_FOUND,
        )
    # A penalty comes off Criterion D, so it always needs a written reason and a photo.
    if delta < 0 and (not note or not has_photo):
        return RedirectResponse(
            f"/teacher/discipline?grade={grade}&date={selected_date}&error=evidence",
            status_code=status.HTTP_302_FOUND,
        )
    c = db.cursor()
    c.execute(
        "SELECT id FROM users WHERE id = ? AND role = 'student' AND grade = ?",
        (student_id, grade),
    )
    if not c.fetchone():
        return RedirectResponse(
            f"/teacher/discipline?grade={grade}&date={selected_date}&error=student",
            status_code=status.HTTP_302_FOUND,
        )
    if not note:
        note = "Хичээлд идэвхтэй оролцсон" if delta > 0 else "Сахилгын зөрчил"
    photo_path = _save_discipline_photo(photo_upload)
    c.execute(
        """INSERT INTO discipline_records
           (student_id, grade, date, note, score_delta, source, created_by, created_at, photo_path, period)
           VALUES (?, ?, ?, ?, ?, 'manual', ?, ?, ?, ?)""",
        (student_id, grade, selected_date, note, delta, user["id"], int(time.time()), photo_path, period or None),
    )
    db.commit()
    return RedirectResponse(
        f"/teacher/discipline?grade={grade}&date={selected_date}&saved=1",
        status_code=status.HTTP_302_FOUND,
    )


@app.post("/teacher/discipline/{record_id}/edit")
async def teacher_discipline_edit(
    record_id: int,
    request: Request,
    user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    form = await request.form()
    grade = str(form.get("grade") or "")
    date = str(form.get("date") or "")
    note = str(form.get("note") or "").strip()
    score_delta = form.get("score_delta")
    delta = _clamp_delta(score_delta, -100, 100)
    period = _parse_int(form.get("period"), 0, 0, 8)
    if delta == 0 or not note:
        return RedirectResponse(
            f"/teacher/discipline?grade={grade}&date={date}&error=invalid",
            status_code=status.HTTP_302_FOUND,
        )
    row = db.execute("SELECT photo_path FROM discipline_records WHERE id = ?", (record_id,)).fetchone()
    upload = form.get("photo")
    has_upload = _is_upload(upload) and bool(getattr(upload, "filename", ""))
    if delta < 0 and not ((row and row["photo_path"]) or has_upload):
        return RedirectResponse(
            f"/teacher/discipline?grade={grade}&date={date}&error=evidence",
            status_code=status.HTTP_302_FOUND,
        )
    new_photo = _save_discipline_photo(upload)
    if new_photo and row and row["photo_path"]:
        _remove_discipline_photo(row["photo_path"])
    photo_path = new_photo or (row["photo_path"] if row else None)
    db.execute(
        "UPDATE discipline_records SET note = ?, score_delta = ?, photo_path = ?, period = ? WHERE id = ?",
        (note, delta, photo_path, period or None, record_id),
    )
    db.commit()
    return RedirectResponse(
        f"/teacher/discipline?grade={grade}&date={date}&saved=1",
        status_code=status.HTTP_302_FOUND,
    )


@app.post("/teacher/discipline/{record_id}/delete")
def teacher_discipline_delete(
    record_id: int,
    grade: str = Form(""),
    date: str = Form(""),
    user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    c = db.cursor()
    row = c.execute("SELECT photo_path FROM discipline_records WHERE id = ?", (record_id,)).fetchone()
    c.execute("DELETE FROM discipline_records WHERE id = ?", (record_id,))
    db.commit()
    if row:
        _remove_discipline_photo(row["photo_path"])
    grade = _resolve_grade(db, grade)
    selected_date = _normalize_date(date) or _today_str()
    return RedirectResponse(
        f"/teacher/discipline?grade={grade}&date={selected_date}",
        status_code=status.HTTP_302_FOUND,
    )


@app.get("/teacher/scoring", response_class=HTMLResponse)
def teacher_scoring_page(user: dict = Depends(get_current_user)):
    """Legacy 'Оноо' page — merged into the single term-grade page."""
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    return RedirectResponse("/teacher/term-grades", status_code=status.HTTP_302_FOUND)


# --- STUDENT DASHBOARD & ASSESSMENT ---
@app.get("/student", response_class=HTMLResponse)
def student_dashboard(request: Request, user: dict = Depends(get_current_user), db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "student":
        return RedirectResponse("/login")
    c = db.cursor()
    lessons = _visible_lessons_for_student(db, user["grade"] or "")
    visible_ids = {lesson["id"] for lesson in lessons}
    c.execute('''
        SELECT quizzes.*, lessons.title as lesson_title,
        (SELECT id FROM submissions WHERE submissions.quiz_id = quizzes.id AND submissions.student_id = ?) as sub_id
        FROM quizzes
        JOIN lessons ON quizzes.lesson_id = lessons.id
        WHERE COALESCE(quizzes.is_active, 1) = 1
        ORDER BY quizzes.id DESC
    ''', (user["id"],))
    quizzes = [row for row in c.fetchall() if row["lesson_id"] in visible_ids]
    c.execute(
        """
        SELECT h.*, hs.id AS sub_id, hs.status AS sub_status, hs.score AS sub_score,
               hs.max_score AS sub_max_score
        FROM homework h
        LEFT JOIN homework_submissions hs
               ON hs.homework_id = h.id AND hs.student_id = ?
        WHERE h.is_active = 1
          AND (h.grade IS NULL OR h.grade = '' OR h.grade = ?)
        ORDER BY (h.due_date IS NULL OR h.due_date = ''), h.due_date ASC, h.id DESC
        """,
        (user["id"], user["grade"] or ""),
    )
    homeworks = [dict(row) for row in c.fetchall()]
    ib_exam_rows = c.execute(
        """SELECT e.*, s.id AS submission_id, s.status AS submission_status,
                  s.total_score, s.ib_score
           FROM ib_exams e
           LEFT JOIN ib_exam_submissions s ON s.exam_id = e.id AND s.student_id = ?
           WHERE e.is_active = 1 AND (e.grade IS NULL OR e.grade = '' OR lower(e.grade) = lower(?))
           ORDER BY e.id DESC""",
        (user["id"], user["grade"] or ""),
    ).fetchall()
    ib_exams = [dict(row) for row in ib_exam_rows
                if not row["lesson_id"] or row["lesson_id"] in visible_ids]
    seven11_rows = c.execute(
        """SELECT e.*, s.id AS submission_id, s.status AS submission_status,
                  s.total_score, s.ib_score, s.best_accuracy
           FROM seven11_exams e
           LEFT JOIN seven11_submissions s ON s.exam_id = e.id AND s.student_id = ?
           WHERE e.is_active = 1 AND (e.grade IS NULL OR e.grade = '' OR lower(e.grade) = lower(?))
           ORDER BY e.id DESC""",
        (user["id"], user["grade"] or ""),
    ).fetchall()
    seven11_exams = [dict(row) for row in seven11_rows
                     if not row["lesson_id"] or row["lesson_id"] in visible_ids]
    score_summary = _student_score_summary(db, user["id"])
    c.execute(
        "SELECT * FROM attendance_records WHERE student_id = ? ORDER BY date DESC, id DESC LIMIT 5",
        (user["id"],),
    )
    recent_attendance = [dict(row) for row in c.fetchall()]
    c.execute(
        """SELECT * FROM discipline_records WHERE student_id = ?
           ORDER BY date DESC, id DESC LIMIT 5""",
        (user["id"],),
    )
    recent_discipline = [dict(row) for row in c.fetchall()]
    return templates.TemplateResponse(
        request=request,
        name="student.html",
        context={
            "user": user,
            "lessons": lessons,
            "quizzes": quizzes,
            "homeworks": homeworks,
            "ib_exams": ib_exams,
            "seven11_exams": seven11_exams,
            "score_summary": score_summary,
            "recent_attendance": recent_attendance,
            "recent_discipline": recent_discipline,
        }
    )


@app.get("/student/homework/{homework_id}", response_class=HTMLResponse)
def student_homework_page(
    homework_id: int,
    request: Request,
    user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "student":
        return RedirectResponse("/login")
    homework = _get_homework(db, homework_id)
    if not _student_can_view_homework(homework, user):
        raise HTTPException(status_code=404)
    c = db.cursor()
    c.execute("SELECT COUNT(*) FROM homework_tests WHERE homework_id = ?", (homework_id,))
    test_count = c.fetchone()[0]
    c.execute(
        "SELECT * FROM homework_submissions WHERE homework_id = ? AND student_id = ?",
        (homework_id, user["id"]),
    )
    submission = c.fetchone()
    test_results = {}
    sub_ctx = None
    if submission:
        try:
            test_results = json.loads(submission["test_results_json"] or "{}")
        except Exception:
            test_results = {}
        sub_ctx = dict(submission)
        sub_ctx["criteria_scores"] = _safe_json_loads(sub_ctx.get("criteria_scores_json"), None)
    hw = dict(homework)
    hw["ib_criteria"] = _normalize_homework_ib(homework["ib_criteria_json"] if "ib_criteria_json" in homework.keys() else None)
    return templates.TemplateResponse(
        request=request,
        name="student_homework.html",
        context={
            "user": user,
            "homework": hw,
            "test_count": test_count,
            "submission": sub_ctx,
            "test_results": test_results,
            "is_teacher": False,
        },
    )


@app.post("/student/homework/{homework_id}/submit")
async def student_homework_submit(
    homework_id: int,
    request: Request,
    user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "student":
        raise HTTPException(status_code=403)
    homework = _get_homework(db, homework_id)
    if not _student_can_view_homework(homework, user):
        raise HTTPException(status_code=404)
    form = await request.form()
    if (homework["check_type"] or "tests") == "fixed":
        code = str(form.get("answer") or "")
    else:
        code = str(form.get("code") or "")
    if not code.strip():
        return RedirectResponse(
            f"/student/homework/{homework_id}?error=empty",
            status_code=status.HTTP_302_FOUND,
        )

    max_score = int(homework["max_score"] or DEFAULT_MAX_SCORE)
    now = int(time.time())
    c = db.cursor()
    c.execute(
        "SELECT id FROM homework_submissions WHERE homework_id = ? AND student_id = ?",
        (homework_id, user["id"]),
    )
    existing = c.fetchone()
    if existing:
        submission_id = existing["id"]
        c.execute(
            """UPDATE homework_submissions
               SET code = ?, status = 'checking', score = NULL, max_score = ?, explanation = NULL,
                   test_results_json = NULL, submitted_at = ?, checked_at = NULL
               WHERE id = ?""",
            (code, max_score, now, submission_id),
        )
    else:
        c.execute(
            """INSERT INTO homework_submissions
               (homework_id, student_id, code, status, score, max_score, submitted_at)
               VALUES (?, ?, ?, 'checking', NULL, ?, ?)""",
            (homework_id, user["id"], code, max_score, now),
        )
        submission_id = c.lastrowid
    db.commit()

    if (homework["check_mode"] or "recursive") == "queue":
        threading.Thread(target=_grade_in_background, args=(submission_id,), daemon=True).start()
    else:
        try:
            _grade_and_store(db, submission_id)
        except Exception as exc:
            c.execute(
                "UPDATE homework_submissions SET status = 'error', explanation = ?, checked_at = ? WHERE id = ?",
                (f"Шалгах үед алдаа гарлаа: {exc}", int(time.time()), submission_id),
            )
            db.commit()

    return RedirectResponse(
        f"/student/homework/{homework_id}?submitted=1",
        status_code=status.HTTP_302_FOUND,
    )


@app.get("/lesson/view/{lesson_id}")
def view_lesson(lesson_id: int, db: sqlite3.Connection = Depends(get_db)):
    c = db.cursor()
    c.execute("SELECT * FROM lessons WHERE id = ?", (lesson_id,))
    lesson = c.fetchone()
    if not lesson:
        raise HTTPException(status_code=404, detail="Lesson not found")
    file_path = os.path.join(UPLOAD_LESSONS, lesson["filename"])
    return FileResponse(file_path, media_type="text/html")

@app.get("/quiz/image/{filename}")
def get_quiz_image(filename: str):
    return FileResponse(os.path.join(UPLOAD_IMAGES, filename))


@app.get("/photo/{filename}")
def get_student_photo(filename: str):
    return FileResponse(os.path.join(UPLOAD_PHOTOS, os.path.basename(filename)))


@app.get("/discipline/photo/{filename}")
def get_discipline_photo(filename: str):
    return FileResponse(os.path.join(UPLOAD_DISCIPLINE, os.path.basename(filename)))

@app.get("/quiz/take/{quiz_id}", response_class=HTMLResponse)
def take_quiz_page(quiz_id: int, request: Request, user: dict = Depends(get_current_user), db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "student":
        return RedirectResponse("/login")
    c = db.cursor()
    c.execute("SELECT * FROM quizzes WHERE id = ?", (quiz_id,))
    quiz = c.fetchone()
    if not quiz:
        raise HTTPException(status_code=404)
    if not quiz["is_active"]:
        return RedirectResponse("/student?error=exam_inactive", status_code=status.HTTP_302_FOUND)

    c.execute("SELECT id FROM submissions WHERE quiz_id = ? AND student_id = ?", (quiz_id, user["id"]))
    existing_sub = c.fetchone()
    if existing_sub:
        return RedirectResponse(f"/quiz/result/{existing_sub['id']}", status_code=status.HTTP_302_FOUND)

    time_limit = quiz["time_limit_minutes"] if "time_limit_minutes" in quiz.keys() else None
    time_remaining = None
    if time_limit:
        now = int(time.time())
        c.execute("SELECT id, started_at, submitted_at FROM quiz_attempts WHERE quiz_id = ? AND student_id = ?", (quiz_id, user["id"]))
        attempt = c.fetchone()
        if attempt and attempt["submitted_at"]:
            c.execute("SELECT id FROM submissions WHERE quiz_id = ? AND student_id = ?", (quiz_id, user["id"]))
            sub = c.fetchone()
            if sub:
                return RedirectResponse(f"/quiz/result/{sub['id']}", status_code=status.HTTP_302_FOUND)
        if not attempt:
            c.execute("INSERT INTO quiz_attempts (quiz_id, student_id, started_at) VALUES (?, ?, ?)", (quiz_id, user["id"], now))
            db.commit()
            started_at = now
        else:
            started_at = attempt["started_at"]
        deadline = started_at + int(time_limit) * 60
        time_remaining = max(0, deadline - now)
        if time_remaining <= 0:
            quiz_data = json.loads(quiz["questions_json"])
            student_answers, criterion_scores, total_score = score_quiz(quiz_data["questions"], {})
            eval_result = {
                "criteria_scores": criterion_scores,
                "total_score": total_score,
                "overall_summary": f"{total_score} / 8 асуултад зөв хариулсан. (Хугацаа дууссан — автоматаар илгээгдсэн.)",
                "timed_out": True,
            }
            c.execute(
                "INSERT INTO submissions (quiz_id, student_id, responses_json, evaluation_json, total_score) VALUES (?, ?, ?, ?, ?)",
                (quiz_id, user["id"], json.dumps(student_answers), json.dumps(eval_result), total_score)
            )
            sub_id = c.lastrowid
            c.execute("UPDATE quiz_attempts SET submitted_at = ? WHERE quiz_id = ? AND student_id = ?", (now, quiz_id, user["id"]))
            db.commit()
            return RedirectResponse(f"/quiz/result/{sub_id}", status_code=status.HTTP_302_FOUND)

    quiz_data = json.loads(quiz["questions_json"])
    return templates.TemplateResponse(
        request=request,
        name="take_quiz.html",
        context={
            "user": user,
            "quiz": quiz,
            "quiz_data": quiz_data,
            "time_limit_minutes": time_limit,
            "time_remaining": time_remaining,
        }
    )


@app.post("/quiz/submit/{quiz_id}")
async def submit_quiz(
    quiz_id: int,
    request: Request,
    user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db)
):
    if not user or user["role"] != "student":
        raise HTTPException(status_code=403)
    
    c = db.cursor()
    c.execute("SELECT id FROM submissions WHERE quiz_id = ? AND student_id = ?", (quiz_id, user["id"]))
    existing = c.fetchone()
    if existing:
        return RedirectResponse(f"/quiz/result/{existing['id']}", status_code=status.HTTP_302_FOUND)

    c.execute("SELECT * FROM quizzes WHERE id = ?", (quiz_id,))
    quiz_row = c.fetchone()
    if not quiz_row:
        raise HTTPException(status_code=404, detail="Quiz not found")
    if not quiz_row["is_active"]:
        raise HTTPException(status_code=403, detail="Exam is not active")

    form_data = await request.form()
    timed_out = str(form_data.get("timed_out", "")).strip() in ("1", "true", "yes")
    time_limit = quiz_row["time_limit_minutes"] if "time_limit_minutes" in quiz_row.keys() else None
    if time_limit:
        c.execute("SELECT started_at FROM quiz_attempts WHERE quiz_id = ? AND student_id = ?", (quiz_id, user["id"]))
        att = c.fetchone()
        if att:
            deadline = att["started_at"] + int(time_limit) * 60
            if int(time.time()) > deadline + 5:
                timed_out = True

    quiz_data = json.loads(quiz_row["questions_json"])
    student_answers, criterion_scores, total_score = score_quiz(
        quiz_data["questions"], form_data
    )
    summary = f"{total_score} / 8 асуултад зөв хариулсан."
    if timed_out:
        summary += " (Хугацаа дууссан — автоматаар илгээгдсэн.)"
    eval_result = {
        "criteria_scores": criterion_scores,
        "total_score": total_score,
        "overall_summary": summary,
        "timed_out": timed_out,
    }

    c.execute(
        "INSERT INTO submissions (quiz_id, student_id, responses_json, evaluation_json, total_score) VALUES (?, ?, ?, ?, ?)",
        (quiz_id, user["id"], json.dumps(student_answers), json.dumps(eval_result), total_score)
    )
    sub_id = c.lastrowid
    c.execute("UPDATE quiz_attempts SET submitted_at = ? WHERE quiz_id = ? AND student_id = ?", (int(time.time()), quiz_id, user["id"]))
    db.commit()
    return RedirectResponse(f"/quiz/result/{sub_id}", status_code=status.HTTP_302_FOUND)

@app.get("/quiz/result/{submission_id}", response_class=HTMLResponse)
def view_result(
    submission_id: int,
    request: Request,
    user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db)
):
    if not user:
        return RedirectResponse("/login")
    c = db.cursor()
    c.execute('''
        SELECT s.*, q.title as quiz_title 
        FROM submissions s 
        JOIN quizzes q ON s.quiz_id = q.id 
        WHERE s.id = ?
    ''', (submission_id,))
    sub = c.fetchone()
    if not sub:
        raise HTTPException(status_code=404)
    
    eval_data = json.loads(sub["evaluation_json"])
    answers_data = json.loads(sub["responses_json"])
    
    # return templates.TemplateResponse( request=request, name="result.html")
    return templates.TemplateResponse(
        request=request, 
        name="result.html", 
        context={
            "user": user,
            "sub": sub,
            "eval": eval_data,
            "answers": answers_data
        }
    )


# --- 4 ХЭСЭГТЭЙ IB ШАЛГАЛТ (A-D, ХЭСЭГ ТУС БҮР 4 ОНОО) ---

def _ib_exam_form_values(form):
    """Normalize the shared teacher create/edit form fields."""
    enabled = lambda key: str(form.get(key) or "").strip().lower() in ("1", "on", "true", "yes")
    return {
        "title": str(form.get("title") or "").strip(),
        "description": str(form.get("description") or "").strip(),
        "grade": str(form.get("grade") or "").strip() or None,
        "lesson_id": _parse_int(form.get("lesson_id"), 0) or None,
        "time_limit_minutes": _parse_int(form.get("time_limit_minutes"), 30, 1, 600),
        "dictation_text": str(form.get("dictation_text") or "").strip() or None,
        "translation_check": 1 if enabled("translation_check") else 0,
        "b_no_paste": 1 if enabled("b_no_paste") else 0,
        "allow_retake": 1 if enabled("allow_retake") else 0,
        "image": form.get("prompt_image"),
    }


def _finalize_ib_exam(db: sqlite3.Connection, submission_id: int, exam, answers: dict,
                      files: list[dict], typed_keys: int, timed_out: bool):
    """Auto-grade a submission and persist scores/feedback."""
    teacher = db.execute(
        "SELECT gemini_api_key, deepseek_api_key FROM users WHERE id = ?",
        (exam["created_by"],),
    ).fetchone()
    result = score_ib_exam(
        sources_text=str(answers.get("sources") or ""),
        creative_files=files,
        creative_text=str(answers.get("creative_text") or ""),
        english_text=str(answers.get("english_source") or ""),
        mongolian_text=str(answers.get("mongolian_translation") or ""),
        typed_text=str(answers.get("typed_text") or ""),
        typed_keys=typed_keys,
        expected_text=str(exam["dictation_text"] or ""),
        translation_check=bool(exam["translation_check"]),
        google_key=os.environ.get("GOOGLE_TRANSLATE_API_KEY"),
        gemini_key=(teacher["gemini_api_key"] if teacher else None),
        deepseek_key=(teacher["deepseek_api_key"] if teacher else None),
    )
    answers["creative_files"] = files
    now = int(time.time())
    db.execute(
        """UPDATE ib_exam_submissions
           SET status = 'submitted', answers_json = ?, criteria_json = ?, total_score = ?,
               ib_score = ?, feedback_json = ?, submitted_at = COALESCE(submitted_at, ?),
               timed_out = ?, graded_at = ?
           WHERE id = ?""",
        (
            json.dumps(answers, ensure_ascii=False),
            json.dumps(result["criteria"], ensure_ascii=False),
            result["total_score"], result["ib_score"],
            json.dumps(result["feedback"], ensure_ascii=False),
            now, 1 if timed_out else 0, now, submission_id,
        ),
    )
    db.commit()


@app.get("/teacher/ib-exam", response_class=HTMLResponse)
def teacher_ib_exam_page(request: Request, user: dict = Depends(get_current_user),
                         db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    exams = [dict(row) for row in db.execute(
        """SELECT e.*, l.title AS lesson_title,
                  (SELECT COUNT(*) FROM ib_exam_submissions s WHERE s.exam_id = e.id) AS submission_count
           FROM ib_exams e LEFT JOIN lessons l ON l.id = e.lesson_id ORDER BY e.id DESC"""
    ).fetchall()]
    lessons = [dict(row) for row in db.execute(
        "SELECT id, title FROM lessons ORDER BY id DESC"
    ).fetchall()]
    return templates.TemplateResponse(
        request=request, name="teacher_ib_exam.html",
        context={"user": user, "exams": exams, "lessons": lessons,
                 "grade_options": GRADE_OPTIONS},
    )


@app.post("/teacher/ib-exam")
async def teacher_ib_exam_create(request: Request, user: dict = Depends(get_current_user),
                                 db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    form = await request.form()
    values = _ib_exam_form_values(form)
    if not values["title"]:
        return RedirectResponse("/teacher/ib-exam?error=missing_title", status_code=status.HTTP_302_FOUND)
    saved = _save_ib_exam_upload(values["image"], f"ibprompt_{user['id']}",
                                 UPLOAD_IB_EXAM_IMAGE, IB_IMAGE_EXTENSIONS)
    now = int(time.time())
    db.execute(
        """INSERT INTO ib_exams
           (title, description, grade, lesson_id, prompt_image_path, dictation_text,
            time_limit_minutes, translation_check, b_no_paste, allow_retake,
            is_active, created_by, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)""",
        (
            values["title"], values["description"], values["grade"], values["lesson_id"],
            saved[0] if saved else None, values["dictation_text"],
            values["time_limit_minutes"], values["translation_check"], values["b_no_paste"],
            values["allow_retake"], user["id"], now, now,
        ),
    )
    db.commit()
    return RedirectResponse("/teacher/ib-exam?created=1", status_code=status.HTTP_302_FOUND)


@app.post("/teacher/ib-exam/{exam_id}/edit")
async def teacher_ib_exam_edit(exam_id: int, request: Request,
                               user: dict = Depends(get_current_user),
                               db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    exam = db.execute("SELECT * FROM ib_exams WHERE id = ?", (exam_id,)).fetchone()
    if not exam:
        raise HTTPException(status_code=404)
    form = await request.form()
    values = _ib_exam_form_values(form)
    if not values["title"]:
        return RedirectResponse(f"/teacher/ib-exam/{exam_id}?error=missing_title",
                                status_code=status.HTTP_302_FOUND)
    image_path = exam["prompt_image_path"]
    saved = _save_ib_exam_upload(values["image"], f"ibprompt_{user['id']}",
                                 UPLOAD_IB_EXAM_IMAGE, IB_IMAGE_EXTENSIONS)
    if saved:
        image_path = saved[0]
    db.execute(
        """UPDATE ib_exams
           SET title = ?, description = ?, grade = ?, lesson_id = ?, prompt_image_path = ?,
               dictation_text = ?, time_limit_minutes = ?, translation_check = ?,
               b_no_paste = ?, allow_retake = ?, updated_at = ?
           WHERE id = ?""",
        (
            values["title"], values["description"], values["grade"], values["lesson_id"],
            image_path, values["dictation_text"], values["time_limit_minutes"],
            values["translation_check"], values["b_no_paste"], values["allow_retake"],
            int(time.time()), exam_id,
        ),
    )
    db.commit()
    return RedirectResponse(f"/teacher/ib-exam/{exam_id}?updated=1", status_code=status.HTTP_302_FOUND)


@app.post("/teacher/ib-exam/{exam_id}/toggle")
def teacher_ib_exam_toggle(exam_id: int, user: dict = Depends(get_current_user),
                           db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    exam = db.execute("SELECT is_active FROM ib_exams WHERE id = ?", (exam_id,)).fetchone()
    if not exam:
        raise HTTPException(status_code=404)
    db.execute("UPDATE ib_exams SET is_active = ? WHERE id = ?", (0 if exam["is_active"] else 1, exam_id))
    db.commit()
    return RedirectResponse("/teacher/ib-exam", status_code=status.HTTP_302_FOUND)


@app.post("/teacher/ib-exam/{exam_id}/toggle-b-paste")
def teacher_ib_exam_toggle_b_paste(exam_id: int, user: dict = Depends(get_current_user),
                                   db: sqlite3.Connection = Depends(get_db)):
    """Switch Criterion B between free paste and type-only mode."""
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    exam = db.execute("SELECT b_no_paste FROM ib_exams WHERE id = ?", (exam_id,)).fetchone()
    if not exam:
        raise HTTPException(status_code=404)
    db.execute(
        "UPDATE ib_exams SET b_no_paste = ?, updated_at = ? WHERE id = ?",
        (0 if exam["b_no_paste"] else 1, int(time.time()), exam_id),
    )
    db.commit()
    return RedirectResponse(f"/teacher/ib-exam/{exam_id}", status_code=status.HTTP_302_FOUND)


@app.post("/teacher/ib-exam/{exam_id}/toggle-retake")
def teacher_ib_exam_toggle_retake(exam_id: int, user: dict = Depends(get_current_user),
                                  db: sqlite3.Connection = Depends(get_db)):
    """Allow or block students from retaking this exam."""
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    exam = db.execute("SELECT allow_retake FROM ib_exams WHERE id = ?", (exam_id,)).fetchone()
    if not exam:
        raise HTTPException(status_code=404)
    db.execute(
        "UPDATE ib_exams SET allow_retake = ?, updated_at = ? WHERE id = ?",
        (0 if exam["allow_retake"] else 1, int(time.time()), exam_id),
    )
    db.commit()
    return RedirectResponse(f"/teacher/ib-exam/{exam_id}?retake_toggled=1", status_code=status.HTTP_302_FOUND)


@app.get("/teacher/ib-exam/{exam_id}", response_class=HTMLResponse)
def teacher_ib_exam_detail(exam_id: int, request: Request,
                           user: dict = Depends(get_current_user),
                           db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    exam = db.execute("SELECT * FROM ib_exams WHERE id = ?", (exam_id,)).fetchone()
    if not exam:
        raise HTTPException(status_code=404)
    submissions = []
    for row in db.execute(
        """SELECT s.*, u.name, u.surname, u.username, u.student_code
           FROM ib_exam_submissions s JOIN users u ON u.id = s.student_id
           WHERE s.exam_id = ? ORDER BY u.surname, u.name""",
        (exam_id,),
    ).fetchall():
        item = dict(row)
        item["criteria"] = _load_json_object(row["criteria_json"])
        item["answers"] = _load_json_object(row["answers_json"])
        item["feedback"] = _load_json_object(row["feedback_json"])
        submissions.append(item)
    return templates.TemplateResponse(
        request=request, name="teacher_ib_exam_detail.html",
        context={"user": user, "exam": dict(exam), "submissions": submissions,
                 "criteria": IB_EXAM_CRITERIA, "grade_options": GRADE_OPTIONS,
                 "lessons": [dict(row) for row in db.execute(
                     "SELECT id, title FROM lessons ORDER BY id DESC"
                 ).fetchall()]},
    )


@app.post("/teacher/ib-exam/{exam_id}/submission/{submission_id}/grade")
async def teacher_ib_exam_manual_grade(
    exam_id: int, submission_id: int, request: Request,
    user: dict = Depends(get_current_user), db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    sub = db.execute(
        "SELECT * FROM ib_exam_submissions WHERE id = ? AND exam_id = ?",
        (submission_id, exam_id),
    ).fetchone()
    if not sub:
        raise HTTPException(status_code=404)
    form = await request.form()
    criteria = _load_json_object(sub["criteria_json"], {letter: 0 for letter in IB_EXAM_CRITERIA})
    for letter in IB_EXAM_CRITERIA:
        criteria[letter] = _parse_int(form.get(f"score_{letter}"), 0, 0, CRITERION_MAX)
    total = sum(int(criteria[letter]) for letter in IB_EXAM_CRITERIA)
    db.execute(
        """UPDATE ib_exam_submissions
           SET criteria_json = ?, total_score = ?, ib_score = ?, status = 'graded',
               manual_note = ?, graded_at = ?
           WHERE id = ?""",
        (
            json.dumps(criteria, ensure_ascii=False), total, int(round(total / 4)),
            str(form.get("manual_note") or "").strip()[:2000], int(time.time()), submission_id,
        ),
    )
    db.commit()
    return RedirectResponse(f"/teacher/ib-exam/{exam_id}?saved=1", status_code=status.HTTP_302_FOUND)


@app.get("/ib-exam/prompt/{filename}")
def ib_exam_prompt_image(filename: str, user: dict = Depends(get_current_user)):
    if not user:
        raise HTTPException(status_code=403)
    safe = os.path.basename(filename)
    return FileResponse(os.path.join(UPLOAD_IB_EXAM_IMAGE, safe))


@app.get("/ib-exam/file/{filename}")
def ib_exam_creative_file(filename: str, user: dict = Depends(get_current_user)):
    if not user:
        raise HTTPException(status_code=403)
    safe = os.path.basename(filename)
    return FileResponse(os.path.join(UPLOAD_IB_EXAM_FILES, safe))


@app.get("/student/ib-exam", response_class=HTMLResponse)
def student_ib_exam_page(request: Request, user: dict = Depends(get_current_user),
                         db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "student":
        return RedirectResponse("/login")
    visible_ids = {lesson["id"] for lesson in _visible_lessons_for_student(db, user["grade"] or "")}
    rows = db.execute(
        """SELECT e.*, s.id AS submission_id, s.status AS submission_status,
                  s.total_score, s.ib_score
           FROM ib_exams e
           LEFT JOIN ib_exam_submissions s ON s.exam_id = e.id AND s.student_id = ?
           WHERE e.is_active = 1 AND (e.grade IS NULL OR e.grade = '' OR lower(e.grade) = lower(?))
           ORDER BY e.id DESC""",
        (user["id"], user["grade"] or ""),
    ).fetchall()
    exams = [dict(row) for row in rows
             if not row["lesson_id"] or row["lesson_id"] in visible_ids]
    return templates.TemplateResponse(
        request=request, name="student_ib_exam.html",
        context={"user": user, "exams": exams},
    )


@app.get("/student/ib-exam/{exam_id}", response_class=HTMLResponse)
def student_ib_exam_take(exam_id: int, request: Request,
                         user: dict = Depends(get_current_user),
                         db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "student":
        return RedirectResponse("/login")
    exam = db.execute("SELECT * FROM ib_exams WHERE id = ?", (exam_id,)).fetchone()
    if not exam:
        raise HTTPException(status_code=404)
    if not exam["is_active"]:
        return RedirectResponse("/student?error=exam_inactive", status_code=status.HTTP_302_FOUND)
    if (exam["grade"] or "") and (exam["grade"] or "").lower() != (user["grade"] or "").lower():
        raise HTTPException(status_code=404)
    if exam["lesson_id"] and exam["lesson_id"] not in {
        lesson["id"] for lesson in _visible_lessons_for_student(db, user["grade"] or "")
    }:
        raise HTTPException(status_code=404)

    now = int(time.time())
    sub = db.execute(
        "SELECT * FROM ib_exam_submissions WHERE exam_id = ? AND student_id = ?",
        (exam_id, user["id"]),
    ).fetchone()
    if sub and sub["status"] in ("submitted", "graded"):
        if exam["allow_retake"]:
            db.execute(
                """UPDATE ib_exam_submissions
                   SET status = 'in_progress', answers_json = '{}', criteria_json = NULL,
                       total_score = NULL, ib_score = NULL, feedback_json = NULL,
                       started_at = ?, submitted_at = NULL, timed_out = 0,
                       manual_note = NULL, graded_at = NULL
                   WHERE id = ?""",
                (now, sub["id"]),
            )
            db.commit()
            sub = db.execute("SELECT * FROM ib_exam_submissions WHERE id = ?", (sub["id"],)).fetchone()
        else:
            return RedirectResponse(f"/student/ib-exam/{exam_id}/result", status_code=status.HTTP_302_FOUND)
    if sub:
        submission_id = sub["id"]
        started_at = sub["started_at"] or now
        if not sub["started_at"]:
            db.execute("UPDATE ib_exam_submissions SET started_at = ? WHERE id = ?", (now, submission_id))
            db.commit()
    else:
        db.execute(
            """INSERT INTO ib_exam_submissions
               (exam_id, student_id, status, started_at, answers_json)
               VALUES (?, ?, 'in_progress', ?, '{}')""",
            (exam_id, user["id"], now),
        )
        db.commit()
        submission_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
        started_at = now

    time_limit = int(exam["time_limit_minutes"] or 0)
    remaining = max(0, started_at + time_limit * 60 - now) if time_limit else None
    if remaining is not None and remaining <= 0:
        _finalize_ib_exam(db, submission_id, exam, {}, [], 0, True)
        return RedirectResponse(f"/student/ib-exam/{exam_id}/result", status_code=status.HTTP_302_FOUND)

    answers = _load_json_object(sub["answers_json"]) if sub else {}
    return templates.TemplateResponse(
        request=request, name="student_ib_exam_take.html",
        context={"user": user, "exam": dict(exam), "answers": answers,
                 "time_limit_minutes": time_limit, "time_remaining": remaining},
    )


@app.post("/student/ib-exam/{exam_id}/submit")
async def student_ib_exam_submit(exam_id: int, request: Request,
                                 user: dict = Depends(get_current_user),
                                 db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "student":
        raise HTTPException(status_code=403)
    exam = db.execute("SELECT * FROM ib_exams WHERE id = ?", (exam_id,)).fetchone()
    if not exam or not exam["is_active"]:
        raise HTTPException(status_code=403, detail="Шалгалт идэвхгүй байна")
    sub = db.execute(
        "SELECT * FROM ib_exam_submissions WHERE exam_id = ? AND student_id = ?",
        (exam_id, user["id"]),
    ).fetchone()
    if not sub:
        raise HTTPException(status_code=400, detail="Шалгалт эхлээгүй байна")
    if sub["status"] in ("submitted", "graded"):
        return RedirectResponse(f"/student/ib-exam/{exam_id}/result", status_code=status.HTTP_302_FOUND)

    form = await request.form()
    timed_out = str(form.get("timed_out") or "").strip().lower() in ("1", "true", "yes")
    time_limit = int(exam["time_limit_minutes"] or 0)
    if time_limit and sub["started_at"]:
        if int(time.time()) > sub["started_at"] + time_limit * 60 + 5:
            timed_out = True

    files = []
    for upload in form.getlist("creative_files"):
        saved = _save_ib_exam_upload(upload, f"ibcreative_{user['id']}",
                                     UPLOAD_IB_EXAM_FILES, ALLOWED_CREATIVE_EXTENSIONS)
        if saved:
            files.append({"filename": saved[1], "path": saved[0]})

    answers = {
        "sources": str(form.get("sources") or "")[:12000],
        "creative_text": str(form.get("creative_text") or "")[:12000],
        "english_source": str(form.get("english_source") or "")[:12000],
        "mongolian_translation": str(form.get("mongolian_translation") or "")[:12000],
        "typed_text": str(form.get("typed_text") or "")[:12000],
    }
    typed_keys = _parse_int(form.get("typed_keys"), 0, 0, 100000)
    _finalize_ib_exam(db, sub["id"], exam, answers, files, typed_keys, timed_out)
    return RedirectResponse(f"/student/ib-exam/{exam_id}/result", status_code=status.HTTP_302_FOUND)


@app.get("/student/ib-exam/{exam_id}/result", response_class=HTMLResponse)
def student_ib_exam_result(exam_id: int, request: Request,
                           user: dict = Depends(get_current_user),
                           db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "student":
        return RedirectResponse("/login")
    sub = db.execute(
        """SELECT s.*, e.title AS exam_title, e.description, e.allow_retake
           FROM ib_exam_submissions s JOIN ib_exams e ON e.id = s.exam_id
           WHERE s.exam_id = ? AND s.student_id = ?""",
        (exam_id, user["id"]),
    ).fetchone()
    if not sub:
        raise HTTPException(status_code=404)
    return templates.TemplateResponse(
        request=request, name="student_ib_exam_result.html",
        context={
            "user": user, "exam_id": exam_id,
            "exam_title": sub["exam_title"], "exam_description": sub["description"],
            "allow_retake": bool(sub["allow_retake"]),
            "submission": dict(sub),
            "criteria": _load_json_object(sub["criteria_json"]),
            "answers": _load_json_object(sub["answers_json"]),
            "feedback": _load_json_object(sub["feedback_json"]),
            "criteria_letters": IB_EXAM_CRITERIA,
        },
    )


# --- IB TERM SETUP: ANGI, ULIRAL, HICHEEL, UNIT PLAN, HUVAAR ---

def _setup_counts(db: sqlite3.Connection) -> dict:
    counts = {}
    for key, table in (
        ("grades", "grades"), ("terms", "academic_terms"), ("lessons", "lessons"),
        ("unit_plans", "ib_unit_plans"), ("timetable", "lesson_timetables"),
        ("sessions", "lesson_sessions"), ("assignments", "seven11_exams"),
    ):
        counts[key] = db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    return counts


@app.get("/teacher/setup", response_class=HTMLResponse)
def teacher_setup_page(request: Request, user: dict = Depends(get_current_user),
                       db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    return templates.TemplateResponse(
        request=request, name="teacher_setup.html",
        context={"user": user, "counts": _setup_counts(db)},
    )


@app.get("/teacher/setup/grades", response_class=HTMLResponse)
def teacher_grades_page(request: Request, user: dict = Depends(get_current_user),
                        db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    rows = db.execute(
        """SELECT g.*, (SELECT COUNT(*) FROM users u
                       WHERE u.role = 'student' AND lower(u.grade) = lower(g.name)) as student_count
           FROM grades g ORDER BY g.level, g.section"""
    ).fetchall()
    return templates.TemplateResponse(
        request=request, name="teacher_grades.html",
        context={"user": user, "grades": [dict(r) for r in rows]},
    )


@app.post("/teacher/setup/grades")
def teacher_grade_create(name: str = Form(...), user: dict = Depends(get_current_user),
                         db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    normalized = (name or "").strip().lower()
    parsed = parse_grade(normalized)
    if not parsed:
        return RedirectResponse("/teacher/setup/grades?error=invalid", status_code=status.HTTP_302_FOUND)
    try:
        db.execute(
            "INSERT INTO grades (name, level, section, is_active, created_at) VALUES (?, ?, ?, 1, ?)",
            (normalized, parsed[0], parsed[1], int(time.time())),
        )
        db.commit()
    except sqlite3.IntegrityError:
        return RedirectResponse("/teacher/setup/grades?error=exists", status_code=status.HTTP_302_FOUND)
    return RedirectResponse("/teacher/setup/grades?created=1", status_code=status.HTTP_302_FOUND)


@app.post("/teacher/setup/grades/{grade_id}/edit")
def teacher_grade_edit(grade_id: int, name: str = Form(...), user: dict = Depends(get_current_user),
                       db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    old_name = _grade_name(db, grade_id)
    normalized = (name or "").strip().lower()
    parsed = parse_grade(normalized)
    if not parsed or not old_name:
        return RedirectResponse("/teacher/setup/grades?error=invalid", status_code=status.HTTP_302_FOUND)
    try:
        db.execute(
            "UPDATE grades SET name = ?, level = ?, section = ? WHERE id = ?",
            (normalized, parsed[0], parsed[1], grade_id),
        )
    except sqlite3.IntegrityError:
        return RedirectResponse("/teacher/setup/grades?error=exists", status_code=status.HTTP_302_FOUND)
    if normalized != old_name:
        for table in ("users", "attendance_records", "discipline_records"):
            db.execute(f"UPDATE {table} SET grade = ? WHERE lower(grade) = lower(?)",
                       (normalized, old_name))
    db.commit()
    return RedirectResponse("/teacher/setup/grades?updated=1", status_code=status.HTTP_302_FOUND)


@app.post("/teacher/setup/grades/{grade_id}/delete")
def teacher_grade_delete(grade_id: int, user: dict = Depends(get_current_user),
                         db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    grade_name = _grade_name(db, grade_id)
    for sql in (
        """DELETE FROM criteria_scores WHERE session_id IN
           (SELECT id FROM lesson_sessions WHERE grade_id = ?)""",
        """DELETE FROM attendance_marks WHERE session_id IN
           (SELECT id FROM lesson_sessions WHERE grade_id = ?)""",
        """DELETE FROM lesson_conduct_records WHERE session_id IN
           (SELECT id FROM lesson_sessions WHERE grade_id = ?)""",
        "DELETE FROM lesson_sessions WHERE grade_id = ?",
        "DELETE FROM lesson_grades WHERE grade_id = ?",
        "DELETE FROM lesson_timetables WHERE grade_id = ?",
        "DELETE FROM term_attendance_config WHERE grade_id = ?",
        """DELETE FROM data_analysis_submissions WHERE assignment_id IN
           (SELECT id FROM data_analysis_assignments WHERE grade_id = ?)""",
        "DELETE FROM data_analysis_assignments WHERE grade_id = ?",
    ):
        db.execute(sql, (grade_id,))
    db.execute(
        "DELETE FROM term_grade_overrides WHERE student_id IN (SELECT id FROM users WHERE lower(grade) = lower(?))",
        (grade_name,),
    )
    db.execute("DELETE FROM grades WHERE id = ?", (grade_id,))
    db.commit()
    return RedirectResponse("/teacher/setup/grades?deleted=1", status_code=status.HTTP_302_FOUND)


@app.get("/teacher/setup/terms", response_class=HTMLResponse)
def teacher_terms_page(request: Request, user: dict = Depends(get_current_user),
                       db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    rows = []
    for term in _all_terms(db):
        item = dict(term)
        item["sessions"] = db.execute(
            "SELECT COUNT(*) FROM lesson_sessions WHERE term_id = ? AND date >= ? AND date <= ?",
            (term["id"], term["start_date"], term["end_date"]),
        ).fetchone()[0]
        rows.append(item)
    return templates.TemplateResponse(
        request=request, name="teacher_terms.html",
        context={"user": user, "terms": rows},
    )


@app.post("/teacher/setup/terms")
def teacher_term_create(
    name: str = Form(...), school_year: str = Form(""), start_date: str = Form(...),
    end_date: str = Form(...), weeks: str = Form(""), user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    start, end = _parse_date(start_date), _parse_date(end_date)
    if not start or not end or end < start:
        return RedirectResponse("/teacher/setup/terms?error=invalid_dates", status_code=status.HTTP_302_FOUND)
    computed = _weeks_between(start.isoformat(), end.isoformat())
    week_count = _parse_int(weeks, computed, 1, 52) if str(weeks or "").strip() else computed
    year = (school_year or "").strip() or _default_school_year()[0]
    db.execute(
        """INSERT INTO academic_terms (name, school_year, start_date, end_date, weeks, is_active, created_at)
           VALUES (?, ?, ?, ?, ?, 1, ?)""",
        ((name or "").strip(), year, start.isoformat(), end.isoformat(), week_count, int(time.time())),
    )
    db.commit()
    return RedirectResponse("/teacher/setup/terms?created=1", status_code=status.HTTP_302_FOUND)


@app.post("/teacher/setup/terms/{term_id}/edit")
def teacher_term_edit(
    term_id: int, name: str = Form(...), school_year: str = Form(""),
    start_date: str = Form(...), end_date: str = Form(...), weeks: str = Form(""),
    user: dict = Depends(get_current_user), db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    if not db.execute("SELECT 1 FROM academic_terms WHERE id = ?", (term_id,)).fetchone():
        raise HTTPException(status_code=404)
    start, end = _parse_date(start_date), _parse_date(end_date)
    if not start or not end or end < start or not (name or "").strip():
        return RedirectResponse("/teacher/setup/terms?error=invalid_dates", status_code=status.HTTP_302_FOUND)
    computed = _weeks_between(start.isoformat(), end.isoformat())
    week_count = _parse_int(weeks, computed, 1, 52) if str(weeks or "").strip() else computed
    db.execute(
        """UPDATE academic_terms
           SET name = ?, school_year = ?, start_date = ?, end_date = ?, weeks = ?
           WHERE id = ?""",
        ((name or "").strip(), (school_year or "").strip() or _default_school_year()[0],
         start.isoformat(), end.isoformat(), week_count, term_id),
    )
    # Remove out-of-range sessions that have no grading data attached.
    db.execute(
        """DELETE FROM lesson_sessions
           WHERE term_id = ?
             AND (date < ? OR date > ?)
             AND NOT EXISTS (SELECT 1 FROM attendance_marks am WHERE am.session_id = lesson_sessions.id)
             AND NOT EXISTS (SELECT 1 FROM criteria_scores cs WHERE cs.session_id = lesson_sessions.id)
             AND NOT EXISTS (SELECT 1 FROM lesson_conduct_records lc WHERE lc.session_id = lesson_sessions.id)""",
        (term_id, start.isoformat(), end.isoformat()),
    )
    db.commit()
    return RedirectResponse("/teacher/setup/terms?updated=1", status_code=status.HTTP_302_FOUND)


@app.post("/teacher/setup/terms/{term_id}/delete")
def teacher_term_delete(term_id: int, user: dict = Depends(get_current_user),
                        db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    for sql in (
        "DELETE FROM criteria_scores WHERE session_id IN (SELECT id FROM lesson_sessions WHERE term_id = ?)",
        "DELETE FROM attendance_marks WHERE session_id IN (SELECT id FROM lesson_sessions WHERE term_id = ?)",
        "DELETE FROM lesson_conduct_records WHERE session_id IN (SELECT id FROM lesson_sessions WHERE term_id = ?)",
    ):
        db.execute(sql, (term_id,))
    db.execute(
        """DELETE FROM data_analysis_submissions WHERE assignment_id IN
           (SELECT id FROM data_analysis_assignments WHERE term_id = ?)""",
        (term_id,),
    )
    for sql in (
        "DELETE FROM lesson_sessions WHERE term_id = ?",
        "DELETE FROM lesson_timetables WHERE term_id = ?",
        "DELETE FROM term_attendance_config WHERE term_id = ?",
        "DELETE FROM data_analysis_assignments WHERE term_id = ?",
        "DELETE FROM term_grade_overrides WHERE term_id = ?",
        "DELETE FROM academic_terms WHERE id = ?",
    ):
        db.execute(sql, (term_id,))
    db.commit()
    return RedirectResponse("/teacher/setup/terms?deleted=1", status_code=status.HTTP_302_FOUND)


@app.get("/teacher/setup/lessons", response_class=HTMLResponse)
def teacher_lessons_page(request: Request, user: dict = Depends(get_current_user),
                         db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    rows = []
    for lesson in db.execute("SELECT * FROM lessons ORDER BY id DESC").fetchall():
        item = dict(lesson)
        item["teachers"] = [dict(r) for r in db.execute(
            """SELECT u.id, u.name, u.username FROM lesson_teachers lt
               JOIN users u ON u.id = lt.teacher_id WHERE lt.lesson_id = ? ORDER BY u.id""",
            (lesson["id"],),
        ).fetchall()]
        item["grades"] = [r[0] for r in db.execute(
            """SELECT g.name FROM lesson_grades lg JOIN grades g ON g.id = lg.grade_id
               WHERE lg.lesson_id = ? ORDER BY g.level, g.section""",
            (lesson["id"],),
        ).fetchall()]
        item["grade_ids"] = [r[0] for r in db.execute(
            "SELECT grade_id FROM lesson_grades WHERE lesson_id = ?", (lesson["id"],)
        ).fetchall()]
        item["teacher_ids"] = [r[0] for r in db.execute(
            "SELECT teacher_id FROM lesson_teachers WHERE lesson_id = ?", (lesson["id"],)
        ).fetchall()]
        item["unit_plans"] = db.execute(
            "SELECT COUNT(*) FROM ib_unit_plans WHERE lesson_id = ?", (lesson["id"],)
        ).fetchone()[0]
        rows.append(item)
    return templates.TemplateResponse(
        request=request, name="teacher_lessons.html",
        context={
            "user": user, "lessons": rows,
            "teachers": [dict(r) for r in db.execute(
                "SELECT id, name, username FROM users WHERE role = 'teacher' ORDER BY id"
            ).fetchall()],
            "grades": _all_grades(db),
        },
    )


@app.post("/teacher/setup/lessons")
async def teacher_lesson_register(request: Request, user: dict = Depends(get_current_user),
                                  db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    form = await request.form()
    title = str(form.get("title") or "").strip()
    lesson_id = _parse_int(form.get("lesson_id"), 0)
    teacher_ids = [_parse_int(v) for v in form.getlist("teacher_ids") if str(v).strip()]
    grade_ids = [_parse_int(v) for v in form.getlist("grade_ids") if str(v).strip()]
    if not lesson_id and not title:
        return RedirectResponse("/teacher/setup/lessons?error=missing_title", status_code=status.HTTP_302_FOUND)
    if not teacher_ids or not grade_ids:
        return RedirectResponse("/teacher/setup/lessons?error=missing_mapping", status_code=status.HTTP_302_FOUND)
    if not lesson_id:
        db.execute(
            "INSERT INTO lessons (title, filename, teacher_id) VALUES (?, NULL, ?)",
            (title, teacher_ids[0]),
        )
        lesson_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
    for teacher_id in teacher_ids:
        db.execute("INSERT OR IGNORE INTO lesson_teachers (lesson_id, teacher_id) VALUES (?, ?)",
                   (lesson_id, teacher_id))
    for grade_id in grade_ids:
        db.execute("INSERT OR IGNORE INTO lesson_grades (lesson_id, grade_id) VALUES (?, ?)",
                   (lesson_id, grade_id))
    db.execute("UPDATE lessons SET teacher_id = COALESCE(teacher_id, ?) WHERE id = ?",
               (teacher_ids[0], lesson_id))
    db.commit()
    return RedirectResponse(f"/teacher/setup/lessons/{lesson_id}?created=1", status_code=status.HTTP_302_FOUND)


@app.post("/teacher/setup/lessons/{lesson_id}/edit")
async def teacher_lesson_edit(lesson_id: int, request: Request, user: dict = Depends(get_current_user),
                              db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    if not db.execute("SELECT 1 FROM lessons WHERE id = ?", (lesson_id,)).fetchone():
        raise HTTPException(status_code=404)
    form = await request.form()
    title = str(form.get("title") or "").strip()
    teacher_ids = [_parse_int(v) for v in form.getlist("teacher_ids") if str(v).strip()]
    grade_ids = [_parse_int(v) for v in form.getlist("grade_ids") if str(v).strip()]
    if not title or not teacher_ids or not grade_ids:
        return RedirectResponse("/teacher/setup/lessons?error=missing_mapping", status_code=status.HTTP_302_FOUND)
    db.execute("UPDATE lessons SET title = ?, teacher_id = ? WHERE id = ?",
               (title, teacher_ids[0], lesson_id))
    db.execute("DELETE FROM lesson_teachers WHERE lesson_id = ?", (lesson_id,))
    db.execute("DELETE FROM lesson_grades WHERE lesson_id = ?", (lesson_id,))
    for teacher_id in teacher_ids:
        db.execute("INSERT OR IGNORE INTO lesson_teachers (lesson_id, teacher_id) VALUES (?, ?)",
                   (lesson_id, teacher_id))
    for grade_id in grade_ids:
        db.execute("INSERT OR IGNORE INTO lesson_grades (lesson_id, grade_id) VALUES (?, ?)",
                   (lesson_id, grade_id))
    db.commit()
    return RedirectResponse("/teacher/setup/lessons?updated=1", status_code=status.HTTP_302_FOUND)


@app.get("/teacher/setup/lessons/{lesson_id}", response_class=HTMLResponse)
def teacher_lesson_detail(lesson_id: int, request: Request, user: dict = Depends(get_current_user),
                          db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    lesson = db.execute("SELECT * FROM lessons WHERE id = ?", (lesson_id,)).fetchone()
    if not lesson:
        raise HTTPException(status_code=404)
    unit_plans = [dict(r) for r in db.execute(
        "SELECT * FROM ib_unit_plans WHERE lesson_id = ? ORDER BY id DESC", (lesson_id,)
    ).fetchall()]
    sessions = [dict(r) for r in db.execute(
        """SELECT s.*, t.name as term_name, g.name as grade_name
           FROM lesson_sessions s JOIN academic_terms t ON t.id = s.term_id
           JOIN grades g ON g.id = s.grade_id WHERE s.lesson_id = ?
           ORDER BY s.date DESC""",
        (lesson_id,),
    ).fetchall()]
    return templates.TemplateResponse(
        request=request, name="teacher_lesson_detail.html",
        context={
            "user": user, "lesson": dict(lesson), "unit_plans": unit_plans,
            "sessions": sessions, "criteria": CRITERION_LETTERS,
        },
    )


@app.get("/teacher/setup/unit-plans", response_class=HTMLResponse)
def teacher_unit_plans_page(request: Request, user: dict = Depends(get_current_user),
                            db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    plans = [dict(r) for r in db.execute(
        """SELECT p.*, l.title as lesson_title FROM ib_unit_plans p
           JOIN lessons l ON l.id = p.lesson_id ORDER BY p.id DESC"""
    ).fetchall()]
    return templates.TemplateResponse(
        request=request, name="teacher_unit_plans.html",
        context={"user": user, "plans": plans, "lessons": [dict(r) for r in db.execute(
            "SELECT id, title FROM lessons ORDER BY id DESC"
        ).fetchall()]},
    )


@app.post("/teacher/setup/unit-plans")
def teacher_unit_plan_create(
    lesson_id: int = Form(...), title: str = Form(...), unit_code: str = Form(""),
    description: str = Form(""), atl_skills: str = Form(""), max_score: str = Form("8"),
    user: dict = Depends(get_current_user), db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    if not (title or "").strip():
        return RedirectResponse("/teacher/setup/unit-plans?error=missing_title", status_code=status.HTTP_302_FOUND)
    db.execute(
        """INSERT INTO ib_unit_plans
           (lesson_id, title, unit_code, description, atl_skills, max_score, created_by, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (lesson_id, title.strip(), (unit_code or "").strip(), (description or "").strip(),
         (atl_skills or "").strip(), _parse_int(max_score, 8, 1, 100), user["id"], int(time.time())),
    )
    db.commit()
    return RedirectResponse("/teacher/setup/unit-plans?created=1", status_code=status.HTTP_302_FOUND)


@app.post("/teacher/setup/unit-plans/{plan_id}/edit")
def teacher_unit_plan_edit(
    plan_id: int, lesson_id: int = Form(...), title: str = Form(...), unit_code: str = Form(""),
    description: str = Form(""), atl_skills: str = Form(""), max_score: str = Form("8"),
    user: dict = Depends(get_current_user), db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    if not (title or "").strip():
        return RedirectResponse("/teacher/setup/unit-plans?error=missing_title", status_code=status.HTTP_302_FOUND)
    db.execute(
        """UPDATE ib_unit_plans SET lesson_id = ?, title = ?, unit_code = ?, description = ?,
           atl_skills = ?, max_score = ? WHERE id = ?""",
        (lesson_id, title.strip(), (unit_code or "").strip(), (description or "").strip(),
         (atl_skills or "").strip(), _parse_int(max_score, 8, 1, 100), plan_id),
    )
    db.commit()
    return RedirectResponse("/teacher/setup/unit-plans?updated=1", status_code=status.HTTP_302_FOUND)


@app.post("/teacher/setup/unit-plans/{plan_id}/delete")
def teacher_unit_plan_delete(plan_id: int, user: dict = Depends(get_current_user),
                             db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    for sql in (
        "UPDATE criteria_scores SET unit_plan_id = NULL WHERE unit_plan_id = ?",
        "UPDATE data_analysis_assignments SET unit_plan_id = NULL WHERE unit_plan_id = ?",
        "DELETE FROM ib_unit_plans WHERE id = ?",
    ):
        db.execute(sql, (plan_id,))
    db.commit()
    return RedirectResponse("/teacher/setup/unit-plans?deleted=1", status_code=status.HTTP_302_FOUND)


@app.get("/teacher/timetable", response_class=HTMLResponse)
def teacher_timetable_page(
    request: Request, term_id: Optional[int] = None, grade_id: Optional[int] = None,
    student_id: Optional[int] = None,
    user: dict = Depends(get_current_user), db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    terms, grades = _all_terms(db), _all_grades(db)
    selected_term = term_id or next((t["id"] for t in terms if t["is_active"]), terms[0]["id"] if terms else 0)
    selected_grade = grade_id or next((g["id"] for g in grades if g["is_active"]), grades[0]["id"] if grades else 0)
    where, params = "tt.term_id = ?", [selected_term]
    if selected_grade:
        where += " AND tt.grade_id = ?"
        params.append(selected_grade)
    slots = db.execute(
        f"""SELECT tt.*, l.title as lesson_title, g.name as grade_name,
                   COALESCE(u.name, u.username, '') as teacher_name
            FROM lesson_timetables tt
            JOIN lessons l ON l.id = tt.lesson_id
            JOIN grades g ON g.id = tt.grade_id
            LEFT JOIN users u ON u.id = tt.teacher_id
            WHERE {where} ORDER BY tt.weekday, tt.period""",
        params,
    ).fetchall()
    grid = {}
    for slot in slots:
        grid.setdefault((slot["weekday"], slot["period"]), []).append(dict(slot))

    # Calendar evidence: both deductions and activity rewards, with day/period and photo.
    term = db.execute("SELECT start_date, end_date FROM academic_terms WHERE id = ?", (selected_term,)).fetchone()
    term_start = (term["start_date"] if term else "") or "0000-01-01"
    term_end = (term["end_date"] if term else "") or "9999-12-31"
    grade_name = _grade_name(db, selected_grade)
    deduction_rows = db.execute(
        """SELECT dr.*, u.name AS student_name, u.surname AS student_surname,
                  t.name AS teacher_name, t.surname AS teacher_surname
           FROM discipline_records dr
           JOIN users u ON u.id = dr.student_id
           LEFT JOIN users t ON t.id = dr.created_by
           WHERE lower(COALESCE(dr.grade, '')) = lower(?)
             AND dr.date >= ? AND dr.date <= ?
             AND COALESCE(dr.source, '') != 'attendance'
             AND (? IS NULL OR dr.student_id = ?)
           ORDER BY dr.date, dr.id""",
        (grade_name, term_start, term_end, student_id, student_id),
    ).fetchall()
    deductions = []
    deduction_grid = {}
    for row in deduction_rows:
        day = _parse_date(row["date"])
        if not day:
            continue
        item = dict(row)
        item["weekday"] = day.weekday()
        item["period"] = int(row["period"] or 0)
        item["amount"] = int(row["score_delta"] or 0)
        item["is_bonus"] = item["amount"] > 0
        deductions.append(item)
        deduction_grid.setdefault((item["weekday"], item["period"]), []).append(item)

    lessons = [dict(r) for r in db.execute("""SELECT DISTINCT l.id, l.title FROM lessons l
        JOIN lesson_grades lg ON lg.lesson_id = l.id WHERE lg.grade_id = ? ORDER BY l.title""",
        (selected_grade,)).fetchall()]
    return templates.TemplateResponse(
        request=request, name="teacher_timetable.html",
        context={
            "user": user, "terms": terms, "grades": grades, "lessons": lessons,
            "teachers": [dict(r) for r in db.execute(
                "SELECT id, name, username FROM users WHERE role = 'teacher' ORDER BY id"
            ).fetchall()],
            "selected_term": selected_term, "selected_grade": selected_grade,
            "selected_student": student_id,
            "students": _students_for_grade_name(db, grade_name),
            "weekdays": WEEKDAY_NAMES, "periods": list(range(1, 9)), "grid": grid,
            "deduction_grid": deduction_grid, "deductions": deductions,
            "deduction_total": sum(item["amount"] for item in deductions),
        },
    )


@app.post("/teacher/timetable")
def teacher_timetable_create(
    term_id: int = Form(...), grade_id: int = Form(...), lesson_id: int = Form(...),
    weekday: str = Form(...), period: str = Form(...), teacher_id: str = Form(""),
    room: str = Form(""), user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    day, period_num = _parse_int(weekday, -1, 0, 6), _parse_int(period, -1, 1, 8)
    if day < 0 or period_num < 0:
        return RedirectResponse("/teacher/timetable?error=invalid_slot", status_code=status.HTTP_302_FOUND)
    try:
        db.execute(
            """INSERT INTO lesson_timetables
               (term_id, lesson_id, grade_id, teacher_id, weekday, period, room, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (term_id, lesson_id, grade_id, _parse_int(teacher_id, 0) or None,
             day, period_num, (room or "").strip(), int(time.time())),
        )
        db.commit()
    except sqlite3.IntegrityError:
        return RedirectResponse("/teacher/timetable?error=slot_taken", status_code=status.HTTP_302_FOUND)
    return RedirectResponse(
        f"/teacher/timetable?term_id={term_id}&grade_id={grade_id}&created=1",
        status_code=status.HTTP_302_FOUND,
    )


@app.post("/teacher/timetable/{slot_id}/edit")
def teacher_timetable_edit(
    slot_id: int, term_id: int = Form(...), grade_id: int = Form(...), lesson_id: int = Form(...),
    weekday: str = Form(...), period: str = Form(...), teacher_id: str = Form(""),
    room: str = Form(""), user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    day, period_num = _parse_int(weekday, -1, 0, 6), _parse_int(period, -1, 1, 8)
    if day < 0 or period_num < 0:
        return RedirectResponse(
            f"/teacher/timetable?term_id={term_id}&grade_id={grade_id}&error=invalid_slot",
            status_code=status.HTTP_302_FOUND,
        )
    try:
        db.execute(
            """UPDATE lesson_timetables SET lesson_id = ?, teacher_id = ?, weekday = ?, period = ?, room = ?
               WHERE id = ?""",
            (lesson_id, _parse_int(teacher_id, 0) or None, day, period_num, (room or "").strip(), slot_id),
        )
        db.commit()
    except sqlite3.IntegrityError:
        return RedirectResponse(
            f"/teacher/timetable?term_id={term_id}&grade_id={grade_id}&error=slot_taken",
            status_code=status.HTTP_302_FOUND,
        )
    return RedirectResponse(
        f"/teacher/timetable?term_id={term_id}&grade_id={grade_id}&updated=1",
        status_code=status.HTTP_302_FOUND,
    )


@app.post("/teacher/timetable/{slot_id}/delete")
def teacher_timetable_delete(slot_id: int, term_id: int = Form(...), grade_id: int = Form(...),
                             user: dict = Depends(get_current_user), db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    db.execute("DELETE FROM lesson_timetables WHERE id = ?", (slot_id,))
    db.commit()
    return RedirectResponse(f"/teacher/timetable?term_id={term_id}&grade_id={grade_id}&deleted=1",
                            status_code=status.HTTP_302_FOUND)


@app.post("/teacher/timetable/generate")
def teacher_timetable_generate(term_id: int = Form(...), user: dict = Depends(get_current_user),
                               db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    created = _generate_sessions(db, term_id, user["id"])
    return RedirectResponse(f"/teacher/sessions?term_id={term_id}&generated={created}",
                            status_code=status.HTTP_302_FOUND)


# --- ULIRLYN IRTS TOIRGOO, HICHEELIIN ODNUUD, SHALGUUR A-D ---

@app.get("/teacher/setup/attendance-config", response_class=HTMLResponse)
def teacher_attendance_config_page(
    request: Request, term_id: Optional[int] = None, grade_id: Optional[int] = None,
    user: dict = Depends(get_current_user), db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    terms, grades = _all_terms(db), _all_grades(db)
    selected_term = term_id or next((t["id"] for t in terms if t["is_active"]), terms[0]["id"] if terms else 0)
    selected_grade = grade_id or next((g["id"] for g in grades if g["is_active"]), grades[0]["id"] if grades else 0)
    configs = []
    if selected_term and selected_grade:
        for row in db.execute(
            """SELECT ac.*, l.title as lesson_title FROM term_attendance_config ac
               LEFT JOIN lessons l ON l.id = ac.lesson_id
               WHERE ac.term_id = ? AND ac.grade_id = ? ORDER BY ac.lesson_id""",
            (selected_term, selected_grade),
        ).fetchall():
            item = dict(row)
            item.update(_attendance_setting(db, selected_term, selected_grade, row["lesson_id"]))
            configs.append(item)
    preview = _attendance_setting(db, selected_term, selected_grade)
    lessons = [dict(r) for r in db.execute(
        """SELECT DISTINCT l.id, l.title FROM lessons l
           JOIN lesson_grades lg ON lg.lesson_id = l.id WHERE lg.grade_id = ? ORDER BY l.title""",
        (selected_grade,),
    ).fetchall()]
    return templates.TemplateResponse(
        request=request, name="teacher_attendance_config.html",
        context={
            "user": user, "terms": terms, "grades": grades, "lessons": lessons,
            "selected_term": selected_term, "selected_grade": selected_grade,
            "configs": configs, "preview": preview,
        },
    )


@app.post("/teacher/setup/attendance-config")
def teacher_attendance_config_save(
    term_id: int = Form(...), grade_id: int = Form(...), lesson_id: str = Form("0"),
    total_points: str = Form("30"), atl_skill: str = Form("self-management"),
    user: dict = Depends(get_current_user), db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    db.execute(
        """INSERT INTO term_attendance_config (term_id, grade_id, lesson_id, total_points, atl_skill, updated_at)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(term_id, grade_id, lesson_id)
           DO UPDATE SET total_points = excluded.total_points, atl_skill = excluded.atl_skill,
                         updated_at = excluded.updated_at""",
        (term_id, grade_id, _parse_int(lesson_id, 0, 0), _parse_int(total_points, 30, 1, 1000),
         (atl_skill or "self-management").strip() or "self-management", int(time.time())),
    )
    db.commit()
    return RedirectResponse(
        f"/teacher/setup/attendance-config?term_id={term_id}&grade_id={grade_id}&saved=1",
        status_code=status.HTTP_302_FOUND,
    )


@app.post("/teacher/setup/attendance-config/{config_id}/edit")
def teacher_attendance_config_edit(
    config_id: int, term_id: int = Form(...), grade_id: int = Form(...),
    lesson_id: str = Form("0"), total_points: str = Form("30"),
    atl_skill: str = Form("self-management"), user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    try:
        db.execute(
            """UPDATE term_attendance_config SET lesson_id = ?, total_points = ?, atl_skill = ?, updated_at = ?
               WHERE id = ?""",
            (_parse_int(lesson_id, 0, 0), _parse_int(total_points, 30, 1, 1000),
             (atl_skill or "self-management").strip() or "self-management", int(time.time()), config_id),
        )
        db.commit()
    except sqlite3.IntegrityError:
        return RedirectResponse(
            f"/teacher/setup/attendance-config?term_id={term_id}&grade_id={grade_id}&error=exists",
            status_code=status.HTTP_302_FOUND,
        )
    return RedirectResponse(
        f"/teacher/setup/attendance-config?term_id={term_id}&grade_id={grade_id}&updated=1",
        status_code=status.HTTP_302_FOUND,
    )


@app.post("/teacher/setup/attendance-config/{config_id}/delete")
def teacher_attendance_config_delete(config_id: int, term_id: int = Form(...),
                                     grade_id: int = Form(...), user: dict = Depends(get_current_user),
                                     db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    db.execute("DELETE FROM term_attendance_config WHERE id = ?", (config_id,))
    db.commit()
    return RedirectResponse(
        f"/teacher/setup/attendance-config?term_id={term_id}&grade_id={grade_id}&deleted=1",
        status_code=status.HTTP_302_FOUND,
    )


@app.get("/teacher/sessions", response_class=HTMLResponse)
def teacher_sessions_page(
    request: Request, term_id: Optional[int] = None, lesson_id: Optional[int] = None,
    grade_id: Optional[int] = None, user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    terms = _all_terms(db)
    selected_term = term_id or next((t["id"] for t in terms if t["is_active"]), terms[0]["id"] if terms else 0)
    where, params = "s.term_id = ?", [selected_term]
    if lesson_id:
        where += " AND s.lesson_id = ?"
        params.append(lesson_id)
    if grade_id:
        where += " AND s.grade_id = ?"
        params.append(grade_id)
    sessions = [dict(r) for r in db.execute(
        f"""SELECT s.*, l.title as lesson_title, g.name as grade_name, t.name as term_name
            FROM lesson_sessions s JOIN lessons l ON l.id = s.lesson_id
            JOIN grades g ON g.id = s.grade_id JOIN academic_terms t ON t.id = s.term_id
            WHERE {where} ORDER BY s.date DESC""",
        params,
    ).fetchall()]
    return templates.TemplateResponse(
        request=request, name="teacher_sessions.html",
        context={
            "user": user, "terms": terms, "sessions": sessions,
            "lessons": [dict(r) for r in db.execute("SELECT id, title FROM lessons ORDER BY title").fetchall()],
            "grades": _all_grades(db), "selected_term": selected_term,
            "selected_lesson": lesson_id or 0, "selected_grade": grade_id or 0,
        },
    )


@app.post("/teacher/sessions")
def teacher_session_create(
    term_id: int = Form(...), lesson_id: int = Form(...), grade_id: int = Form(...),
    date: str = Form(...), topic: str = Form(""), user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    day = _parse_date(date)
    if not day:
        return RedirectResponse(f"/teacher/sessions?term_id={term_id}&error=invalid_date",
                                status_code=status.HTTP_302_FOUND)
    try:
        db.execute(
            """INSERT INTO lesson_sessions (term_id, lesson_id, grade_id, date, topic, created_by, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (term_id, lesson_id, grade_id, day.isoformat(), (topic or "").strip(),
             user["id"], int(time.time())),
        )
        db.commit()
    except sqlite3.IntegrityError:
        return RedirectResponse(f"/teacher/sessions?term_id={term_id}&error=exists",
                                status_code=status.HTTP_302_FOUND)
    return RedirectResponse(f"/teacher/sessions?term_id={term_id}&created=1",
                            status_code=status.HTTP_302_FOUND)


@app.post("/teacher/sessions/{session_id}/delete")
def teacher_session_delete(session_id: int, term_id: int = Form(...),
                           user: dict = Depends(get_current_user), db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    for sql in (
        "DELETE FROM criteria_scores WHERE session_id = ?",
        "DELETE FROM attendance_marks WHERE session_id = ?",
        "DELETE FROM lesson_conduct_records WHERE session_id = ?",
        "DELETE FROM lesson_sessions WHERE id = ?",
    ):
        db.execute(sql, (session_id,))
    db.commit()
    return RedirectResponse(f"/teacher/sessions?term_id={term_id}&deleted=1",
                            status_code=status.HTTP_302_FOUND)


@app.post("/teacher/sessions/{session_id}/edit")
def teacher_session_edit(
    session_id: int, term_id: int = Form(...), lesson_id: int = Form(...), grade_id: int = Form(...),
    date: str = Form(...), topic: str = Form(""), user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    day = _parse_date(date)
    if not day:
        return RedirectResponse(f"/teacher/sessions?term_id={term_id}&error=invalid_date",
                                status_code=status.HTTP_302_FOUND)
    try:
        db.execute(
            """UPDATE lesson_sessions SET term_id = ?, lesson_id = ?, grade_id = ?, date = ?, topic = ?
               WHERE id = ?""",
            (term_id, lesson_id, grade_id, day.isoformat(), (topic or "").strip(), session_id),
        )
        db.commit()
    except sqlite3.IntegrityError:
        return RedirectResponse(f"/teacher/sessions?term_id={term_id}&error=exists",
                                status_code=status.HTTP_302_FOUND)
    return RedirectResponse(f"/teacher/sessions?term_id={term_id}&updated=1",
                            status_code=status.HTTP_302_FOUND)


@app.get("/teacher/sessions/{session_id}", response_class=HTMLResponse)
def teacher_session_grading_page(session_id: int, request: Request,
                                 user: dict = Depends(get_current_user),
                                 db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    session = db.execute(
        """SELECT s.*, l.title as lesson_title, g.name as grade_name, t.name as term_name
           FROM lesson_sessions s JOIN lessons l ON l.id = s.lesson_id
           JOIN grades g ON g.id = s.grade_id JOIN academic_terms t ON t.id = s.term_id
           WHERE s.id = ?""",
        (session_id,),
    ).fetchone()
    if not session:
        raise HTTPException(status_code=404)
    setting = _attendance_setting(db, session["term_id"], session["grade_id"], session["lesson_id"])
    students = _students_for_grade_name(db, session["grade_name"])
    marks = {r["student_id"]: dict(r) for r in db.execute(
        "SELECT * FROM attendance_marks WHERE session_id = ?", (session_id,)
    ).fetchall()}
    criteria = {(r["student_id"], r["criterion"]): r["score"] for r in db.execute(
        "SELECT * FROM criteria_scores WHERE session_id = ?", (session_id,)
    ).fetchall()}
    conduct = {}
    for r in db.execute(
        "SELECT student_id, SUM(points) as total FROM lesson_conduct_records WHERE session_id = ? GROUP BY student_id",
        (session_id,),
    ).fetchall():
        conduct[r["student_id"]] = r["total"]
    rows = []
    for student in students:
        row = dict(student)
        row["mark"] = marks.get(student["id"], {})
        row["criteria"] = {letter: criteria.get((student["id"], letter), "") for letter in CRITERION_LETTERS}
        row["conduct"] = conduct.get(student["id"], 0)
        rows.append(row)
    return templates.TemplateResponse(
        request=request, name="teacher_session_grading.html",
        context={
            "user": user, "session": dict(session), "students": rows,
            "criteria": CRITERION_LETTERS, "setting": setting,
            "unit_plans": [dict(r) for r in db.execute(
                "SELECT id, title, unit_code FROM ib_unit_plans WHERE lesson_id = ? ORDER BY id",
                (session["lesson_id"],),
            ).fetchall()],
        },
    )


@app.post("/teacher/sessions/{session_id}")
async def teacher_session_grading_save(session_id: int, request: Request,
                                       user: dict = Depends(get_current_user),
                                       db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    session = db.execute("SELECT * FROM lesson_sessions WHERE id = ?", (session_id,)).fetchone()
    if not session:
        raise HTTPException(status_code=404)
    form = await request.form()
    unit_plan_id = _parse_int(form.get("unit_plan_id"), 0) or None
    students = _students_for_grade_name(db, _grade_name(db, session["grade_id"]))
    now = int(time.time())
    for student in students:
        sid = student["id"]
        attendance_status = str(form.get(f"status_{sid}") or "present")
        if attendance_status not in {"present", "late", "absent"}:
            attendance_status = "present"
        points = _round1(form.get(f"points_{sid}"))
        db.execute(
            """INSERT INTO attendance_marks (session_id, student_id, status, points, note)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(session_id, student_id)
               DO UPDATE SET status = excluded.status, points = excluded.points, note = excluded.note""",
            (session_id, sid, attendance_status, points, str(form.get(f"note_{sid}") or "").strip()),
        )
        for letter in CRITERION_LETTERS:
            raw = form.get(f"c_{letter}_{sid}")
            if raw is None or str(raw).strip() == "":
                continue
            score = max(0.0, min(2.0, _round1(raw)))
            db.execute(
                """INSERT INTO criteria_scores
                   (session_id, student_id, unit_plan_id, criterion, score, updated_by, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(session_id, student_id, criterion)
                   DO UPDATE SET score = excluded.score, unit_plan_id = excluded.unit_plan_id,
                                 updated_by = excluded.updated_by, updated_at = excluded.updated_at""",
                (session_id, sid, unit_plan_id, letter, score, user["id"], now),
            )
        conduct = _round1(form.get(f"conduct_{sid}"))
        db.execute("DELETE FROM lesson_conduct_records WHERE session_id = ? AND student_id = ?",
                   (session_id, sid))
        if conduct:
            db.execute(
                """INSERT INTO lesson_conduct_records (session_id, student_id, points, note, created_by, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (session_id, sid, min(0.0, conduct), str(form.get(f"note_{sid}") or "").strip(),
                 user["id"], now),
            )
    db.commit()
    return RedirectResponse(f"/teacher/sessions/{session_id}?saved=1", status_code=status.HTTP_302_FOUND)


# --- DATA ANALYSIS HUUDAS HASHIRLAJ, SEVEN11 RUU SHILJIILGESEN ---

@app.get("/teacher/data-analysis")
def teacher_data_analysis_legacy(user: dict = Depends(get_current_user)):
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    return RedirectResponse("/teacher/seven11", status_code=status.HTTP_302_FOUND)


@app.get("/student/data-analysis")
def student_data_analysis_legacy(user: dict = Depends(get_current_user)):
    if not user or user["role"] != "student":
        return RedirectResponse("/login")
    return RedirectResponse("/student/seven11", status_code=status.HTTP_302_FOUND)


# --- ULIRLYN DUN, BASHI ZASAH ---

@app.get("/teacher/term-grades", response_class=HTMLResponse)
def teacher_term_grades_page(
    request: Request, term_id: Optional[int] = None, grade_id: Optional[int] = None,
    lesson_id: Optional[int] = None, user: dict = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
):
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    terms, grades = _all_terms(db), _all_grades(db)
    selected_term = term_id or next((t["id"] for t in terms if t["is_active"]), terms[0]["id"] if terms else 0)
    selected_grade = grade_id or next((g["id"] for g in grades if g["is_active"]), grades[0]["id"] if grades else 0)
    lessons = [dict(r) for r in db.execute(
        """SELECT DISTINCT l.id, l.title FROM lessons l
           JOIN lesson_grades lg ON lg.lesson_id = l.id WHERE lg.grade_id = ? ORDER BY l.title""",
        (selected_grade,),
    ).fetchall()]
    selected_lesson = lesson_id or (lessons[0]["id"] if lessons else 0)
    grade_name = _grade_name(db, selected_grade)
    rows = []
    if selected_lesson and selected_term:
        for student in _students_for_grade_name(db, grade_name):
            item = dict(student)
            item.update(_term_grade_breakdown(db, selected_term, student["id"], selected_lesson, selected_grade))
            rows.append(item)
    return templates.TemplateResponse(
        request=request, name="teacher_term_grades.html",
        context={
            "user": user, "terms": terms, "grades": grades, "lessons": lessons,
            "selected_term": selected_term, "selected_grade": selected_grade,
            "selected_lesson": selected_lesson, "rows": rows,
            "criteria_letters": CRITERION_LETTERS, "ib_exam_max": IB_EXAM_MAX_TOTAL,
        },
    )


@app.post("/teacher/term-grades")
async def teacher_term_grades_save(request: Request, user: dict = Depends(get_current_user),
                                   db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    form = await request.form()
    term_id = _parse_int(form.get("term_id"), 0)
    lesson_id = _parse_int(form.get("lesson_id"), 0)
    grade_id = _parse_int(form.get("grade_id"), 0)
    saved = 0
    for key in form.keys():
        if not str(key).startswith("final_"):
            continue
        student_id = _parse_int(str(key).replace("final_", ""), 0)
        if not student_id:
            continue

        existing = db.execute(
            "SELECT * FROM term_grade_overrides WHERE term_id = ? AND student_id = ? AND lesson_id = ?",
            (term_id, student_id, lesson_id),
        ).fetchone()
        computed = _term_grade_breakdown(
            db, term_id, student_id, lesson_id, grade_id, apply_override=False
        )
        current = _term_grade_breakdown(db, term_id, student_id, lesson_id, grade_id)
        if current.get("legacy_override_ignored"):
            existing = None
        elif current.get("override_derived_stale") and existing:
            existing = dict(existing)
            existing["criteria_total"] = None
            existing["ib_score"] = None
            existing["final_100"] = None

        crit_values: dict[str, int] = {}
        crit_storage: dict[str, Optional[int]] = {}
        act_storage: dict[str, Optional[int]] = {}
        crit_changed = False
        act_changed = False
        for letter in CRITERION_LETTERS:
            column = letter.lower()
            present, value = _form_score(form, f"crit_{letter}_{student_id}", CRITERION_MAX)
            current_value = int(current["criteria_final"].get(letter, 0) or 0)
            if not present:
                new_value = current_value
                stored_crit = existing[f"criteria_{column}"] if existing else None
            elif value is None:
                new_value = int(computed["criteria_final"].get(letter, 0) or 0)
                stored_crit = None
                crit_changed = crit_changed or new_value != current_value
            elif value != current_value:
                new_value, stored_crit = value, value
                crit_changed = True
            else:
                new_value = current_value
                stored_crit = existing[f"criteria_{column}"] if existing else None
            crit_values[letter] = new_value
            crit_storage[letter] = stored_crit

            present, act_value = _form_score(form, f"act_{letter}_{student_id}", CRITERION_MAX)
            current_act = int(current["activity_additions"].get(letter, 0) or 0)
            if not present:
                new_act = current_act
                stored_act = existing[f"activity_{column}"] if existing else None
            elif act_value is None:
                new_act = int(computed["activity_additions"].get(letter, 0) or 0)
                stored_act = None
                act_changed = act_changed or new_act != current_act
            elif act_value != current_act:
                new_act, stored_act = act_value, act_value
                act_changed = True
            else:
                new_act = current_act
                stored_act = existing[f"activity_{column}"] if existing else None
            act_storage[letter] = stored_act

            # Editing only the activity points moves the criterion score with it.
            if new_act != current_act and new_value == current_value:
                base = int(current["criteria_base"].get(letter, 0) or 0)
                adjusted = max(0, min(CRITERION_MAX, base + new_act))
                if adjusted != new_value:
                    crit_values[letter] = adjusted
                    crit_storage[letter] = adjusted
                    crit_changed = True

        # Criteria_total / IB mark / 100 score are recalculated from the edited
        # criteria unless the teacher explicitly changed that field itself.
        total_present, total_value = _form_score(form, f"total_{student_id}", IB_EXAM_MAX_TOTAL)
        current_total = int(current["criteria_total"] or 0)
        recomputed_total = sum(crit_values.values())
        total_edited = total_present and (total_value is None or total_value != current_total)
        if not total_present:
            target_total = current_total
            stored_total = existing["criteria_total"] if existing else None
        elif total_value is None:
            target_total = recomputed_total
            stored_total = None
        elif total_value != current_total:
            target_total = total_value
            stored_total = None if (crit_changed and total_value == recomputed_total) else total_value
        elif crit_changed:
            target_total = recomputed_total
            stored_total = None
        else:
            target_total = current_total
            stored_total = existing["criteria_total"] if existing else None
        total_recalc = crit_changed or total_edited

        mark_present, mark_value = _form_score(form, f"mark_{student_id}", 7)
        current_mark = int(current["final_mark"] or 0)
        recomputed_mark = midterm_mark(target_total)
        mark_edited = mark_present and (mark_value is None or mark_value != current_mark)
        if not mark_present:
            target_mark = current_mark
            stored_mark = existing["ib_score"] if existing else None
        elif mark_value is None:
            target_mark = recomputed_mark
            stored_mark = None
        elif mark_value != current_mark:
            target_mark = mark_value
            stored_mark = None if (total_recalc and mark_value == recomputed_mark) else mark_value
        elif total_recalc:
            target_mark = recomputed_mark
            stored_mark = None
        else:
            target_mark = current_mark
            stored_mark = existing["ib_score"] if existing else None
        mark_recalc = total_recalc or mark_edited

        final_present, final_value = _form_score(form, f"final_{student_id}", 100)
        current_final = int(current["final_100"] or 0)
        recomputed_final = mark_to_100(target_mark)
        final_edited = final_present and (final_value is None or final_value != current_final)
        if not final_present:
            stored_final = existing["final_100"] if existing else None
        elif final_value is None:
            stored_final = None
        elif final_value != current_final:
            stored_final = None if (mark_recalc and final_value == recomputed_final) else final_value
        elif mark_recalc:
            stored_final = None
        else:
            stored_final = existing["final_100"] if existing else None

        note = str(form.get(f"note_{student_id}") or "").strip()
        existing_note = (existing["note"] or "") if existing else ""
        note_changed = note != existing_note
        field_changed = crit_changed or act_changed or total_edited or mark_edited or final_edited
        if not field_changed and not note_changed:
            continue

        stored_values: dict[str, Optional[int]] = {
            "final_100": stored_final, "ib_score": stored_mark,
            "criteria_total": stored_total,
            **{f"criteria_{letter.lower()}": value for letter, value in crit_storage.items()},
            **{f"activity_{letter.lower()}": value for letter, value in act_storage.items()},
        }
        if not note and all(value is None for value in stored_values.values()):
            if existing:
                db.execute(
                    "DELETE FROM term_grade_overrides WHERE term_id = ? AND student_id = ? AND lesson_id = ?",
                    (term_id, student_id, lesson_id),
                )
            continue
        db.execute(
            """INSERT INTO term_grade_overrides
               (term_id, student_id, lesson_id, final_100, ib_score, criteria_total,
                criteria_a, criteria_b, criteria_c, criteria_d,
                activity_a, activity_b, activity_c, activity_d, note, updated_by, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(term_id, student_id, lesson_id) DO UPDATE SET
                   final_100 = excluded.final_100, ib_score = excluded.ib_score,
                   criteria_total = excluded.criteria_total,
                   criteria_a = excluded.criteria_a, criteria_b = excluded.criteria_b,
                   criteria_c = excluded.criteria_c, criteria_d = excluded.criteria_d,
                   activity_a = excluded.activity_a, activity_b = excluded.activity_b,
                   activity_c = excluded.activity_c, activity_d = excluded.activity_d,
                   note = excluded.note, updated_by = excluded.updated_by,
                   updated_at = excluded.updated_at""",
            (term_id, student_id, lesson_id, stored_final, stored_mark, stored_total,
             crit_storage["A"], crit_storage["B"], crit_storage["C"], crit_storage["D"],
             act_storage["A"], act_storage["B"], act_storage["C"], act_storage["D"],
             note, user["id"], int(time.time())),
        )
        saved += 1
    db.commit()
    return RedirectResponse(
        f"/teacher/term-grades?term_id={term_id}&grade_id={grade_id}&lesson_id={lesson_id}&saved={saved}",
        status_code=status.HTTP_302_FOUND,
    )


@app.get("/student/term-grades", response_class=HTMLResponse)
def student_term_grades_page(request: Request, term_id: Optional[int] = None,
                             user: dict = Depends(get_current_user),
                             db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "student":
        return RedirectResponse("/login")
    terms = _all_terms(db)
    selected_term = term_id or next((t["id"] for t in terms if t["is_active"]), terms[0]["id"] if terms else 0)
    grade_id = _grade_id_by_name(db, user["grade"] or "")
    rows = []
    for lesson in _visible_lessons_for_student(db, user["grade"] or ""):
        item = dict(lesson)
        item.update(_term_grade_breakdown(db, selected_term, user["id"], lesson["id"], grade_id or 0))
        rows.append(item)
    return templates.TemplateResponse(
        request=request, name="student_term_grades.html",
        context={"user": user, "terms": terms, "selected_term": selected_term, "rows": rows},
    )


# --- CSV EXPORT / IMPORT: SUragchid, dun ---

CSV_HEADERS = {
    # Сургуулийн students_and_parents.csv загвар. Хуучин student_code/username/grade
    # гарчгийг импорт тасралтгүй дэмжинэ (доор teacher_data_transfer_import-д үзнэ үү).
    "students": ["Student ID", "First Name", "Last Name", "E-mail Address",
                 "Year Group", "Gender", "Mobile Phone", "Phone Number"],
    "quiz_scores": ["student_code", "quiz_title", "total_score"],
    "term_grades": ["student_code", "term_name", "school_year", "lesson_title",
                    "final_100", "ib_score", "note"],
}

CSV_SAMPLES = {
    "students": [
        ["12b-5", "А.Гоосэцэн", "овог", "a.gootsetsen2027@shildeg.edu.mn", "2026-12b",
         "", "", ""],
        ["10a-3", "Б.Марал", "Баярмагнай", "b.maral2027@shildeg.edu.mn", "2026-10a",
         "Female", "99112233", ""],
    ],
    "quiz_scores": [
        ["20260001", "Математик — 1-р шалгалт", "7"],
        ["20260002", "Математик — 1-р шалгалт", "6"],
    ],
    "term_grades": [
        ["20260001", "1-р улирал", "2026-2027", "Математик", "88", "7", "Сайн ажилласан"],
        ["20260002", "1-р улирал", "2026-2027", "Математик", "75", "6", ""],
    ],
}

CSV_LABELS = {
    "students": "Сурагчид",
    "quiz_scores": "Шалгалтын дүн",
    "term_grades": "Улирлын дүн",
}


def _transfer_page(request: Request, user: dict, db: sqlite3.Connection, result: dict | None = None,
                   error: str = ""):
    counts = {
        "students": db.execute("SELECT COUNT(*) FROM users WHERE role = 'student'").fetchone()[0],
        "quiz_scores": db.execute("SELECT COUNT(*) FROM submissions").fetchone()[0],
        "term_grades": db.execute("SELECT COUNT(*) FROM term_grade_overrides").fetchone()[0],
    }
    return templates.TemplateResponse(
        request=request, name="teacher_data_transfer.html",
        context={
            "user": user, "counts": counts, "labels": CSV_LABELS,
            "headers": CSV_HEADERS, "result": result, "error": error,
        },
    )


@app.get("/teacher/data-transfer", response_class=HTMLResponse)
def teacher_data_transfer_page(request: Request, user: dict = Depends(get_current_user),
                               db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    return _transfer_page(request, user, db)


@app.get("/teacher/data-transfer/sample/{kind}")
def teacher_data_transfer_sample(kind: str, user: dict = Depends(get_current_user),
                                 db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    if kind not in CSV_HEADERS:
        raise HTTPException(status_code=404)
    rows = [CSV_HEADERS[kind], *CSV_SAMPLES[kind]]
    return _csv_response(f"{kind}_sample.csv", rows)


@app.get("/teacher/data-transfer/export/{kind}")
def teacher_data_transfer_export(kind: str, user: dict = Depends(get_current_user),
                                 db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    if kind not in CSV_HEADERS:
        raise HTTPException(status_code=404)
    rows = [CSV_HEADERS[kind]]
    if kind == "students":
        _, start_year = _default_school_year()
        for r in db.execute(
            """SELECT student_code, name, surname, email, grade, gender, phone
               FROM users WHERE role = 'student' ORDER BY grade, surname, name, id"""
        ).fetchall():
            grade = (r["grade"] or "").strip().lower()
            year_group = f"{start_year}-{grade}" if parse_grade(grade) else ""
            rows.append([
                r["student_code"] or "", r["name"] or "", r["surname"] or "",
                r["email"] or "", year_group, r["gender"] or "", r["phone"] or "", "",
            ])
    elif kind == "quiz_scores":
        for r in db.execute(
            """SELECT u.student_code, q.title as quiz_title, s.total_score
               FROM submissions s JOIN quizzes q ON q.id = s.quiz_id
               JOIN users u ON u.id = s.student_id
               WHERE u.role = 'student' ORDER BY u.grade, u.surname, q.title"""
        ).fetchall():
            rows.append([r["student_code"] or "", r["quiz_title"] or "", r["total_score"]])
    else:
        for r in db.execute(
            """SELECT u.student_code, t.name as term_name, t.school_year, l.title as lesson_title,
                      o.final_100, o.ib_score, o.note
               FROM term_grade_overrides o
               JOIN users u ON u.id = o.student_id
               JOIN academic_terms t ON t.id = o.term_id
               JOIN lessons l ON l.id = o.lesson_id
               ORDER BY t.start_date, u.grade, u.surname"""
        ).fetchall():
            rows.append([r["student_code"] or "", r["term_name"] or "", r["school_year"] or "",
                         r["lesson_title"] or "", r["final_100"] if r["final_100"] is not None else "",
                         r["ib_score"] if r["ib_score"] is not None else "", r["note"] or ""])
    return _csv_response(f"{kind}.csv", rows)


@app.post("/teacher/data-transfer/import/{kind}")
async def teacher_data_transfer_import(kind: str, request: Request,
                                       file: Optional[UploadFile] = File(None),
                                       user: dict = Depends(get_current_user),
                                       db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    if kind not in CSV_HEADERS:
        raise HTTPException(status_code=404)
    if not file or not file.filename:
        return _transfer_page(request, user, db, error="Файл сонгоно уу.")
    text = (await file.read()).decode("utf-8-sig", errors="replace")
    rows = _csv_dicts(text)
    if not rows:
        return _transfer_page(request, user, db, error="CSV файл хоосон байна.")

    imported, skipped = 0, 0
    errors: list[str] = []

    if kind == "students":
        for index, raw_row in enumerate(rows, start=2):
            row = _csv_row_lower(raw_row)
            # Сургуулийн students_and_parents.csv: Student ID + Year Group гарчгаар танина.
            school_format = "student id" in row and "year group" in row
            if school_format:
                code = row.get("student id", "").strip()
                username = code  # register() болон хуучин импортын ёсоор код = нэвтрэх нэр
                grade = _school_csv_grade(row.get("year group", ""))
                name = (row.get("first name") or row.get("preferred name") or "").strip()
                surname = (row.get("last name") or "").strip()
                email = (row.get("e-mail address") or row.get("email") or "").strip().lower()
                gender = _csv_gender(row.get("gender", ""))
                phone = (row.get("mobile phone") or row.get("phone number") or "").strip()
                instagram = None
                password = (row.get("password") or "").strip()
                # Year Group л ангийг тогтооно. Grade багана / Student ID префикс зөрвөл тоохгүй.
                if not code or not grade or not email:
                    errors.append(f"Мөр {index}: Student ID, Year Group эсвэл имэйл буруу.")
                    skipped += 1
                    continue
            else:
                # Хуучин загвар: student_code, username, grade, ...
                code = row.get("student_code", "").strip()
                username = row.get("username", "").strip() or code
                grade = row.get("grade", "").strip().lower()
                name = row.get("name", "").strip()
                surname = row.get("surname", "").strip()
                email = row.get("email", "").strip().lower()
                gender = row.get("gender", "").strip()
                phone = row.get("phone", "").strip()
                instagram = row.get("instagram", "").strip() or None
                password = (row.get("password") or "").strip()
                if not code or not username or not parse_grade(grade) or not email:
                    errors.append(f"Мөр {index}: код, нэвтрэх нэр, анги эсвэл имэйл буруу.")
                    skipped += 1
                    continue

            existing = db.execute(
                """SELECT id, name, surname, email, gender, phone, instagram
                   FROM users WHERE student_code = ? OR username = ?""",
                (code, username),
            ).fetchone()
            if school_format and existing:
                # Сурагчийн бусад мэдээлэл хоосон байвал хуучнаар үлдээнэ.
                name = name or existing["name"] or ""
                surname = surname or existing["surname"] or ""
                gender = gender or existing["gender"] or ""
                phone = phone or existing["phone"] or ""
                instagram = existing["instagram"]
            values = (username, grade, name, surname, code, email, gender, phone, instagram)
            try:
                if existing:
                    db.execute(
                        """UPDATE users SET username = ?, grade = ?, name = ?, surname = ?, student_code = ?,
                           email = ?, gender = ?, phone = ?, instagram = ?
                           WHERE id = ?""",
                        (*values, existing["id"]),
                    )
                    if password:
                        db.execute("UPDATE users SET password = ? WHERE id = ?", (password, existing["id"]))
                else:
                    db.execute(
                        """INSERT INTO users
                           (username, password, role, grade, name, surname, student_code, email,
                            gender, phone, instagram)
                           VALUES (?, ?, 'student', ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (username, password or "user123", *values[1:]),
                    )
                imported += 1
            except sqlite3.IntegrityError as exc:
                errors.append(f"Мөр {index}: давхардсан өгөгдөл ({exc}).")
                skipped += 1

    elif kind == "quiz_scores":
        for index, row in enumerate(rows, start=2):
            code = row.get("student_code", "").strip()
            quiz_title = row.get("quiz_title", "").strip()
            raw_score = row.get("total_score", "").strip()
            if not code or not quiz_title or not raw_score:
                errors.append(f"Мөр {index}: код, шалгалт эсвэл оноо хоосон.")
                skipped += 1
                continue
            student = db.execute(
                "SELECT id FROM users WHERE role = 'student' AND (student_code = ? OR username = ?)",
                (code, code),
            ).fetchone()
            quiz = db.execute(
                "SELECT id FROM quizzes WHERE lower(title) = lower(?) ORDER BY id DESC LIMIT 1",
                (quiz_title,),
            ).fetchone()
            if not student or not quiz:
                errors.append(f"Мөр {index}: сурагч эсвэл шалгалт олдсонгүй.")
                skipped += 1
                continue
            score = _parse_int(raw_score, 0, 0, 8)
            existing = db.execute(
                "SELECT id FROM submissions WHERE quiz_id = ? AND student_id = ? ORDER BY id DESC LIMIT 1",
                (quiz["id"], student["id"]),
            ).fetchone()
            if existing:
                db.execute("UPDATE submissions SET total_score = ? WHERE id = ?", (score, existing["id"]))
            else:
                db.execute(
                    """INSERT INTO submissions (quiz_id, student_id, responses_json, evaluation_json, total_score)
                       VALUES (?, ?, '[]', '{}', ?)""",
                    (quiz["id"], student["id"], score),
                )
            imported += 1

    else:
        for index, row in enumerate(rows, start=2):
            code = row.get("student_code", "").strip()
            term_name = row.get("term_name", "").strip()
            lesson_title = row.get("lesson_title", "").strip()
            if not code or not term_name or not lesson_title or not row.get("final_100", "").strip():
                errors.append(f"Мөр {index}: код, улирал, хичээл эсвэл оноо хоосон.")
                skipped += 1
                continue
            student = db.execute(
                "SELECT id FROM users WHERE role = 'student' AND (student_code = ? OR username = ?)",
                (code, code),
            ).fetchone()
            sql = "SELECT id FROM academic_terms WHERE lower(name) = lower(?)"
            params: list = [term_name]
            if row.get("school_year", "").strip():
                sql += " AND lower(school_year) = lower(?)"
                params.append(row["school_year"].strip())
            sql += " ORDER BY start_date DESC LIMIT 1"
            term = db.execute(sql, params).fetchone()
            lesson = db.execute(
                "SELECT id FROM lessons WHERE lower(title) = lower(?) ORDER BY id DESC LIMIT 1",
                (lesson_title,),
            ).fetchone()
            if not student or not term or not lesson:
                errors.append(f"Мөр {index}: сурагч, улирал эсвэл хичээл олдсонгүй.")
                skipped += 1
                continue
            final_100 = max(0.0, min(100.0, _round1(row["final_100"])))
            ib_raw = row.get("ib_score", "").strip()
            ib_score = max(0.0, min(8.0, _round1(ib_raw))) if ib_raw else round(final_100 / 12.5, 1)
            db.execute(
                """INSERT INTO term_grade_overrides
                   (term_id, student_id, lesson_id, final_100, ib_score, note, updated_by, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(term_id, student_id, lesson_id)
                   DO UPDATE SET final_100 = excluded.final_100, ib_score = excluded.ib_score,
                                 note = excluded.note, updated_by = excluded.updated_by,
                                 updated_at = excluded.updated_at""",
                (term["id"], student["id"], lesson["id"], final_100, ib_score,
                 row.get("note", "").strip(), user["id"], int(time.time())),
            )
            imported += 1

    db.commit()
    result = {
        "kind": CSV_LABELS[kind], "imported": imported, "skipped": skipped, "errors": errors[:20],
    }
    return _transfer_page(request, user, db, result=result)


# --- SEVEN11 БОРЛУУЛАЛТЫН ӨГӨГДЛИЙН ШИНЖИЛГЭЭ ШАЛГАЛТ ---
# А: дүгнэлт (хамгийн их/бага ашигтай компани, бараа, сар)
# B: эх сурвалж ашиглалт (CSV, sample script таталт)
# C: тооцооллын нарийвчлал (ширхэг, орлого, татвар)
# D: алдаа засах чадвар — хамгийн сайн оролдлогын зөв хувь (IB 1-7)


def _seven11_exam(db: sqlite3.Connection, exam_id: int):
    exam = db.execute("SELECT * FROM seven11_exams WHERE id = ?", (exam_id,)).fetchone()
    if not exam:
        raise HTTPException(status_code=404, detail="Шалгалт олдсонгүй")
    return exam


def _seven11_visible(exam, user) -> bool:
    return not exam["grade"] or (exam["grade"] or "").lower() == (user["grade"] or "").lower()


def _seven11_submission(db: sqlite3.Connection, exam_id: int, student_id: int):
    return db.execute(
        "SELECT * FROM seven11_submissions WHERE exam_id = ? AND student_id = ?",
        (exam_id, student_id),
    ).fetchone()


def _seven11_specs(exam) -> list[dict]:
    return field_specs(_load_json_object(exam["correct_json"]))


def _seven11_public_specs(specs: list[dict]) -> list[dict]:
    """Strip embedded correct values before sending specs to a student."""
    return [{key: value for key, value in spec.items() if key != "correct"} for spec in specs]


def _seven11_labels(specs: list[dict]) -> dict[str, str]:
    return {spec["key"]: spec["label"] for spec in specs}


def _seven11_mark_download(db: sqlite3.Connection, exam_id: int, user, resource: str):
    if not user or user["role"] != "student":
        return
    sub = _seven11_submission(db, exam_id, user["id"])
    if not sub:
        return
    downloads = _load_json_object(sub["downloads_json"])
    downloads[resource] = True
    db.execute(
        "UPDATE seven11_submissions SET downloads_json = ? WHERE id = ?",
        (json.dumps(downloads), sub["id"]),
    )
    db.commit()


def _seven11_finalize(db: sqlite3.Connection, exam, sub, answers: dict,
                      final_score: dict, best_accuracy: int) -> dict:
    downloads = _load_json_object(sub["downloads_json"])
    attempts_made = len(json.loads(sub["attempts_json"] or "[]"))
    result = criteria_from(final_score, best_accuracy, downloads,
                           bool(exam["allow_script"]), attempts_made=attempts_made)
    now = int(time.time())
    db.execute(
        """UPDATE seven11_submissions
           SET status = 'graded', answers_json = ?, criteria_json = ?, total_score = ?,
               ib_score = ?, feedback_json = ?, best_accuracy = ?,
               submitted_at = COALESCE(submitted_at, ?), graded_at = ?
           WHERE id = ?""",
        (json.dumps(answers), json.dumps(result["criteria"]), result["total_score"],
         result["ib_score"], json.dumps(result), best_accuracy, now, now, sub["id"]),
    )
    db.commit()
    return result


@app.get("/teacher/seven11", response_class=HTMLResponse)
def teacher_seven11_page(request: Request, user: dict = Depends(get_current_user),
                         db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    exams = [dict(row) for row in db.execute(
        """SELECT e.*, l.title AS lesson_title,
                  (SELECT COUNT(*) FROM seven11_submissions s WHERE s.exam_id = e.id) AS submission_count
           FROM seven11_exams e LEFT JOIN lessons l ON l.id = e.lesson_id ORDER BY e.id DESC"""
    ).fetchall()]
    lessons = [dict(row) for row in db.execute("SELECT id, title FROM lessons ORDER BY id DESC").fetchall()]
    return templates.TemplateResponse(
        request=request, name="teacher_seven11.html",
        context={"user": user, "exams": exams, "lessons": lessons,
                 "defaults": normalize_params({}), "grade_options": GRADE_OPTIONS},
    )


@app.post("/teacher/seven11")
async def teacher_seven11_create(request: Request, user: dict = Depends(get_current_user),
                                 db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    form = await request.form()
    title = str(form.get("title") or "").strip()
    if not title:
        return RedirectResponse("/teacher/seven11?error=missing_title", status_code=status.HTTP_302_FOUND)
    params = normalize_params(form)
    now = int(time.time())
    cursor = db.execute(
        """INSERT INTO seven11_exams
           (title, description, grade, lesson_id, branch_count, company_count,
            product_count, row_count, price_min, price_max, tax_rate, mistakes_allowed,
            time_limit_minutes, allow_script, is_active, created_by, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)""",
        (title, str(form.get("description") or "").strip(),
         str(form.get("grade") or "").strip() or None,
         _parse_int(form.get("lesson_id"), 0) or None,
         params["branch_count"], params["company_count"], params["product_count"],
         params["row_count"], params["price_min"], params["price_max"], params["tax_rate"],
         params["mistakes_allowed"], params["time_limit_minutes"],
         1 if str(form.get("allow_script") or "").lower() in ("1", "on", "true", "yes") else 0,
         user["id"], now, now),
    )
    exam_id = cursor.lastrowid
    generated = generate_exam_data(params, exam_id)
    csv_name = f"seven11_{exam_id}_{uuid.uuid4().hex}.csv"
    with open(os.path.join(UPLOAD_SEVEN11, csv_name), "w", encoding="utf-8", newline="") as handle:
        handle.write(generated["csv_text"])
    db.execute(
        "UPDATE seven11_exams SET csv_path = ?, correct_json = ? WHERE id = ?",
        (csv_name, json.dumps(generated["correct"]), exam_id),
    )
    db.commit()
    return RedirectResponse(f"/teacher/seven11/{exam_id}?created=1", status_code=status.HTTP_302_FOUND)


@app.post("/teacher/seven11/{exam_id}/edit")
async def teacher_seven11_edit(exam_id: int, request: Request,
                               user: dict = Depends(get_current_user),
                               db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    _seven11_exam(db, exam_id)
    form = await request.form()
    title = str(form.get("title") or "").strip()
    if not title:
        return RedirectResponse(f"/teacher/seven11/{exam_id}?error=missing_title",
                                status_code=status.HTTP_302_FOUND)
    params = normalize_params({
        "mistakes_allowed": form.get("mistakes_allowed"),
        "time_limit_minutes": form.get("time_limit_minutes"),
    })
    db.execute(
        """UPDATE seven11_exams
           SET title = ?, description = ?, grade = ?, lesson_id = ?,
               mistakes_allowed = ?, time_limit_minutes = ?, updated_at = ?
           WHERE id = ?""",
        (title, str(form.get("description") or "").strip(),
         str(form.get("grade") or "").strip() or None,
         _parse_int(form.get("lesson_id"), 0) or None,
         params["mistakes_allowed"], params["time_limit_minutes"], int(time.time()), exam_id),
    )
    db.commit()
    return RedirectResponse(f"/teacher/seven11/{exam_id}?updated=1", status_code=status.HTTP_302_FOUND)


@app.post("/teacher/seven11/{exam_id}/toggle-script")
def teacher_seven11_toggle_script(exam_id: int, user: dict = Depends(get_current_user),
                                  db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    exam = _seven11_exam(db, exam_id)
    db.execute(
        "UPDATE seven11_exams SET allow_script = ?, updated_at = ? WHERE id = ?",
        (0 if exam["allow_script"] else 1, int(time.time()), exam_id),
    )
    db.commit()
    return RedirectResponse(f"/teacher/seven11/{exam_id}", status_code=status.HTTP_302_FOUND)


@app.post("/teacher/seven11/{exam_id}/toggle-active")
def teacher_seven11_toggle_active(exam_id: int, user: dict = Depends(get_current_user),
                                  db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        raise HTTPException(status_code=403)
    exam = _seven11_exam(db, exam_id)
    db.execute(
        "UPDATE seven11_exams SET is_active = ?, updated_at = ? WHERE id = ?",
        (0 if exam["is_active"] else 1, int(time.time()), exam_id),
    )
    db.commit()
    return RedirectResponse("/teacher/seven11", status_code=status.HTTP_302_FOUND)


@app.get("/teacher/seven11/{exam_id}", response_class=HTMLResponse)
def teacher_seven11_detail(exam_id: int, request: Request,
                           user: dict = Depends(get_current_user),
                           db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "teacher":
        return RedirectResponse("/login")
    exam = dict(_seven11_exam(db, exam_id))
    correct = _load_json_object(exam["correct_json"])
    submissions = [dict(row) for row in db.execute(
        """SELECT s.*, u.name, u.surname, u.username
           FROM seven11_submissions s JOIN users u ON u.id = s.student_id
           WHERE s.exam_id = ? ORDER BY s.id DESC""", (exam_id,)
    ).fetchall()]
    lessons = [dict(row) for row in db.execute("SELECT id, title FROM lessons ORDER BY id DESC").fetchall()]
    return templates.TemplateResponse(
        request=request, name="teacher_seven11_detail.html",
        context={"user": user, "exam": exam, "correct": correct,
                 "specs": field_specs(correct), "submissions": submissions,
                 "lessons": lessons, "grade_options": GRADE_OPTIONS},
    )


@app.get("/seven11/{exam_id}/download/csv")
def seven11_download_csv(exam_id: int, user: dict = Depends(get_current_user),
                         db: sqlite3.Connection = Depends(get_db)):
    if not user:
        raise HTTPException(status_code=403)
    exam = _seven11_exam(db, exam_id)
    if user["role"] == "student" and not _seven11_visible(exam, user):
        raise HTTPException(status_code=404)
    path = os.path.join(UPLOAD_SEVEN11, os.path.basename(exam["csv_path"] or ""))
    if not exam["csv_path"] or not os.path.exists(path):
        raise HTTPException(status_code=404, detail="Өгөгдлийн файл олдсонгүй")
    _seven11_mark_download(db, exam_id, user, "csv")
    return FileResponse(path, media_type="text/csv; charset=utf-8",
                        filename="seven11_sales.csv")


@app.get("/seven11/{exam_id}/download/script")
def seven11_download_script(exam_id: int, user: dict = Depends(get_current_user),
                            db: sqlite3.Connection = Depends(get_db)):
    if not user:
        raise HTTPException(status_code=403)
    exam = _seven11_exam(db, exam_id)
    if user["role"] == "student" and not _seven11_visible(exam, user):
        raise HTTPException(status_code=404)
    if user["role"] == "student" and not exam["allow_script"]:
        raise HTTPException(status_code=403, detail="Багш скриптийн таталтыг хаасан")
    correct = _load_json_object(exam["correct_json"])
    script = build_sample_script(correct)
    _seven11_mark_download(db, exam_id, user, "script")
    return Response(
        content=script.encode("utf-8"),
        media_type="text/x-python; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="calculate_sample.py"'},
    )


@app.get("/student/seven11", response_class=HTMLResponse)
def student_seven11_page(request: Request, user: dict = Depends(get_current_user),
                         db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "student":
        return RedirectResponse("/login")
    visible_ids = {row["id"] for row in _visible_lessons_for_student(db, user["grade"] or "")}
    rows = db.execute(
        """SELECT e.*, s.id AS submission_id, s.status AS submission_status,
                  s.total_score, s.ib_score, s.best_accuracy, s.wrong_count
           FROM seven11_exams e
           LEFT JOIN seven11_submissions s ON s.exam_id = e.id AND s.student_id = ?
           WHERE e.is_active = 1 AND (e.grade IS NULL OR e.grade = '' OR lower(e.grade) = lower(?))
           ORDER BY e.id DESC""",
        (user["id"], user["grade"] or ""),
    ).fetchall()
    exams = [dict(row) for row in rows
             if not row["lesson_id"] or row["lesson_id"] in visible_ids]
    return templates.TemplateResponse(
        request=request, name="student_seven11.html",
        context={"user": user, "exams": exams},
    )


@app.get("/student/seven11/{exam_id}", response_class=HTMLResponse)
def student_seven11_take(exam_id: int, request: Request,
                         user: dict = Depends(get_current_user),
                         db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "student":
        return RedirectResponse("/login")
    exam = _seven11_exam(db, exam_id)
    if not exam["is_active"]:
        return RedirectResponse("/student/seven11?error=inactive", status_code=status.HTTP_302_FOUND)
    if not _seven11_visible(exam, user):
        raise HTTPException(status_code=404)
    if exam["lesson_id"] and exam["lesson_id"] not in {
        row["id"] for row in _visible_lessons_for_student(db, user["grade"] or "")
    }:
        raise HTTPException(status_code=404)

    now = int(time.time())
    sub = _seven11_submission(db, exam_id, user["id"])
    if not sub:
        db.execute(
            """INSERT INTO seven11_submissions (exam_id, student_id, status, started_at)
               VALUES (?, ?, 'in_progress', ?)""", (exam_id, user["id"], now),
        )
        db.commit()
        sub = _seven11_submission(db, exam_id, user["id"])

    if sub["status"] in ("submitted", "graded"):
        return RedirectResponse(f"/student/seven11/{exam_id}/result", status_code=status.HTTP_302_FOUND)

    time_limit = int(exam["time_limit_minutes"] or 0)
    remaining = max(0, int(sub["started_at"] or now) + time_limit * 60 - now) if time_limit else None
    if remaining is not None and remaining <= 0:
        answers = _load_json_object(sub["answers_json"])
        final_score = score_answers(answers, _load_json_object(exam["correct_json"]))
        _seven11_finalize(db, exam, sub, answers, final_score, int(sub["best_accuracy"] or 0))
        return RedirectResponse(f"/student/seven11/{exam_id}/result", status_code=status.HTTP_302_FOUND)

    specs = _seven11_specs(exam)
    attempts = json.loads(sub["attempts_json"] or "[]")
    last = attempts[-1] if attempts else None
    wrong_labels = [_seven11_labels(specs).get(key, key) for key in (last or {}).get("wrong_fields", [])]
    invalid_labels = [_seven11_labels(specs).get(key, key) for key in (last or {}).get("invalid_fields", [])]
    return templates.TemplateResponse(
        request=request, name="student_seven11_take.html",
        context={
            "user": user, "exam": dict(exam), "specs": _seven11_public_specs(specs),
            "answers": _load_json_object(sub["answers_json"]),
            "checked": request.query_params.get("checked") == "1",
            "wrong_labels": wrong_labels, "invalid_labels": invalid_labels,
            "last_accuracy": (last or {}).get("accuracy"),
            "mistakes_used": int(sub["wrong_count"] or 0),
            "mistakes_allowed": int(exam["mistakes_allowed"] or 0),
            "time_limit_minutes": time_limit, "time_remaining": remaining,
        },
    )


@app.post("/student/seven11/{exam_id}/submit")
async def student_seven11_submit(exam_id: int, request: Request,
                                 user: dict = Depends(get_current_user),
                                 db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "student":
        raise HTTPException(status_code=403)
    exam = _seven11_exam(db, exam_id)
    if not exam["is_active"] or not _seven11_visible(exam, user):
        raise HTTPException(status_code=403, detail="Шалгалт идэвхгүй байна")
    sub = _seven11_submission(db, exam_id, user["id"])
    if not sub:
        raise HTTPException(status_code=400, detail="Шалгалт эхлээгүй байна")
    if sub["status"] in ("submitted", "graded"):
        return RedirectResponse(f"/student/seven11/{exam_id}/result", status_code=status.HTTP_302_FOUND)

    form = await request.form()
    specs = _seven11_specs(exam)
    answers = {spec["key"]: str(form.get(spec["key"]) or "").strip() for spec in specs}
    correct = _load_json_object(exam["correct_json"])
    final_score = score_answers(answers, correct)
    best_accuracy = max(int(sub["best_accuracy"] or 0), final_score["accuracy"])
    wrong_count = int(sub["wrong_count"] or 0) + (0 if final_score["all_correct"] else 1)
    attempts = json.loads(sub["attempts_json"] or "[]")
    attempts.append({
        "number": len(attempts) + 1,
        "answers": answers,
        "correct_fields": final_score["correct_fields"],
        "total_fields": final_score["total_fields"],
        "accuracy": final_score["accuracy"],
        "wrong_fields": final_score["wrong_fields"],
        "invalid_fields": final_score["invalid_fields"],
        "submitted_at": int(time.time()),
    })
    db.execute(
        """UPDATE seven11_submissions
           SET answers_json = ?, attempts_json = ?, wrong_count = ?, best_accuracy = ?
           WHERE id = ?""",
        (json.dumps(answers), json.dumps(attempts), wrong_count, best_accuracy, sub["id"]),
    )
    db.commit()
    sub = _seven11_submission(db, exam_id, user["id"])

    if final_score["all_correct"] or wrong_count > int(exam["mistakes_allowed"] or 0):
        _seven11_finalize(db, exam, sub, answers, final_score, best_accuracy)
        return RedirectResponse(f"/student/seven11/{exam_id}/result", status_code=status.HTTP_302_FOUND)
    return RedirectResponse(f"/student/seven11/{exam_id}?checked=1", status_code=status.HTTP_302_FOUND)


@app.get("/student/seven11/{exam_id}/result", response_class=HTMLResponse)
def student_seven11_result(exam_id: int, request: Request,
                           user: dict = Depends(get_current_user),
                           db: sqlite3.Connection = Depends(get_db)):
    if not user or user["role"] != "student":
        return RedirectResponse("/login")
    exam = _seven11_exam(db, exam_id)
    sub = _seven11_submission(db, exam_id, user["id"])
    if not sub or sub["status"] != "graded":
        return RedirectResponse(f"/student/seven11/{exam_id}", status_code=status.HTTP_302_FOUND)
    specs = _seven11_specs(exam)
    attempts = json.loads(sub["attempts_json"] or "[]")
    labels = _seven11_labels(specs)
    for attempt in attempts:
        attempt["wrong_labels"] = [labels.get(key, key) for key in attempt.get("wrong_fields", [])]
    return templates.TemplateResponse(
        request=request, name="student_seven11_result.html",
        context={
            "user": user, "exam": dict(exam), "submission": dict(sub),
            "specs": specs, "answers": _load_json_object(sub["answers_json"]),
            "result": _load_json_object(sub["feedback_json"]),
            "attempts": attempts,
        },
    )
