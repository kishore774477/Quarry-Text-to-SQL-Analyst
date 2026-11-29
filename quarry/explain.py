"""Back-translation: SQL -> plain English, computed from the AST (no LLM).

Because the explanation is derived from the query that actually ran, the user
can check what was computed without reading SQL, and the explanation can never
"sound right" while the SQL does something else.
"""
from __future__ import annotations

import re

import sqlglot
from sqlglot import exp

_AGG_WORDS = {"Sum": "total of", "Avg": "average of", "Min": "smallest", "Max": "largest"}


def _name(e: exp.Expression) -> str:
    if isinstance(e, exp.Column):
        return e.name.replace("_", " ")
    return _human(e)


def _human(e: exp.Expression | None) -> str:
    if e is None:
        return ""
    if isinstance(e, exp.Alias):
        return _human(e.this)
    if isinstance(e, exp.Column):
        if isinstance(e.this, exp.Star):
            return "all columns"
        return e.name.replace("_", " ")
    if isinstance(e, exp.Count):
        inner = e.this
        if inner is None or isinstance(inner, exp.Star):
            return "number of rows"
        if isinstance(inner, exp.Distinct):
            return "number of distinct " + ", ".join(_name(x) for x in inner.expressions)
        return f"number of {_name(inner)} values"
    if isinstance(e, exp.Sum) and isinstance(e.this, exp.Case):
        ifs = e.this.args.get("ifs") or []
        default = e.this.args.get("default")
        if len(ifs) == 1 and ifs[0].args.get("true") is not None and ifs[0].args["true"].sql() == "1" \
                and (default is None or default.sql() == "0"):
            return "number of rows where " + " and ".join(_cond(ifs[0].this))
    if isinstance(e, exp.Sum) and isinstance(e.this, (exp.Subquery, exp.Paren)) and e.this.find(exp.Table):
        return f"total of {e.this.find(exp.Table).name} counted per row"
    if type(e).__name__ in _AGG_WORDS:
        return f"{_AGG_WORDS[type(e).__name__]} {_human(e.this)}"
    if isinstance(e, exp.Round):
        return _human(e.this)
    if isinstance(e, exp.Paren):
        return f"({_human(e.this)})" if isinstance(e.this, (exp.Sub, exp.Add)) else _human(e.this)
    if isinstance(e, exp.Div):
        left = e.this
        if isinstance(left, exp.Mul) and isinstance(left.this, exp.Literal) and left.this.this in ("100", "100.0"):
            return f"{_human(left.expression)} ÷ {_human(e.expression)}, as a percentage"
        if isinstance(left, exp.Mul) and isinstance(left.this, exp.Literal) and left.this.this in ("1", "1.0"):
            return f"{_human(left.expression)} ÷ {_human(e.expression)}"
        return f"{_human(e.this)} ÷ {_human(e.expression)}"
    if isinstance(e, exp.Mul):
        l, r = e.this, e.expression
        if isinstance(l, exp.Literal) and l.this in ("100", "100.0"):
            return f"{_human(r)} as a percentage"
        if isinstance(l, exp.Literal) and l.this in ("1", "1.0"):
            return _human(r)
        return f"{_human(l)} × {_human(r)}"
    if isinstance(e, exp.Sub):
        return f"{_human(e.this)} − {_human(e.expression)}"
    if isinstance(e, exp.Add):
        return f"{_human(e.this)} + {_human(e.expression)}"
    if isinstance(e, exp.Case):
        return "a conditional count"
    if isinstance(e, exp.Subquery):
        return "a per-row subquery"
    sql = e.sql(dialect="sqlite")
    low = sql.lower()
    if "strftime('%y-%m'" in low:
        return "month"
    if "-q'" in low:
        return "quarter"
    if "strftime('%y'" in low and "%m" not in low:
        return "year"
    if "strftime('%w'" in low:
        return "day of week"
    if "strftime('%h'" in low:
        return "hour of day"
    if "strftime('%Y-%m'" in sql:
        return "month"
    if "-Q'" in sql:
        return "quarter"
    if "strftime('%Y'" in sql and "%m" not in sql:
        return "year"
    if "strftime('%w'" in sql:
        return "day of week"
    if "strftime('%H'" in sql:
        return "hour of day"
    return sql


def _cond(e: exp.Expression) -> list[str]:
    if isinstance(e, exp.And):
        return _cond(e.this) + _cond(e.expression)
    if isinstance(e, exp.Paren):
        return _cond(e.this)
    if isinstance(e, exp.Not) and isinstance(e.this, exp.Is):
        return [f"{_human(e.this.this)} is set"]
    s = e.sql(dialect="sqlite")
    s = re.sub(r"\b[a-z_]+\.(?=[a-z_])", "", s)           # drop table qualifiers
    s = s.replace(" >= ", " ≥ ").replace(" <= ", " ≤ ").replace(" <> ", " ≠ ").replace(" != ", " ≠ ")
    s = re.sub(r"\bIS NOT NULL\b", "is set", s)
    s = re.sub(r"\bIS NULL\b", "is empty", s)
    s = s.replace("_", " ")
    return [s]


def explain(sql: str) -> list[str]:
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
    except Exception:
        return ["(could not explain this query)"]
    steps: list[str] = []
    with_ = tree.args.get("with_") or tree.args.get("with")
    if with_:
        for cte in with_.expressions:
            sub = _select_steps(cte.this)
            steps.append(f"First builds a temporary table '{cte.alias}': " + "; ".join(s[0].lower() + s[1:] for s in sub) + ".")
    if isinstance(tree, exp.Select):
        steps.extend(_select_steps(tree))
    elif isinstance(tree, exp.SetOperation):
        steps.append("Combines the results of two queries (" + type(tree).__name__.upper() + ").")
    return steps


def _select_steps(sel: exp.Expression) -> list[str]:
    if not isinstance(sel, exp.Select):
        return [sel.sql(dialect="sqlite")]
    out = []
    frm = sel.args.get("from_") or sel.args.get("from")
    joins = sel.args.get("joins") or []
    if frm is not None:
        base = frm.this
        base_name = base.name if isinstance(base, exp.Table) else "a subquery"
        if joins:
            others = [j.this.name if isinstance(j.this, exp.Table) else "a subquery" for j in joins]
            out.append(f"Starts from {base_name} and joins {', '.join(others)}.")
        else:
            out.append(f"Reads {base_name}.")
    where = sel.args.get("where")
    if where is not None:
        out.append("Keeps rows where " + " and ".join(_cond(where.this)) + ".")
    group = sel.args.get("group")
    if group is not None:
        names = []
        sel_alias = {a.alias: a for a in sel.expressions if isinstance(a, exp.Alias)}
        for g in group.expressions:
            if isinstance(g, exp.Column) and g.name in sel_alias:
                names.append(g.name.replace("_", " "))
            elif isinstance(g, exp.Literal):
                idx = int(g.this) - 1
                names.append(sel.expressions[idx].alias_or_name.replace("_", " ") if 0 <= idx < len(sel.expressions) else g.this)
            else:
                names.append(_human(g))
        out.append("Groups rows by " + ", ".join(names) + ".")
    measures = [e for e in sel.expressions if e.find(exp.AggFunc)]
    for m in measures:
        out.append(f"Computes {m.alias_or_name.replace('_', ' ')} = {_human(m)}.")
    having = sel.args.get("having")
    if having is not None:
        out.append("Keeps only groups where " + " and ".join(_cond(having.this)) + ".")
    order = sel.args.get("order")
    if order is not None:
        parts = []
        for o in order.expressions:
            key = o.this
            label = key.name.replace("_", " ") if isinstance(key, exp.Column) else _human(key)
            if label.startswith("smallest"):
                label = label.replace("smallest ", "")
            desc = o.args.get("desc")
            parts.append(f"{label} ({'highest first' if desc else 'lowest first'})" if measures and not label in ("month", "quarter", "year", "day of week", "hour of day") and isinstance(key, exp.Column) and any(m.alias_or_name == key.name for m in measures)
                         else f"{label} ({'descending' if desc else 'ascending'})")
        out.append("Sorts by " + ", ".join(parts) + ".")
    limit = sel.args.get("limit")
    if limit is not None:
        n = limit.expression.sql() if limit.expression is not None else limit.this
        out.append(f"Keeps the first {n} row{'s' if str(n) != '1' else ''}.")
    return out
