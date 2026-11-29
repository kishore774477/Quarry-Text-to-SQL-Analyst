"""Offline semantic compiler: question -> plan -> SQL, with no LLM.

It reads the question against the semantic layer (metric synonyms, dimension
names, known values, time phrases) and builds SQL from the metric definitions.
Joins follow foreign keys many-to-one only, so its SQL can never fan out.

It is deliberately conservative: when a question contains words that would
change the meaning and it cannot model them (negation, "excluding", medians,
growth rates, ...) it abstains instead of guessing. In LLM mode it still runs
and becomes one independent voter in the consensus.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta

from .semantic import Dimension, Metric, SemanticLayer

MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
     "november", "december"], start=1)}
MONTHS.update({k[:3]: v for k, v in list(MONTHS.items())})
MONTHS["sept"] = 9
NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
                "nine": 9, "ten": 10, "twelve": 12, "fifteen": 15, "twenty": 20}
ORDINAL_Q = {"first": 1, "second": 2, "third": 3, "fourth": 4, "1st": 1, "2nd": 2, "3rd": 3, "4th": 4}

STOPWORDS = set("""
a an the of in on at to for from by per with and or is are was were be been being do does did have has had
what which who whom whose how many much show me give list tell display get find see compare comparison
total number count counts amount overall all our we us my their its this that these those there it
each every across over during between broken down breakdown split group grouped grouping versus
top bottom best worst highest lowest most least largest smallest biggest fewest more less rank ranked ranking
order ordered sorted sort chart plot graph table please can could would you i want know
month months monthly quarter quarters quarterly year years yearly annual annually week weeks weekly day days
daily date dates time today yesterday last past previous this current since ytd trailing recent recently
q1 q2 q3 q4 first second third fourth quarter half trend trends over-time
busiest quietest popular popularity performing perform performs performance doing did
brightwave gym's company business so far far up to as by-month value values
""".split())
# words the compiler cannot model; if present it abstains rather than guess
RISKY = {"not", "no", "without", "excluding", "exclude", "except", "never", "median", "percentile", "growth",
         "change", "increase", "decrease", "ratio", "share", "proportion", "versus", "vs", "difference",
         "cumulative", "running", "rolling", "forecast", "predict", "first-time", "repeat", "retention",
         "lifetime", "ltv", "cohort", "older", "younger", "age", "aged", "than", "above", "below", "under",
         "over", "between", "twice", "multiple", "both", "either", "neither", "same",
         "longest", "shortest", "oldest", "newest", "earliest", "latest", "why", "should"}
SUPERLATIVE_DESC = {"most", "highest", "best", "top", "largest", "biggest", "busiest", "max", "maximum", "greatest", "popular"}
SUPERLATIVE_ASC = {"least", "lowest", "fewest", "worst", "smallest", "quietest", "min", "minimum"}


@dataclass
class CompileResult:
    ok: bool
    sql: str | None = None
    reason: str = ""
    plan: dict = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    unexplained: list[str] = field(default_factory=list)
    metric: Metric | None = None


class _Text:
    """Question text with a mask of characters already explained by a match."""

    def __init__(self, q: str):
        q = q.lower().replace("’", "'").replace("‘", "'")
        q = re.sub(r"[?!.,;:()\"]", " ", q)
        self.s = re.sub(r"\s+", " ", q).strip()
        self.used = [False] * len(self.s)

    def find(self, phrase: str, plural: bool = True):
        pat = r"(?<![a-z0-9'])" + re.escape(phrase) + (r"(?:s|es)?" if plural and " " not in phrase else "") \
              + r"(?![a-z0-9])"
        for m in re.finditer(pat, self.s):
            if not any(self.used[m.start():m.end()]):
                return m
        return None

    def regex(self, pattern: str):
        for m in re.finditer(pattern, self.s):
            if not any(self.used[m.start():m.end()]):
                return m
        return None

    def consume(self, start: int, end: int) -> None:
        for i in range(start, end):
            self.used[i] = True

    def leftover_words(self) -> list[str]:
        out, word = [], []
        for ch, u in zip(self.s + " ", self.used + [True]):
            if not u and (ch.isalnum() or ch in "-'_"):
                word.append(ch)
            else:
                if word:
                    out.append("".join(word))
                word = []
        return out


class Compiler:
    def __init__(self, sem: SemanticLayer):
        self.sem = sem
        self.anchor = sem.anchor
        # metric phrases, longest first
        self.metric_phrases = sorted(
            ((syn.lower(), m) for m in sem.metrics.values() for syn in [m.key.replace("_", " "), *m.synonyms]),
            key=lambda x: -len(x[0]))
        self.dim_phrases = sorted(
            ((syn.lower(), d) for d in sem.dimensions.values() for syn in d.synonyms),
            key=lambda x: -len(x[0]))
        self.value_phrases: list[tuple[str, str, str]] = []   # (phrase, column, value)
        for col, values in sem.dim_values.items():
            if col in ("members.gender", "payments.status"):
                continue
            for v in values:
                if not isinstance(v, str):
                    continue
                phrase = v.lower().replace("_", " ")
                self.value_phrases.append((phrase, col, v))
                if col == "locations.name" and " " in phrase:
                    self.value_phrases.append((phrase.split(" ", 1)[1], col, v))   # "downtown"
                if col == "trainers.name":
                    self.value_phrases.append((phrase.split(" ")[0], col, v))       # first name
        for col, mapping in sem.value_aliases.items():
            for v, aliases in mapping.items():
                for a in aliases:
                    self.value_phrases.append((a.lower(), col, v))
        for v in ("paid", "refunded", "failed"):
            self.value_phrases.append((v, "payments.status", v))
        self.value_phrases.sort(key=lambda x: -len(x[0]))

    # ------------------------------------------------------------------ public
    def compile(self, question: str) -> CompileResult:
        t = _Text(question)
        notes: list[str] = []
        if re.search(r"\b(delete|drop|update|insert|remove|truncate|alter|modify|overwrite|wipe)\b", t.s):
            return CompileResult(False, reason="Quarry only runs read-only queries; it will not delete or change data.")

        # 1. multi-word metric phrases ("visits per member" must win over "per member")
        metrics: list[tuple[int, Metric]] = []
        for phrase, m in self.metric_phrases:
            if " " in phrase or "-" in phrase:
                hit = t.find(phrase)
                if hit:
                    t.consume(hit.start(), hit.end())
                    metrics.append((hit.start(), m))

        # 2. dimensions introduced by a grouping cue: by / per / each / which / top 5 ...
        group: list[Dimension] = []
        cue = r"(?:by|per|for each|for every|each|every|across|which|what|among|top(?: \d+| [a-z]+)?|bottom(?: \d+| [a-z]+)?|rank(?: the)?|compare(?: the)?|split by|broken down by)"
        explicit_dims: set[str] = set()
        for phrase, d in self.dim_phrases:
            m = t.regex(rf"\b{cue} (?:the |our |all )?{re.escape(phrase)}(?:s|es)?\b")
            if m and d.key not in explicit_dims:
                t.consume(m.start(), m.end())
                group.append(d)
                explicit_dims.add(d.key)

        # 3. single-word metric phrases
        for phrase, m in self.metric_phrases:
            if " " not in phrase and "-" not in phrase:
                hit = t.find(phrase)
                if hit:
                    t.consume(hit.start(), hit.end())
                    metrics.append((hit.start(), m))
        if not metrics:
            return CompileResult(False, reason="No metric from the semantic layer was recognised in the question.")
        metrics.sort(key=lambda x: x[0])
        specific = [m for _, m in metrics if m.key not in ("members", "payments")]
        ordered = specific or [m for _, m in metrics]
        primary = ordered[0]
        extra = [m for m in dict.fromkeys(ordered[1:]) if m.key != primary.key and m.base == primary.base
                 and m.filters == primary.filters and m.time == primary.time]
        clash = [m for m in dict.fromkeys(specific[1:]) if m.key != primary.key and m not in extra]
        if clash:
            return CompileResult(False, reason=f"The question combines {primary.label.lower()} with "
                                               f"{clash[0].label.lower()}, which have different definitions (tables or "
                                               f"filters). Each needs its own aggregation, which the offline compiler "
                                               f"does not do.",
                                 metric=primary)

        # 4. values used as filters (Austin, Premium, yoga, referral, women ...)
        filters: dict[str, list[str]] = {}
        for phrase, col, v in self.value_phrases:
            while True:
                hit = t.find(phrase, plural=False)
                if not hit:
                    break
                t.consume(hit.start(), hit.end())
                if v not in filters.setdefault(col, []):
                    filters[col].append(v)

        # 5. time grain
        grain = None
        grain_patterns = [
            ("weekday", r"\bday of (?:the )?week\b|\bweekdays?\b|\b(?:which|what) day\b|\bbusiest day\b|\bby day\b"),
            ("hour", r"\b(?:by |per |which |what )?hour(?: of (?:the )?day)?\b|\btime of day\b|\b(?:busiest|what|which) time\b"),
            ("month", r"\b(?:which|what) month\b|\b(?:by|per|each|every) month\b|\bmonthly\b|\bmonth[- ]over[- ]month\b|\bmonth by month\b|\bover time\b|\btrends?\b"),
            ("quarter", r"\b(?:which|what) quarter\b|\b(?:by|per|each|every) quarter\b|\bquarterly\b|\bquarter[- ]over[- ]quarter\b"),
            ("year", r"\b(?:which|what) year\b|\b(?:by|per|each|every) year\b|\byearly\b|\bannual(?:ly)?\b|\byear[- ]over[- ]year\b"),
            ("week", r"\b(?:by|per|each|every) week\b|\bweekly\b"),
        ]
        for g, pat in grain_patterns:
            m = t.regex(pat)
            if m:
                grain = g
                t.consume(m.start(), m.end())
                break

        # 6. time range
        rng = self._time_range(t)

        # 7. remaining bare dimension mentions become group-bys ("gym revenue")
        for phrase, d in self.dim_phrases:
            hit = t.find(phrase, plural=False)
            if hit:
                t.consume(hit.start(), hit.end())
                if d.key in explicit_dims or d.column in filters:
                    continue
                if d.key == "class_type" and phrase in ("class", "classes"):
                    continue   # "class" alone is usually part of the metric ("class bookings")
                group.append(d)
                explicit_dims.add(d.key)

        # values of a dimension that is also grouped, or several values of one dimension
        # (e.g. "compare Austin and Denver") -> group by that dimension and keep the IN filter
        for col, vals in filters.items():
            d = next((d for d in self.sem.dimensions.values() if d.column == col), None)
            if d and len(vals) > 1 and d.key not in explicit_dims:
                group.append(d)
                explicit_dims.add(d.key)

        # 8. ordering and limit
        if re.search(r"\bat (?:least|most)\b|\b(?:more|less|fewer|greater) than\b", t.s):
            return CompileResult(False, reason="The question has a threshold (at least / more than ...), which the "
                                               "offline compiler does not model, so it abstains.", metric=primary)
        order, limit = self._order_limit(t, bool(group) or bool(grain))

        # 9. abstain on words that would change the meaning
        left = [w for w in t.leftover_words() if w not in STOPWORDS and not w.isdigit()]
        risky = [w for w in left if w in RISKY]
        if risky:
            return CompileResult(False, reason=f"The question uses '{risky[0]}', which the offline compiler cannot "
                                               f"model safely, so it abstains instead of guessing.",
                                 unexplained=left, metric=primary)

        # ----------------------------------------------------------- build SQL
        needed = set(primary.tables()) | {d.table for d in group} | {c.split(".")[0] for c in filters}
        for m in extra:
            needed |= m.tables()
        if primary.time is None and (grain or rng):
            if grain:
                return CompileResult(False, reason=f"{primary.label} is a point-in-time metric; it has no date "
                                                   f"to group by {grain}.", metric=primary)
            notes.append(f"{primary.label} is measured as of {self.anchor.isoformat()}; the time filter was not applied.")
            rng = None
        # metric-level time filter for a status/payment column on the same table etc. is in metric.filters
        joins: list[str] = []
        joined = {primary.base}
        for tbl in sorted(needed - {primary.base}, key=lambda x: (len(self.sem.join_path(primary.base, x) or [1] * 9), x)):
            path = self.sem.join_path(primary.base, tbl)
            if path is None:
                return CompileResult(False, reason=f"The semantic layer has no safe (many-to-one) join from "
                                                   f"{primary.base} to {tbl}, so '{primary.label}' cannot be split by it.",
                                     metric=primary)
            for e in path:
                if e.dst_table not in joined:
                    joins.append(f"JOIN {e.dst_table} ON {e.dst_table}.{e.dst_col} = {e.src_table}.{e.src_col}")
                    joined.add(e.dst_table)

        select, group_by = [], []
        period_expr = None
        if grain:
            col = primary.time
            period_expr = {
                "month": f"strftime('%Y-%m', {col})",
                "quarter": f"strftime('%Y', {col}) || '-Q' || ((CAST(strftime('%m', {col}) AS INTEGER) + 2) / 3)",
                "year": f"strftime('%Y', {col})",
                "week": f"strftime('%Y-W%W', {col})",
                "weekday": f"substr('SunMonTueWedThuFriSat', 1 + 3 * CAST(strftime('%w', {col}) AS INTEGER), 3)",
                "hour": f"CAST(strftime('%H', {col}) AS INTEGER)",
            }[grain]
            alias = {"weekday": "weekday", "hour": "hour"}.get(grain, grain)
            select.append(f"{period_expr} AS {alias}")
            group_by.append(alias)
        for d in group:
            select.append(f"{d.column} AS {d.key}")
            group_by.append(d.key)
        select.append(f"{primary.sql} AS {primary.key}")
        for m in extra:
            select.append(f"{m.sql} AS {m.key}")

        where = list(primary.filters)
        for col, vals in filters.items():
            tbl = col.split(".")[0]
            if tbl not in joined:
                continue
            if len(vals) == 1:
                where.append(f"{col} = '{vals[0]}'")
            else:
                where.append(f"{col} IN ({', '.join(repr(v) for v in vals)})")
        if rng:
            start, end, label = rng
            where.append(f"{primary.time} >= '{start.isoformat()}' AND {primary.time} < '{end.isoformat()}'")

        sql = "SELECT " + ",\n       ".join(select) + f"\nFROM {primary.base}"
        if joins:
            sql += "\n" + "\n".join(joins)
        if where:
            sql += "\nWHERE " + "\n  AND ".join(where)
        if group_by:
            sql += "\nGROUP BY " + ", ".join(group_by)
        direction = "ASC" if order == "asc" else "DESC"
        order_sql = None
        if grain and order and limit:          # "which month had the most ..."
            order_sql = f"{primary.key} {direction}"
        elif grain == "weekday":
            order_sql = ", ".join([f"MIN(CAST(strftime('%w', {primary.time}) AS INTEGER))", *group_by[1:]])
        elif grain:
            order_sql = ", ".join(group_by)
        elif group:
            order_sql = f"{primary.key} {direction}"
        if order_sql:
            sql += f"\nORDER BY {order_sql}"
        if limit:
            sql += f"\nLIMIT {limit}"

        for a in primary.assumptions:
            if "home gym" in a and "locations" not in joined:
                continue           # only matters when the answer is split by gym or city
            if "cohort" in a and not rng:
                continue
            notes.append(a)
        if primary.key == "members" and not rng:
            notes.append("'Members' counts everyone who ever joined, including cancelled members. "
                         "Ask for 'active members' to count current members only.")
        if left:
            notes.append(f"Ignored words: {', '.join(left)}")
        plan = {
            "metric": primary.label,
            "metric_key": primary.key,
            "extra_metrics": [m.label for m in extra],
            "group_by": [d.label for d in group],
            "time_grain": grain,
            "filters": {k: v for k, v in filters.items()},
            "time_range": f"{rng[2]} ({rng[0].isoformat()} to {(rng[1] - timedelta(days=1)).isoformat()})" if rng else None,
            "order": order,
            "limit": limit,
        }
        return CompileResult(True, sql=sql, plan=plan, notes=notes, unexplained=left, metric=primary)

    # ------------------------------------------------------------------ helpers
    def detect_metrics(self, question: str) -> list[Metric]:
        t = _Text(question)
        found = []
        for phrase, m in self.metric_phrases:
            hit = t.find(phrase)
            if hit:
                t.consume(hit.start(), hit.end())
                if m not in found:
                    found.append(m)
        return found

    def _order_limit(self, t: _Text, grouped: bool):
        num = r"(\d+|" + "|".join(NUMBER_WORDS) + r")"
        # searched on the raw text: "top 5" may already be consumed as a grouping cue
        m = re.search(rf"\b(top|best|highest|largest|biggest|most) {num}\b", t.s)
        if m:
            t.consume(m.start(), m.end())
            return "desc", _num(m.group(2))
        m = re.search(rf"\b(bottom|worst|lowest|smallest|least|fewest) {num}\b", t.s)
        if m:
            t.consume(m.start(), m.end())
            return "asc", _num(m.group(2))
        words = set(t.s.split())
        single = bool(re.search(r"\b(which|what)\b", t.s)) and grouped
        if words & SUPERLATIVE_ASC:
            for w in words & SUPERLATIVE_ASC:
                h = t.find(w, plural=False)
                if h:
                    t.consume(h.start(), h.end())
            return "asc", (1 if single else None)
        if words & SUPERLATIVE_DESC:
            for w in words & SUPERLATIVE_DESC:
                h = t.find(w, plural=False)
                if h:
                    t.consume(h.start(), h.end())
            return "desc", (1 if single else (5 if "top" in words or "best" in words else None))
        return None, None

    def _time_range(self, t: _Text):
        a = self.anchor
        num = r"(\d+|" + "|".join(NUMBER_WORDS) + r")"
        # last / past N units
        m = t.regex(rf"\b(?:in |over |during )?(?:the )?(?:last|past|previous|trailing) {num} (day|week|month|year)s?\b")
        if m:
            t.consume(m.start(), m.end())
            n, unit = _num(m.group(1)), m.group(2)
            end = a + timedelta(days=1)
            if unit == "day":
                start = end - timedelta(days=n)
            elif unit == "week":
                start = end - timedelta(days=7 * n)
            elif unit == "month":   # the last n calendar months, including the anchor's month
                start = _shift_month(date(a.year, a.month, 1), -(n - 1))
            else:
                start = date(a.year - n, a.month, a.day) + timedelta(days=1)
            return start, end, f"last {n} {unit}s"
        # quarter
        m = t.regex(r"\b(?:in |during |for )?(?:the )?(?:q([1-4])|(first|second|third|fourth|1st|2nd|3rd|4th) quarter)(?: of)?(?: (20\d\d))?\b")
        if m:
            t.consume(m.start(), m.end())
            q = int(m.group(1)) if m.group(1) else ORDINAL_Q[m.group(2)]
            y = int(m.group(3)) if m.group(3) else (a.year if q <= (a.month - 1) // 3 + 1 else a.year - 1)
            start = date(y, 3 * q - 2, 1)
            return start, _shift_month(start, 3), f"Q{q} {y}"
        # month + year
        mn = "|".join(sorted(MONTHS, key=len, reverse=True))
        m = t.regex(rf"\b(?:in |during |for )?({mn}) (20\d\d)\b")
        if m:
            t.consume(m.start(), m.end())
            start = date(int(m.group(2)), MONTHS[m.group(1)], 1)
            return start, _shift_month(start, 1), start.strftime("%B %Y")
        # relative named periods
        m = t.regex(r"\b(?:in |during |for )?(last|this|previous|current) (month|quarter|year|week)\b")
        if m:
            t.consume(m.start(), m.end())
            rel, unit = m.group(1), m.group(2)
            back = 1 if rel in ("last", "previous") else 0
            if unit == "month":
                start = _shift_month(date(a.year, a.month, 1), -back)
                return start, _shift_month(start, 1), start.strftime("%B %Y")
            if unit == "quarter":
                q0 = date(a.year, 3 * ((a.month - 1) // 3) + 1, 1)
                start = _shift_month(q0, -3 * back)
                return start, _shift_month(start, 3), f"Q{(start.month - 1) // 3 + 1} {start.year}"
            if unit == "year":
                y = a.year - back
                end = date(y + 1, 1, 1) if back else a + timedelta(days=1)
                return date(y, 1, 1), end, f"{y}" + ("" if back else " to date")
            start = a - timedelta(days=a.weekday()) - timedelta(days=7 * back)
            return start, start + timedelta(days=7), f"week of {start.isoformat()}"
        m = t.regex(r"\b(?:year to date|ytd)\b")
        if m:
            t.consume(m.start(), m.end())
            return date(a.year, 1, 1), a + timedelta(days=1), f"{a.year} to date"
        m = t.regex(rf"\bsince (?:({mn}) )?(20\d\d)\b")
        if m:
            t.consume(m.start(), m.end())
            start = date(int(m.group(2)), MONTHS[m.group(1)] if m.group(1) else 1, 1)
            return start, a + timedelta(days=1), f"since {start.strftime('%B %Y')}"
        m = t.regex(r"\b(?:in |during |for |of )?(?:the year )?(20\d\d)\b")
        if m:
            t.consume(m.start(), m.end())
            y = int(m.group(1))
            return date(y, 1, 1), date(y + 1, 1, 1), str(y)
        m = t.regex(rf"\b(?:in |during |for )({mn})\b")
        if m:
            t.consume(m.start(), m.end())
            mo = MONTHS[m.group(1)]
            y = a.year if mo <= a.month else a.year - 1
            start = date(y, mo, 1)
            return start, _shift_month(start, 1), start.strftime("%B %Y")
        return None


def _num(s: str) -> int:
    return int(s) if s.isdigit() else NUMBER_WORDS[s]


def _shift_month(d: date, n: int) -> date:
    m = d.month - 1 + n
    return date(d.year + m // 12, m % 12 + 1, 1)


def _month_end(d: date) -> date:
    return _shift_month(date(d.year, d.month, 1), 1) - timedelta(days=1)
