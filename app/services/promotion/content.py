"""Promotion pull request content (Slice 10): which Issues the commits from the development branch close or reference,
and the title and body of the pull request from the development branch to the stable branch, in English.

Only the Issues the owner ticked get `Closes #N`; untrusted text (Issue titles, commit lines, authors) is neutralized
so it can never add a closing keyword, an @mention or a #reference of its own.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Iterable

from ...schemas.promotion import CompareCommit, PromotionIssue
from ..pull_request.content import FINAL_LINE, MAX_BODY_CHARS, escape_inline, find_closing_keywords

MAX_LISTED_COMMITS = 100
MAX_LINE_CHARS = 200
# A closing keyword in a commit message: GitHub closes that Issue when the commit reaches the default branch.
COMMIT_CLOSING_RE = re.compile(r"\b(close[sd]?|fix(e[sd])?|resolve[sd]?)\s*:?\s+#(\d+)\b", re.IGNORECASE)
# The same keywords with a repository-qualified reference or an Issue URL, which GitHub also honours.
COMMIT_CLOSING_QUALIFIED_RE = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s+(?:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)"
    r"|https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/(\d+))\b", re.IGNORECASE)
# An Issue reference that does not close anything: `(#N)` (the Factory's commit subjects, squash titles) or `Refs #N`.
COMMIT_REFERENCE_RE = re.compile(r"\(#(\d+)\)|\bRefs\s+#(\d+)\b", re.IGNORECASE)
HOW_TO_MERGE = ("Use **Create a merge commit**. Squash or rebase would copy dev's commits onto main with new SHAs and "
                "make the next promotion conflict.")
TRUNCATED_COMMITS = "_The commit list was shortened to keep the description under 60,000 characters._"


def _unique(numbers: Iterable[int]) -> list[int]:
    return list(dict.fromkeys(number for number in numbers if number > 0))


def closing_references(commits: Iterable[CompareCommit], repository: str = "") -> tuple[list[int], list[str]]:
    """What closing keywords in the commit messages close when the commits reach the default branch: Issue numbers of
    `repository` (`Fixes #N`, `Fixes owner/repo#N`, `Fixes https://github.com/owner/repo/issues/N`) and references
    to other repositories (`other/repo#N`), each in commit order."""
    same: list[int] = []
    other: list[str] = []
    for commit in commits:
        same += [int(match.group(3)) for match in COMMIT_CLOSING_RE.finditer(commit.message)]
        for match in COMMIT_CLOSING_QUALIFIED_RE.finditer(commit.message):
            target, number = match.group(1) or match.group(3), int(match.group(2) or match.group(4))
            if target.lower() == repository.lower():
                same.append(number)
            else:
                other.append(f"{target}#{number}")
    return _unique(same), list(dict.fromkeys(other))


def closing_keyword_issues(commits: Iterable[CompareCommit], repository: str = "") -> list[int]:
    """Issues of `repository` that closing keywords in the commit messages will close, in commit order."""
    return closing_references(commits, repository)[0]


def referenced_issues(commits: Iterable[CompareCommit]) -> list[int]:
    """Issues referenced as `(#N)` or `Refs #N` in the commit messages, in commit order."""
    return _unique(int(match.group(1) or match.group(2)) for commit in commits
                   for match in COMMIT_REFERENCE_RE.finditer(commit.message))


def promotion_title(dev_branch: str, stable_branch: str, today: date) -> str:
    return f"Promote {dev_branch} to {stable_branch} ({today.isoformat()})"


def _clip(text: str | None, limit: int = MAX_LINE_CHARS) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _issue_line(prefix: str, issue: PromotionIssue) -> str:
    title = escape_inline(_clip(issue.title)) or "_title not read_"
    return f"- {prefix}#{issue.number} — {title}"


def commit_line(commit: CompareCommit) -> str:
    author = f" — {escape_inline(_clip(commit.author, 60))}" if commit.author else ""
    return f"- `{commit.short_sha}` {escape_inline(_clip(commit.first_line)) or '_no message_'}{author}"


@dataclass(frozen=True)
class PromotionInputs:
    dev_branch: str
    stable_branch: str
    head_sha: str
    total_commits: int
    commits: list[CompareCommit]
    closing: list[PromotionIssue]
    keyword: list[PromotionIssue]
    referenced: list[PromotionIssue]
    today: date


@dataclass
class PromotionContent:
    title: str
    body: str
    closes: list[int]
    listed_commits: int
    truncated: bool = False
    warnings: list[str] = field(default_factory=list)


def build_promotion_content(inputs: PromotionInputs) -> PromotionContent:
    count = inputs.total_commits
    head = [f"Promotes {count} commit{'s' if count != 1 else ''} from `{inputs.dev_branch}` at "
            f"`{inputs.head_sha[:12]}` to `{inputs.stable_branch}`.", "",
            "## Issues closed by this promotion", ""]
    head += [_issue_line("Closes ", issue) for issue in inputs.closing] or ["_None._"]
    head.append("")
    if inputs.keyword:
        head += ["## Issues that commit messages will also close", "",
                 f"Commit messages contain closing keywords for these Issues. GitHub closes them when this pull "
                 f"request is merged into `{inputs.stable_branch}`.", ""]
        head += [_issue_line("", issue) for issue in inputs.keyword]
        head.append("")
    head += ["## Other Issues referenced", ""]
    head += [_issue_line("Refs ", issue) for issue in inputs.referenced] or ["_None._"]
    head += ["", "## Commits", ""]
    tail = ["", "## How to merge", "", HOW_TO_MERGE, "", FINAL_LINE, ""]

    head_text, tail_text = "\n".join(head) + "\n", "\n".join(tail)
    lines = [commit_line(commit) for commit in inputs.commits[:MAX_LISTED_COMMITS]]
    room = MAX_BODY_CHARS - len(head_text) - len(tail_text) - len(TRUNCATED_COMMITS) - 80
    if room < 0:
        raise ValueError("The promotion description would be longer than 60,000 characters even without commits.")
    listed: list[str] = []
    used = 0
    for line in lines:
        if used + len(line) + 1 > room:
            break
        listed.append(line)
        used += len(line) + 1
    truncated = len(listed) < len(lines)
    more = count - len(listed)
    commit_text = "\n".join(listed)
    if more > 0:
        commit_text += ("\n" if listed else "") + f"- … and {more} more"
    if truncated:
        commit_text += "\n\n" + TRUNCATED_COMMITS
    body = head_text + (commit_text or "_None._") + "\n" + tail_text
    title = promotion_title(inputs.dev_branch, inputs.stable_branch, inputs.today)

    closes = [issue.number for issue in inputs.closing]
    if find_closing_keywords(title):
        raise ValueError("The promotion title would contain a closing keyword.")
    # Defense in depth: the body closes exactly the ticked Issues, nothing else.
    if sorted(find_closing_keywords(body)) != sorted(f"Closes #{number}" for number in closes):
        raise ValueError("The promotion description would close other Issues than the ticked ones.")
    return PromotionContent(title=title, body=body, closes=closes, listed_commits=len(listed), truncated=truncated)
