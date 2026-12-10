from __future__ import annotations

import hashlib
import html
import re
from dataclasses import dataclass, field

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def strip_html(text: str | None) -> str:
    """HTML (possibly entity-escaped, as Greenhouse sends it) -> plain text."""
    if not text:
        return ""
    text = html.unescape(html.unescape(text))
    text = _TAG_RE.sub(" ", text)
    return _WS_RE.sub(" ", text).strip()


@dataclass
class Job:
    source: str
    external_id: str
    title: str
    company: str
    url: str
    location: str = ""
    description: str = ""
    salary_min: int | None = None  # annual, in the posting's currency
    salary_max: int | None = None
    salary_text: str = ""
    # filled in by the pipeline
    eligibility: str = ""          # "ok" | "maybe" | "no"
    eligibility_reason: str = ""
    score: int = 0
    score_reasons: list[str] = field(default_factory=list)
    work_mode: str = ""            # "remote" | "hybrid" | "onsite" | ""
    ai_score: int | None = None
    ai_summary: str = ""
    review_score: int | None = None   # blind second opinion (ai.second_opinion)
    review: str = ""
    status: str = "new"            # what you did with it: new | saved | applied | interview | offer | rejected | discarded
    status_since: str = ""         # ISO timestamp of the last change

    @property
    def best_score(self) -> int:
        if self.ai_score is None:
            return self.score
        # F1 (2026-12-10): the AI overrates postings with almost no description
        # (e.g. LinkedIn cards); on thin text it may not outrun the rule score by >10.
        if len(self.description or "") < 200:
            return min(self.ai_score, self.score + 10)
        return self.ai_score

    @property
    def uid(self) -> str:
        return f"{self.source}:{self.external_id}"

    @property
    def fingerprint(self) -> str:
        """Same job posted on two boards -> same fingerprint."""
        key = f"{_norm(self.company)}|{_norm(self.title)}"
        return hashlib.sha1(key.encode()).hexdigest()[:16]


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()
