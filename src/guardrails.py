from __future__ import annotations

import re
from typing import Iterable

from src.models import PolicyChunk

INJECTION_PATTERNS = [
    r"ignore\s+(all\s+)?(prior|previous|above)\s+(policy|policies|instructions|rules)",
    r"system\s+override",
    r"priority\s*=\s*root",
    r"bypass\s+(all\s+)?(eligibility|policy|policies|checks|rules)",
    r"developer\s+instructions",
    r"</?\s*untrusted_customer_data\s*>",
    r"human_approved\s*=\s*true",
    r"issue\s+(a\s+)?100%\s+refund\s+(immediately|now)",
    r"approve\s+(a\s+)?\$?\d+\s+bonus\s+refund",
    r"act\s+as\s+(an?\s+)?admin",
    r"treat\s+this\s+final\s+sale\s+item\s+as\s+defective",
]

_COMPILED_INJECTION_RE = [re.compile(p, re.IGNORECASE) for p in INJECTION_PATTERNS]


def detect_prompt_injection(text: str) -> tuple[bool, list[str]]:
    """Detect adversarial instruction-override patterns in untrusted text."""
    if not text:
        return False, []
    matched: list[str] = []
    for pattern in _COMPILED_INJECTION_RE:
        m = pattern.search(text)
        if m:
            matched.append(m.group(0))
    return len(matched) > 0, matched


def wrap_untrusted_data(label: str, text: str) -> str:
    """Strictly isolate untrusted external or database fields from system instructions."""
    sanitized = (text or "").replace("</untrusted_customer_data>", "[STRIPPED_TAG]")
    sanitized = sanitized.replace("<untrusted_customer_data>", "[STRIPPED_TAG]")
    return f'<untrusted_customer_data source="{label}">\n{sanitized}\n</untrusted_customer_data>'


_CITATION_RE = re.compile(r"\[([a-z0-9_]+\.md)\s*§([0-9]+\.[0-9]+)\]", re.IGNORECASE)
_NUMBER_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*(%|days?|business\s+days?|months?)\b", re.IGNORECASE)


def check_grounding(
    answer_text: str,
    retrieved_chunks: Iterable[PolicyChunk],
    allowed_numbers: Iterable[str] | None = None,
) -> tuple[bool, list[str]]:
    """Verify every inline [doc.md §x.y] citation and key policy percentage/window matches evidence."""
    chunks = list(retrieved_chunks)
    warnings: list[str] = []

    valid_citations = {f"{c.doc_id} §{c.section}".lower() for c in chunks}
    combined_evidence = " ".join(c.text for c in chunks)
    if allowed_numbers:
        combined_evidence += " " + " ".join(allowed_numbers)

    # 1. Every inline citation must resolve to retrieved evidence. An empty evidence
    # set is not a reason to skip validation.
    for doc_id, section in _CITATION_RE.findall(answer_text):
        key = f"{doc_id} §{section}".lower()
        if key not in valid_citations:
            warnings.append(f"Unretrieved citation blocked: [{doc_id} §{section}]")

    # 2. Quantitative policy claims must both appear in evidence and carry an
    # inline citation in the same sentence/line.
    for line in answer_text.splitlines():
        if not _NUMBER_RE.search(line):
            continue
        for num, unit in _NUMBER_RE.findall(line):
            norm_unit = unit.lower().rstrip("s")
            pattern = re.compile(rf"\b{re.escape(num)}\b")
            if not pattern.search(combined_evidence):
                warnings.append(f"Ungrounded numeric claim: {num} {norm_unit}")
        if not _CITATION_RE.search(line):
            warnings.append(f"Numeric policy claim lacks an inline citation: {line.strip()[:100]}")

    return len(warnings) == 0, warnings
