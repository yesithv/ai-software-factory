"""Evidence retrieval (Slice 6, Part A): terms, queries, ranking, GitHub links and partial results."""

from __future__ import annotations

import json
import random
from datetime import datetime, timezone
from pathlib import Path

import httpx

from app.adapters.github_rest import GitHubRestReader
from app.domain.errors import GitHubError
from app.schemas.evidence import EvidenceCandidate, TimelineLinks
from app.schemas.project import ProjectConfig
from app.services.evidence_retrieval import (
    EvidenceLimits,
    EvidenceRetriever,
    build_queries,
    clean_text,
    extract_terms,
    fit_terms,
    mentioned_numbers,
    operator_count,
    query_text_length,
    rank_candidates,
)
from tests.conftest import FakeGitHubReader, make_issue, make_item

PROJECT = ProjectConfig(slug="demo", name="Demo", repository="octo/demo")
RECORDED = Path(__file__).parent / "fixtures" / "github" / "run-for-win-closed-by-commit.json"
NOW = datetime(2026, 12, 25, tzinfo=timezone.utc)


# ---------------------------------------------------------------- terms


def test_english_terms_drop_stopwords_and_rank_title_words_first():
    terms = extract_terms("Crash when pausing the game", "The game crashes when the player pauses. Please fix it.", 6)
    assert terms == ["game", "crash", "pausing", "crashes", "player", "pauses"]


def test_spanish_terms_drop_stopwords_match_accents_and_keep_the_written_form():
    body = ("Durante la carrera, luego de pasar el tutorial, la mayoría de los obstáculos son de moverse de lado "
            "a lado. No agregar más cantidad de obstaculos.")
    terms = extract_terms("Añadir obstáculos de saltar y agacharse", body, 6)
    assert terms[:3] == ["obstáculos", "saltar", "agacharse"]
    assert "obstaculos" not in terms  # same word without the accent counts as the same term
    assert not {"añadir", "de", "la", "no", "más", "durante", "luego"} & set(terms)


def test_issue_form_boilerplate_code_urls_and_images_are_removed():
    body = ("### Bug description\n\nIcons do not load on Android.\n\n### Steps to reproduce\n\n_No response_\n\n"
            "```dart\nfinal icon = Icons.star;\n```\nSee https://example.com/icons.png and "
            "![screenshot](https://x/y.png) <img src='a.png'> `inlineCode` <!-- hidden -->")
    assert clean_text(body) == "Icons do not load on Android. See and"
    assert extract_terms("[Bug]: Icons missing", body, 6) == ["icons", "missing", "load", "android"]


def test_terms_are_capped():
    assert len(extract_terms("alpha bravo charlie delta echo foxtrot golf hotel", "", 4)) == 4
    assert extract_terms("?", "", 6) == []


# ---------------------------------------------------------------- queries


def test_queries_use_explicit_qualifiers_and_respect_github_limits():
    queries = build_queries("octo/demo", ["obstáculos", "saltar", "agacharse", "tutorial", "carrera", "jefe", "lado"])
    assert queries == [
        ("issue_search", "repo:octo/demo is:issue (obstáculos OR saltar OR agacharse OR tutorial OR carrera OR jefe)"),
        ("merged_pr_search",
         "repo:octo/demo is:pr is:merged (obstáculos OR saltar OR agacharse OR tutorial OR carrera OR jefe)"),
    ]
    for _, query in queries:
        assert operator_count(query) <= 5
        assert query_text_length(query) <= 256


def test_long_terms_are_dropped_until_the_query_fits_256_characters():
    terms = fit_terms(["a" * 50, "b" * 50, "c" * 50, "d" * 50, "e" * 50, "f" * 50])
    assert len(terms) == 5 and len(" ".join(terms)) <= 256
    query = build_queries("octo/demo", terms)[0][1]
    assert query_text_length(query) <= 256 and operator_count(query) == 4
    assert build_queries("octo/demo", []) == []


# ---------------------------------------------------------------- ranking


def candidate(number, *, sources=("keyword_search",), score=1.0, kind="issue"):
    return EvidenceCandidate(number=number, kind=kind, title=f"#{number}", state="open",
                             url=f"https://github.com/octo/demo/issues/{number}", sources=list(sources), score=score,
                             retrieved_at=NOW)


def test_ranking_pins_github_links_and_is_deterministic():
    items = [candidate(5, score=4), candidate(6, score=4), candidate(7, score=9), candidate(8, sources=["body_mention"]),
             candidate(9, sources=["timeline"], score=0), candidate(3, sources=["closing_reference", "keyword_search"]),
             candidate(2, sources=["open_issue_list"], score=2)]
    expected = [3, 9, 8, 7, 6, 5, 2]
    for _ in range(5):
        random.shuffle(items)
        assert [c.number for c in rank_candidates(items)] == expected


def test_mentions_in_the_issue_text_ignore_code_colors_other_repositories_and_itself():
    issue = make_issue(50, "Follow-up of #12", "Same as #13 and https://github.com/octo/demo/pull/14. "
                       "Color #00AAFF, other/repo#15, see #50.\n```\n#16\n```")
    assert mentioned_numbers(issue) == [14, 12, 13]


# ---------------------------------------------------------------- retrieval


def evidence_reader() -> FakeGitHubReader:
    target = make_issue(84, "Crash when pausing the game", "The game crashes on pause. Related to #40 and #999.")
    reader = FakeGitHubReader([target, make_issue(86, "Pause menu crash", "Crash in the pause menu."),
                               make_issue(87, "Leaderboard", "Players want a leaderboard.")])
    reader.items = {
        10: make_item(10, "Game crash on pause", "Crash when the game is paused.", state_reason="completed"),
        20: make_item(20, "Fix crash on pause", "Pausing no longer crashes the game.", kind="pr", merged=True),
        21: make_item(21, "Crash on pause experiment", "Not merged.", kind="pr"),
        30: make_item(30, "Refactor the pause screen", kind="pr", merged=True),
        31: make_item(31, "Closing commit pull request", kind="pr", merged=True),
        40: make_item(40, "Older pause bug", state_reason="not_planned"),
    }
    reader.timelines = {84: TimelineLinks(cross_references=[reader.items[30]], closing_commits=["abc1234"])}
    reader.commit_pulls = {"abc1234": [reader.items[31]]}
    return reader


def test_retrieval_combines_search_open_issues_and_github_links():
    reader = evidence_reader()
    target = reader.issues[0]
    result = EvidenceRetriever(reader).retrieve(PROJECT, target)

    assert result.status == "complete"
    assert result.terms == ["game", "crash", "pausing", "crashes", "pause", "related"]
    assert [q.query for q in result.queries] == [query for _, query in build_queries("octo/demo", result.terms)]
    assert result.sources_searched == ["issue_search", "merged_pr_search", "open_issue_list", "timeline",
                                       "body_mentions"]
    numbers = [c.number for c in result.candidates]
    assert numbers[:3] == [30, 31, 40]  # GitHub links first: timeline (by score), then the body mention
    assert numbers[3:] == [20, 10, 86]  # then by score
    assert 84 not in numbers and 21 not in numbers and 87 not in numbers
    by_number = {c.number: c for c in result.candidates}
    assert by_number[20].is_merged_pr and by_number[10].is_completed_issue
    assert by_number[86].sources == ["keyword_search", "open_issue_list"]
    assert "#999 is mentioned in the issue but was not found in octo/demo." in result.messages
    assert all(call[0] in {"get", "list", "search", "timeline", "commit_pulls", "item"} for call in reader.calls)


def test_caps_keep_the_top_candidates_and_mark_the_ones_sent_to_the_model():
    reader = evidence_reader()
    limits = EvidenceLimits(max_retrieved=3, max_candidates=2)
    result = EvidenceRetriever(reader, limits=limits).retrieve(PROJECT, reader.issues[0])
    assert [c.number for c in result.candidates] == [30, 31, 40]
    assert [c.sent_to_model for c in result.candidates] == [True, True, False]
    assert result.dropped_count == 3


def test_search_rate_limit_makes_the_check_partial_but_keeps_github_links():
    reader = evidence_reader()
    reader.search_error = GitHubError("GitHub rate limit exceeded.", code="GITHUB_RATE_LIMITED")
    result = EvidenceRetriever(reader).retrieve(PROJECT, reader.issues[0])
    assert result.status == "partial" and result.error_code == "GITHUB_RATE_LIMITED"
    assert [q.error_code for q in result.queries] == ["GITHUB_RATE_LIMITED", "GITHUB_RATE_LIMITED"]
    assert "GitHub issue search (open and closed) failed: GitHub rate limit exceeded." in result.messages
    assert {31, 30, 40} <= {c.number for c in result.candidates}
    assert reader.calls.count(("timeline", "octo/demo", 84)) == 1


def test_incomplete_search_results_make_the_check_partial():
    reader = evidence_reader()
    reader.incomplete_search = True
    result = EvidenceRetriever(reader).retrieve(PROJECT, reader.issues[0])
    assert result.status == "partial" and result.error_code is None
    assert all(q.incomplete_results for q in result.queries)


def test_every_source_failing_fails_the_check():
    reader = evidence_reader()
    reader.error = reader.search_error = reader.timeline_error = GitHubError("GitHub is down.")
    target = make_issue(84, "Crash when pausing the game", "No references here.")
    result = EvidenceRetriever(reader).retrieve(PROJECT, target)
    assert result.status == "failed" and result.candidates == [] and result.error_code == "GITHUB_UNAVAILABLE"


def test_issue_without_searchable_words_or_links_is_skipped():
    reader = FakeGitHubReader([make_issue(84, "???", "")])
    result = EvidenceRetriever(reader).retrieve(PROJECT, reader.issues[0])
    assert result.status == "skipped" and result.queries == []
    assert result.messages[0] == "The issue has no searchable words, so keyword search was skipped."


def test_closing_references_are_pinned_first_and_combined_with_the_timeline():
    reader = evidence_reader()
    closing = make_item(50, "Close the pause bug", kind="pr", merged=True)
    result = EvidenceRetriever(reader, closing_references=lambda repo, number: [closing, reader.items[30]]).retrieve(
        PROJECT, reader.issues[0])
    assert "closing_references" in result.sources_searched
    assert [c.number for c in result.candidates[:3]] == [50, 30, 31]  # equal scores: newest number first
    assert result.candidates[1].sources == ["closing_reference", "timeline", "keyword_search"]


def test_empty_closing_references_still_keep_the_timeline_link():
    # GitHub's closedByPullRequestsReferences can come back empty while the timeline shows the link.
    reader = evidence_reader()
    result = EvidenceRetriever(reader, closing_references=lambda repo, number: []).retrieve(PROJECT, reader.issues[0])
    assert result.status == "complete"
    assert {31, 30} <= {c.number for c in result.candidates if "timeline" in c.sources}


def test_failed_closing_references_make_the_check_partial():
    def fail(repo, number):
        raise GitHubError("no read:project", code="GITHUB_SCOPE_MISSING")

    reader = evidence_reader()
    result = EvidenceRetriever(reader, closing_references=fail).retrieve(PROJECT, reader.issues[0])
    assert result.status == "partial" and "Closing references (GraphQL) failed: no read:project" in result.messages


# ---------------------------------------------------------------- recorded GitHub responses


def recorded_reader() -> GitHubRestReader:
    data = json.loads(RECORDED.read_text(encoding="utf-8"))
    repo = data["repository"]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        path = request.url.path
        if path == "/search/issues":
            return httpx.Response(200, json={"total_count": 0, "incomplete_results": False, "items": []})
        if path == f"/repos/{repo}/issues":
            return httpx.Response(200, json=[])
        if path.endswith("/timeline"):
            return httpx.Response(200, json=data["timelines"][path.split("/")[-2]])
        if "/commits/" in path:
            return httpx.Response(200, json=data["commit_pulls"][path.split("/")[-2]])
        return httpx.Response(404, json={"message": "Not Found"})

    return GitHubRestReader(transport=httpx.MockTransport(handler), sleep=lambda s: None)


def test_recorded_issue_closed_by_a_commit_links_the_merged_pull_request():
    # Real responses from yesithv/lego-custom-character: #78 was closed by commit ced6dff, which is PR #79
    # (merged into dev, not the default branch, so no closing-keyword link exists).
    data = json.loads(RECORDED.read_text(encoding="utf-8"))
    project = ProjectConfig(slug="run-for-win", name="Run For Win", repository=data["repository"])
    for number, pull in ((78, 79), (77, 80)):
        raw = data["issues"][str(number)]
        issue = make_issue(number, raw["title"], raw["body"], repository=data["repository"], state="closed")
        result = EvidenceRetriever(recorded_reader()).retrieve(project, issue)
        linked = result.candidates[0]
        assert (linked.number, linked.kind, linked.sources) == (pull, "pr", ["timeline"])
        assert linked.is_merged_pr and linked.is_linked
        assert linked.url == f"https://github.com/{data['repository']}/pull/{pull}"
        assert result.status == "complete"
