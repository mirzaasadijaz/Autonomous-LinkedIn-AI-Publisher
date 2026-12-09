"""Parse the checker's structured output and add deterministic checks.

LLM fact-checking cannot guarantee accuracy. This module is deliberately
conservative: anything it cannot parse or match against the recorded research
evidence is flagged, and a flagged draft can only proceed through a human who
explicitly acknowledges the issues.
"""
from __future__ import annotations

import json
import re
from typing import Iterable, List, Optional

from .models import Claim, FactCheckReport, Source, content_hash

VALID_STATUSES = {"supported", "unsupported", "unverifiable"}
_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)
# Numbers that look like statistics: percentages, decimals, or 2+ digit values.
_NUM_RE = re.compile(r"(?<![#\w])(\d+(?:[.,]\d+)*\s?%|\d+\.\d+|\d{2,}(?:,\d{3})*)(?!\w)")
_URL_RE = re.compile(r"https?://[^\s)\]>\"']+")


def _extract_json(text: str) -> Optional[dict]:
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.MULTILINE).strip()
    m = _JSON_RE.search(text)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _norm_num(s: str) -> str:
    return s.replace(",", "").replace(" ", "")


def find_unsupported_numbers(draft: str, sources: Iterable[Source]) -> List[str]:
    """Numbers in the draft that appear in none of the research evidence."""
    evidence = " ".join(f"{s.title} {s.content}" for s in sources)
    evidence_nums = {_norm_num(n) for n in _NUM_RE.findall(evidence)}
    missing = []
    for n in _NUM_RE.findall(draft):
        if _norm_num(n) not in evidence_nums:
            missing.append(n.strip())
    return list(dict.fromkeys(missing))


def find_unknown_urls(draft: str, sources: Iterable[Source]) -> List[str]:
    known = {s.url.rstrip("/") for s in sources}
    return [u for u in _URL_RE.findall(draft) if u.rstrip("/.,") not in known]


def build_report(checker_output: str, draft: str, sources: List[Source]) -> FactCheckReport:
    """Combine the checker's JSON verdict with deterministic evidence checks."""
    issues: List[str] = []
    claims: List[Claim] = []
    known_urls = {s.url.rstrip("/") for s in sources}

    data = _extract_json(checker_output)
    verdict = None
    if data is None:
        issues.append("Fact-checker output could not be parsed; treat the draft as unverified.")
    else:
        verdict = str(data.get("verdict", "")).strip().lower()
        raw_claims = data.get("claims", [])
        if not isinstance(raw_claims, list):
            raw_claims = []
            issues.append("Fact-checker returned malformed claims.")
        for rc in raw_claims[:50]:
            if not isinstance(rc, dict):
                continue
            status = str(rc.get("status", "")).strip().lower()
            if status not in VALID_STATUSES:
                status = "unverifiable"
            url = rc.get("source_url") or None
            text = str(rc.get("claim", ""))[:500]
            claim = Claim(text=text, status=status, source_url=url,
                          evidence=str(rc.get("evidence", ""))[:500])
            if status == "supported":
                if not url:
                    claim.status = "unverifiable"
                    issues.append(f"Claim marked supported without a source: {text!r}")
                elif str(url).rstrip("/") not in known_urls:
                    claim.status = "unverifiable"
                    issues.append(
                        f"Claim cites a URL that is not in the recorded research "
                        f"(possible fabricated source): {url}"
                    )
            elif status == "unsupported":
                issues.append(f"Unsupported claim: {text!r}")
            else:
                issues.append(f"Unverifiable claim: {text!r}")
            claims.append(claim)
        if verdict not in {"pass", "fail"}:
            issues.append("Fact-checker gave no clear pass/fail verdict.")
        elif verdict == "fail" and not issues:
            issues.append(str(data.get("summary") or "Fact-checker failed the draft.")[:500])

    if not sources:
        issues.append("No research sources were recorded for this draft.")
    for n in find_unsupported_numbers(draft, sources):
        issues.append(f"Number '{n}' does not appear in any research source (possible invented statistic).")
    for u in find_unknown_urls(draft, sources):
        issues.append(f"Draft links to a URL that was not part of the research: {u}")

    issues = list(dict.fromkeys(issues))
    passed = verdict == "pass" and not issues
    return FactCheckReport(passed=passed, claims=claims, issues=issues,
                           checked_hash=content_hash(draft))
