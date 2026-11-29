"""LLM providers that write SQL candidates: a local model through Ollama, or Claude."""
from __future__ import annotations

import json
import os
import re

import httpx


class LLMError(Exception):
    pass


class Provider:
    key = "base"
    label = "LLM"
    model = ""
    supports_temperature = True

    def available(self) -> tuple[bool, str]:
        raise NotImplementedError

    def chat(self, system: str, messages: list[dict], temperature: float = 0.2) -> str:
        raise NotImplementedError


class OllamaProvider(Provider):
    key = "ollama"

    def __init__(self):
        self.host = os.getenv("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
        if not self.host.startswith("http"):
            self.host = "http://" + self.host
        self.model = os.getenv("QUARRY_OLLAMA_MODEL", "qwen3:4b")
        self.label = f"Local LLM · {self.model}"

    def available(self) -> tuple[bool, str]:
        try:
            r = httpx.get(f"{self.host}/api/tags", timeout=2.0)
            names = [m["name"] for m in r.json().get("models", [])]
        except Exception:
            return False, "Ollama is not running (start it, then refresh)."
        if self.model not in names and f"{self.model}:latest" not in names:
            return False, f"Model {self.model} is not pulled (run: ollama pull {self.model})."
        return True, "ready"

    def chat(self, system: str, messages: list[dict], temperature: float = 0.2) -> str:
        # Small local models tend to think out loud around the SQL. Constraining the reply to a
        # JSON schema (Ollama structured outputs) keeps a short plan and the query in separate fields.
        body = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, *messages],
            "stream": False,
            "think": False,
            "keep_alive": "30m",
            "format": {
                "type": "object",
                # "sql" first: generation follows property order, so the query is complete
                # even if the model rambles in the note afterwards and hits the token limit
                "properties": {
                    "sql": {"type": "string", "description": "one SQLite SELECT statement"},
                    "note": {"type": "string", "description": "one short sentence on assumptions"},
                },
                "required": ["sql", "note"],
            },
            "options": {"temperature": temperature, "num_ctx": 8192, "num_predict": 700},
        }
        try:
            r = httpx.post(f"{self.host}/api/chat", json=body, timeout=240.0)
            r.raise_for_status()
        except httpx.HTTPError as e:
            raise LLMError(f"Ollama request failed: {e}") from e
        text = r.json().get("message", {}).get("content", "")
        text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
        sql = ""
        try:
            sql = str(json.loads(text).get("sql", "")).strip()
        except (json.JSONDecodeError, AttributeError):
            m = re.search(r'"sql"\s*:\s*"((?:[^"\\]|\\.)*)"', text, re.S)   # JSON cut off after the sql field
            if m:
                try:
                    sql = json.loads(f'"{m.group(1)}"').strip()
                except json.JSONDecodeError:
                    sql = ""
        return f"```sql\n{sql}\n```" if sql else text


class ClaudeProvider(Provider):
    key = "claude"
    supports_temperature = False      # current Claude models reject sampling parameters

    def __init__(self):
        self.model = os.getenv("QUARRY_CLAUDE_MODEL", "claude-opus-5-5")
        self.label = f"Claude · {self.model}"
        self._client = None

    def available(self) -> tuple[bool, str]:
        try:
            import anthropic  # noqa: F401
        except ImportError:
            return False, "pip install anthropic"
        if not (os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN")):
            return False, "Set ANTHROPIC_API_KEY in .env to enable."
        return True, "ready"

    def chat(self, system: str, messages: list[dict], temperature: float = 0.2) -> str:
        import anthropic
        if self._client is None:
            self._client = anthropic.Anthropic(max_retries=2, timeout=120.0)
        try:
            resp = self._client.beta.messages.create(
                model=self.model,
                max_tokens=4000,
                # the schema prompt is identical for every candidate, so cache it
                system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                messages=messages,
                output_config={"effort": "low"},
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except anthropic.AuthenticationError as e:
            raise LLMError("Claude rejected the API key.") from e
        except anthropic.RateLimitError as e:
            raise LLMError("Claude rate limit reached; try again shortly.") from e
        except anthropic.APIStatusError as e:
            raise LLMError(f"Claude API error {e.status_code}: {e.message}") from e
        except anthropic.APIConnectionError as e:
            raise LLMError("Could not reach the Claude API.") from e
        if resp.stop_reason == "refusal":
            raise LLMError("Claude declined this request.")
        return "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()


# Each candidate gets a different approach so that the candidates fail in different ways.
STRATEGIES = [
    ("direct", "Write the most direct query that answers the question.", 0.1),
    ("plan-first", "Before the query, decide the grain (what one output row represents), the tables, the joins and "
                   "the filters. Write that plan as SQL comments (-- ...) at the top of the query, then the query.", 0.3),
    ("cte", "If the question needs more than one measure or table, compute each measure at its own grain in a "
            "CTE (WITH ...) first, then join the CTEs. This avoids join fan-out.", 0.5),
    ("self-check", "Write the query, then re-read the question and make sure every filter, date range, grouping "
                   "and ordering it asks for is in the query. Return only the final query.", 0.4),
]


def system_prompt(sem_context: str, anchor: str) -> str:
    return f"""You are Quarry, a careful analytics engineer who writes SQLite queries for business questions.

{sem_context}

## Rules
- Reply with exactly one SQLite SELECT statement (CTEs allowed) inside a ```sql code block, nothing else.
- Use only the tables and columns listed above. Follow the business definitions exactly
  (for example, revenue only counts payments with status = 'paid').
- Never select members.email or members.phone.
- Strings use single quotes. Dates are compared as text, e.g. paid_on >= '2025-01-01'.
- "Today" is {anchor}. Do not use date('now') or CURRENT_DATE.
- For "top N" or "which ... most/least" questions, use ORDER BY with LIMIT.
- Give result columns short snake_case aliases.
"""
