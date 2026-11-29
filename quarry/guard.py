"""Static checks on a SQL candidate before (and after) it touches the database.

Every candidate, whether it came from the offline compiler or an LLM, is parsed
into an AST with sqlglot and checked:

  read-only      exactly one SELECT statement; no writes, PRAGMA, ATTACH ...
  schema         every table and column exists ("did you mean ...?" hints feed the repair loop)
  pii            projected PII columns are masked in the result
  fan-out        an aggregate whose rows are multiplied by a join (chasm trap / one-to-many fan-out)
  contract       a metric the question asks for is computed without its required filter
"""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp

from .semantic import SemanticLayer

_FORBIDDEN = [getattr(exp, n) for n in ("Insert", "Update", "Delete", "Drop", "Create", "Alter", "Command",
                                         "Pragma", "Attach", "Detach", "Merge", "TruncateTable", "Transaction",
                                         "Commit", "Rollback", "Set", "Use") if hasattr(exp, n)]


@dataclass
class Check:
    name: str
    status: str          # pass | info | warn | fail
    detail: str

    def as_dict(self) -> dict:
        return {"name": self.name, "status": self.status, "detail": self.detail}


@dataclass
class GuardResult:
    ok: bool
    sql: str
    checks: list[Check] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)        # blocking; sent to the repair loop
    contract_violations: list[str] = field(default_factory=list)
    mask_columns: set[str] = field(default_factory=set)
    tables: list[str] = field(default_factory=list)

    @property
    def warnings(self) -> list[Check]:
        return [c for c in self.checks if c.status == "warn"]


_SQL_LINE = re.compile(
    r"^\s*($|--|\)|,|\(|(select|from|where|and|or|not|join|left|right|inner|outer|cross|full|on|group|order|having|"
    r"limit|offset|with|union|intersect|except|case|when|then|else|end|as|over|partition|window)\b|[a-z_][a-z0-9_]*\s+as\s*\()",
    re.I)


def _strip(sql: str) -> str:
    sql = sql.strip()
    while sql.endswith(";"):
        sql = sql[:-1].rstrip()
    return sql


def _parses(sql: str) -> bool:
    try:
        return len([s for s in sqlglot.parse(sql, read="sqlite") if s is not None]) == 1
    except sqlglot.errors.SqlglotError:
        return False


def _conjuncts(e: exp.Expression) -> list[exp.Expression]:
    while isinstance(e, exp.Paren):
        e = e.this
    if isinstance(e, exp.And):
        return _conjuncts(e.this) + _conjuncts(e.expression)
    return [e]


def clean_sql(text: str) -> str:
    """Pull the SQL out of an LLM reply: code fences, or SQL mixed with prose."""
    fences = [_strip(f) for f in re.findall(r"```(?:sql|sqlite)?\s*(.*?)```", text, re.S | re.I)]
    if fences:
        good = [f for f in fences if _parses(f)]
        return (good or fences)[-1]           # the last block is the model's final answer
    # No fences: cut statements out of the prose. A statement starts on a line beginning with
    # SELECT/WITH and runs while lines still look like SQL (indented, keywords, brackets).
    lines = text.splitlines()
    segments = []
    i = 0
    while i < len(lines):
        if re.match(r"^\s*(select|with)\b", lines[i], re.I):
            seg = [lines[i]]
            j = i + 1
            while j < len(lines) and not seg[-1].rstrip().endswith(";"):
                ln = lines[j]
                if ln.strip() == "":
                    nxt = next((x for x in lines[j + 1:] if x.strip()), "")
                    if not (nxt.startswith((" ", "\t")) or _SQL_LINE.match(nxt)):
                        break
                elif not (ln.startswith((" ", "\t")) or _SQL_LINE.match(ln)):
                    break
                seg.append(ln)
                j += 1
            segments.append(_strip("\n".join(seg)))
            i = j
        else:
            i += 1
    if segments:
        good = [s for s in segments if _parses(s)]
        return (good or segments)[-1]
    return _strip(text)


class SqlGuard:
    def __init__(self, sem: SemanticLayer):
        self.sem = sem
        self.real_tables = {t.lower() for t in sem.columns}
        self.pii_cols = {k.lower() for k in sem.pii}
        self.pii_names = {k.split(".")[1].lower() for k in sem.pii}

    def inspect(self, sql: str, asked_metrics: list | None = None) -> GuardResult:
        sql = clean_sql(sql)
        res = GuardResult(ok=False, sql=sql)
        if not sql:
            res.errors.append("No SQL was produced.")
            res.checks.append(Check("syntax", "fail", "empty query"))
            return res
        try:
            stmts = [s for s in sqlglot.parse(sql, read="sqlite") if s is not None]
        except sqlglot.errors.SqlglotError as e:          # ParseError, TokenError, ...
            msg = str(e).split("\n")[0]
            if "following CTE" in msg:
                msg += " (a WITH clause must be followed by a final SELECT that uses it)"
            res.errors.append(f"SQL syntax error: {msg}")
            res.checks.append(Check("syntax", "fail", msg))
            return res
        if len(stmts) != 1:
            res.errors.append("Exactly one SQL statement is allowed.")
            res.checks.append(Check("read-only", "fail", f"{len(stmts)} statements; only one SELECT is allowed"))
            return res
        tree = stmts[0]
        bad = [n for n in tree.walk() if isinstance(n, tuple(_FORBIDDEN))] if _FORBIDDEN else []
        if not isinstance(tree, exp.Query) or bad:
            kind = type(bad[0] if bad else tree).__name__.upper()
            res.errors.append(f"Only read-only SELECT queries are allowed (found {kind}).")
            res.checks.append(Check("read-only", "fail", f"{kind} statement blocked"))
            return res
        res.checks.append(Check("read-only", "pass", "single SELECT statement"))

        # ---------------------------------------------------------- tables
        cte_names = {c.alias.lower() for c in tree.find_all(exp.CTE)}
        derived = set(cte_names) | {s.alias.lower() for s in tree.find_all(exp.Subquery) if s.alias}
        alias_map: dict[str, str] = {}
        errors: list[str] = []
        used_real: list[str] = []
        for t in tree.find_all(exp.Table):
            name = t.name.lower()
            if name in self.real_tables:
                alias_map[t.alias_or_name.lower()] = name
                alias_map.setdefault(name, name)
                if name not in used_real:
                    used_real.append(name)
            elif name in cte_names:
                alias_map[t.alias_or_name.lower()] = name
            else:
                hint = difflib.get_close_matches(name, self.real_tables, n=1)
                errors.append(f"Unknown table '{t.name}'." + (f" Did you mean '{hint[0]}'?" if hint else
                              f" Tables: {', '.join(sorted(self.real_tables))}."))
        res.tables = used_real

        # ---------------------------------------------------------- columns
        select_aliases = {a.alias.lower() for a in tree.find_all(exp.Alias)}
        for col in tree.find_all(exp.Column):
            if isinstance(col.this, exp.Star):
                continue
            name, q = col.name.lower(), col.table.lower()
            if q:
                if q not in alias_map and q not in derived:
                    errors.append(f"Unknown table or alias '{col.table}' in '{col.sql()}'.")
                    continue
                real = alias_map.get(q)
                if real in self.real_tables and not self.sem.has_column(real, name):
                    hint = difflib.get_close_matches(name, [c.lower() for c in self.sem.table_columns(real)], n=1)
                    errors.append(f"Column '{col.name}' does not exist in table '{real}'."
                                  + (f" Did you mean '{hint[0]}'?" if hint else
                                     f" Columns: {', '.join(self.sem.table_columns(real))}."))
            else:
                if any(self.sem.has_column(t, name) for t in used_real) or name in select_aliases:
                    continue
                if derived:
                    continue   # may come from a CTE/subquery; let the database decide
                owners = [t for t in self.real_tables if self.sem.has_column(t, name)]
                if owners:
                    errors.append(f"Column '{col.name}' belongs to table '{owners[0]}', which is not in the query.")
                else:
                    hint = difflib.get_close_matches(name, {c.lower() for t in used_real for c in self.sem.table_columns(t)}, n=1)
                    extra = " (string values need single quotes, e.g. 'paid')" if col.this.args.get("quoted") else ""
                    errors.append(f"Unknown column '{col.name}'{extra}." + (f" Did you mean '{hint[0]}'?" if hint else ""))
        if errors:
            res.errors.extend(errors)
            res.checks.append(Check("schema", "fail", " ".join(errors[:3])))
            return res
        res.checks.append(Check("schema", "pass", f"tables: {', '.join(used_real) or '-'}"))

        # ---------------------------------------------------------- PII
        for sel in tree.selects:
            if isinstance(sel, exp.Star) or (isinstance(sel, exp.Column) and isinstance(sel.this, exp.Star)):
                if "members" in used_real:
                    res.mask_columns |= self.pii_names
                continue
            if sel.find(exp.AggFunc):
                continue
            for c in sel.find_all(exp.Column):
                real = alias_map.get(c.table.lower()) if c.table else next(
                    (t for t in used_real if self.sem.has_column(t, c.name)), None)
                if real and f"{real}.{c.name.lower()}" in self.pii_cols:
                    res.mask_columns.add(sel.alias_or_name.lower())
        if res.mask_columns:
            res.checks.append(Check("pii", "info", f"masked in results: {', '.join(sorted(res.mask_columns))}"))
        else:
            res.checks.append(Check("pii", "pass", "no personal data selected"))

        # ---------------------------------------------------------- fan-out
        fan = self._fanout(tree, alias_map)
        res.checks.extend(fan or [Check("fan-out", "pass", "no join multiplies an aggregated table")])

        # ---------------------------------------------------------- metric contract
        for m in asked_metrics or []:
            verdict = self._contract(tree, alias_map, m)
            if verdict is None:
                continue
            if verdict:
                res.checks.append(Check("metric contract", "pass", f"{m.label} follows its definition"))
            else:
                res.contract_violations.append(m.contract["message"])
                res.checks.append(Check("metric contract", "warn", f"{m.label}: {m.contract['message']}"))
        res.ok = True
        return res

    # ------------------------------------------------------------------
    def _contract(self, tree: exp.Expression, alias_map: dict[str, str], metric) -> bool | None:
        """None: the query doesn't compute this metric. True/False: it does, with/without the required filter.

        The filter must be a top-level AND condition of the SELECT that aggregates the metric's
        column, so "status = 'paid' OR status = 'refunded'" does not count as following the rule.
        """
        con = metric.contract
        if not con:
            return None
        ct, cc = con["column"].lower().split(".")
        scopes = []
        for sel in tree.find_all(exp.Select):
            srcs = []
            frm = sel.args.get("from_") or sel.args.get("from")
            for s in ([frm.this] if frm is not None else []) + [j.this for j in (sel.args.get("joins") or [])]:
                if isinstance(s, exp.Table):
                    srcs.append(alias_map.get(s.alias_or_name.lower()))
            if ct not in srcs:
                continue
            if cc.endswith("_id"):
                uses = any(e.find(exp.AggFunc) for e in sel.expressions)
            else:
                uses = any(
                    (alias_map.get(c.table.lower()) if c.table else ct) == ct and c.name.lower() == cc
                    for agg in sel.find_all(exp.AggFunc) if agg.find_ancestor(exp.Select) is sel
                    for c in agg.find_all(exp.Column))
            if uses:
                scopes.append(sel)
        if not scopes:
            return None
        # "status = 'refunded'" means the scope computes a different metric (refunds), not a broken revenue
        m = re.match(r"^(\w+) = '", con["require"][0])
        other_value = re.compile(rf"{m.group(1)} = '[^']*'") if m else None
        checked = 0
        for sel in scopes:
            where = sel.args.get("where")
            conds = _conjuncts(where.this) if where is not None else []
            for j in sel.args.get("joins") or []:
                if j.args.get("on") is not None:
                    conds += _conjuncts(j.args["on"])
            norm = [re.sub(r"\b[a-z_][a-z0-9_]*\.(?=[a-z_])", "", re.sub(r"\s+", " ", c.sql(dialect="sqlite").lower()))
                    .strip("() ") for c in conds]
            if any(re.fullmatch(p, n) for p in con["require"] for n in norm):
                checked += 1
                continue
            if other_value and any(other_value.fullmatch(n) for n in norm):
                continue
            return False
        return True if checked else None

    def _fanout(self, tree: exp.Expression, alias_map: dict[str, str]) -> list[Check]:
        out: list[Check] = []
        for sel in tree.find_all(exp.Select):
            scope_tables = []
            frm = sel.args.get("from_") or sel.args.get("from")
            sources = ([frm.this] if frm is not None else []) + [j.this for j in (sel.args.get("joins") or [])]
            for s in sources:
                if isinstance(s, exp.Table):
                    real = alias_map.get(s.alias_or_name.lower())
                    if real in self.real_tables:
                        scope_tables.append(real)
            if len(scope_tables) < 2:
                continue
            aggs = [a for e in sel.expressions for a in e.find_all(exp.AggFunc)
                    if a.find_ancestor(exp.Select) is sel]
            if not aggs:
                continue
            facts = [t for t in dict.fromkeys(scope_tables) if t in self.sem.fact_tables]
            risky_aggs = [a for a in aggs if not (isinstance(a, exp.Count) and isinstance(a.this, exp.Distinct))
                          and not isinstance(a, (exp.Max, exp.Min))]
            if len(facts) >= 2 and risky_aggs:
                out.append(Check("fan-out", "warn",
                                 f"Chasm trap: {facts[0]} and {facts[1]} are joined in one aggregate, so each "
                                 f"{facts[0]} row repeats for every matching {facts[1]} row and totals are inflated. "
                                 f"Aggregate each fact table separately, then join the results."))
                continue
            for a in risky_aggs:
                if isinstance(a, exp.Count):
                    continue
                for c in a.find_all(exp.Column):
                    real = alias_map.get(c.table.lower()) if c.table else None
                    if not real or real in self.sem.fact_tables:
                        continue
                    many = [t for t in scope_tables if t != real and self._multiplies(real, t)]
                    if many:
                        out.append(Check("fan-out", "warn",
                                         f"{a.sql(dialect='sqlite')} repeats {real}.{c.name} once per {many[0]} row, "
                                         f"because {many[0]} is on the many side of the join. The total is inflated "
                                         f"unless that repetition is intended."))
                        break
        return out

    def _multiplies(self, one: str, other: str) -> bool:
        """True if joining `other` repeats rows of `one` (other -> ... -> one is many-to-one)."""
        if other not in self.sem.fact_tables and other != "classes":
            return False
        return self.sem.join_path(other, one) is not None
