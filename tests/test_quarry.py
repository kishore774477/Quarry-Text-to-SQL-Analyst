"""Offline tests: no LLM needed. Run with:  python -m pytest -q"""
import sqlite3
from pathlib import Path

import pytest

from quarry.analyst import Analyst
from quarry.consensus import Candidate, agree, signature, vote
from quarry.explain import explain
from quarry.guard import clean_sql

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def analyst():
    return Analyst(ROOT)


def run(analyst, sql):
    con = sqlite3.connect(analyst.db_path)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


# ---------------------------------------------------------------- guardrails
@pytest.mark.parametrize("sql", [
    "DELETE FROM members",
    "DROP TABLE payments",
    "UPDATE members SET plan_id = 1",
    "PRAGMA table_info(members)",
    "ATTACH 'other.db' AS x",
    "SELECT 1; DELETE FROM members",
])
def test_guard_blocks_non_select(analyst, sql):
    g = analyst.guard.inspect(sql)
    assert not g.ok
    assert any(c.name == "read-only" and c.status == "fail" for c in g.checks)


def test_guard_unknown_column_suggests_fix(analyst):
    g = analyst.guard.inspect("SELECT SUM(amout) FROM payments")
    assert not g.ok
    assert "amount" in " ".join(g.errors)


def test_guard_unknown_table_suggests_fix(analyst):
    g = analyst.guard.inspect("SELECT COUNT(*) FROM member")
    assert not g.ok and "members" in " ".join(g.errors)


def test_guard_masks_pii(analyst):
    r = analyst.run_sql("SELECT full_name, email, phone FROM members LIMIT 3")
    assert r["ok"]
    rows = r["answer"]["rows"]
    assert all("***" in row[1] and "***" in row[2] for row in rows)


def test_guard_flags_chasm_trap(analyst):
    sql = """SELECT locations.name, SUM(payments.amount), COUNT(checkins.checkin_id)
             FROM payments JOIN members ON members.member_id = payments.member_id
             JOIN locations ON locations.location_id = members.location_id
             JOIN checkins ON checkins.member_id = members.member_id
             WHERE payments.status = 'paid' GROUP BY locations.name"""
    g = analyst.guard.inspect(sql)
    assert g.ok and any(c.name == "fan-out" and c.status == "warn" for c in g.checks)


def test_guard_flags_one_to_many_fanout(analyst):
    sql = """SELECT SUM(classes.capacity) FROM classes JOIN bookings ON bookings.class_id = classes.class_id"""
    g = analyst.guard.inspect(sql)
    assert any(c.name == "fan-out" and c.status == "warn" for c in g.checks)


def test_guard_no_fanout_for_mrr(analyst):
    sql = """SELECT SUM(plans.monthly_price) FROM members JOIN plans ON plans.plan_id = members.plan_id
             WHERE members.cancelled_on IS NULL"""
    g = analyst.guard.inspect(sql)
    assert not any(c.name == "fan-out" and c.status == "warn" for c in g.checks)


def test_metric_contract(analyst):
    asked = analyst.compiler.detect_metrics("total revenue in 2025")
    bad = analyst.guard.inspect("SELECT SUM(amount) FROM payments", asked)
    sneaky = analyst.guard.inspect("SELECT SUM(amount) FROM payments WHERE status = 'paid' OR status = 'refunded'", asked)
    good = analyst.guard.inspect("SELECT SUM(p.amount) FROM payments p WHERE p.status = 'paid'", asked)
    refunds = analyst.guard.inspect("SELECT SUM(amount) FROM payments WHERE status = 'refunded'", asked)
    assert bad.contract_violations and sneaky.contract_violations
    assert not good.contract_violations and not refunds.contract_violations


def test_clean_sql_from_prose():
    text = "Sure. Here is the query:\nSELECT COUNT(*)\nFROM members\nWHERE gender = 'F';\nThis counts women."
    assert clean_sql(text) == "SELECT COUNT(*)\nFROM members\nWHERE gender = 'F'"
    assert clean_sql("```sql\nSELECT 1;\n```") == "SELECT 1"


# ---------------------------------------------------------------- compiler
GOLD = {
    "What was total revenue in 2025?":
        "SELECT SUM(amount) FROM payments WHERE status='paid' AND paid_on BETWEEN '2025-01-01' AND '2025-12-31'",
    "How many active members do we have?":
        "SELECT COUNT(*) FROM members WHERE cancelled_on IS NULL",
    "Churn rate by plan":
        "SELECT p.name, ROUND(100.0*SUM(m.cancelled_on IS NOT NULL)/COUNT(*),1) FROM members m JOIN plans p USING(plan_id) GROUP BY 1",
    "Top 5 trainers by bookings":
        "SELECT t.name, COUNT(*) c FROM bookings b JOIN classes c2 USING(class_id) JOIN trainers t ON t.trainer_id=c2.trainer_id GROUP BY 1 ORDER BY c DESC LIMIT 5",
    "Check-ins by day of week":
        "SELECT strftime('%w', checked_in_at), COUNT(*) FROM checkins GROUP BY 1",
    "MRR by city":
        "SELECT l.city, SUM(p.monthly_price) FROM members m JOIN plans p USING(plan_id) JOIN locations l USING(location_id) WHERE m.cancelled_on IS NULL GROUP BY 1",
}


@pytest.mark.parametrize("question", list(GOLD))
def test_compiler_matches_gold(analyst, question):
    r = analyst.ask(question, "offline")
    assert r["ok"], r.get("message")
    gold = run(analyst, GOLD[question])
    a = r["answer"]
    if question == "Check-ins by day of week":   # weekday labels differ; compare the counts
        assert sorted(x[-1] for x in gold) == sorted(x[-1] for x in a["rows"])
    else:
        assert agree(signature(a["columns"], a["rows"]), signature(["x"] * len(gold[0]), [list(g) for g in gold]))


@pytest.mark.parametrize("question", [
    "Revenue excluding Austin",
    "Members older than 40",
    "Delete all cancelled members",
    "Total revenue and total check-ins for each gym",
])
def test_compiler_abstains(analyst, question):
    assert not analyst.compiler.compile(question).ok


def test_compiler_never_fans_out(analyst):
    for q in ["Revenue by gym", "Bookings by trainer", "MRR by plan", "Attendance rate by city"]:
        r = analyst.ask(q, "offline")
        assert r["ok"]
        assert not any(c["name"] == "fan-out" and c["status"] == "warn" for c in r["answer"]["checks"])


# ---------------------------------------------------------------- consensus
def _cand(id_, cols, rows, source="llm", contract=0):
    c = Candidate(id=id_, source=source, label=id_, sql="SELECT 1", ok=True, columns=cols, rows=rows)
    c.contract_violations = contract
    return c


def test_consensus_groups_equivalent_results():
    a = _cand("a", ["gym", "revenue"], [["X", 10.0], ["Y", 5.0]])
    b = _cand("b", ["revenue", "location_name"], [[5, "Y"], [10, "X"]])       # other order, other names
    c = _cand("c", ["gym", "revenue"], [["X", 11.0], ["Y", 5.0]])
    v = vote([a, b, c])
    assert {x.id for x in v.clusters[0]} == {"a", "b"}
    assert v.label == "medium" or v.label == "high"


def test_consensus_contract_violation_cannot_win():
    a = _cand("a", ["r"], [[100]], contract=1)
    b = _cand("b", ["r"], [[100]], contract=1)
    c = _cand("c", ["r"], [[90]])
    assert vote([a, b, c]).winner.id == "c"


def test_consensus_month_bucket_formats_agree():
    a = signature(["m", "v"], [["2026-01", 1], ["2026-02", 2]])
    b = signature(["m", "v"], [["2026-01-01", 1], ["2026-02-01", 2]])
    assert agree(a, b)


# ---------------------------------------------------------------- explanation
def test_explain_mentions_filters_and_grouping():
    steps = explain("SELECT city, SUM(amount) AS revenue FROM payments JOIN members ON 1=1 "
                    "WHERE status = 'paid' GROUP BY city ORDER BY revenue DESC LIMIT 3")
    text = " ".join(steps)
    assert "status = 'paid'" in text and "Groups rows by city" in text and "first 3 rows" in text
