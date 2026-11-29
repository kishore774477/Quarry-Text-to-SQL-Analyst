"""Execution consensus: candidates vote with their results, not their SQL text.

Two queries can look completely different and still be the same answer. So
each candidate is executed, its result is reduced to a canonical signature,
and candidates whose results agree form a cluster. The biggest clean cluster
wins; its size relative to the number of candidates is the confidence.
Disagreement is surfaced as alternative "readings" of the question.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field


def _norm(v) -> str:
    if v is None:
        return "∅"
    if isinstance(v, bool):
        return str(int(v))
    if isinstance(v, (int, float)):
        f = float(v)
        if f.is_integer() and abs(f) < 1e15:
            return str(int(f)) if abs(f) < 10_000 else f"{f:.4g}"
        return f"{f:.3g}"            # tolerate ROUND(x, 1) vs. unrounded
    s = str(v).strip()
    try:                                     # numbers that came back as text
        return _norm(float(s))
    except ValueError:
        return s.lower()


def signature(columns: list[str], rows: list[list]) -> tuple[int, frozenset]:
    """Row count + the multiset of values in each column, ignoring column names and order."""
    cols = []
    for i in range(len(columns)):
        vals = [_norm(r[i]) for r in rows]
        # '2026-01-01' (start of month) and '2026-01' are the same month bucket
        if vals and all(re.fullmatch(r"\d{4}-\d{2}-01( 00:00:00)?", v) for v in vals):
            vals = [v[:7] for v in vals]
        cols.append(tuple(sorted(Counter(vals).items())))
    return len(rows), frozenset(cols)


def agree(a: tuple[int, frozenset], b: tuple[int, frozenset]) -> bool:
    """Same rows, and one result's columns are a subset of the other's (extra columns are tolerated)."""
    if a[0] != b[0]:
        return False
    if not a[1] or not b[1]:
        return False
    return a[1] <= b[1] or b[1] <= a[1]


@dataclass
class Candidate:
    id: str
    source: str                 # "compiler" | "llm"
    label: str                  # e.g. "Semantic compiler", "LLM · plan-first"
    sql: str = ""
    attempts: list[dict] = field(default_factory=list)   # repair history
    checks: list[dict] = field(default_factory=list)
    ok: bool = False
    error: str = ""
    columns: list[str] = field(default_factory=list)
    rows: list[list] = field(default_factory=list)
    truncated: bool = False
    masked: list[str] = field(default_factory=list)
    ms: int = 0
    warnings: int = 0
    contract_violations: int = 0
    cluster: int | None = None
    explanation: list[str] = field(default_factory=list)

    def as_dict(self, max_rows: int = 200) -> dict:
        return {
            "id": self.id, "source": self.source, "label": self.label, "sql": self.sql,
            "attempts": self.attempts, "checks": self.checks, "ok": self.ok, "error": self.error,
            "columns": self.columns, "rows": self.rows[:max_rows], "row_count": len(self.rows),
            "truncated": self.truncated, "masked": self.masked, "ms": self.ms, "warnings": self.warnings,
            "contract_violations": self.contract_violations, "cluster": self.cluster,
            "explanation": self.explanation,
        }


@dataclass
class Verdict:
    winner: Candidate | None
    clusters: list[list[Candidate]]
    confidence: float
    label: str
    reason: str


def vote(cands: list[Candidate]) -> Verdict:
    ok = [c for c in cands if c.ok]
    if not ok:
        return Verdict(None, [], 0.0, "none", "No candidate produced a valid result.")
    sigs = {c.id: signature(c.columns, c.rows) for c in ok}
    clusters: list[list[Candidate]] = []
    for c in ok:
        for cl in clusters:
            if agree(sigs[cl[0].id], sigs[c.id]):
                cl.append(c)
                break
        else:
            clusters.append([c])

    def score(cl: list[Candidate]):
        clean = all(c.contract_violations == 0 for c in cl)
        return (clean,                                   # contract violators cannot beat a clean reading
                any(c.rows for c in cl),                 # an empty result never outvotes a real one
                len(cl),                                 # more independent agreement
                any(c.source == "compiler" for c in cl),  # tie-break: the semantic compiler's reading
                -min(c.warnings for c in cl))
    clusters.sort(key=score, reverse=True)
    for i, cl in enumerate(clusters):
        for c in cl:
            c.cluster = i
    best = clusters[0]
    # inside the winning cluster prefer: no warnings, compiler, fewest repairs, shortest SQL
    winner = sorted(best, key=lambda c: (c.contract_violations, c.warnings, c.source != "compiler",
                                         len(c.attempts), len(c.sql)))[0]
    total = len(cands)
    conf = len(best) / total
    if winner.warnings:
        conf -= 0.15
    if winner.contract_violations:
        conf -= 0.3
    conf = max(0.05, min(1.0, conf))
    if total == 1:
        label = "single reading"
        reason = "Only one candidate was generated, so there was no vote."
    else:
        label = "high" if conf >= 0.75 else ("medium" if conf >= 0.45 else "low")
        failed = total - len(ok)
        reason = f"{len(best)} of {total} candidates returned the same result"
        if len(clusters) > 1:
            reason += f"; {len(clusters) - 1} other reading{'s' if len(clusters) > 2 else ''} disagreed"
        if failed:
            reason += f"; {failed} failed"
        reason += "."
    return Verdict(winner, clusters, round(conf, 2), label, reason)
