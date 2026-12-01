"""Scoring helpers for the four-part written exam (criteria A-D, 8 points each).

The exam is intentionally deterministic: a filled source URL, an uploaded file,
two completed translation boxes and a typed dictation each earn 8 points.
Every score is an integer. AI/Google checks only add advisory feedback and never
change the score.
"""

import difflib
import json
import os
import re

import requests

CRITERIA = ("A", "B", "C", "D")
POINTS_PER_CRITERION = 8
MAX_SCORE = 32
MAX_IB_SCORE = 8

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
MONGOLIAN_RE = re.compile(r"[\u0400-\u04ff]")
ALLOWED_CREATIVE_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg",
    ".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx", ".csv", ".txt",
}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


def normalize_text(value) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def find_urls(value) -> list[str]:
    return [match.rstrip(".,;:)]}") for match in URL_RE.findall(str(value or ""))]


def _similarity(left: str, right: str) -> float:
    left, right = normalize_text(left).lower(), normalize_text(right).lower()
    if not left or not right:
        return 0.0
    return round(difflib.SequenceMatcher(None, left, right).ratio(), 3)


def dictation_points(expected_text, typed_text) -> dict:
    """Compare typed copy with the teacher's text and award an integer 0-8.

    Boundaries are lower-inclusive: 60-69% = 2, 70-79% = 4,
    80-89% = 6, 90-100% = 8. Comparison ignores repeated/trailing spaces
    but is case- and punctuation-sensitive, like a real copying exercise.
    """
    expected, typed = normalize_text(expected_text), normalize_text(typed_text)
    if not expected:
        return {
            "available": False, "accuracy": 0.0, "points": 0,
            "note": "Багш жишиг текст оруулаагүй тул нийцлийг тооцоолсонгүй.",
        }
    if not typed:
        return {
            "available": True, "accuracy": 0.0, "points": 0,
            "note": "Зурган дээрх бичгийг хуулж бичээгүй (0%).",
        }
    accuracy = round(difflib.SequenceMatcher(None, expected, typed).ratio() * 100, 1)
    if accuracy >= 90:
        points = 8
    elif accuracy >= 80:
        points = 6
    elif accuracy >= 70:
        points = 4
    elif accuracy >= 60:
        points = 2
    else:
        points = 0
    return {
        "available": True, "accuracy": accuracy, "points": points,
        "note": f"{accuracy}% зөв бичсэн → {points}/8 оноо.",
    }


def _google_translate(text: str, api_key: str) -> str:
    response = requests.post(
        "https://translation.googleapis.com/language/translate/v2",
        params={"key": api_key},
        json={"q": text, "source": "en", "target": "mn", "format": "text"},
        timeout=(5, 30),
    )
    response.raise_for_status()
    return response.json()["data"]["translations"][0]["translatedText"]


def _ai_translation_verdict(english: str, mongolian: str, provider: str,
                            api_key: str) -> dict:
    prompt = (
        "Check whether the Mongolian text is an accurate translation of the English text. "
        "Reply with JSON only: {\"accurate\": true/false, \"note\": \"short Mongolian note\"}.\n"
        f"ENGLISH: {english[:4000]}\nMONGOLIAN: {mongolian[:4000]}"
    )
    if provider == "gemini":
        from google import genai
        from google.genai import types

        response = genai.Client(api_key=api_key).models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json", temperature=0,
            ),
        )
        raw = response.text
    else:
        response = requests.post(
            "https://api.deepseek.com/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "model": "deepseek-chat",
                "messages": [{"role": "user", "content": prompt}],
                "response_format": {"type": "json_object"},
                "temperature": 0,
            },
            timeout=(5, 60),
        )
        response.raise_for_status()
        raw = response.json()["choices"][0]["message"]["content"]

    match = re.search(r"\{.*\}", raw or "", re.S)
    data = json.loads(match.group(0)) if match else {}
    return {
        "accurate": bool(data.get("accurate")),
        "note": str(data.get("note") or "").strip(),
    }


def check_translation(english: str, mongolian: str, *, google_key: str | None = None,
                      gemini_key: str | None = None,
                      deepseek_key: str | None = None) -> dict:
    """Return advisory translation feedback. Never raises and never scores."""
    english, mongolian = normalize_text(english), normalize_text(mongolian)
    if not english or not mongolian:
        return {"mode": "none", "checked": False,
                "note": "Орчуулгыг шалгахад хоёр талбарыг бөглөнө үү."}

    if google_key:
        try:
            expected = _google_translate(english, google_key)
            ratio = _similarity(expected, mongolian)
            return {
                "mode": "google",
                "checked": True,
                "similarity": ratio,
                "note": f"Google Translate-тэй нийцэл: {round(ratio * 100)}%. "
                        + ("Сайн таарлаа." if ratio >= 0.55 else "Зөрүүтэй хэсэг байна; багш хянана уу."),
            }
        except Exception as exc:  # network/key errors must not fail grading
            google_error = str(exc)[:160]
    else:
        google_error = ""

    if gemini_key or deepseek_key:
        provider, key = ("gemini", gemini_key) if gemini_key else ("deepseek", deepseek_key)
        try:
            verdict = _ai_translation_verdict(english, mongolian, provider, key)
            return {
                "mode": provider,
                "checked": True,
                "accurate": verdict["accurate"],
                "note": verdict["note"] or ("Орчуулга утгын хувьд таарлаа." if verdict["accurate"]
                                            else "Утгын зөрүү байна; багш хянана уу."),
            }
        except Exception as exc:
            ai_error = str(exc)[:160]
    else:
        ai_error = ""

    # Fallback: structural check only. The teacher still makes the final judgement.
    has_cyrillic = bool(MONGOLIAN_RE.search(mongolian))
    different = mongolian.lower() != english.lower()
    word_ratio = round(len(mongolian.split()) / max(1, len(english.split())), 2)
    plausible = has_cyrillic and different and 0.2 <= word_ratio <= 5
    notes = []
    if not has_cyrillic:
        notes.append("Монгол бичгээр бичээгүй байна.")
    if not different:
        notes.append("Англи эхтэй ижил байна.")
    if not 0.2 <= word_ratio <= 5:
        notes.append("Хэмжээний зөрүү их байна.")
    notes.append("Автомат утгын шалгалт хийгдээгүй — багш хянана уу.")
    if google_error:
        notes.append(f"Google Translate алдаа: {google_error}")
    if ai_error:
        notes.append(f"AI шалгалтын алдаа: {ai_error}")
    return {
        "mode": "heuristic",
        "checked": False,
        "plausible": plausible,
        "note": " ".join(notes),
    }


def score_ib_exam(*, sources_text: str = "", creative_files=None,
                  creative_text: str = "", english_text: str = "",
                  mongolian_text: str = "", typed_text: str = "",
                  typed_keys: int | None = None, expected_text: str = "",
                  translation_check: bool = False,
                  google_key: str | None = None, gemini_key: str | None = None,
                  deepseek_key: str | None = None) -> dict:
    """Score the four sections. Returns per-criterion, total and IB scores."""
    criteria = {letter: 0 for letter in CRITERIA}
    feedback = {}

    urls = find_urls(sources_text)
    if urls:
        criteria["A"] = POINTS_PER_CRITERION
        feedback["A"] = f"{len(urls)} эх сурвалжийн URL бүртгэгдлээ."
    else:
        feedback["A"] = "Хүчинтэй http(s) URL олдсонгүй."

    valid_files = []
    for item in creative_files or []:
        name = str((item or {}).get("filename") or (item or {}).get("path") or "")
        if os.path.splitext(name)[1].lower() in ALLOWED_CREATIVE_EXTENSIONS:
            valid_files.append(name)
    creative = normalize_text(creative_text)
    if valid_files or creative:
        criteria["B"] = POINTS_PER_CRITERION
        parts = []
        if valid_files:
            parts.append(f"{len(valid_files)} бүтээлч файл/зураг")
        if creative:
            parts.append("бичсэн тайлбар")
        feedback["B"] = ", ".join(parts) + " хүлээн авлаа."
    else:
        feedback["B"] = "Зураг, хүснэгт, chart, Word/PPT/Excel файл эсвэл тайлбар бичээгүй."

    english, mongolian = normalize_text(english_text), normalize_text(mongolian_text)
    if english and mongolian:
        criteria["C"] = POINTS_PER_CRITERION
        feedback["C"] = "Англи эх болон Монгол орчуулга хоёулаа бөглөгдсөн."
    else:
        missing = []
        if not english:
            missing.append("англи эх")
        if not mongolian:
            missing.append("монгол орчуулга")
        feedback["C"] = "Хоосон талбар: " + ", ".join(missing) + "."

    typed = normalize_text(typed_text)
    dictation = dictation_points(expected_text, typed_text)
    if dictation["available"]:
        criteria["D"] = dictation["points"]
        feedback["D"] = dictation["note"]
        feedback["dictation_match"] = {
            "accuracy": dictation["accuracy"],
            "percent": dictation["accuracy"],
            "points": dictation["points"],
            "note": dictation["note"],
        }
    elif typed:
        # Backward compatibility for exams created before a reference text was required.
        criteria["D"] = POINTS_PER_CRITERION
        feedback["D"] = f"{len(typed)} тэмдэгт хуулж бичсэн (жишиг текст байхгүй — багш хянана уу)."
        feedback["dictation_match"] = {
            "accuracy": None, "percent": None, "points": None,
            "note": "Багш жишиг текст оруулаагүй тул зөв бичсэний хувь тооцоогдохгүй.",
        }
    else:
        feedback["D"] = "Зураг дээрх бичгийг хуулж бичээгүй."

    if translation_check:
        feedback["translation"] = check_translation(
            english, mongolian, google_key=google_key,
            gemini_key=gemini_key, deepseek_key=deepseek_key,
        )

    if typed_keys is not None and typed and typed_keys < len(typed) // 2:
        feedback["paste_suspected"] = {
            "keystrokes": typed_keys,
            "note": "Хуулж буулгах шинж илэрсэн; багш хянана уу.",
        }

    total = sum(criteria.values())
    return {
        "criteria": criteria,
        "total_score": total,
        "ib_score": int(round(total / (MAX_SCORE / MAX_IB_SCORE))),
        "feedback": feedback,
    }
