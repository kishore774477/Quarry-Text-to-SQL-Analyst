"""The pipeline: compile + generate candidates -> guard -> execute -> repair -> vote -> explain."""
from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import dataset
from .compiler import Compiler
from .consensus import Candidate, vote
from .executor import execute
from .explain import explain
from .guard import SqlGuard, clean_sql
from .llm import STRATEGIES, ClaudeProvider, LLMError, OllamaProvider, system_prompt
from .semantic import SemanticLayer
from .viz import choose_chart, headline

MAX_REPAIRS = 2


class Analyst:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.db_path = self.root / "data" / "brightwave.db"
        if not self.db_path.exists():
            dataset.build(self.db_path)
        self.sem = SemanticLayer(self.root / "semantic" / "brightwave.yaml", self.db_path)
        self.compiler = Compiler(self.sem)
        self.guard = SqlGuard(self.sem)
        self.providers = {"ollama": OllamaProvider(), "claude": ClaudeProvider()}
        self.system = system_prompt(self.sem.prompt_context() + "\n\n" + self._examples(),
                                    self.sem.anchor.isoformat())
        self.timeout_s = float(os.getenv("QUARRY_QUERY_TIMEOUT", "5"))

    def _examples(self) -> str:
        """Few-shot examples, written by the semantic compiler so they always match the definitions."""
        qs = ["Revenue by gym last quarter", "Monthly new members in 2025", "No-show rate by class type",
              "Top 3 trainers by bookings in 2026"]
        out = ["## Worked examples (correct joins and definitions)"]
        for q in qs:
            r = self.compiler.compile(q)
            if r.ok:
                out.append(f"Question: {q}\n```sql\n{r.sql}\n```")
        return "\n".join(out)

    # ------------------------------------------------------------------ status
    def provider_status(self) -> list[dict]:
        out = [{"key": "offline", "label": "Offline compiler", "available": True,
                "detail": "Semantic-layer compiler only. No LLM, instant, abstains when unsure."}]
        for p in self.providers.values():
            ok, detail = p.available()
            out.append({"key": p.key, "label": p.label, "available": ok, "detail": detail})
        return out

    # ------------------------------------------------------------------ one candidate
    def _check_and_run(self, cand: Candidate, sql: str, asked) -> tuple[bool, str]:
        """Guard + execute. Returns (ok, error message for the repair loop)."""
        cand.columns, cand.rows, cand.truncated, cand.masked = [], [], False, []
        g = self.guard.inspect(sql, asked)
        cand.sql = g.sql
        cand.checks = [c.as_dict() for c in g.checks]
        cand.warnings = len(g.warnings)
        cand.contract_violations = len(g.contract_violations)
        if not g.ok:
            return False, " ".join(g.errors)
        r = execute(str(self.db_path), g.sql, g.mask_columns, timeout_s=self.timeout_s)
        cand.ms = r.ms
        if not r.ok:
            cand.checks.append({"name": "execution", "status": "fail", "detail": r.error})
            return False, f"SQLite error: {r.error}"
        cand.checks.append({"name": "execution", "status": "pass",
                            "detail": f"{len(r.rows)} row{'s' if len(r.rows) != 1 else ''} in {r.ms} ms"
                                      + (" (capped at 1000)" if r.truncated else "")})
        if r.masked:
            cand.checks.append({"name": "pii", "status": "info", "detail": f"masked: {', '.join(r.masked)}"})
        cand.columns, cand.rows, cand.truncated, cand.masked = r.columns, r.rows, r.truncated, r.masked
        if g.contract_violations:
            return False, "The query breaks a business definition: " + " ".join(g.contract_violations)
        return True, ""

    def _safe_llm_candidate(self, provider, idx: int, question: str, asked) -> Candidate:
        try:
            return self._llm_candidate(provider, idx, question, asked)
        except Exception as e:  # one broken candidate must not sink the others
            c = Candidate(id=f"llm-{idx + 1}", source="llm", label=f"LLM · {STRATEGIES[idx % len(STRATEGIES)][0]}")
            c.error = f"Internal error: {e}"
            return c

    def _llm_candidate(self, provider, idx: int, question: str, asked) -> Candidate:
        key, approach, temp = STRATEGIES[idx % len(STRATEGIES)]
        cand = Candidate(id=f"llm-{idx + 1}", source="llm", label=f"LLM · {key}")
        messages = [{"role": "user", "content": f"Question: {question}\n\nApproach: {approach}"}]
        max_repairs = getattr(self, "_repairs", MAX_REPAIRS)
        for attempt in range(max_repairs + 1):
            t0 = time.perf_counter()
            try:
                reply = provider.chat(self.system, messages, temperature=temp)
            except LLMError as e:
                cand.error = str(e)
                cand.attempts.append({"attempt": attempt + 1, "sql": "", "error": str(e), "ms": _ms(t0)})
                return cand
            sql = clean_sql(reply)
            ok, err = self._check_and_run(cand, sql, asked)
            cand.attempts.append({"attempt": attempt + 1, "sql": cand.sql, "error": err, "ms": _ms(t0)})
            if ok:
                cand.ok, cand.error = True, ""
                return cand
            # a contract violation still produced rows; keep them if repairs run out
            cand.ok = bool(cand.rows) and "business definition" in err
            cand.error = err
            if attempt < max_repairs:
                messages += [{"role": "assistant", "content": f"```sql\n{sql}\n```"},
                             {"role": "user", "content": f"That query has a problem: {err}\n"
                                                         f"Fix it and reply with the corrected query in a ```sql block."}]
        return cand

    # ------------------------------------------------------------------ public
    def ask(self, question: str, provider: str = "offline", k: int = 3, use_compiler: bool = True,
            repairs: int = MAX_REPAIRS) -> dict:
        """use_compiler / repairs exist so the evaluation can measure a plain single-LLM baseline."""
        t_start = time.perf_counter()
        question = question.strip()
        stages = []
        asked = self.compiler.detect_metrics(question)
        cands: list[Candidate] = []
        self._repairs = repairs

        t0 = time.perf_counter()
        comp = self.compiler.compile(question)
        if comp.ok and use_compiler:
            c = Candidate(id="compiler", source="compiler", label="Semantic compiler")
            ok, err = self._check_and_run(c, comp.sql, asked)
            c.ok, c.error = ok, err
            c.attempts.append({"attempt": 1, "sql": c.sql, "error": err, "ms": _ms(t0)})
            cands.append(c)
        stages.append({"stage": "semantic compiler", "ms": _ms(t0),
                       "detail": "compiled" if comp.ok else "abstained"})

        model = None
        if provider in self.providers:
            p = self.providers[provider]
            ok, detail = p.available()
            if not ok:
                return self._fail(question, provider, f"{p.label} is not available: {detail}", comp, cands, stages, t_start)
            model = p.model
            k = max(1, min(4, int(k)))
            t0 = time.perf_counter()
            with ThreadPoolExecutor(max_workers=k) as pool:
                futures = [pool.submit(self._safe_llm_candidate, p, i, question, asked) for i in range(k)]
                cands.extend(f.result() for f in futures)
            stages.append({"stage": f"{k} LLM candidates (+ repairs)", "ms": _ms(t0),
                           "detail": f"{sum(len(c.attempts) for c in cands if c.source == 'llm')} model calls"})
        elif provider != "offline":
            return self._fail(question, provider, f"Unknown provider '{provider}'.", comp, cands, stages, t_start)

        if not cands:
            return self._fail(question, provider, comp.reason, comp, cands, stages, t_start)

        t0 = time.perf_counter()
        verdict = vote(cands)
        for c in cands:
            if c.sql:
                c.explanation = explain(c.sql)
        stages.append({"stage": "execution consensus", "ms": _ms(t0), "detail": verdict.reason})
        w = verdict.winner
        if w is None:
            errs = "; ".join(f"{c.label}: {c.error}" for c in cands if c.error)
            return self._fail(question, provider, f"No candidate produced a valid result. {errs}", comp, cands,
                              stages, t_start)

        chart = choose_chart(w.columns, w.rows)
        metric_label = asked[0].label if len(asked) == 1 else None
        notes = list(comp.notes) if comp.ok and w.source == "compiler" else []
        if not notes:
            for m in asked[:2]:
                notes += [a for a in m.assumptions if "cohort" not in a]
        if w.truncated:
            notes.append("Only the first 1,000 rows are shown.")
        return {
            "ok": True,
            "question": question,
            "provider": provider,
            "model": model,
            "answer": {
                "headline": headline(w.columns, w.rows, chart, metric_label),
                "columns": w.columns, "rows": w.rows[:1000], "row_count": len(w.rows), "truncated": w.truncated,
                "chart": chart, "sql": w.sql, "explanation": w.explanation, "checks": w.checks,
                "masked": w.masked, "winner": w.id, "winner_label": w.label, "notes": notes,
            },
            "confidence": {"score": verdict.confidence, "label": verdict.label, "reason": verdict.reason},
            "candidates": [c.as_dict() for c in cands],
            "clusters": [[c.id for c in cl] for cl in verdict.clusters],
            "compiler": {"ok": comp.ok, "reason": comp.reason, "plan": comp.plan, "notes": comp.notes},
            "asked_metrics": [m.label for m in asked],
            "stages": stages,
            "total_ms": _ms(t_start),
        }

    def run_sql(self, sql: str, question: str = "") -> dict:
        """Run SQL the user wrote or edited, through the same guard."""
        t_start = time.perf_counter()
        asked = self.compiler.detect_metrics(question) if question else []
        c = Candidate(id="user", source="user", label="Your SQL")
        ok, err = self._check_and_run(c, sql, asked)
        c.ok = ok or bool(c.rows)
        c.error = err
        c.explanation = explain(c.sql) if c.sql else []
        if not c.ok:
            return {"ok": False, "error": err, "checks": c.checks, "sql": c.sql, "explanation": c.explanation}
        chart = choose_chart(c.columns, c.rows)
        return {"ok": True, "answer": {
            "headline": headline(c.columns, c.rows, chart), "columns": c.columns, "rows": c.rows,
            "row_count": len(c.rows), "truncated": c.truncated, "chart": chart, "sql": c.sql,
            "explanation": c.explanation, "checks": c.checks, "masked": c.masked, "winner": "user",
            "winner_label": "Your SQL", "notes": [err] if err else []}, "total_ms": _ms(t_start)}

    def _fail(self, question, provider, message, comp, cands, stages, t_start) -> dict:
        return {"ok": False, "question": question, "provider": provider, "message": message,
                "compiler": {"ok": comp.ok, "reason": comp.reason, "plan": comp.plan, "notes": comp.notes},
                "candidates": [c.as_dict() for c in cands], "stages": stages, "total_ms": _ms(t_start)}


def _ms(t0: float) -> int:
    return int((time.perf_counter() - t0) * 1000)
