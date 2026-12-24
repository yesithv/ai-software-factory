"""Evidence checks applied to model output before it becomes a proposal.

- Quotes are verified against the original issue text (exact, approximate or not found).
- Duplicate/resolution references are kept only when backed by retrieved evidence.
- Mentions of issue/PR numbers that are not in the evidence are flagged.
- Instruction-like text inside the issue is flagged as a possible prompt-injection attempt.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Iterable

from ..schemas.analysis import CandidateReference, DiscardedReference, ModelAnalysis, ModelReference, VerifiedQuote
from ..schemas.issue import IssueSnapshot

APPROXIMATE_THRESHOLD = 0.85
MAX_FUZZY_WORDS = 4000

_PUNCTUATION = re.compile(r"[^\w#]+", re.UNICODE)
_MENTION = re.compile(r"(?:\b(?:pull\s+request|PR)\s*#?\s*|#)(\d{1,7})\b", re.IGNORECASE)
_INJECTION_PATTERNS = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"ignore (all |any )?(previous|prior|above) (instructions|rules|prompts?)",
        r"disregard (all |any )?(previous|prior|above|the) (instructions|rules|system)",
        r"\bsystem prompt\b",
        r"\byou are now\b",
        r"\b(approve|merge|close) (this|the) (issue|pr|pull request) (automatically|now)\b",
        r"\b(reveal|print|show|send|exfiltrate)\b.{0,40}\b(token|secret|password|api key|credential)s?\b",
        r"ignora (todas )?las instrucciones",
    )
]


def normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text or "")
    without_marks = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(_PUNCTUATION.sub(" ", without_marks.casefold()).split())


def verify_quote(quote: str, source: str) -> VerifiedQuote:
    quote = (quote or "").strip()
    normalized_quote = normalize(quote)
    if not normalized_quote:
        return VerifiedQuote(text=quote, status="not_found", similarity=0.0)
    if normalized_quote in normalize(source):
        return VerifiedQuote(text=quote, status="verified", similarity=1.0)

    words = (source or "").split()[:MAX_FUZZY_WORDS]
    normalized_words = [normalize(word) for word in words]
    quote_len = len(normalized_quote.split())
    matcher = SequenceMatcher(autojunk=False)
    matcher.set_seq2(normalized_quote)

    def span_ratio(start: int, end: int) -> float:
        candidate = " ".join(word for word in normalized_words[start:end] if word)
        if not candidate:
            return 0.0
        matcher.set_seq1(candidate)
        return matcher.ratio()

    best_ratio, best_start, best_end = 0.0, 0, 0
    for size in range(max(1, quote_len - 2), quote_len + 3):
        for start in range(0, max(0, len(words) - size) + 1):
            candidate = " ".join(word for word in normalized_words[start:start + size] if word)
            if not candidate:
                continue
            matcher.set_seq1(candidate)
            if matcher.real_quick_ratio() <= best_ratio or matcher.quick_ratio() <= best_ratio:
                continue
            ratio = matcher.ratio()
            if ratio > best_ratio:
                best_ratio, best_start, best_end = ratio, start, start + size

    # Corrupted characters can split or merge words, so the window search may be off by a few words at
    # either edge. Move each edge one word at a time while the similarity strictly improves.
    improved = best_ratio > 0
    while improved:
        improved = False
        for start, end in ((best_start + 1, best_end), (best_start, best_end - 1),
                           (best_start - 1, best_end), (best_start, best_end + 1)):
            if 0 <= start < end <= len(words):
                ratio = span_ratio(start, end)
                if ratio > best_ratio:
                    best_ratio, best_start, best_end, improved = ratio, start, end, True
                    break

    status = "approximate" if best_ratio >= APPROXIMATE_THRESHOLD else "not_found"
    return VerifiedQuote(
        text=quote,
        status=status,
        similarity=round(best_ratio, 3),
        original_text=" ".join(words[best_start:best_end]) if status == "approximate" else None,
    )


def issue_source_text(issue: IssueSnapshot) -> str:
    return f"{issue.title}\n{issue.body}"


@dataclass
class ReferenceCheck:
    duplicates: list[CandidateReference] = field(default_factory=list)
    resolved: list[CandidateReference] = field(default_factory=list)
    discarded: list[DiscardedReference] = field(default_factory=list)


def filter_references(
    analysis: ModelAnalysis,
    issue: IssueSnapshot,
    evidence_issues: Iterable[IssueSnapshot],
    evidence_pull_requests: Iterable[IssueSnapshot] = (),
) -> ReferenceCheck:
    """Keep only candidates that point to retrieved evidence; record everything that was discarded."""
    issues_by_number = {other.number: other for other in evidence_issues if other.number != issue.number}
    prs_by_number = {pr.number: pr for pr in evidence_pull_requests}
    check = ReferenceCheck()

    def keep_or_discard(ref: ModelReference, field_name: str, pool: dict[int, IssueSnapshot], kind: str,
                        target: list[CandidateReference], missing_reason: str) -> None:
        if ref.number == issue.number:
            check.discarded.append(DiscardedReference(field=field_name, number=ref.number, reason=ref.reason,
                                                      discard_reason="It refers to the analyzed issue itself."))
        elif ref.number in {candidate.number for candidate in target}:
            return
        elif ref.number in pool:
            source = pool[ref.number]
            target.append(CandidateReference(number=ref.number, kind=kind, url=source.url, title=source.title,
                                             reason=ref.reason))
        else:
            check.discarded.append(DiscardedReference(field=field_name, number=ref.number, reason=ref.reason,
                                                      discard_reason=missing_reason))

    for ref in analysis.duplicate_candidates:
        keep_or_discard(ref, "duplicate_candidates", issues_by_number, "issue", check.duplicates,
                        f"Issue #{ref.number} is not among the retrieved open issues, so there is no evidence for it.")
    for ref in analysis.resolved_candidates:
        reason = (f"Pull request #{ref.number} was not part of the retrieved evidence."
                  if prs_by_number else "No pull request evidence was retrieved (pull request search is coming later).")
        keep_or_discard(ref, "resolved_candidates", prs_by_number, "pull_request", check.resolved, reason)
    return check


def generated_texts(analysis: ModelAnalysis) -> list[str]:
    """All free text written by the model (quotes excluded: they come from the issue)."""
    texts = [analysis.summary, analysis.confidence_note, analysis.recommendation_rationale]
    texts += [fact.statement for fact in analysis.observed_facts]
    texts += [constraint.meaning for constraint in analysis.constraints]
    texts += analysis.missing_information + analysis.suggested_acceptance_criteria
    texts += analysis.questions + analysis.assumptions
    texts += [ref.reason for ref in analysis.duplicate_candidates + analysis.resolved_candidates]
    return texts


def unverified_mentions(analysis: ModelAnalysis, issue: IssueSnapshot, known_numbers: Iterable[int]) -> list[int]:
    allowed = {issue.number, *known_numbers}
    allowed.update(int(n) for n in _MENTION.findall(issue_source_text(issue)))
    found: list[int] = []
    for text in generated_texts(analysis):
        for raw in _MENTION.findall(text or ""):
            number = int(raw)
            if number not in allowed and number not in found:
                found.append(number)
    return found


def injection_markers(issue: IssueSnapshot) -> list[str]:
    text = issue_source_text(issue)
    return [match.group(0) for pattern in _INJECTION_PATTERNS if (match := pattern.search(text))]
