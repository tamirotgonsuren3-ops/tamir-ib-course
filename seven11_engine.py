"""Deterministic Seven11 convenience-store data-analysis exam engine.

The teacher creates an exam with parameters; the engine generates the sales CSV,
computes every correct answer once and stores it with the exam.  When a student
submits answers we only compare them against the stored answer object — the
3000-row CSV is never re-read or re-aggregated at submission time.
"""

import csv
import hashlib
import io
import json
import re
from typing import Mapping

CRITERIA = ("A", "B", "C", "D")
MAX_PER_CRITERION = 8
MAX_TOTAL = 32
MONTH_COUNT = 12
INTEGER_RE = re.compile(r"^-?\d+$")

DEFAULTS = {
    "branch_count": 8,
    "company_count": 4,
    "product_count": 4,
    "row_count": 3000,
    "price_min": 5000,
    "price_max": 50000,
    "tax_rate": 15,
    "mistakes_allowed": 2,
    "time_limit_minutes": 60,
}


def normalize_params(raw: Mapping | None = None) -> dict:
    """Clamp teacher form values into safe generator parameters."""
    raw = dict(raw or {})

    def number(key, default, low, high):
        try:
            value = int(str(raw.get(key, default)).strip())
        except (TypeError, ValueError):
            value = int(default)
        return max(low, min(high, value))

    params = {
        "branch_count": number("branch_count", 8, 1, 20),
        "company_count": number("company_count", 4, 1, 6),
        "product_count": number("product_count", 4, 1, 6),
        "row_count": number("row_count", 3000, 100, 20000),
        "price_min": number("price_min", 5000, 100, 10_000_000),
        "price_max": number("price_max", 50000, 100, 10_000_000),
        "tax_rate": number("tax_rate", 15, 0, 100),
        "mistakes_allowed": number("mistakes_allowed", 2, 0, 10),
        "time_limit_minutes": number("time_limit_minutes", 60, 5, 600),
    }
    if params["price_max"] < params["price_min"]:
        params["price_max"] = params["price_min"]
    return params


def _seed(params: dict, exam_id: int = 0) -> int:
    payload = json.dumps(params, sort_keys=True) + "|" + str(exam_id)
    return int.from_bytes(hashlib.sha256(payload.encode("utf-8")).digest()[:8], "big")


def names_for(params: dict) -> tuple[list[str], list[str], list[str]]:
    companies = [f"Company {chr(65 + i)}" for i in range(params["company_count"])]
    products = [f"Product {i + 1}" for i in range(params["product_count"])]
    branches = [f"Branch {i + 1}" for i in range(params["branch_count"])]
    return companies, products, branches


def generate_exam_data(params: dict, exam_id: int = 0) -> dict:
    """Generate the CSV and all correct answers in one deterministic pass."""
    import random

    params = normalize_params(params)
    rng = random.Random(_seed(params, exam_id))
    companies, products, branches = names_for(params)
    prices = [
        rng.randint(params["price_min"], params["price_max"])
        for _ in products
    ]

    units = [[0 for _ in products] for _ in companies]
    revenue = [[0 for _ in products] for _ in companies]
    month_revenue = [0] * (MONTH_COUNT + 1)
    rows = []
    for index in range(1, params["row_count"] + 1):
        month = rng.randint(1, MONTH_COUNT)
        ci = rng.randrange(len(companies))
        pi = rng.randrange(len(products))
        qty = rng.randint(1, 20)
        amount = qty * prices[pi]
        units[ci][pi] += qty
        revenue[ci][pi] += amount
        month_revenue[month] += amount
        rows.append([
            index, month, branches[rng.randrange(len(branches))],
            companies[ci], products[pi], prices[pi], qty, amount,
        ])

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Row", "Month", "Branch", "Company", "Product", "UnitPrice", "Qty", "Revenue"])
    writer.writerows(rows)

    total_revenue = sum(sum(line) for line in revenue)
    tax_total = int(round(total_revenue * params["tax_rate"] / 100.0))
    company_totals = [sum(line) for line in revenue]
    product_totals = [
        sum(revenue[ci][pi] for ci in range(len(companies)))
        for pi in range(len(products))
    ]
    correct = {
        "params": params,
        "companies": companies,
        "products": products,
        "branches": branches,
        "prices": prices,
        "units": units,
        "revenue": revenue,
        "company_totals": company_totals,
        "product_totals": product_totals,
        "month_totals": month_revenue[1:],
        "total_revenue": total_revenue,
        "tax_total": tax_total,
        "best_company": max(range(len(companies)), key=lambda i: (company_totals[i], -i)),
        "worst_company": min(range(len(companies)), key=lambda i: (company_totals[i], i)),
        "best_product": max(range(len(products)), key=lambda i: (product_totals[i], -i)),
        "worst_product": min(range(len(products)), key=lambda i: (product_totals[i], i)),
        "best_month": max(range(1, MONTH_COUNT + 1), key=lambda m: (month_revenue[m], -m)),
        "worst_month": min(range(1, MONTH_COUNT + 1), key=lambda m: (month_revenue[m], m)),
    }
    return {"csv_text": buf.getvalue(), "correct": correct, "row_count": len(rows)}


def field_specs(correct: dict) -> list[dict]:
    """Ordered answer fields shared by the student form, feedback and scoring."""
    specs = []
    companies = correct.get("companies", [])
    products = correct.get("products", [])
    units = correct.get("units", [])
    revenue = correct.get("revenue", [])
    for ci, company in enumerate(companies):
        for pi, product in enumerate(products):
            specs.append({
                "key": f"units_{ci}_{pi}",
                "label": f"{company} · {product} — зарагдсан ширхэг",
                "group": "numeric", "correct": int(units[ci][pi]),
            })
    for ci, company in enumerate(companies):
        for pi, product in enumerate(products):
            specs.append({
                "key": f"revenue_{ci}_{pi}",
                "label": f"{company} · {product} — орлого (₮)",
                "group": "numeric", "correct": int(revenue[ci][pi]),
            })
    specs.append({
        "key": "tax_total", "label": f"Жилийн татвар ({correct['params']['tax_rate']}%) — ₮",
        "group": "numeric", "correct": int(correct["tax_total"]),
    })
    choices = [
        ("best_company", "Хамгийн ашигтай компани", companies),
        ("worst_company", "Хамгийн ашиггүй компани", companies),
        ("best_product", "Хамгийн ашигтай бараа", products),
        ("worst_product", "Хамгийн ашиггүй бараа", products),
    ]
    for key, label, options in choices:
        specs.append({
            "key": key, "label": label, "group": "choice",
            "correct": int(correct[key]),
            "options": [{"value": i, "label": name} for i, name in enumerate(options)],
        })
    months = [{"value": m, "label": f"{m}-р сар"} for m in range(1, MONTH_COUNT + 1)]
    for key, label in (("best_month", "Хамгийн ашигтай сар"),
                       ("worst_month", "Хамгийн ашиггүй сар")):
        specs.append({
            "key": key, "label": label, "group": "choice",
            "correct": int(correct[key]), "options": months,
        })
    return specs


def normalize_answer(value, group: str = "numeric") -> int | None:
    """Accept integers only; reject decimals, text and empty values."""
    text = str(value if value is not None else "").strip().replace(" ", "").replace(",", "")
    if not INTEGER_RE.match(text):
        return None
    try:
        return int(text)
    except ValueError:
        return None


def score_answers(answers: Mapping, correct: dict) -> dict:
    """Compare submitted answers with the precomputed correct answer object."""
    specs = field_specs(correct)
    wrong_fields, invalid_fields = [], []
    numeric_correct = numeric_total = 0
    choice_correct = choice_total = 0
    for spec in specs:
        parsed = normalize_answer(answers.get(spec["key"]), spec["group"])
        if parsed is None:
            invalid_fields.append(spec["key"])
            wrong_fields.append(spec["key"])
            is_right = False
        else:
            is_right = parsed == spec["correct"]
            if not is_right:
                wrong_fields.append(spec["key"])
        if spec["group"] == "numeric":
            numeric_total += 1
            numeric_correct += int(is_right)
        else:
            choice_total += 1
            choice_correct += int(is_right)
    total = len(specs)
    right = numeric_correct + choice_correct
    accuracy = int(right * 100 / total) if total else 0  # floor, so 60.9 -> 60
    return {
        "correct_fields": right, "total_fields": total, "accuracy": accuracy,
        "wrong_fields": wrong_fields, "invalid_fields": invalid_fields,
        "numeric_correct": numeric_correct, "numeric_total": numeric_total,
        "choice_correct": choice_correct, "choice_total": choice_total,
        "all_correct": right == total,
    }


def d_points(accuracy) -> int:
    """Correction-based integer 0-8 band (lower-inclusive)."""
    try:
        percent = int(accuracy)
    except (TypeError, ValueError):
        return 0
    if percent >= 97:
        return 8
    if percent >= 93:
        return 7
    if percent >= 84:
        return 6
    if percent >= 72:
        return 5
    if percent >= 61:
        return 4
    if percent >= 50:
        return 3
    if percent >= 35:
        return 2
    if percent >= 15:
        return 1
    return 0


def criteria_from(final_score: dict, best_accuracy, downloads: Mapping | None,
                  allow_script: bool, attempts_made: int | None = None) -> dict:
    """A: interpretation, B: resource use, C: calculations, D: corrections."""
    downloads = dict(downloads or {})
    has_csv = bool(downloads.get("csv"))
    has_script = bool(downloads.get("script"))
    if allow_script:
        b_points = 8 if has_csv and has_script else 6 if has_csv else 4 if has_script else 0
    else:
        b_points = 8 if has_csv else 0

    def scaled(correct, total):
        return round(correct * MAX_PER_CRITERION / total) if total else 0

    a_points = scaled(final_score.get("choice_correct", 0), final_score.get("choice_total", 0))
    c_points = scaled(final_score.get("numeric_correct", 0), final_score.get("numeric_total", 0))
    d = 0 if attempts_made == 0 else d_points(best_accuracy)
    total = a_points + b_points + c_points + d
    return {
        "criteria": {"A": a_points, "B": b_points, "C": c_points, "D": d},
        "total_score": total,
        "ib_score": int(round(total / 4)),
        "final_100": int(round(total / MAX_TOTAL * 100)),
        "correct_fields": final_score.get("correct_fields", 0),
        "total_fields": final_score.get("total_fields", 0),
        "best_accuracy": best_accuracy,
    }


def build_sample_script(correct: dict, csv_filename: str = "seven11_sales.csv") -> str:
    """A runnable pandas starting point students can edit; reads the downloaded CSV."""
    params = correct.get("params", DEFAULTS)
    return f'''#!/usr/bin/env python3
"""Seven11 sales analysis — pandas sample. Edit and run with the CSV next to it."""
import pandas as pd

CSV_FILE = {csv_filename!r}
TAX_RATE = {params.get("tax_rate", 15)}  # percent

df = pd.read_csv(CSV_FILE, encoding="utf-8-sig")
df["Revenue"] = df["Qty"] * df["UnitPrice"]

# Company x product: sold pieces and revenue.
units = df.groupby(["Company", "Product"])["Qty"].sum()
revenue = df.groupby(["Company", "Product"])["Revenue"].sum()

print("Company x product — sold pieces:")
for (company, product), qty in units.items():
    print(f"  {{company}} | {{product}}: {{int(qty)}}")

print("Company x product — revenue (₮):")
for (company, product), amount in revenue.items():
    print(f"  {{company}} | {{product}}: {{int(amount)}}")

print()
print("Sold pieces table:")
print(units.unstack(fill_value=0).to_string())
print()
print("Revenue table (₮):")
print(revenue.unstack(fill_value=0).to_string())

company_totals = revenue.groupby(level="Company").sum()
product_totals = revenue.groupby(level="Product").sum()
month_totals = df.groupby("Month")["Revenue"].sum()
total = int(company_totals.sum())

print()
print("Company totals:", company_totals.to_dict())
print("Product totals:", product_totals.to_dict())
print("Best company:", company_totals.idxmax())
print("Worst company:", company_totals.idxmin())
print("Best product:", product_totals.idxmax())
print("Worst product:", product_totals.idxmin())
print("Best month:", int(month_totals.idxmax()))
print("Worst month:", int(month_totals.idxmin()))
print("Total revenue:", total)
print("Annual tax:", round(total * TAX_RATE / 100))
# TODO: fill in every company x product units and revenue value in the exam form.
'''
