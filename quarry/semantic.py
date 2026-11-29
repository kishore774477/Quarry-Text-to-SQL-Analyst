"""Semantic layer: the warehouse schema plus the business definitions on top of it."""
from __future__ import annotations

import re
import sqlite3
from collections import deque
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import yaml


@dataclass(eq=False)
class Metric:
    key: str
    label: str
    synonyms: list[str]
    sql: str
    base: str
    time: str | None
    filters: list[str] = field(default_factory=list)
    format: str = "number"
    ratio: bool = False
    description: str = ""
    assumptions: list[str] = field(default_factory=list)
    contract: dict | None = None

    def tables(self) -> set[str]:
        found = set(re.findall(r"\b([a-z_]+)\.[a-z_]+", self.sql + " " + " ".join(self.filters)))
        found.discard("b")  # alias inside the fill-rate subquery
        if self.time:
            found.add(self.time.split(".")[0])
        found.add(self.base)
        return found


@dataclass(eq=False)
class Dimension:
    key: str
    column: str
    label: str
    synonyms: list[str]

    @property
    def table(self) -> str:
        return self.column.split(".")[0]


@dataclass
class Edge:
    src_table: str
    src_col: str
    dst_table: str
    dst_col: str


class SemanticLayer:
    def __init__(self, yaml_path: str | Path, db_path: str | Path):
        self.path = Path(yaml_path)
        self.db_path = Path(db_path)
        spec = yaml.safe_load(self.path.read_text(encoding="utf-8-sig"))
        self.name = spec["name"]
        self.description = spec.get("description", "")
        self.anchor = date.fromisoformat(spec["anchor_date"])
        self.tables_meta: dict = spec["tables"]
        self.fact_tables = {t for t, m in self.tables_meta.items() if m.get("kind") == "fact"}
        self.pii: dict[str, str] = spec.get("pii", {})
        self.edges: list[Edge] = []
        for rel in spec["relationships"]:
            left, right = [s.strip() for s in rel.split("->")]
            st, sc = left.split(".")
            dt, dc = right.split(".")
            self.edges.append(Edge(st, sc, dt, dc))
        self.metrics: dict[str, Metric] = {}
        for key, m in spec["metrics"].items():
            self.metrics[key] = Metric(
                key=key, label=m.get("label", key), synonyms=m.get("synonyms", []), sql=m["sql"],
                base=m["base"], time=m.get("time"), filters=m.get("filters", []) or [],
                format=m.get("format", "number"), ratio=bool(m.get("ratio", False)),
                description=m.get("description", ""), assumptions=m.get("assumptions", []) or [],
                contract=m.get("contract"),
            )
        self.dimensions: dict[str, Dimension] = {
            k: Dimension(k, d["column"], d.get("label", k), d.get("synonyms", []))
            for k, d in spec["dimensions"].items()
        }
        self.value_aliases: dict[str, dict[str, list[str]]] = spec.get("value_aliases", {})
        self._introspect()

    # ------------------------------------------------------------------ schema
    def _introspect(self) -> None:
        con = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        try:
            self.columns: dict[str, list[tuple[str, str]]] = {}
            self.row_counts: dict[str, int] = {}
            self.samples: dict[str, list] = {}
            names = [r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
            for t in names:
                cols = [(r[1], r[2]) for r in con.execute(f"PRAGMA table_info({t})")]
                self.columns[t] = cols
                self.row_counts[t] = con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for c, typ in cols:
                    if typ == "TEXT":
                        vals = [r[0] for r in con.execute(
                            f"SELECT DISTINCT {c} FROM {t} WHERE {c} IS NOT NULL LIMIT 13")]
                        self.samples[f"{t}.{c}"] = vals
            # categorical values for dimension columns (used to spot filters in questions)
            self.dim_values: dict[str, list[str]] = {}
            for d in self.dimensions.values():
                t, c = d.column.split(".")
                vals = [r[0] for r in con.execute(f"SELECT DISTINCT {c} FROM {t} ORDER BY 1")]
                if len(vals) <= 40:
                    self.dim_values[d.column] = vals
            self.ddl = {r[0]: r[1] for r in con.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        finally:
            con.close()

    def table_columns(self, table: str) -> list[str]:
        return [c for c, _ in self.columns.get(table, [])]

    def has_column(self, table: str, column: str) -> bool:
        return column.lower() in {c.lower() for c in self.table_columns(table)}

    # ------------------------------------------------------------------ joins
    def join_path(self, start: str, target: str) -> list[Edge] | None:
        """Shortest path from start to target following foreign keys many-to-one only.

        Following only many-to-one edges means joins never multiply rows of the
        base table, so the compiler cannot produce a fan-out by construction.
        """
        if start == target:
            return []
        q = deque([(start, [])])
        seen = {start}
        while q:
            node, path = q.popleft()
            for e in self.edges:
                if e.src_table == node and e.dst_table not in seen:
                    np = path + [e]
                    if e.dst_table == target:
                        return np
                    seen.add(e.dst_table)
                    q.append((e.dst_table, np))
        return None

    def relationship_between(self, a: str, b: str) -> Edge | None:
        for e in self.edges:
            if {e.src_table, e.dst_table} == {a, b}:
                return e
        return None

    # ------------------------------------------------------------------ prompt text
    def prompt_context(self) -> str:
        """Schema + business rules, written for an LLM."""
        out = [f"Database: {self.name} (SQLite). {self.description}",
               f"Today's date for this dataset is {self.anchor.isoformat()}. Use it for relative dates "
               f"(never use date('now')). Dates are TEXT 'YYYY-MM-DD'; timestamps are TEXT 'YYYY-MM-DD HH:MM:SS'.",
               "", "## Tables"]
        for t, ddl in self.ddl.items():
            meta = self.tables_meta.get(t, {})
            out.append(f"-- {t}: {meta.get('description', '')} ({self.row_counts[t]:,} rows; grain: {meta.get('grain', '?')})")
            out.append(ddl.strip() + ";")
            hints = []
            for c, typ in self.columns[t]:
                key = f"{t}.{c}"
                if key in self.pii:
                    hints.append(f"{c}: PII, never select it")
                elif typ == "TEXT" and not c.endswith(("_on", "_at")) and c != "full_name":
                    vals = self.samples.get(key, [])
                    if vals and len(vals) <= 12:   # only list small categorical columns
                        hints.append(f"{c} values: {', '.join(map(repr, vals))}")
            if hints:
                out.append("-- " + "; ".join(hints))
            out.append("")
        out.append("## Business definitions (authoritative; use exactly these)")
        for m in self.metrics.values():
            f = f" WHERE {' AND '.join(m.filters)}" if m.filters else ""
            t = f"; date column {m.time}" if m.time else "; point-in-time, no date column"
            out.append(f"- {m.label} [{m.key}]: {m.sql} FROM {m.base}{f}{t}. {m.description}")
        out.append("")
        out.append("## Join rules")
        for e in self.edges:
            out.append(f"- {e.src_table}.{e.src_col} = {e.dst_table}.{e.dst_col}")
        out.append("- Do not join two of the fact tables (payments, checkins, bookings) in one aggregate query: "
                   "it multiplies rows. Aggregate each in its own subquery/CTE first.")
        return "\n".join(out)

    def describe(self) -> dict:
        """Data for the UI's data-model panel."""
        return {
            "name": self.name,
            "description": self.description,
            "anchor_date": self.anchor.isoformat(),
            "tables": [
                {"name": t, "kind": self.tables_meta.get(t, {}).get("kind", "dimension"),
                 "description": self.tables_meta.get(t, {}).get("description", ""),
                 "rows": self.row_counts[t],
                 "columns": [{"name": c, "type": typ, "pii": f"{t}.{c}" in self.pii} for c, typ in self.columns[t]]}
                for t in self.columns
            ],
            "relationships": [f"{e.src_table}.{e.src_col} → {e.dst_table}.{e.dst_col}" for e in self.edges],
            "metrics": [
                {"key": m.key, "label": m.label, "sql": m.sql, "base": m.base, "filters": m.filters,
                 "time": m.time, "description": m.description, "synonyms": m.synonyms[:5],
                 "has_contract": bool(m.contract)}
                for m in self.metrics.values()
            ],
            "dimensions": [{"key": d.key, "label": d.label, "column": d.column} for d in self.dimensions.values()],
        }
