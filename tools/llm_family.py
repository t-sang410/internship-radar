"""Optional LLM fallback for generic titles ("Software Engineer Intern").

New requests are off unless asked for: `python -m tools.hunt analyze --llm`. It costs
API credits, so it

  - only sees postings the title rules could not place (see tools/role_family.py)
  - caches every answer by jd_hash in llm_family_cache: the same text is never sent twice
  - stops calling after `max_calls` new requests in one run (the cost cap)
  - sends the posting's title and text only; nothing about any person

A plain `analyze` runs it with `max_calls=0`: answers already in the cache are used, and
nothing is sent. Otherwise a run without --llm would quietly undo a run with it.

The model is asked for one family id as JSON, constrained by a schema, so the answer is
always one of the known ids. Needs `pip install anthropic` and an API key in the environment.
"""

from __future__ import annotations

import json
from typing import Any

from tools import db, normalize, role_family

MODEL = "claude-haiku-5-5"
MAX_CALLS = 500        # new requests per run
TEXT_CHARS = 6000      # enough of a posting to see what the work is

SYSTEM = """You sort internship postings into role families for a tool that shows students \
which skills each kind of role asks for.

Read the posting and choose the one family that best describes the day-to-day work:

{families}

Choose general_swe when the posting is ordinary software engineering with no clear \
specialty, or when the intern could be placed on any team. Choose other when the work is \
technical but none of the families fit. Go by what the intern will do, not by the \
technologies the company happens to list."""


def build_system(cfg: dict | None = None) -> str:
    names = role_family.families(cfg)
    return SYSTEM.format(families="\n".join(f"- {fid}: {name}" for fid, name in names.items()))


def build_schema(cfg: dict | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {"family": {"type": "string", "enum": list(role_family.families(cfg))}},
        "required": ["family"],
        "additionalProperties": False,
    }


class LlmFallback:
    """Callable (title, jd_text) -> family id or None, with a cache and a call cap."""

    def __init__(self, conn, client: Any = None, *, model: str = MODEL, max_calls: int = MAX_CALLS) -> None:
        self.conn = conn
        self._client = client      # made on first use: cached answers need no SDK and no key
        self.model = model
        self.max_calls = max_calls
        self.calls = 0
        self.cache_hits = 0
        self.skipped_cap = 0
        self.failed = 0
        self._system = build_system()
        self._schema = build_schema()

    @property
    def client(self) -> Any:
        if self._client is None:
            import anthropic  # imported here so the rest of the project runs without it
            self._client = anthropic.Anthropic()
        return self._client

    def __call__(self, title: str, jd_text: str) -> str | None:
        key = normalize.jd_hash(jd_text)
        row = self.conn.execute("SELECT role_family FROM llm_family_cache WHERE jd_hash=?", (key,)).fetchone()
        if row is not None:
            self.cache_hits += 1
            return row["role_family"]
        if self.calls >= self.max_calls:
            self.skipped_cap += 1
            return None
        self.calls += 1
        family = self._ask(title, jd_text)
        if family is None:
            self.failed += 1
            return None
        self.conn.execute(
            "INSERT OR REPLACE INTO llm_family_cache (jd_hash, model, role_family, created_at) VALUES (?,?,?,?)",
            (key, self.model, family, db.now_iso()),
        )
        return family

    def _ask(self, title: str, jd_text: str) -> str | None:
        client = self.client     # outside the try: a missing SDK or key should stop the run loudly
        try:
            response = client.messages.create(
                model=self.model,
                max_tokens=2000,
                system=self._system,
                output_config={"effort": "low", "format": {"type": "json_schema", "schema": self._schema}},
                messages=[{"role": "user", "content": f"Title: {title}\n\nPosting:\n{jd_text[:TEXT_CHARS]}"}],
            )
        except Exception:  # network, rate limit, bad key: the title rule's answer stands
            return None
        if getattr(response, "stop_reason", None) != "end_turn":
            return None
        text = next((b.text for b in response.content if getattr(b, "type", None) == "text"), "")
        try:
            family = json.loads(text).get("family")
        except (ValueError, AttributeError):
            return None
        return family if family in self._schema["properties"]["family"]["enum"] else None

    def summary(self) -> dict[str, int]:
        return {"llm_calls": self.calls, "llm_cache_hits": self.cache_hits,
                "llm_skipped_cap": self.skipped_cap, "llm_failed": self.failed}
