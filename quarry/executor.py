"""Sandboxed execution: read-only connection, time limit, row cap, PII masking."""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, field


@dataclass
class ExecResult:
    ok: bool
    columns: list[str] = field(default_factory=list)
    rows: list[list] = field(default_factory=list)
    truncated: bool = False
    ms: int = 0
    error: str = ""
    masked: list[str] = field(default_factory=list)


def mask_value(col: str, v):
    if v is None:
        return v
    s = str(v)
    if "@" in s:
        user, _, dom = s.partition("@")
        return f"{user[:1]}***@{dom}"
    if any(ch.isdigit() for ch in s):
        return "***-" + s[-4:]
    return s[:1] + "***"


def execute(db_path: str, sql: str, mask_columns: set[str] | None = None, timeout_s: float = 5.0,
            row_cap: int = 1000) -> ExecResult:
    start = time.perf_counter()
    deadline = start + timeout_s
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, check_same_thread=False)
    try:
        con.execute("PRAGMA query_only = ON")
        con.set_progress_handler(lambda: 1 if time.perf_counter() > deadline else 0, 20_000)
        cur = con.execute(sql)
        cols = [d[0] for d in (cur.description or [])]
        rows = cur.fetchmany(row_cap + 1)
        truncated = len(rows) > row_cap
        rows = [list(r) for r in rows[:row_cap]]
        masked = []
        mask_columns = {c.lower() for c in (mask_columns or set())}
        for i, c in enumerate(cols):
            if c.lower() in mask_columns:
                masked.append(c)
                for r in rows:
                    r[i] = mask_value(c, r[i])
        return ExecResult(True, cols, rows, truncated, int((time.perf_counter() - start) * 1000), masked=masked)
    except sqlite3.OperationalError as e:
        msg = str(e)
        if "interrupted" in msg:
            msg = f"Query exceeded the {timeout_s:.0f}s time limit and was stopped."
        return ExecResult(False, error=msg, ms=int((time.perf_counter() - start) * 1000))
    except sqlite3.Error as e:
        return ExecResult(False, error=str(e), ms=int((time.perf_counter() - start) * 1000))
    finally:
        con.close()
