# Project Agent Instructions (EduPath IB & Coding)

## AI Memory & Prompts (Homework)
- **Memory log:** `ai_memory/homework_memory.jsonl` — append one JSON object per AI homework generation (ts, teacher_id optional, topic, source_url, title, grade, test_count, ib_criteria keys, notes). Read recent entries to provide continuity and avoid repetition.
- **Notes:** `ai_memory/teacher_feedback_notes.md` for qualitative feedback.
- **Prompt templates:** `prompts/homework_generation_system.md`, `prompts/homework_generation_user.md`.
- **Skill:** `.agents/skills/homework-ai/SKILL.md`.

## GitNexus
- Use GitNexus for codebase exploration/impact analysis when helpful. If indexed artifacts are missing or stale, run `gitnexus analyze` from the repo root (CLI required).

## Implementation notes
- Stack: FastAPI + Jinja2 + SQLite (`edupath.db`), single main app in `app.py`.
- Keep UI in Mongolian where appropriate, consistent with existing templates and Tailwind CDN usage.
- Homework code/tests should render with VS Code-like dark syntax highlighting for readability.
- AI-generated homework must include IB MYP Criteria A–D and automated tests where applicable; preserve teacher edit/override flows.

<!-- gitnexus:start -->
# GitNexus — Code Intelligence

This project is indexed by GitNexus as **tamir-ib-course** (829 symbols, 10429 relationships, 67 execution flows). Use the GitNexus MCP tools to understand code, assess impact, and navigate safely.

> Index stale? Run `node .gitnexus/run.cjs analyze` from the project root — it auto-selects an available runner. No `.gitnexus/run.cjs` yet? `npx gitnexus analyze` (npm 11 crash → `npm i -g gitnexus`; #1939).

## Always Do

- **MUST run impact analysis before editing any symbol.** Before modifying a function, class, or method, run `impact({target: "symbolName", direction: "upstream"})` and report the blast radius (direct callers, affected processes, risk level) to the user.
- **MUST run `detect_changes()` before committing** to verify your changes only affect expected symbols and execution flows. For regression review, compare against the default branch: `detect_changes({scope: "compare", base_ref: "main"})`.
- **MUST warn the user** if impact analysis returns HIGH or CRITICAL risk before proceeding with edits.
- When exploring unfamiliar code, use `query({search_query: "concept"})` to find execution flows instead of grepping. It returns process-grouped results ranked by relevance.
- When you need full context on a specific symbol — callers, callees, which execution flows it participates in — use `context({name: "symbolName"})`.
- For security review, `explain({target: "fileOrSymbol"})` lists taint findings (source→sink flows; needs `analyze --pdg`).

## Never Do

- NEVER edit a function, class, or method without first running `impact` on it.
- NEVER ignore HIGH or CRITICAL risk warnings from impact analysis.
- NEVER rename symbols with find-and-replace — use `rename` which understands the call graph.
- NEVER commit changes without running `detect_changes()` to check affected scope.

## Resources

| Resource | Use for |
|----------|---------|
| `gitnexus://repo/tamir-ib-course/context` | Codebase overview, check index freshness |
| `gitnexus://repo/tamir-ib-course/clusters` | All functional areas |
| `gitnexus://repo/tamir-ib-course/processes` | All execution flows |
| `gitnexus://repo/tamir-ib-course/process/{name}` | Step-by-step execution trace |

## CLI

| Task | Read this skill file |
|------|---------------------|
| Understand architecture / "How does X work?" | `.claude/skills/gitnexus/gitnexus-exploring/SKILL.md` |
| Blast radius / "What breaks if I change X?" | `.claude/skills/gitnexus/gitnexus-impact-analysis/SKILL.md` |
| Trace bugs / "Why is X failing?" | `.claude/skills/gitnexus/gitnexus-debugging/SKILL.md` |
| Rename / extract / split / refactor | `.claude/skills/gitnexus/gitnexus-refactoring/SKILL.md` |
| Tools, resources, schema reference | `.claude/skills/gitnexus/gitnexus-guide/SKILL.md` |
| Index, status, clean, wiki CLI commands | `.claude/skills/gitnexus/gitnexus-cli/SKILL.md` |

<!-- gitnexus:end -->
