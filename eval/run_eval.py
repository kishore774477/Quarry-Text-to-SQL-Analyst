"""Evaluate Quarry against hand-written gold SQL.

    python eval/run_eval.py                      # offline compiler only (no LLM)
    python eval/run_eval.py --provider ollama    # baseline vs. Quarry with the local model
    python eval/run_eval.py --provider claude

For an LLM provider it runs two configurations on every question:
  baseline   one LLM call, no compiler, no repair loop (a typical text-to-SQL demo)
  quarry     compiler + k LLM candidates + guardrails + repair loop + execution consensus

Metrics
  correct     the answer's result matches the gold result
  wrong       an answer was given but it does not match (the costly failure)
  abstained   no answer was given (honest "I can't")
  precision   correct / answered: how far you can trust an answer that is given
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from quarry.analyst import Analyst            # noqa: E402
from quarry.consensus import _norm, agree, signature  # noqa: E402


def gold_result(db: Path, sql: str):
    con = sqlite3.connect(db)
    try:
        cur = con.execute(sql)
        return [d[0] for d in cur.description], [list(r) for r in cur.fetchall()]
    finally:
        con.close()


def is_correct(item: dict, gold, out: dict) -> bool:
    if not out.get("ok"):
        return False
    a = out["answer"]
    if item.get("match") == "first_cell":
        want = _norm(gold[1][0][0]) if gold[1] else None
        return bool(a["rows"]) and want in {_norm(v) for v in a["rows"][0]}
    return agree(signature(a["columns"], a["rows"]), signature(*gold))


def evaluate(analyst: Analyst, items: list[dict], label: str, **kw) -> dict:
    rows, t_all = [], time.perf_counter()
    for i, item in enumerate(items, 1):
        gold = gold_result(analyst.db_path, item["sql"])
        t0 = time.perf_counter()
        out = analyst.ask(item["q"], **kw)
        ok = is_correct(item, gold, out)
        status = "correct" if ok else ("wrong" if out.get("ok") else "abstained")
        conf = (out.get("confidence") or {}).get("label", "-")
        rows.append({"q": item["q"], "status": status, "confidence": conf, "s": round(time.perf_counter() - t0, 1)})
        mark = {"correct": "✓", "wrong": "✗", "abstained": "·"}[status]
        print(f"  [{label}] {i:2}/{len(items)} {mark} {status:9} {conf:14} {item['q']}", flush=True)
    n = len(rows)
    c = sum(r["status"] == "correct" for r in rows)
    w = sum(r["status"] == "wrong" for r in rows)
    a = sum(r["status"] == "abstained" for r in rows)
    return {"label": label, "n": n, "correct": c, "wrong": w, "abstained": a,
            "accuracy": round(c / n, 3), "precision": round(c / (c + w), 3) if c + w else None,
            "seconds": round(time.perf_counter() - t_all, 1), "rows": rows}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider", default="offline", choices=["offline", "ollama", "claude"])
    ap.add_argument("--k", type=int, default=3)
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
    except ImportError:
        pass

    analyst = Analyst(ROOT)
    items = yaml.safe_load((ROOT / "eval" / "golden.yaml").read_text(encoding="utf-8"))
    if args.limit:
        items = items[: args.limit]

    results = []
    if args.provider == "offline":
        results.append(evaluate(analyst, items, "offline compiler", provider="offline"))
    else:
        results.append(evaluate(analyst, items, "baseline: 1 LLM call", provider=args.provider, k=1,
                                use_compiler=False, repairs=0))
        results.append(evaluate(analyst, items, "offline compiler", provider="offline"))
        results.append(evaluate(analyst, items, f"quarry: compiler + {args.k} LLM + repair + vote",
                                provider=args.provider, k=args.k))

    print("\n| Configuration | Correct | Wrong | Abstained | Accuracy | Precision (correct / answered) | Time |")
    print("|---|---|---|---|---|---|---|")
    for r in results:
        prec = f"{r['precision']:.0%}" if r["precision"] is not None else "-"
        print(f"| {r['label']} | {r['correct']}/{r['n']} | {r['wrong']} | {r['abstained']} | {r['accuracy']:.0%} | "
              f"{prec} | {r['seconds']:.0f}s |")
    model = analyst.providers[args.provider].model if args.provider in analyst.providers else "none"
    out = ROOT / "eval" / f"results_{args.provider}.json"
    out.write_text(json.dumps({"provider": args.provider, "model": model, "k": args.k, "results": results},
                              indent=2), encoding="utf-8")
    print(f"\nSaved {out.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
