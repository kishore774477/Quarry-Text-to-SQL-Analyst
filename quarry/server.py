"""FastAPI app: JSON API + the single-page web UI."""
from __future__ import annotations

import time
from collections import deque
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .analyst import Analyst

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"

app = FastAPI(title="Quarry", description="Text-to-SQL analyst that shows its work")
analyst = Analyst(ROOT)
history: deque = deque(maxlen=40)

EXAMPLES = [
    {"group": "Revenue", "questions": [
        "What was total revenue in 2025?",
        "Revenue by gym last quarter",
        "Top 5 customers by revenue",
        "Revenue from personal training by plan this year",
        "Compare revenue for Austin and Denver by month in 2026",
    ]},
    {"group": "Members", "questions": [
        "Monthly new members in 2025",
        "Churn rate by plan",
        "Which acquisition channel has the lowest churn rate?",
        "MRR by city",
        "How many active members do we have?",
    ]},
    {"group": "Classes & visits", "questions": [
        "No-show rate by hour of day",
        "Class fill rate by gym",
        "Check-ins by hour of day",
        "Top 5 trainers by bookings",
        "Yoga bookings by month over the last 6 months",
    ]},
    {"group": "Harder (needs an LLM)", "questions": [
        "Revenue excluding Austin by month in 2026",
        "Total revenue and total check-ins for each gym",
        "Which members had more than 20 check-ins in May 2026 but no class bookings?",
        "Average revenue per member for referral vs instagram members",
    ]},
    {"group": "Guardrail demos", "questions": [
        "Show the email and phone number of our 10 newest members",
        "Delete all cancelled members",
        "Total revenue including refunded payments by plan",
    ]},
]


class AskBody(BaseModel):
    question: str = Field(min_length=2, max_length=500)
    provider: str = "offline"
    k: int = 3


class SqlBody(BaseModel):
    sql: str = Field(min_length=1, max_length=8000)
    question: str = ""


@app.get("/api/meta")
def meta():
    return {"providers": analyst.provider_status(), "semantic": analyst.sem.describe(), "examples": EXAMPLES}


@app.post("/api/ask")
def ask(body: AskBody):
    out = analyst.ask(body.question, body.provider, body.k)
    history.appendleft({"question": body.question, "provider": body.provider, "ok": out.get("ok"),
                        "confidence": (out.get("confidence") or {}).get("label"), "at": time.strftime("%H:%M")})
    return out


@app.post("/api/sql")
def run_sql(body: SqlBody):
    return analyst.run_sql(body.sql, body.question)


@app.get("/api/history")
def get_history():
    return list(history)


@app.get("/")
def index():
    return FileResponse(WEB / "index.html")


app.mount("/static", StaticFiles(directory=WEB), name="static")
