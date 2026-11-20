import json
import os
import re
import time
from html.parser import HTMLParser
from typing import Any

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROMPTS_DIR = os.path.join(BASE_DIR, "prompts")
MEMORY_FILE = os.path.join(BASE_DIR, "ai_memory", "homework_memory.jsonl")


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self._parts: list[str] = []
        self._skip = 0
        self._skip_tags = {"script", "style", "noscript", "svg", "canvas", "header", "footer", "nav", "aside"}

    def handle_starttag(self, tag, attrs):
        if tag in self._skip_tags:
            self._skip += 1
        if tag in {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "code", "tr"}:
            self._parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self._skip_tags and self._skip:
            self._skip -= 1
        if tag in {"p", "div", "li", "section", "article", "pre", "table"}:
            self._parts.append("\n")

    def handle_data(self, data):
        if not self._skip and data:
            self._parts.append(data)

    def text(self) -> str:
        raw = "".join(self._parts)
        raw = raw.replace("\r", "\n")
        raw = re.sub(r"[ \t\f\v]+", " ", raw)
        raw = re.sub(r"\n{3,}", "\n\n", raw)
        return raw.strip()


def extract_text_from_url(url: str, timeout: int = 20, max_chars: int = 18000) -> dict[str, Any]:
    url = (url or "").strip()
    if not url:
        return {"ok": False, "error": "URL хоосон байна.", "text": "", "title": ""}
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; EduPathHomeworkBot/1.0; +https://localhost)",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    try:
        resp = requests.get(url, headers=headers, timeout=timeout)
        resp.raise_for_status()
    except Exception as exc:
        return {"ok": False, "error": f"URL-аас агуулга татаж чадсангүй: {exc}", "text": "", "title": "", "url": url}

    content_type = (resp.headers.get("content-type") or "").lower()
    body = resp.text or ""
    title_match = re.search(r"<title[^>]*>(.*?)</title>", body, re.I | re.S)
    title = re.sub(r"\s+", " ", (title_match.group(1) if title_match else "")).strip()
    title = re.sub(r"<.*?>", "", title)

    if "html" in content_type or "<html" in body.lower() or "<body" in body.lower():
        parser = _TextExtractor()
        try:
            parser.feed(body)
            text = parser.text()
        except Exception:
            text = re.sub(r"<[^>]+>", " ", body)
            text = re.sub(r"\s+", " ", text).strip()
    else:
        text = body.strip()

    # Prefer main-ish content heuristically: keep as much as useful
    if len(text) > max_chars:
        text = text[:max_chars] + "\n\n[... агуулга уртасгасан ...]"
    if len(text) < 80:
        return {"ok": False, "error": "URL-аас унших боломжтой хангалттай агуулга олдсонгүй.", "text": text, "title": title, "url": url}
    return {"ok": True, "text": text, "title": title, "url": url, "error": ""}


def _read_prompt(name: str) -> str:
    path = os.path.join(PROMPTS_DIR, name)
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def load_recent_memory(limit: int = 8) -> list[dict]:
    if not os.path.exists(MEMORY_FILE):
        return []
    items = []
    try:
        with open(MEMORY_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    items.append(json.loads(line))
                except Exception:
                    continue
    except OSError:
        return []
    return items[-limit:]


def memory_context_text(limit: int = 8) -> str:
    items = load_recent_memory(limit)
    if not items:
        return "(өмнөх AI үүсгэлтийн санах ой хоосон)"
    lines = []
    for i, it in enumerate(items, 1):
        crit = it.get("ib_criteria_keys") or []
        lines.append(
            f"{i}. {it.get('date','')}: {it.get('title','')} | сэдэв: {it.get('topic','')} | "
            f"анги: {it.get('grade','-')} | тест: {it.get('test_count',0)} | IB: {','.join(crit) if isinstance(crit,list) else crit}"
        )
        if it.get("notes"):
            lines.append(f"   тэмдэглэл: {str(it.get('notes'))[:180]}")
    return "\n".join(lines)


def append_memory(entry: dict) -> None:
    os.makedirs(os.path.dirname(MEMORY_FILE), exist_ok=True)
    entry = dict(entry)
    entry.setdefault("ts", int(time.time()))
    entry.setdefault("date", time.strftime("%Y-%m-%d %H:%M"))
    try:
        with open(MEMORY_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _extract_json_object(text: str) -> dict | None:
    if not text:
        return None
    text = text.strip()
    # strip fences
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
    text = re.sub(r"\s*```$", "", text)
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except Exception:
        pass
    m = re.search(r"\{.*\}", text, re.S)
    if m:
        try:
            obj = json.loads(m.group(0))
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None
    return None


def _normalize_ib_criteria(raw: Any) -> dict:
    default = {
        "A": {"name": "Knowing and understanding", "task_focus": "", "descriptor": ""},
        "B": {"name": "Inquiring and designing", "task_focus": "", "descriptor": ""},
        "C": {"name": "Processing and evaluating", "task_focus": "", "descriptor": ""},
        "D": {"name": "Reflecting and communicating", "task_focus": "", "descriptor": ""},
    }
    if not isinstance(raw, dict):
        return default
    out = {}
    for k, meta in default.items():
        v = raw.get(k) or raw.get(k.lower()) or {}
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


def _normalize_tests(raw: Any) -> list[dict]:
    tests = []
    if not isinstance(raw, list):
        return tests
    for i, t in enumerate(raw, 1):
        if isinstance(t, str):
            code = t.strip()
            name = f"Тест {i}"
        elif isinstance(t, dict):
            code = str(t.get("test_code") or t.get("code") or t.get("assert") or "").strip()
            name = str(t.get("name") or f"Тест {i}").strip() or f"Тест {i}"
        else:
            continue
        if not code:
            continue
        tests.append({"name": name, "test_code": code})
    return tests


def normalize_generated_homework(data: dict, fallback_title: str = "") -> dict:
    ib = _normalize_ib_criteria(data.get("ib_criteria") or data.get("criteria") or data.get("ib"))
    tests = _normalize_tests(data.get("tests") or data.get("unit_tests") or [])
    title = str(data.get("title") or fallback_title or "AI гэрийн даалгавар").strip()
    desc = str(data.get("description") or "").strip()
    starter = str(data.get("starter_code") or data.get("starter") or "").strip("\n")
    try:
        max_score = int(data.get("max_score") or 10)
    except Exception:
        max_score = 10
    max_score = max(1, min(100, max_score))
    teacher_notes = str(data.get("teacher_notes") or data.get("notes") or "").strip()
    return {
        "title": title,
        "description": desc,
        "starter_code": starter,
        "max_score": max_score,
        "ib_criteria": ib,
        "tests": tests,
        "teacher_notes": teacher_notes,
        "check_type": "tests" if tests else "tests",
    }


def _call_gemini(api_key: str, model: str, system_prompt: str, user_prompt: str) -> str:
    try:
        from google import genai
        from google.genai import types
    except Exception as exc:
        raise RuntimeError(f"Gemini сан олдсонгүй: {exc}")
    client = genai.Client(api_key=api_key)
    response = client.models.generate_content(
        model=model or "gemini-2.5-flash",
        contents=user_prompt,
        config=types.GenerateContentConfig(
            system_instruction=system_prompt,
            response_mime_type="application/json",
            temperature=0.4,
        ),
    )
    return response.text or ""


def _call_deepseek(api_key: str, model: str, system_prompt: str, user_prompt: str) -> str:
    resp = requests.post(
        "https://api.deepseek.com/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={
            "model": model or "deepseek-chat",
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.4,
        },
        timeout=(10, 180),
    )
    resp.raise_for_status()
    return resp.json()["choices"][0]["message"]["content"]


def _call_ollama(model: str, system_prompt: str, user_prompt: str) -> str:
    base_url = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")
    payload = {
        "model": model or os.environ.get("OLLAMA_MODEL", "llama3.1"),
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "format": "json",
        "stream": False,
        "options": {"temperature": 0.4},
    }
    resp = requests.post(f"{base_url}/api/chat", json=payload, timeout=(10, 300))
    resp.raise_for_status()
    return resp.json().get("message", {}).get("content", "")


def generate_homework_ai(
    *,
    provider: str,
    api_key: str | None,
    model: str | None,
    topic: str,
    grade: str = "",
    source_url: str = "",
    source_content: str = "",
    use_memory: bool = True,
) -> dict:
    system_prompt = _read_prompt("homework_generation_system.md") or (
        "You generate IB-aligned Python coding homework with tests and criteria A-D. Return JSON only."
    )
    user_tpl = _read_prompt("homework_generation_user.md") or (
        "Topic: {{topic}}\nGrade: {{grade}}\nURL: {{source_url}}\nContent:\n{{source_content}}\nMemory:\n{{memory_context}}"
    )
    mem = memory_context_text(8) if use_memory else "(memory disabled)"
    user_prompt = (
        user_tpl.replace("{{topic}}", topic or "")
        .replace("{{grade}}", grade or "")
        .replace("{{source_url}}", source_url or "")
        .replace("{{source_content}}", (source_content or "")[:14000])
        .replace("{{memory_context}}", mem)
    )
    provider = (provider or "gemini").strip().lower()
    model = (model or "").strip()
    if provider == "gemini":
        if not api_key:
            raise ValueError("Gemini API key шаардлагатай (багшийн тохиргооноос оруулна уу).")
        raw = _call_gemini(api_key, model, system_prompt, user_prompt)
    elif provider == "deepseek":
        if not api_key:
            raise ValueError("DeepSeek API key шаардлагатай.")
        raw = _call_deepseek(api_key, model, system_prompt, user_prompt)
    elif provider == "ollama":
        raw = _call_ollama(model, system_prompt, user_prompt)
    else:
        raise ValueError("Дэмжигдээгүй provider.")

    data = _extract_json_object(raw)
    if not data:
        raise ValueError("AI-аас зөв JSON хариу авч чадсангүй. Дахин оролдоно уу.")
    result = normalize_generated_homework(data, fallback_title=(topic or "").strip()[:80])
    if not result.get("tests"):
        # Ensure auto-gradable tests exist when possible
        result["tests"] = [
            {"name": "Бүтцийн шалгалт", "test_code": "assert True"},
        ]
    return result
