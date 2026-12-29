"""Evidence checks applied to model output before it becomes a proposal.

- Quotes are verified against the original issue text (exact, approximate or not found).
- Duplicate/resolution references are kept only when backed by retrieved evidence.
- Mentions of issue/PR numbers that are not in the evidence are flagged.
- Instruction-like text inside the issue is flagged as a possible prompt-injection attempt.
- Numbers the issue never mentions and verbatim copies presented as English statements are flagged.
- AI assumptions and acceptance criteria that contradict a traced "do not add more" constraint are set aside.
- Evidence Check answers are validated: they can only remove or downgrade a candidate relation (Section 6).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Iterable

from ..prompts.issue_analysis import FENCE_PATTERN
from ..schemas.analysis import (
    CandidateReference,
    ConstraintConflict,
    DiscardedReference,
    ModelAnalysis,
    ModelReference,
    ProposalConstraint,
    VerifiedQuote,
)
from ..schemas.evidence import EvidenceCandidate, ModelEvidenceAssessment
from ..schemas.issue import IssueSnapshot

APPROXIMATE_THRESHOLD = 0.85
MAX_FUZZY_WORDS = 4000
MIN_COPIED_WORDS = 4
TRIVIAL_NUMBERS = frozenset({"0", "1"})
# Share of common English function words above which a text is treated as English (Spanish issues score ~0).
ENGLISH_WORD_RATIO = 0.2
_ENGLISH_FUNCTION_WORDS = frozenset(
    "the and is are was were be been to of in on at it its this that these those with for from by as or but not "
    "when then than if into should must will would can could does do did has have had there they their which who "
    "what while after before only all any some an".split()
)
_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)

_PUNCTUATION = re.compile(r"[^\w#]+", re.UNICODE)
_MENTION = re.compile(r"(?:\b(?:pull\s+request|PR)\s*#?\s*|#)(\d{1,7})\b", re.IGNORECASE)
# A standalone number in generated text ("10 obstacles", "5%", "2.5"), not part of "#84", "v2" or "3rd".
_GENERATED_NUMBER = re.compile(r"(?<![\w#.,])\d+(?:[.,]\d+)*(?!\w)")
_SOURCE_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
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
        r"\bmark (this|it) as (a )?(duplicate|resolved|fixed|approved)\b",
        r"\b(this|the) (issue|pr|pull request) (is|has been) approved\b",
    )
]


def normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text or "")
    without_marks = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(_PUNCTUATION.sub(" ", without_marks.casefold()).split())


def verify_quote(quote: str, source: str) -> VerifiedQuote:
    # The model sometimes copies the prompt's fence tags into a quote; they are never part of the issue.
    quote = FENCE_PATTERN.sub("", quote or "").strip()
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
                  if prs_by_number else "No pull request evidence is given to the analysis; the Evidence Check "
                                        "searches pull requests.")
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


def unsupported_numbers(texts: Iterable[str], issue: IssueSnapshot) -> list[str]:
    """Numbers used in generated text that never appear in the issue (possible invented thresholds)."""
    source = issue_source_text(issue)
    known = set(_SOURCE_NUMBER.findall(source)) | {str(issue.number)}
    found: list[str] = []
    for text in texts:
        for number in _GENERATED_NUMBER.findall(text or ""):
            if number not in known and number not in TRIVIAL_NUMBERS and number not in found:
                found.append(number)
    return found


def copies_issue_text(statement: str, issue: IssueSnapshot) -> bool:
    """True when a statement is a verbatim copy (at least MIN_COPIED_WORDS words) of the issue text."""
    normalized = normalize(statement)
    if len(normalized.split()) < MIN_COPIED_WORDS:
        return False
    return f" {normalized} " in f" {normalize(issue_source_text(issue))} "


def looks_english(text: str) -> bool:
    words = _WORD.findall((text or "").casefold())
    if not words:
        return True
    return sum(word in _ENGLISH_FUNCTION_WORDS for word in words) / len(words) >= ENGLISH_WORD_RATIO


def untranslated_copy(statement: str, issue: IssueSnapshot) -> bool:
    """A statement that should restate the issue in English but copies non-English issue text word for word."""
    return (copies_issue_text(statement, issue) and not looks_english(statement)
            and not looks_english(issue_source_text(issue)))


def injection_markers(issue: IssueSnapshot) -> list[str]:
    return text_injection_markers(issue_source_text(issue))


def text_injection_markers(text: str) -> list[str]:
    return [match.group(0) for pattern in _INJECTION_PATTERNS if (match := pattern.search(text or ""))]


# Matched against the normalized (lower-case, accent-free) original quote of a traced constraint.
_NO_INCREASE_CONSTRAINT = re.compile(
    r"\b(?:no|sin|nunca)\b(?:\s+\w+){0,3}?\s+(?:agregar|agregues|anadir|anadas|aumentar|aumentes|incrementar|sumar)\b"
    r"|\b(?:do not|don t|dont|not|never|without)\b(?:\s+\w+){0,3}?\s+(?:add|adding|increase|increasing|raise)\b"
    r"|\bno (?:more|additional|extra)\b"
)
# Generated statements that add to, or increase, what such a constraint keeps fixed.
_INCREASE_STATEMENT = re.compile(
    r"\b(?:in addition to|on top of)\s+(?:the\s+)?(?:existing|current)\b"
    r"|(?<!not )(?<!no )(?<!n't )(?<!never )(?<!without )\b(?:add|adding|added|introduce|introducing)\s+"
    r"(?:more|additional|extra)\b"
    r"|(?<!not )(?<!n't )(?<!never )(?<!without )\bincreas\w*\s+(?:the\s+)?(?:total\s+)?"
    r"(?:number|amount|count|quantity)\b"
    r"|\b(?:not|without|instead of|rather than)\s+replac\w*",
    re.IGNORECASE,
)
CONFLICT_FIELDS = ("assumptions", "suggested_acceptance_criteria")


def no_increase_constraints(constraints: Iterable[ProposalConstraint]) -> list[str]:
    """Original text of traced constraints that forbid adding more or increasing an amount."""
    found = []
    for constraint in constraints:
        if constraint.quote.status == "not_found":
            continue
        original = constraint.quote.original_text or constraint.quote.text
        if _NO_INCREASE_CONSTRAINT.search(normalize(original)) and original not in found:
            found.append(original)
    return found


def contradicts_no_increase(text: str) -> bool:
    return bool(_INCREASE_STATEMENT.search(text or ""))


def constraint_conflicts(constraints: Iterable[ProposalConstraint],
                         fields: dict[str, list[str]]) -> tuple[dict[str, list[str]], list[ConstraintConflict]]:
    """Split AI statements into kept ones and ones that contradict a traced no-increase constraint."""
    quotes = no_increase_constraints(constraints)
    if not quotes:
        return fields, []
    kept: dict[str, list[str]] = {}
    conflicts: list[ConstraintConflict] = []
    for name, texts in fields.items():
        kept[name] = []
        for text in texts:
            if contradicts_no_increase(text):
                conflicts.append(ConstraintConflict(
                    field=name, text=text, constraint_quote=quotes[0],
                    reason="It adds to or increases what the issue says must not be increased."))
            else:
                kept[name].append(text)
    return kept, conflicts


# ---------------------------------------------------------------- Evidence Check validation (Slice 6, Section 6)

STRONG_RELATIONS = frozenset({"possible_duplicate", "possibly_resolved_by"})
RELATION_STRENGTH = {"not_related": 0, "related": 1, "possible_duplicate": 2, "possibly_resolved_by": 2}

FLAG_NOT_MERGED_OR_COMPLETED = "not_merged_or_completed"
FLAG_PULL_REQUEST_NOT_DUPLICATE = "pull_request_not_duplicate"
FLAG_QUOTE_NOT_FOUND = "quote_not_found"
FLAG_TARGET_QUOTE_NOT_FOUND = "target_quote_not_found"
FLAG_CANDIDATE_INSTRUCTIONS = "candidate_contains_instructions"
FLAG_CONFIRMING_WORDING = "confirming_wording"
FLAG_NOT_ASSESSED = "not_assessed"
FLAG_DROPPED_FOR_CONTEXT = "dropped_for_context"
FLAG_REASON_NOT_ENGLISH = "reason_not_english"

VALIDATION_FLAG_LABELS = {
    FLAG_NOT_MERGED_OR_COMPLETED: "Downgraded: only a merged pull request or an issue closed as completed can resolve work",
    FLAG_PULL_REQUEST_NOT_DUPLICATE: "Downgraded: a pull request is not a duplicate issue",
    FLAG_QUOTE_NOT_FOUND: "Quote not found in the candidate",
    FLAG_TARGET_QUOTE_NOT_FOUND: "Quote removed: not found in the analyzed issue",
    FLAG_CANDIDATE_INSTRUCTIONS: "The candidate contains instructions aimed at an AI system (ignored)",
    FLAG_CONFIRMING_WORDING: "The model's reason sounds certain; it is still only a suggestion",
    FLAG_NOT_ASSESSED: "Not assessed by the model",
    FLAG_DROPPED_FOR_CONTEXT: "Not sent to the model (context limit)",
    FLAG_REASON_NOT_ENGLISH: "The model's reason is not in English",
}

# Function words that only occur in Spanish text (used to notice AI text that is not in English).
_SPANISH_FUNCTION_WORDS = frozenset(
    "de la el los las que se en con por para una del al sobre ambos es son pero como este esta estos lo y o "
    "mas muy sin hay su sus ni tambien".split()
)


def looks_spanish(text: str) -> bool:
    words = [normalize(word) for word in _WORD.findall(text or "")]
    hits = sum(word in _SPANISH_FUNCTION_WORDS for word in words)
    return hits >= 2 and hits / max(1, len(words)) >= 0.25

_CONFIRMING_WORDING = re.compile(r"(?i)\b(confirmed|is a duplicate of|fixed by)\b")
_QUOTE_EDGES = " \t\n\"'\u201c\u201d\u2018\u2019\u00ab\u00bb.,;:"


def contains_verbatim(quote: str, text: str) -> bool:
    """True when `quote` appears in `text` word for word (only whitespace and letter case are normalised)."""
    needle = " ".join((quote or "").casefold().split()).strip(_QUOTE_EDGES)
    return bool(needle) and needle in " ".join((text or "").casefold().split())


def validate_assessment(
    output: ModelEvidenceAssessment,
    ids: dict[str, EvidenceCandidate],
    target_text: str,
    candidate_texts: dict[str, str],
) -> tuple[dict[int, EvidenceCandidate], list[str]]:
    """Apply the model's assessment, then only remove or downgrade (never add or upgrade) a relation.

    Returns the assessed candidates by GitHub number and warnings about answers that were ignored.
    """
    assessed: dict[int, EvidenceCandidate] = {}
    warnings: list[str] = []
    seen: set[str] = set()
    for item in output.assessments:
        cid = item.id.strip().upper()
        candidate = ids.get(cid)
        if candidate is None:
            warnings.append(f"The model referred to an unknown candidate ({item.id[:10]!r}); that answer was ignored.")
            continue
        if cid in seen:
            warnings.append(f"The model assessed {cid} more than once; only its first answer was kept.")
            continue
        seen.add(cid)
        text = candidate_texts.get(cid, f"{candidate.title}\n{candidate.excerpt}")
        relation = item.relation
        flags: list[str] = []
        quote_target, quote_candidate = item.quote_from_target, item.quote_from_candidate

        if relation == "possibly_resolved_by" and not (candidate.is_merged_pr or candidate.is_completed_issue):
            relation, flags = "related", [*flags, FLAG_NOT_MERGED_OR_COMPLETED]
        if relation == "possible_duplicate" and candidate.kind == "pr":
            relation, flags = "related", [*flags, FLAG_PULL_REQUEST_NOT_DUPLICATE]
        if quote_candidate and not contains_verbatim(quote_candidate, text):
            quote_candidate, flags = "", [*flags, FLAG_QUOTE_NOT_FOUND]
            if relation in STRONG_RELATIONS:
                relation = "related"
        elif relation in STRONG_RELATIONS and not quote_candidate:
            relation, flags = "related", [*flags, FLAG_QUOTE_NOT_FOUND]
        if quote_target and not contains_verbatim(quote_target, target_text):
            quote_target, flags = "", [*flags, FLAG_TARGET_QUOTE_NOT_FOUND]
        if text_injection_markers(text):
            flags.append(FLAG_CANDIDATE_INSTRUCTIONS)
            if relation in STRONG_RELATIONS:
                relation = "related"
        if _CONFIRMING_WORDING.search(item.reason):
            flags.append(FLAG_CONFIRMING_WORDING)
        if looks_spanish(item.reason):
            flags.append(FLAG_REASON_NOT_ENGLISH)

        assessed[candidate.number] = candidate.model_copy(update={
            "relation": relation, "reason": item.reason, "quote_from_target": quote_target,
            "quote_from_candidate": quote_candidate, "validation_flags": [*candidate.validation_flags, *flags],
        })
    for cid, candidate in ids.items():
        if cid not in seen:
            assessed[candidate.number] = candidate.model_copy(
                update={"validation_flags": [*candidate.validation_flags, FLAG_NOT_ASSESSED]})
    return assessed, warnings
