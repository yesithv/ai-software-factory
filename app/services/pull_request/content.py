"""Pull request title, body and commit message (Slice 9), all in English.

Untrusted text (the Issue, the model's proposal and the agent's summary) is neutralized before it reaches GitHub:
no @mentions, no #references and never a closing keyword. Closing the Issue stays the owner's decision, so the
Factory only writes `Refs #<n>`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

from ...schemas.analysis import AnalysisProposal
from ...schemas.development import DevelopmentRecord
from ...schemas.pull_request import PullRequestContent

MAX_BODY_CHARS = 60_000
MAX_ASSUMPTIONS_CHARS = 2_000
MAX_SUBJECT_CHARS = 72
MAX_TITLE_CHARS = 256
MAX_ITEM_CHARS = 400
FINAL_LINE = "Opened by AI Software Factory. Requires human review; the Factory never merges."
TRUNCATION_NOTE = "_The description was truncated to 60,000 characters._"
ZWSP = "\u200b"

_KEYWORDS = r"close|closes|closed|fix|fixes|fixed|resolve|resolves|resolved"
_REPO_PREFIX = r"(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?"
_ISSUE_URL = r"https?://github\.com/[^\s/]+/[^\s/]+/(issues|pull)/(\d+)"
CLOSING_KEYWORD_RE = re.compile(rf"(?i)\b(?:{_KEYWORDS})\b\s*:?\s*(?:{_REPO_PREFIX}#\d+|{_ISSUE_URL})")
_CLOSING_REF_RE = re.compile(rf"(?i)\b({_KEYWORDS})\b(\s*:?\s*)({_REPO_PREFIX})#(\d+)")
_CLOSING_URL_RE = re.compile(rf"(?i)\b({_KEYWORDS})\b(\s*:?\s*){_ISSUE_URL}")
AC_HEADING_RE = re.compile(r"(?i)^\s{0,3}(?:#{1,6}\s*|\*\*|__)?\s*(?:acceptance criteria|criterios de aceptaci[oó]n)"
                           r"\b[^\n]*$")
HEADING_RE = re.compile(r"^\s{0,3}(?:#{1,6}\s+\S|\*\*[^*]+\*\*\s*:?\s*$)")
LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?(.+)$")
ASSUMPTIONS_HEADING_RE = re.compile(
    r"(?i)^\s*(?:#{1,6}\s*|\*\*|__)?\s*(?:agent\s+)?assumptions?\b\s*(?:\*\*|__)?\s*:?\s*(?:\*\*|__)?(.*)$")


def find_closing_keywords(text: str) -> list[str]:
    """Closing keywords followed by an Issue or pull request reference (GitHub would close it)."""
    return [match.group(0) for match in CLOSING_KEYWORD_RE.finditer(text or "")]


def strip_closing_keywords(text: str) -> str:
    """'Fixes #12' becomes 'Fixes issue 12': no reference, so nothing is closed."""
    def reference(match: re.Match[str]) -> str:
        repository = f"{match.group(3)} " if match.group(3) else ""
        return f"{match.group(1)}{match.group(2)}{repository}issue {match.group(4)}"

    def url(match: re.Match[str]) -> str:
        kind = "issue" if match.group(3).lower() == "issues" else "pull request"
        return f"{match.group(1)}{match.group(2)}{kind} {match.group(4)}"

    return _CLOSING_URL_RE.sub(url, _CLOSING_REF_RE.sub(reference, text or ""))


def neutralize(text: str) -> str:
    """Untrusted text for the pull request: no closing keywords, @mentions or #references."""
    text = strip_closing_keywords(text)
    text = re.sub(r"@(?=[A-Za-z0-9])", "@" + ZWSP, text)
    return re.sub(r"#(?=\d)", "#" + ZWSP, text)


def escape_inline(text: str) -> str:
    """One line of untrusted text as plain Markdown (markup characters escaped, HTML not rendered)."""
    text = " ".join((text or "").split())
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = re.sub(r"([\\`*_\[\]|!~])", r"\\\1", text)
    return neutralize(text)


def fenced(text: str) -> str:
    """Untrusted multi-line text as a code block whose fence is longer than any backtick run inside it."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{text}\n{fence}"


def _truncate(text: str, limit: int, suffix: str = "…") -> str:
    return text if len(text) <= limit else text[: max(0, limit - len(suffix))].rstrip() + suffix


def one_line(text: str) -> str:
    return " ".join((text or "").split())


def pr_title(issue_title: str, number: int) -> str:
    suffix = f" (#{number})"
    return _truncate(strip_closing_keywords(one_line(issue_title)), MAX_TITLE_CHARS - len(suffix)) + suffix


def commit_subject(issue_title: str, number: int) -> str:
    """`<Issue title> (#<n>)`, at most 72 characters (the title is shortened, never the reference)."""
    suffix = f" (#{number})"
    return _truncate(strip_closing_keywords(one_line(issue_title)), MAX_SUBJECT_CHARS - len(suffix)) + suffix


def commit_message(issue_title: str, number: int, *, approval_hash: str, run_id: int, diff_sha256: str) -> str:
    return (f"{commit_subject(issue_title, number)}\n\n"
            f"Refs #{number}\n"
            f"Approved proposal: {approval_hash[:12]}\n"
            f"Factory run: #{run_id}\n"
            f"Diff SHA-256: {diff_sha256}\n")


def issue_acceptance_criteria(body: str, *, limit: int = 20) -> list[str]:
    """List items under an 'Acceptance criteria' heading of the Issue body, until the next heading."""
    lines = (body or "").replace("\r\n", "\n").split("\n")
    start = next((index for index, line in enumerate(lines) if AC_HEADING_RE.match(line)), None)
    if start is None:
        return []
    items: list[str] = []
    for line in lines[start + 1:]:
        if HEADING_RE.match(line):
            break
        match = LIST_ITEM_RE.match(line)
        if match:
            items.append(match.group(1).strip())
        elif line.strip() and not items:
            items.append(line.strip())
        if len(items) >= limit:
            break
    return items


def agent_assumptions(summary: str | None) -> tuple[str, bool]:
    """The agent's assumptions: the lines after an 'Assumptions' heading of its final summary. Returns the text and
    whether such a section was found; without one, the end of the summary is used."""
    text = (summary or "").replace("\r\n", "\n").strip()
    if not text:
        return "", False
    lines = text.split("\n")
    for index, line in enumerate(lines):
        match = ASSUMPTIONS_HEADING_RE.match(line)
        if not match:
            continue
        section = [match.group(1).strip()] if match.group(1).strip() else []
        for following in lines[index + 1:]:
            if HEADING_RE.match(following) and not LIST_ITEM_RE.match(following):
                break
            section.append(following)
        found = "\n".join(section).strip()
        if found:
            return found, True
    return text[-MAX_ASSUMPTIONS_CHARS:], False


@dataclass(frozen=True)
class PullRequestInputs:
    issue_number: int
    issue_title: str
    issue_body: str
    proposal: AnalysisProposal
    record: DevelopmentRecord
    run_id: int
    agent_summary: str | None
    approval_comment_url: str | None
    verified_at: datetime | None
    issue_ai_credits: float
    issue_runs: int


def _duration(ms: int) -> str:
    seconds = max(0, round(ms / 1000))
    return f"{seconds // 60} min {seconds % 60} s" if seconds >= 60 else f"{seconds} s"


def build_content(inputs: PullRequestInputs) -> PullRequestContent:
    record = inputs.record
    number = inputs.issue_number
    head: list[str] = ["## Summary", "", escape_inline(inputs.proposal.summary) or "_No summary._", ""]

    head += ["## Acceptance criteria", ""]
    proposal_criteria = inputs.proposal.suggested_acceptance_criteria
    issue_criteria = issue_acceptance_criteria(inputs.issue_body)
    if proposal_criteria:
        head += ["From the approved proposal:", ""]
        head += [f"- {escape_inline(_truncate(item, MAX_ITEM_CHARS))}" for item in proposal_criteria]
        head.append("")
    if issue_criteria:
        head += [f"From Issue #{number}:", ""]
        head += [f"- {escape_inline(_truncate(item, MAX_ITEM_CHARS))}" for item in issue_criteria]
        head.append("")
    if not proposal_criteria and not issue_criteria:
        head += ["_None listed._", ""]

    head += ["## Changed files", ""]
    for item in record.changed_files:
        counts = f"+{item.added} −{item.removed or 0}" if item.added is not None else "binary"
        head.append(f"- `{item.path.replace('`', chr(39))}` — {item.status_label} ({counts})")
    count = len(record.changed_files)
    head += ["", f"{count} file{'s' if count != 1 else ''}, +{record.lines_added} −{record.lines_removed}.", ""]

    head += ["## Checks run by the Factory", ""]
    head += [f"- `{check.name}` — {check.label[0]} ({_duration(check.duration_ms)})" for check in record.checks]
    head += ["", "The Factory ran these checks itself in the worktree after the last agent attempt.", ""]

    assumptions, found = agent_assumptions(inputs.agent_summary)
    head += ["## Agent assumptions", ""]
    if assumptions:
        note = "" if found else "The agent's final summary has no separate assumptions section; its end is shown. "
        head += [f"{note}Untrusted text written by the coding agent:", "",
                 fenced(neutralize(_truncate(assumptions, MAX_ASSUMPTIONS_CHARS, "… (truncated)"))), ""]
    else:
        head += ["_The agent did not report assumptions._", ""]

    verified = inputs.verified_at.strftime("%Y-%m-%d %H:%M UTC") if inputs.verified_at else "not recorded"
    runs = inputs.issue_runs
    tail = ["## Approval", "",
            f"- Approval hash: `{record.approval_hash[:12]}`",
            f"- Approval comment: {inputs.approval_comment_url or 'not recorded'}",
            f"- Verified by the Factory on GitHub: {verified}", "",
            "## Cost", "",
            f"- AI credits for Issue #{number}: {inputs.issue_ai_credits:.2f} "
            f"({runs} development run{'s' if runs != 1 else ''})", "",
            "## Provenance", "",
            f"- Factory run: #{inputs.run_id}",
            f"- Base: `{record.base_branch}` at `{record.base_sha}`",
            f"- Diff SHA-256: `{record.diff_sha256}`", "",
            f"Refs #{number}", "",
            FINAL_LINE]
    head_text = "\n".join(head).rstrip() + "\n\n"
    tail_text = "\n".join(tail) + "\n"
    truncated = len(head_text) + len(tail_text) > MAX_BODY_CHARS
    if truncated:
        room = MAX_BODY_CHARS - len(tail_text) - len(TRUNCATION_NOTE) - 4
        head_text = head_text[:room].rstrip() + "\n\n" + TRUNCATION_NOTE + "\n\n"
    content = PullRequestContent(
        title=pr_title(inputs.issue_title, number), body=head_text + tail_text,
        commit_message=commit_message(inputs.issue_title, number, approval_hash=record.approval_hash,
                                      run_id=inputs.run_id, diff_sha256=record.diff_sha256 or ""),
        truncated=truncated)
    for name, text in (("title", content.title), ("description", content.body),
                       ("commit message", content.commit_message)):
        if find_closing_keywords(text):  # defense in depth: the Factory never asks GitHub to close anything
            raise ValueError(f"The pull request {name} would contain a closing keyword.")
    return content
