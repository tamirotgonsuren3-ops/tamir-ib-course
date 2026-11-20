---
name: homework-ai
description: Generate and maintain IB-aligned coding homework with automated tests, syntax-highlighted display, and AI memory for this EduPath app.
---

# Homework AI Skill (IB Coding Homework)

## When to use
- Creating or improving homework generation, prompts, grading, or memory in this repository.
- Working on AI-generated Python coding homework with unit tests and IB MYP Criteria A–D.

## Project conventions
- App: single-file `app.py` (FastAPI + Jinja2 + SQLite `edupath.db`), templates in `templates/`, static uploads in `uploads/`.
- Homework engine: `homework_engine.py` (subprocess test runner, deterministic scoring; optional Ollama feedback).
- AI providers/keys: teacher `gemini_api_key` / `deepseek_api_key` stored on `users`; quiz and data-analysis generation use `quiz_engine.py` / `data_analysis_engine.py` patterns.

## Memory & prompts
- Read/write generation memory: `ai_memory/homework_memory.jsonl` (append one JSON per AI generation; include timestamp, topic, source_url, title, ib_criteria summary, test_count). Do not store secrets or student PII.
- Prompt templates: `prompts/homework_generation_system.md`, `prompts/homework_generation_user.md`.
- Feed recent relevant memory entries into generation prompts to avoid repetition and support progression.

## IB Criteria A–D
- Every AI-generated homework should include criterion-specific task focus/descriptors (A: knowing/understanding, B: inquiring/designing/planning, C: processing/evaluating/creating solution, D: reflecting/communicating/impacts as appropriate to coding tasks).
- Auto-grading should produce a total score and, when possible, per-criterion evidence/scores.

## UI
- Code and tests must be readable on a dark, VS Code-like theme with syntax highlighting in templates.
