"""Evidence retrieval: deterministic, GitHub read-only, no LLM (Slice 6, Part A).

For one analyzed Issue it collects candidate Issues and Pull Requests from:

- keyword search (`GET /search/issues`): open and closed Issues, and merged Pull Requests;
- the already fetched list of open Issues, ranked locally (new Issues the search index has not seen yet);
- GitHub's own links: timeline cross-references, the Pull Requests of closing commits and `#N` mentions
  in the Issue (and, when available, GraphQL closing references).

Search terms
    The title and body are cleaned (code, URLs, images, Markdown and issue-form boilerplate removed) and
    split into words. English and Spanish stopwords are dropped (accent-insensitive). Each remaining word
    gets 3 points if it appears in the title plus 1 point per body occurrence (at most 3). Words are
    ordered by points, then by first appearance, and sent to GitHub as written (lower case, accents kept).

Ranking
    For every search term, a candidate earns 2 points if the term is in its title, otherwise 1 point if
    it is in its body (accent-insensitive, with light plural folding). Candidates linked by GitHub are
    pinned first (closing reference, then timeline, then body mention), then by score, then newest
    number first. The same input always produces the same ranking.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Iterable

from ..domain.errors import FactoryError
from ..logging_setup import get_logger
from ..ports.github import EvidenceReader
from ..schemas.evidence import (
    BODY_MENTIONS,
    CLOSING_REFERENCES,
    OPEN_ISSUE_LIST,
    SEARCH_ISSUES,
    SEARCH_MERGED_PRS,
    SOURCE_ORDER,
    TIMELINE,
    EvidenceCandidate,
    EvidenceQuery,
    GitHubItem,
    RetrievalResult,
)
from ..schemas.issue import IssueSnapshot
from ..schemas.project import ProjectConfig
from . import evidence as ev

log = get_logger("evidence")

# GitHub rejects search text longer than 256 characters (operators and qualifiers excluded) and
# queries with more than five AND/OR/NOT operators, so at most six terms are joined with OR.
MAX_QUERY_TEXT_CHARS = 256
MAX_QUERY_TERMS = 6
MIN_TERM_CHARS = 3
MAX_TERM_CHARS = 40
MAX_CLOSING_COMMITS = 5

SOURCE_LABELS = {
    SEARCH_ISSUES: "GitHub issue search (open and closed)",
    SEARCH_MERGED_PRS: "GitHub merged pull request search",
    OPEN_ISSUE_LIST: "Open issue list",
    TIMELINE: "Issue timeline",
    BODY_MENTIONS: "References in the issue text",
    CLOSING_REFERENCES: "Closing references (GraphQL)",
}

_STOPWORDS_EN = """
a about above after again against all also am an and any are aren as at be because been before being below
between both but by can cannot could couldn did didn do does doesn doing don down during each either etc
few for from further get gets got had has hasn have haven having he her here hers him his how however i if
in into is isn it its itself just let lets like ll me might more most must my no nor not now of off on once
only or other our ours out over own per same see she should shouldn so some such than that the their theirs them
then there these they this those through thus to too under until up upon us use used using very via was
wasn way we were weren what when where whether which while who whom whose why will with within without won
would wouldn yet you your yours
"""
_STOPWORDS_ES = """
a ahora al algo alguna algunas alguno algunos ante antes aqui asi aun aunque bajo bien cada casi como con
contra cual cuales cuando de del desde despues donde dos durante el ella ellas ellos en entonces entre era
eran es esa esas ese eso esos esta estaba estado estan estar estas este esto estos fue fueron ha habia hace
hacen hacer hacia han hasta hay la las le les lo los luego mas me mi mis mismo misma muy nada ni no nos
nosotros o otra otras otro otros para pero poco por porque pues que quien quienes se sea segun ser si sido
sin sino sobre solo son su sus tal tambien tan tanto te tiene tienen todo todos toda todas tu tus un una unas
uno unos usted ustedes vez ya yo
"""
# Generic request words that say nothing about the subject of an Issue (English and Spanish).
_GENERIC_WORDS = """
add adding added please need needs want wants issue issues bug bugs feature features story request requests
problem change changes new
agregar anadir favor necesito necesita quiero queremos debe deberia cambiar cambio nuevo nueva
"""
STOPWORDS = frozenset(ev.normalize(word) for word in (_STOPWORDS_EN + _STOPWORDS_ES + _GENERIC_WORDS).split())

# Issue-form boilerplate (GitHub issue forms render each field label as a "### Label" heading).
FORM_HEADINGS = frozenset(ev.normalize(label) for label in (
    "Bug description", "Describe the bug", "Steps to reproduce", "Expected behavior", "Expected behaviour",
    "Actual behavior", "Platform", "App version", "Version", "Logs and evidence", "Logs", "Screenshots",
    "Additional context", "Problem or opportunity", "Proposed solution", "Player value", "User value",
    "Suggested acceptance criteria", "Acceptance criteria", "Alternatives considered", "User or player",
    "Goal", "Benefit", "Dependencies", "Technical considerations", "Description", "Environment",
))

_FENCED_CODE = re.compile(r"(^|\n)\s*(```|~~~).*?(\n\s*\2[^\n]*|\Z)", re.DOTALL)
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_INLINE_CODE = re.compile(r"`[^`\n]*`")
_MD_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_URL = re.compile(r"\b(?:https?://|www\.)\S+", re.IGNORECASE)
_HTML_TAG = re.compile(r"<[^>\n]+>")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")
_NO_RESPONSE = re.compile(r"(?im)^\s*_no response_\s*$")
_TITLE_PREFIX = re.compile(r"^\s*\[[^\]]{1,30}\]\s*:?\s*")
_MARKDOWN_NOISE = re.compile(r"[*_~>|]+")
_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)
_SAME_REPO_URL = r"https?://github\.com/{repo}/(?:issues|pull)/(\d{{1,7}})"
_HASH_MENTION = re.compile(r"(?<![\w/#&])#(\d{1,7})\b")


# ------------------------------------------------------------------------------------- text and terms


def clean_text(text: str) -> str:
    """Remove code, URLs, images, HTML, Markdown syntax and issue-form boilerplate; keep the prose."""
    text = (text or "").replace("\r\n", "\n")
    text = _FENCED_CODE.sub("\n", text)
    text = _HTML_COMMENT.sub(" ", text)
    text = _INLINE_CODE.sub(" ", text)
    text = _MD_IMAGE.sub(" ", text)
    text = _MD_LINK.sub(r"\1", text)
    text = _URL.sub(" ", text)
    text = _HTML_TAG.sub(" ", text)
    text = _NO_RESPONSE.sub(" ", text)
    lines = []
    for line in text.split("\n"):
        heading = _HEADING.match(line)
        if heading:
            if ev.normalize(heading.group(1)) in FORM_HEADINGS:
                continue
            line = heading.group(1)
        lines.append(_MARKDOWN_NOISE.sub(" ", line))
    return " ".join(" ".join(lines).split())


def clean_title(title: str) -> str:
    """Drop issue-form prefixes such as "[Bug]: "."""
    return clean_text(_TITLE_PREFIX.sub("", title or ""))


def term_key(word: str) -> str:
    """Accent- and case-insensitive key with light plural folding ("Obstáculos" -> "obstaculo")."""
    key = ev.normalize(word).replace(" ", "")
    if len(key) >= 4 and key.endswith("s") and not key.endswith("ss"):
        key = key[:-1]
    return key


def words(text: str) -> list[str]:
    return [word for word in _WORD.findall(text or "") if MIN_TERM_CHARS <= len(word) <= MAX_TERM_CHARS]


def is_stopword(word: str) -> bool:
    return ev.normalize(word) in STOPWORDS


def extract_terms(title: str, body: str, max_terms: int) -> list[str]:
    """Search terms for an Issue, most significant first (see the module docstring for the scoring)."""
    points: dict[str, list] = {}  # key -> [title_hits, body_hits, first_position, word as written]
    position = 0
    for in_title, text in ((True, clean_title(title)), (False, clean_text(body))):
        for word in words(text):
            position += 1
            if is_stopword(word):
                continue
            key = term_key(word)
            entry = points.setdefault(key, [0, 0, position, word.lower()])
            entry[0 if in_title else 1] += 1
    ranked = sorted(points.values(), key=lambda e: (-(3 * bool(e[0]) + min(e[1], 3)), e[2]))
    return [entry[3] for entry in ranked[: max(0, max_terms)]]


# ------------------------------------------------------------------------------------- queries


def fit_terms(terms: Iterable[str]) -> list[str]:
    """Keep the terms GitHub accepts in one query: at most six (five OR operators) within 256 characters."""
    kept = [term for term in terms if term and term.isalpha()][:MAX_QUERY_TERMS]
    while kept and len(" ".join(kept)) > MAX_QUERY_TEXT_CHARS:
        kept.pop()
    return kept


def build_queries(repository: str, terms: Iterable[str]) -> list[tuple[str, str]]:
    """The two default searches: Issues (any state) and merged Pull Requests, each with explicit qualifiers."""
    kept = fit_terms(terms)
    if not kept:
        return []
    group = "(" + " OR ".join(kept) + ")"
    return [
        (SEARCH_ISSUES, f"repo:{repository} is:issue {group}"),
        (SEARCH_MERGED_PRS, f"repo:{repository} is:pr is:merged {group}"),
    ]


def query_text_length(query: str) -> int:
    """Length GitHub counts against the 256-character limit (qualifiers and operators excluded)."""
    text = re.sub(r"\S+:\S+", " ", query)
    text = re.sub(r"\b(?:AND|OR|NOT)\b", " ", text)
    return len(" ".join(text.replace("(", " ").replace(")", " ").split()))


def operator_count(query: str) -> int:
    return len(re.findall(r"\b(?:AND|OR|NOT)\b", query))


# ------------------------------------------------------------------------------------- ranking


def score_candidate(term_keys: Iterable[str], title: str, body: str) -> float:
    title_keys = {term_key(word) for word in words(clean_title(title))}
    body_keys = {term_key(word) for word in words(clean_text(body))}
    return float(sum(2 if key in title_keys else 1 if key in body_keys else 0 for key in term_keys))


def _source_rank(candidate: EvidenceCandidate) -> int:
    return min(SOURCE_ORDER.index(source) for source in candidate.sources)


def rank_candidates(candidates: Iterable[EvidenceCandidate]) -> list[EvidenceCandidate]:
    return sorted(candidates, key=lambda c: (0 if c.is_linked else 1, _source_rank(c) if c.is_linked else 0,
                                             -c.score, -c.number))


def excerpt(body: str, limit: int) -> str:
    text = clean_text(body)
    return text if len(text) <= limit else text[:limit].rstrip() + "\u2026"


def mentioned_numbers(issue: IssueSnapshot) -> list[int]:
    """`#N` references and same-repository Issue/PR URLs written in the Issue (code blocks ignored)."""
    text = _INLINE_CODE.sub(" ", _FENCED_CODE.sub("\n", f"{issue.title}\n{issue.body}"))
    url_pattern = re.compile(_SAME_REPO_URL.format(repo=re.escape(issue.repository)), re.IGNORECASE)
    found: list[int] = []
    for raw in [*url_pattern.findall(text), *_HASH_MENTION.findall(_URL.sub(" ", text))]:
        number = int(raw)
        if number >= 1 and number != issue.number and number not in found:
            found.append(number)
    return found


# ------------------------------------------------------------------------------------- retrieval


@dataclass(frozen=True)
class EvidenceLimits:
    search_terms: int = 6
    max_retrieved: int = 30
    max_candidates: int = 8
    excerpt_chars: int = 600
    max_body_mentions: int = 5


class _Collector:
    def __init__(self, issue: IssueSnapshot, term_keys: list[str], limits: EvidenceLimits, now: datetime) -> None:
        self._issue = issue
        self._term_keys = term_keys
        self._limits = limits
        self._now = now
        self.by_number: dict[int, EvidenceCandidate] = {}

    def add(self, item: GitHubItem, source: str, *, require_score: bool = False) -> None:
        if item.number == self._issue.number or item.repository.lower() != self._issue.repository.lower():
            return
        existing = self.by_number.get(item.number)
        if existing is not None:
            if source not in existing.sources:
                sources = sorted([*existing.sources, source], key=SOURCE_ORDER.index)
                self.by_number[item.number] = existing.model_copy(update={"sources": sources})
            return
        score = score_candidate(self._term_keys, item.title, item.body)
        if require_score and score <= 0:
            return
        self.by_number[item.number] = EvidenceCandidate(
            number=item.number, kind=item.kind, title=item.title, state=item.state,
            state_reason=item.state_reason, merged_at=item.merged_at, closed_at=item.closed_at, url=item.url,
            labels=list(item.labels), excerpt=excerpt(item.body, self._limits.excerpt_chars), sources=[source],
            score=score, retrieved_at=self._now,
        )


class EvidenceRetriever:
    def __init__(self, github: EvidenceReader, *, limits: EvidenceLimits | None = None,
                 closing_references: Callable[[str, int], list[GitHubItem]] | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._github = github
        self._limits = limits or EvidenceLimits()
        self._closing_references = closing_references
        self._clock = clock

    @property
    def limits(self) -> EvidenceLimits:
        return self._limits

    def retrieve(self, project: ProjectConfig, issue: IssueSnapshot, *,
                 open_issues: list[IssueSnapshot] | None = None) -> RetrievalResult:
        started = self._clock()
        now = datetime.now(timezone.utc)
        repository = project.repository
        limits = self._limits
        terms = fit_terms(extract_terms(issue.title, issue.body, limits.search_terms))
        term_keys = list(dict.fromkeys(term_key(term) for term in terms))
        collector = _Collector(issue, term_keys, limits, now)
        queries: list[EvidenceQuery] = []
        sources: list[str] = []
        messages: list[str] = []
        errors: list[FactoryError] = []
        attempted = 0
        partial = False

        def failed(source: str, exc: FactoryError) -> None:
            errors.append(exc)
            messages.append(f"{SOURCE_LABELS[source]} failed: {exc.message}")

        if not terms:
            messages.append("The issue has no searchable words, so keyword search was skipped.")
        for source, query in build_queries(repository, terms):
            sources.append(source)
            attempted += 1
            try:
                # One extra result, because the analyzed Issue itself is excluded from every result.
                result = self._github.search_issues(repository, query, per_page=min(100, limits.max_retrieved + 1))
            except FactoryError as exc:
                queries.append(EvidenceQuery(source=source, query=query, error_code=exc.code))
                failed(source, exc)
                continue
            queries.append(EvidenceQuery(source=source, query=query, total_count=result.total_count,
                                         returned=len(result.items), incomplete_results=result.incomplete_results,
                                         from_cache=result.from_cache))
            if result.incomplete_results:
                partial = True
                messages.append(f"GitHub returned incomplete results for the {SOURCE_LABELS[source].lower()}.")
            for item in result.items:
                if source == SEARCH_MERGED_PRS and not (item.kind == "pr" and item.merged_at):
                    continue
                collector.add(item, "keyword_search")

        if terms:
            sources.append(OPEN_ISSUE_LIST)
            attempted += 1
            try:
                listed = open_issues if open_issues is not None else self._github.list_open_issues(repository).issues
                for other in listed:
                    collector.add(_snapshot_item(other), "open_issue_list", require_score=True)
            except FactoryError as exc:
                failed(OPEN_ISSUE_LIST, exc)

        if self._closing_references is not None:
            sources.append(CLOSING_REFERENCES)
            attempted += 1
            try:
                for item in self._closing_references(repository, issue.number):
                    collector.add(item, "closing_reference")
            except FactoryError as exc:
                failed(CLOSING_REFERENCES, exc)
        else:
            messages.append("Closing references need a GitHub token (GraphQL), so only the issue timeline was used "
                            "for GitHub links.")

        sources.append(TIMELINE)
        attempted += 1
        try:
            links = self._github.issue_timeline(repository, issue.number)
            for item in links.cross_references:
                collector.add(item, "timeline")
            for sha in links.closing_commits[:MAX_CLOSING_COMMITS]:
                for pull in self._github.pulls_for_commit(repository, sha):
                    collector.add(pull, "timeline")
        except FactoryError as exc:
            failed(TIMELINE, exc)

        mentions = mentioned_numbers(issue)
        if mentions:
            sources.append(BODY_MENTIONS)
            attempted += 1
            for number in mentions[: limits.max_body_mentions]:
                try:
                    collector.add(self._github.get_item(repository, number), "body_mention")
                except FactoryError as exc:
                    if exc.code == "GITHUB_NOT_FOUND":
                        messages.append(f"#{number} is mentioned in the issue but was not found in {repository}.")
                    else:
                        failed(BODY_MENTIONS, exc)
                        break
            if len(mentions) > limits.max_body_mentions:
                messages.append(f"Only the first {limits.max_body_mentions} references in the issue text were read.")

        ranked = rank_candidates(collector.by_number.values())
        dropped = max(0, len(ranked) - limits.max_retrieved)
        kept = [candidate.model_copy(update={"sent_to_model": index < limits.max_candidates})
                for index, candidate in enumerate(ranked[: limits.max_retrieved])]

        if attempted and len(errors) >= attempted:
            status = "failed"
        elif errors or partial:
            status = "partial"
        elif not terms and not kept:
            status = "skipped"
        else:
            status = "complete"
        duration_ms = int((self._clock() - started) * 1000)
        log.info("Evidence retrieval for #%d finished: %s", issue.number, status,
                 extra={"project": project.slug, "issue": issue.number, "stage": "retrieval",
                        "candidates": len(kept), "duration_ms": duration_ms,
                        **({"error_code": errors[0].code} if errors else {})})
        return RetrievalResult(
            status=status, terms=terms, queries=queries, sources_searched=sources, candidates=kept,
            messages=messages, error_code=errors[0].code if errors else None, retrieved_at=now,
            duration_ms=duration_ms, dropped_count=dropped,
        )


def _snapshot_item(issue: IssueSnapshot) -> GitHubItem:
    return GitHubItem(repository=issue.repository, number=issue.number, kind="issue", title=issue.title,
                      body=issue.body, state=issue.state, url=issue.url, labels=list(issue.labels))
