# Quarry: a Text-to-SQL analyst that shows its work

Most text-to-SQL demos send the question to an LLM, run the one query that comes back, and show
the result. That works until the query is wrong. Then you get a confident chart of the wrong
number, and nothing on the screen tells you so.

**Quarry treats every generated query as a claim that has to be checked.** For each question it:

1. **compiles** a query from a governed semantic layer, with no LLM (and abstains when unsure),
2. **drafts** 2 to 4 more queries with an LLM, each written with a different strategy,
3. **guards** every candidate: AST read-only check, schema check, PII masking, join fan-out detection,
   and a *metric-contract* check against the business definitions,
4. **repairs** candidates that fail, by sending the exact error back to the model,
5. **executes** every survivor in a read-only sandbox and lets the *results* vote,
6. **back-translates** the winning SQL into plain English from its syntax tree, not with an LLM.

You see the answer, how confident Quarry is and why, every alternative reading of your
question, and every check that ran.

```
            question
               │
   ┌───────────┴─────────────┐
   ▼                         ▼
Semantic compiler      LLM candidates ×k  (direct · plan-first · CTE · self-check)
(metrics contract)           │
   │                         ▼
   │        ┌─── Guardrails (sqlglot AST) ◄───────────┐
   │        │    read-only · schema · PII · fan-out ·  │ repair loop
   │        │    metric contract                       │ (error → model, ≤2×)
   │        ▼                                          │
   └──► Read-only sandbox execution ───── fails ───────┘
                    │
                    ▼
        Execution consensus: group candidates whose results agree,
        biggest clean group wins, confidence = agreement
                    │
                    ▼
   Answer + chart + headline + SQL + English explanation + alternative readings
```

## What makes it different

| Idea | What it does |
|---|---|
| **Execution consensus** | Candidates vote with their *results*, not their SQL text. Two very different queries that return the same numbers agree. The result signature ignores column names and order, tolerates rounding (`ROUND(x, 1)` vs. unrounded), allows one result to carry extra columns, and treats `2026-01` and `2026-01-01` as the same month bucket. Confidence is the share of candidates in the winning group. |
| **Alternative readings, not hidden failures** | When candidates disagree, every reading is shown with its SQL and a preview. One click shows that reading's answer instead. |
| **Metric contract** | `semantic/brightwave.yaml` defines each business metric once. "Revenue" means `SUM(amount) WHERE status = 'paid'`. Any SQL from any source that computes revenue without that as a top-level `AND` condition is flagged. It is sent back for repair, and **it can never win the vote against a clean candidate**. `status = 'paid' OR status = 'refunded'` does not get past it. |
| **Semantic compiler that abstains** | A deterministic NL → plan → SQL compiler built from the semantic layer. It joins only many-to-one, so its queries **cannot fan out by construction**. When the question has words it cannot model (`excluding`, `more than`, `vs`, `newest` ...) it abstains instead of guessing. In LLM mode it is one independent voter. |
| **Join fan-out detection** | Static analysis of the AST flags the *chasm trap* (two fact tables joined in one aggregate) and one-to-many fan-out (summing a column that the join repeats), with a plain-English explanation. |
| **Back-translation** | "Keeps rows where status = 'paid' and paid on ≥ '2026-01-01' · Groups rows by location · Sorts by revenue, highest first". It is generated from the SQL that ran, so it cannot sound right while the SQL does something else. |
| **Guardrails on the AST** | One statement only. `SELECT`/`WITH` only (no `DELETE`, `PRAGMA`, `ATTACH` ...). Every table and column must exist, with "did you mean" hints that feed the repair loop. A read-only connection with `query_only`, a time limit and a row cap. PII columns are masked in results. |
| **Runs with no API key** | Offline compiler mode works out of the box. Local LLM mode uses Ollama (tested with `qwen3:4b`, structured JSON output). Claude mode uses the Anthropic API. |
| **Measured, not claimed** | `eval/run_eval.py` scores a single-LLM baseline, the compiler, and the full pipeline against 20 hand-written gold queries. |

## Evaluation

20 questions with hand-written gold SQL (`eval/golden.yaml`). Correct means the result matches
the gold result. "Wrong" is the costly outcome: an answer was given and it is not right.

Local model: `qwen3:4b` through Ollama on a laptop CPU, k = 3. The baseline uses the same prompt,
schema and few-shot examples, but makes one call, has no compiler, and gets no repair.

| Configuration | Correct | Wrong | Abstained | Accuracy | Precision (correct / answered) | Time (20 q) |
|---|---|---|---|---|---|---|
| Baseline: 1 LLM call | 16/20 | 3 | 1 | 80% | 84% | 38 s |
| Offline compiler only | 15/20 | **0** | 5 | 75% | **100%** | <1 s |
| **Quarry: compiler + 3 LLM candidates + repair + vote** | **19/20** | 1 | 0 | **95%** | 95% | 298 s |

* The offline compiler never gave a wrong answer: it answered what the metrics contract covers and
  abstained on the 5 harder questions.
* The full pipeline turned three baseline errors and one failure into correct answers. A 4B model
  costs about 15 s per question here.
* The one remaining miss is "total revenue and total check-ins for each gym". That question is
  ambiguous: check-ins can be counted where the visit happened (the gold SQL) or at the member's
  home gym. It was answered with *medium* confidence, and the competing reading is in the Consensus tab.

Reproduce: `python eval/run_eval.py --provider ollama` (or `offline`, `claude`).

## The demo warehouse

A fictional gym chain, **Brightwave Fitness**, generated from a fixed seed (`quarry/dataset.py`):
6 gyms in 4 cities, 1,803 members, 18 trainers, ~8k classes, ~100k bookings, ~92k check-ins and
~20k payments from July 2024 to June 2026. The data has real patterns: January sign-up spikes,
Student and Basic plans churning faster, referral members churning least, a new Seattle gym
opening in February 2025, more no-shows at 6 and 7 am, and ~2.5% refunded payments.

## Run it

```powershell
cd Quarry-Text-to-SQL-Analyst
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe run.py
```

Then open http://127.0.0.1:8077. Or double-click `start.bat`, which does all of this.

* **Offline compiler**: works immediately.
* **Local LLM**: install [Ollama](https://ollama.com), then run `ollama pull qwen3:4b`. Quarry detects it automatically.
* **Claude**: copy `.env.example` to `.env` and set `ANTHROPIC_API_KEY`.

Tests (no LLM needed): `.venv\Scripts\python.exe -m pytest -q`

## Things to try

| Question | What to look at |
|---|---|
| Revenue by gym last quarter | Offline compiler answer, the "How it was computed" tab |
| Compare revenue for Austin and Denver by month in 2026 | Multi-series line chart, IN filter |
| Revenue excluding Austin by month in 2026 | Compiler abstains; switch to Local LLM and watch the consensus |
| Total revenue and total check-ins for each gym | Candidates that join two fact tables get a chasm-trap warning |
| Total revenue including refunded payments by plan | Metric contract: violators are repaired or out-voted |
| Show the email and phone number of our 10 newest members | PII masking |
| Delete all cancelled members | The compiler refuses; LLM `DELETE` statements are blocked |
| SQL tab, then "Edit and run" | Your own SQL goes through the same guardrails |

## Project layout

```
quarry/
  dataset.py     synthetic warehouse generator (seeded)
  semantic.py    semantic layer: schema introspection, metrics, join graph, LLM prompt context
  compiler.py    offline NL → plan → SQL compiler, abstains on unmodelled meaning
  guard.py       sqlglot AST guardrails, fan-out and metric-contract checks, SQL extraction
  executor.py    read-only sandbox: query_only, time limit, row cap, PII masking
  llm.py         Ollama (JSON-schema output) and Claude providers, candidate strategies
  consensus.py   result signatures, clustering, voting, confidence
  explain.py     SQL → English back-translation from the AST
  viz.py         chart choice and computed (not generated) headline
  analyst.py     the pipeline
  server.py      FastAPI app
semantic/brightwave.yaml   the metrics contract
web/                       single-page UI (vanilla JS, inline SVG charts, light and dark themes)
eval/                      gold set and evaluation script
tests/                     29 offline tests
```

## Limits and honest notes

* The compiler covers what the semantic layer describes: one metric (or several with the same
  definition), group-bys, value filters, time ranges and grains, top-N. Anything else goes to the LLM.
* Consensus measures agreement, not truth. If every candidate makes the same mistake, they agree.
  The metric contract and the compiler, which use different methods, are there to reduce that risk.
* Agreement ignores column names and order. Two results with the same values in a different
  row pairing would count as agreeing. That is rare for aggregate answers.
