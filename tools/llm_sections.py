"""Optional LLM fallback for resumes whose section headings the rules do not recognise.

Used only when asked for (`python -m tools.resume --llm`) and only when tools/resume.py
found fewer than two of the main sections. It costs API credits and sends the resume's
text to the API, so:

  - emails, phone numbers and links are replaced with placeholders before sending
  - the model returns section boundaries only (a line number and a section id each),
    constrained by a JSON schema; it never rewrites or summarises the resume
  - nothing is cached or written anywhere: a resume is handled in memory and dropped

Needs `pip install anthropic` and an API key in the environment.
"""

from __future__ import annotations

import json
import re
from typing import Any

from tools import resume

MODEL = "claude-haiku-5-5"
MAX_LINES = 400      # a resume is one or two pages; anything longer is cut before sending

SYSTEM = """You mark where the sections of a resume start. The resume is given as numbered \
lines. Return each place a new section starts as its line number and one of these section ids:

- experience: jobs, internships, co-ops, research positions
- projects: personal, course or hackathon projects
- education: degrees, schools, coursework
- skills: lists of languages, tools and technologies
- certifications: certificates and licences
- activities: clubs, leadership, volunteering
- other: name and contact details, summary, awards, interests

Line 1 always starts a section (usually other). List the starts in order. Do not return \
anything else about the resume."""

_EMAIL = re.compile(r"\S+@\S+")
_URL = re.compile(r"https?://\S+|\b[\w-]+(\.[\w-]+)*\.(com|io|dev|org|net|ca|me|app|ai|edu)\b(/\S*)?", re.I)
_PHONE = re.compile(r"(\+?\d[\d\s().-]{8,}\d)")


def mask(line: str) -> str:
    """Contact details are not needed to find section boundaries, so they are not sent."""
    return _PHONE.sub("[phone]", _URL.sub("[link]", _EMAIL.sub("[email]", line)))


def build_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "sections": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "line": {"type": "integer"},
                        "section": {"type": "string", "enum": list(resume.SECTIONS)},
                    },
                    "required": ["line", "section"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["sections"],
        "additionalProperties": False,
    }


class SectionFallback:
    """Callable (resume lines) -> [(line number, section), ...] or None."""

    def __init__(self, client: Any = None, *, model: str = MODEL) -> None:
        self._client = client      # made on first use
        self.model = model
        self.calls = 0

    @property
    def client(self) -> Any:
        if self._client is None:
            import anthropic  # imported here so the rest of the project runs without it
            self._client = anthropic.Anthropic()
        return self._client

    def __call__(self, lines: list[str]) -> list[tuple[int, str]] | None:
        lines = lines[:MAX_LINES]
        numbered = "\n".join(f"{n}: {mask(text)}" for n, text in enumerate(lines, start=1))
        client = self.client     # outside the try: a missing SDK or key should fail loudly
        self.calls += 1
        try:
            response = client.messages.create(
                model=self.model,
                max_tokens=2000,
                system=SYSTEM,
                output_config={"effort": "low", "format": {"type": "json_schema", "schema": build_schema()}},
                messages=[{"role": "user", "content": numbered}],
            )
        except Exception:  # network, rate limit: the rules' answer stands
            return None
        if getattr(response, "stop_reason", None) != "end_turn":
            return None
        text = next((b.text for b in response.content if getattr(b, "type", None) == "text"), "")
        try:
            items = json.loads(text)["sections"]
        except (ValueError, KeyError, TypeError):
            return None
        return check(items, len(lines))


def check(items: Any, n_lines: int) -> list[tuple[int, str]] | None:
    """Accept only a clean answer: known sections, line numbers inside the resume and
    strictly increasing. Anything else is thrown away rather than half-used."""
    out: list[tuple[int, str]] = []
    last = 0
    if not isinstance(items, list) or not items:
        return None
    for item in items:
        if not isinstance(item, dict):
            return None
        line, section = item.get("line"), item.get("section")
        if not isinstance(line, int) or section not in resume.SECTIONS or not last < line <= n_lines:
            return None
        out.append((line, section))
        last = line
    return out
