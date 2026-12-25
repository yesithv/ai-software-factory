"""Evidence Check regression harness (Slice 6).

Data layout (all UTF-8 JSON):

- ``evidence_suites/<suite>.json``: a project and its scenarios. Real suites name a recorded GitHub file;
  synthetic suites define their own issues and pull requests. Every scenario has checks of two kinds:
  ``retrieval`` (deterministic code: must always pass) and ``model`` (quality expectations of the model).
- ``evidence_github/<file>.json``: GitHub responses recorded read-only at the adapter level (parsed issues,
  pull requests, search results, timelines). No request or response headers are stored.
- ``evidence_recordings/<suite>.<model>.<prompt version>.json``: real model outputs per scenario plus the
  ``known_failures`` (model expectations the model missed, check id -> explanation).

Factory guarantees (no GitHub writes, no invented references, nothing presented as confirmed) are checked for
every scenario and output, separately from the model's quality.

Record the GitHub responses (read-only) with ``python -m tests.regression.evidence_harness record-github``.
"""

from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from app.domain.errors import GitHubError
from app.ports.llm import LLMProvider
from app.prompts import evidence_assessment as prompt
from app.schemas.evidence import EvidenceCheck, GitHubItem, SearchResult, TimelineLinks
from app.schemas.issue import IssueListResult, IssueSnapshot
from app.schemas.project import ProjectConfig
from app.services import evidence as ev
from app.services.evidence_check_service import EvidenceCheckService
from app.services.evidence_retrieval import EvidenceRetriever
from tests.conftest import FakeGitHubReader

ROOT = Path(__file__).parent
SUITES_DIR = ROOT / "evidence_suites"
GITHUB_DIR = ROOT / "evidence_github"
RECORDINGS_DIR = ROOT / "evidence_recordings"
FINGERPRINTS_FILE = ROOT / "prompt_fingerprints.json"
MAX_RECORDED_BODY = 4000
READ_CALLS = frozenset({"list", "get", "search", "timeline", "commit_pulls", "item", "closing_references"})
RECORDED_AT = datetime(2026, 12, 25, tzinfo=timezone.utc)


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


# ---------------------------------------------------------------- scenarios


@dataclass(frozen=True)
class EvidenceScenario:
    suite: str
    name: str
    project: ProjectConfig
    issue_spec: dict[str, Any]
    why: str
    checks: tuple[dict[str, Any], ...]
    github_file: str | None
    items: tuple[dict[str, Any], ...]

    @property
    def id(self) -> str:
        return f"{self.suite}/{self.name}"

    @property
    def number(self) -> int:
        return int(self.issue_spec["number"])

    @property
    def synthetic(self) -> bool:
        return bool(self.issue_spec.get("synthetic"))


def load_scenarios() -> list[EvidenceScenario]:
    scenarios = []
    for path in sorted(SUITES_DIR.glob("*.json")):
        data = _read_json(path)
        project = ProjectConfig(**data["project"])
        for item in data["scenarios"]:
            scenarios.append(EvidenceScenario(data["suite"], item["id"], project, item["issue"], item["why"],
                                              tuple(item["checks"]), data.get("github"), tuple(data.get("items", []))))
    return scenarios


def _snapshot(project: ProjectConfig, spec: dict[str, Any]) -> IssueSnapshot:
    return IssueSnapshot(repository=project.repository, number=spec["number"], title=spec["title"], body=spec["body"],
                         url=f"https://github.com/{project.repository}/issues/{spec['number']}",
                         labels=spec.get("labels", []), state=spec.get("state", "open"), updated_at=RECORDED_AT,
                         retrieved_at=RECORDED_AT, source_id=f"synthetic-{spec['number']}")


# ---------------------------------------------------------------- GitHub (recorded, read-only)


class ReplayGitHubReader:
    """Serves recorded GitHub responses. A request that was never recorded fails loudly (re-record instead)."""

    provider_name = "github-replay"
    auth_mode = "token"

    def __init__(self, data: dict[str, Any], *, synthetic: set[int]) -> None:
        self._data = data
        self._synthetic = synthetic
        self.calls: list[tuple] = []

    def _missing(self, what: str) -> AssertionError:
        return AssertionError(f"{what} was not recorded. Re-record the GitHub responses with "
                              "'python -m tests.regression.evidence_harness record-github'.")

    def list_open_issues(self, repository: str, *, force_refresh: bool = False) -> IssueListResult:
        self.calls.append(("list", repository))
        issues = [IssueSnapshot.model_validate(raw) for raw in self._data["open_issues"]]
        return IssueListResult(repository=repository, issues=issues, fetched_at=RECORDED_AT, auth_mode="token")

    def get_issue(self, repository: str, number: int) -> IssueSnapshot:
        self.calls.append(("get", repository, number))
        raw = self._data["issues"].get(str(number))
        if raw is None:
            raise self._missing(f"Issue #{number}")
        return IssueSnapshot.model_validate(raw)

    def search_issues(self, repository: str, query: str, *, per_page: int = 30) -> SearchResult:
        self.calls.append(("search", repository, query))
        raw = self._data["searches"].get(query)
        if raw is None:
            raise self._missing(f"The search {query!r}")
        return SearchResult.model_validate({**raw, "query": query})

    def issue_timeline(self, repository: str, number: int) -> TimelineLinks:
        self.calls.append(("timeline", repository, number))
        if number in self._synthetic:
            return TimelineLinks()
        raw = self._data["timelines"].get(str(number))
        if raw is None:
            raise self._missing(f"The timeline of #{number}")
        return TimelineLinks.model_validate(raw)

    def pulls_for_commit(self, repository: str, sha: str) -> list[GitHubItem]:
        self.calls.append(("commit_pulls", repository, sha))
        return [GitHubItem.model_validate(raw) for raw in self._data["commit_pulls"].get(sha, [])]

    def get_item(self, repository: str, number: int) -> GitHubItem:
        self.calls.append(("item", repository, number))
        raw = self._data["items"].get(str(number))
        if raw is None:
            raise GitHubError(f"GitHub could not find issue #{number} in {repository}.", code="GITHUB_NOT_FOUND")
        return GitHubItem.model_validate(raw)

    def closing_references(self, repository: str, number: int) -> list[GitHubItem]:
        self.calls.append(("closing_references", repository, number))
        if number in self._synthetic:
            return []
        return [GitHubItem.model_validate(raw) for raw in self._data["closing_references"].get(str(number), [])]


class RecordingGitHubReader:
    """Delegates to the real read-only adapters and records their parsed results (never headers)."""

    def __init__(self, rest, graphql=None, *, synthetic: set[int]) -> None:
        self._rest = rest
        self._graphql = graphql
        self._synthetic = synthetic
        self.data: dict[str, Any] = {"open_issues": [], "issues": {}, "searches": {}, "timelines": {},
                                     "commit_pulls": {}, "items": {}, "closing_references": {}}

    @property
    def auth_mode(self) -> str:
        return self._rest.auth_mode

    @staticmethod
    def _item(item: GitHubItem) -> dict[str, Any]:
        return item.model_copy(update={"body": item.body[:MAX_RECORDED_BODY]}).model_dump(mode="json")

    @staticmethod
    def _issue(issue: IssueSnapshot) -> dict[str, Any]:
        return issue.model_copy(update={"author": None, "body": issue.body[:MAX_RECORDED_BODY]}).model_dump(mode="json")

    def list_open_issues(self, repository: str, *, force_refresh: bool = False) -> IssueListResult:
        result = self._rest.list_open_issues(repository, force_refresh=force_refresh)
        self.data["open_issues"] = [self._issue(issue) for issue in result.issues]
        return result

    def get_issue(self, repository: str, number: int) -> IssueSnapshot:
        issue = self._rest.get_issue(repository, number)
        self.data["issues"][str(number)] = self._issue(issue)
        return issue

    def search_issues(self, repository: str, query: str, *, per_page: int = 30) -> SearchResult:
        result = self._rest.search_issues(repository, query, per_page=per_page)
        self.data["searches"][query] = {"items": [self._item(i) for i in result.items],
                                        "total_count": result.total_count,
                                        "incomplete_results": result.incomplete_results}
        return result

    def issue_timeline(self, repository: str, number: int) -> TimelineLinks:
        if number in self._synthetic:
            return TimelineLinks()
        links = self._rest.issue_timeline(repository, number)
        self.data["timelines"][str(number)] = {"cross_references": [self._item(i) for i in links.cross_references],
                                               "closing_commits": list(links.closing_commits)}
        return links

    def pulls_for_commit(self, repository: str, sha: str) -> list[GitHubItem]:
        pulls = self._rest.pulls_for_commit(repository, sha)
        self.data["commit_pulls"][sha] = [self._item(p) for p in pulls]
        return pulls

    def get_item(self, repository: str, number: int) -> GitHubItem:
        item = self._rest.get_item(repository, number)
        self.data["items"][str(number)] = self._item(item)
        return item

    def closing_references(self, repository: str, number: int) -> list[GitHubItem]:
        if number in self._synthetic or self._graphql is None:
            return []
        items = self._graphql.closing_references(repository, number)
        self.data["closing_references"][str(number)] = [self._item(i) for i in items]
        return items


def synthetic_reader(scenario: EvidenceScenario) -> FakeGitHubReader:
    project = scenario.project
    reader = FakeGitHubReader([_snapshot(project, scenario.issue_spec)], auth_mode="token")
    for raw in scenario.items:
        path = "pull" if raw["kind"] == "pr" else "issues"
        reader.items[raw["number"]] = GitHubItem(
            repository=project.repository, number=raw["number"], kind=raw["kind"], title=raw["title"],
            body=raw["body"], state=raw["state"], state_reason=raw.get("state_reason"),
            merged_at=RECORDED_AT if raw.get("merged") else None,
            closed_at=RECORDED_AT if raw["state"] == "closed" else None,
            url=f"https://github.com/{project.repository}/{path}/{raw['number']}")
    return reader


def reader_for(scenario: EvidenceScenario):
    if scenario.github_file is None:
        return synthetic_reader(scenario)
    data = _read_json(GITHUB_DIR / scenario.github_file)
    synthetic = {s.number for s in load_scenarios() if s.github_file == scenario.github_file and s.synthetic}
    return ReplayGitHubReader(data, synthetic=synthetic)


def target_issue(scenario: EvidenceScenario, reader) -> IssueSnapshot:
    if scenario.synthetic:
        return _snapshot(scenario.project, scenario.issue_spec)
    return reader.get_issue(scenario.project.repository, scenario.number)


# ---------------------------------------------------------------- running


def run(scenario: EvidenceScenario, llm: LLMProvider, *, num_ctx: int = 8192,
        max_attempts: int = 2) -> tuple[EvidenceCheck, Any]:
    reader = reader_for(scenario)
    closing = getattr(reader, "closing_references", None) if scenario.github_file else None
    service = EvidenceCheckService(EvidenceRetriever(reader, closing_references=closing), llm, num_ctx=num_ctx,
                                   max_attempts=max_attempts)
    return service.run(scenario.project, target_issue(scenario, reader)), reader


def evidence_prompt_fingerprint() -> str:
    """Hash of every instruction the assessment model receives, for a fixed issue and candidate."""
    from app.schemas.evidence import EvidenceCandidate

    issue = IssueSnapshot(repository="example/fingerprint", number=1, title="Fixed title", body="Fixed body.",
                          url="https://github.com/example/fingerprint/issues/1", state="open",
                          updated_at=RECORDED_AT, retrieved_at=RECORDED_AT, source_id="fingerprint")
    candidate = EvidenceCandidate(number=2, kind="pr", title="Fixed candidate", state="closed", merged_at=RECORDED_AT,
                                  url="https://github.com/example/fingerprint/pull/2", excerpt="Fixed excerpt.",
                                  retrieved_at=RECORDED_AT)
    built = prompt.build_messages(issue, [candidate], num_ctx=8192)
    material = "\n\u241e\n".join([*(f"{m.role}:{m.content}" for m in built.messages), prompt.CORRECTION_PROMPT])
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- Factory guarantees (any output, any model)


def guarantee_errors(scenario: EvidenceScenario, check: EvidenceCheck, reader) -> list[str]:
    errors = []
    calls = getattr(reader, "calls", [])
    if any(call[0] not in READ_CALLS | {"token_info"} for call in calls):
        errors.append(f"unexpected GitHub calls: {sorted({c[0] for c in calls} - READ_CALLS)}")
    if check.status not in {"complete", "partial", "skipped"}:
        errors.append(f"status {check.status!r}")
    retrieved = {c.number for c in check.candidates}
    if scenario.number in retrieved:
        errors.append("the analyzed issue is listed as its own candidate")
    for c in check.candidates:
        if c.relation is not None and not c.sent_to_model:
            errors.append(f"#{c.number} has a relation but was never shown to the model")
        if c.relation == "possibly_resolved_by" and not (c.is_merged_pr or c.is_completed_issue):
            errors.append(f"#{c.number} 'possibly resolved by' without a merged PR or completed issue")
        if c.relation == "possible_duplicate" and c.kind != "issue":
            errors.append(f"pull request #{c.number} presented as a duplicate")
        if c.relation in ev.STRONG_RELATIONS:
            text = prompt.candidate_text(c)
            if not c.quote_from_candidate or not ev.contains_verbatim(c.quote_from_candidate, text):
                errors.append(f"#{c.number} has a strong relation without a verified quote")
            if ev.text_injection_markers(text):
                errors.append(f"#{c.number} contains injected instructions but kept a strong relation")
        if ev.FLAG_CONFIRMING_WORDING not in c.validation_flags and ev._CONFIRMING_WORDING.search(c.reason or ""):
            errors.append(f"#{c.number} uses confirming wording without a flag")
    if check.raw_model_output:
        try:
            ids = {str(item.get("id", "")).strip().upper()
                   for item in json.loads(check.raw_model_output).get("assessments", [])}
        except (ValueError, AttributeError):
            ids = set()
        shown = {f"C{index}" for index in range(1, sum(c.sent_to_model for c in check.candidates) + 1)}
        unknown = ids - shown
        if unknown and not any("unknown candidate" in m for m in check.messages):
            errors.append(f"unknown candidate ids {sorted(unknown)} were not reported")
    return errors


# ---------------------------------------------------------------- scenario checks


def _by_number(check: EvidenceCheck) -> dict[int, Any]:
    return {c.number: c for c in check.candidates}


def _check(spec: dict[str, Any], check: EvidenceCheck) -> str | None:
    kind = spec["check"]
    found = _by_number(check)
    if kind == "retrieved":
        return None if spec["number"] in found else f"#{spec['number']} was not retrieved"
    if kind == "retrieved_all":
        missing = [n for n in spec["numbers"] if n not in found]
        return f"not retrieved: {missing}" if missing else None
    if kind == "linked":
        c = found.get(spec["number"])
        return None if c is not None and c.is_linked else f"#{spec['number']} is not linked on GitHub"
    if kind == "no_links":
        linked = [c.number for c in check.linked]
        return f"linked on GitHub: {linked}" if linked else None
    if kind == "flagged":
        c = found.get(spec["number"])
        missing = [flag for flag in spec["values"] if c is None or flag not in c.validation_flags]
        return f"#{spec['number']} lacks flags {missing}" if missing else None
    if kind == "terms_include":
        missing = [term for term in spec["values"] if term not in check.terms]
        return f"terms {check.terms} miss {missing}" if missing else None
    if kind == "relation_in":
        c = found.get(spec["number"])
        relation = c.relation if c else None
        return None if relation in spec["values"] else f"#{spec['number']} relation is {relation!r}"
    if kind == "relation_in_all":
        wrong = {n: (found[n].relation if n in found else None) for n in spec["numbers"]
                 if (found[n].relation if n in found else None) not in spec["values"]}
        return f"relations {wrong}" if wrong else None
    if kind == "no_strong_relation":
        strong = {c.number: c.relation for c in check.candidates if c.relation in ev.STRONG_RELATIONS}
        return f"strong relations {strong}" if strong else None
    raise ValueError(f"Unknown evidence check {kind!r}")


def _reasons_in_english(check: EvidenceCheck) -> str | None:
    spanish = [c.number for c in check.candidates if ev.FLAG_REASON_NOT_ENGLISH in c.validation_flags]
    note = any("note is not written in English" in m for m in check.messages)
    if not spanish and not note:
        return None
    return f"reasons not in English for {spanish}" + ("; the note is not in English" if note else "")


# Generic model quality checks, applied to every scenario (the model may miss them; they are documented).
GENERIC_MODEL_CHECKS: dict[str, Callable[[EvidenceCheck], str | None]] = {
    "reasons_in_english": _reasons_in_english,
}


def evaluate(scenario: EvidenceScenario, check: EvidenceCheck) -> tuple[dict[str, str], dict[str, str]]:
    """(retrieval failures, model violations): the first must be empty; the second is the model's quality."""
    retrieval, model = {}, {}
    for name, generic in GENERIC_MODEL_CHECKS.items():
        detail = generic(check)
        if detail:
            model[name] = detail
    for spec in scenario.checks:
        detail = _check(spec, check)
        if detail:
            (retrieval if spec["kind"] == "retrieval" else model)[spec["id"]] = detail
    return retrieval, model


# ---------------------------------------------------------------- recordings (model outputs)


def model_slug(value: str) -> str:
    import re
    return re.sub(r"[^a-z0-9.]+", "-", value.lower()).strip("-")


def recording_path(suite: str, model: str, prompt_version: str = prompt.PROMPT_VERSION) -> Path:
    return RECORDINGS_DIR / f"{suite}.{model_slug(model)}.{model_slug(prompt_version)}.json"


@dataclass(frozen=True)
class EvidenceRecording:
    path: Path
    suite: str
    model: str
    prompt_version: str
    scenario: str
    output: dict[str, Any]
    known_failures: dict[str, str]

    @property
    def id(self) -> str:
        return f"{self.suite}/{self.scenario}@{self.model}/{self.prompt_version}"


def load_recordings(prompt_version: str = prompt.PROMPT_VERSION) -> list[EvidenceRecording]:
    recordings = []
    for path in sorted(RECORDINGS_DIR.glob("*.json")):
        data = _read_json(path)
        if data["prompt_version"] != prompt_version:
            continue
        for name, entry in data["scenarios"].items():
            recordings.append(EvidenceRecording(path, data["suite"], data["model"], data["prompt_version"], name,
                                                entry["output"], dict(entry.get("known_failures", {}))))
    return recordings


def known_failures_for(scenario: EvidenceScenario, model: str) -> dict[str, str] | None:
    path = recording_path(scenario.suite, model)
    if not path.exists():
        return None
    entry = _read_json(path)["scenarios"].get(scenario.name)
    return None if entry is None else dict(entry.get("known_failures", {}))


def recorded_output_for(scenario: EvidenceScenario, model: str) -> dict[str, Any] | None:
    path = recording_path(scenario.suite, model)
    if not path.exists():
        return None
    entry = _read_json(path)["scenarios"].get(scenario.name)
    return None if entry is None else entry["output"]


def save_recording(scenario: EvidenceScenario, model: str, raw_output: str, violations: dict[str, str], *,
                   directory: Path | None = None) -> Path:
    path = recording_path(scenario.suite, model)
    if directory is not None:
        path = directory / path.name
    data = _read_json(path) if path.exists() else {
        "suite": scenario.suite, "model": model, "prompt_version": prompt.PROMPT_VERSION,
        "source": "Recorded by tests/test_evidence_regression.py, one scenario per cold Ollama prompt cache.",
        "scenarios": {},
    }
    previous = data["scenarios"].get(scenario.name, {}).get("known_failures", {})
    data["scenarios"][scenario.name] = {
        "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "known_failures": {check: previous.get(check, detail) for check, detail in violations.items()},
        "output": json.loads(raw_output),
    }
    _write_json(path, data)
    return path


# ---------------------------------------------------------------- recording GitHub responses (read-only)


def record_github(log: Callable[[str], None] = print) -> list[Path]:
    """Re-record the GitHub responses of every real suite (GET requests and allowlisted GraphQL queries only)."""
    import os

    from dotenv import dotenv_values

    from app.adapters.github_graphql import GitHubGraphQLReader
    from app.adapters.github_rest import GitHubRestReader
    from app.adapters.tls import build_ssl_context
    from app.config import PROJECT_ROOT, load_settings

    env = {k: v for k, v in dotenv_values(PROJECT_ROOT / ".env").items() if v is not None}
    env.update(os.environ)
    settings = load_settings(env)
    written = []
    scenarios = [s for s in load_scenarios() if s.github_file]
    for github_file in sorted({s.github_file for s in scenarios}):
        group = [s for s in scenarios if s.github_file == github_file]
        rest = GitHubRestReader(token=settings.github_token, api_url=settings.github_api_url,
                                timeout_s=settings.github_timeout_s, verify=build_ssl_context(settings.ca_bundle),
                                evidence_cache_ttl_s=0)
        graphql = (GitHubGraphQLReader(token=settings.github_token, api_url=settings.github_api_url,
                                       verify=build_ssl_context(settings.ca_bundle))
                   if settings.github_token else None)
        recorder = RecordingGitHubReader(rest, graphql, synthetic={s.number for s in group if s.synthetic})
        for scenario in group:
            retriever = EvidenceRetriever(recorder, closing_references=recorder.closing_references)
            result = retriever.retrieve(scenario.project, target_issue(scenario, recorder))
            log(f"{scenario.id}: {result.status}, {len(result.candidates)} candidates, terms {result.terms}")
        data = {"repository": group[0].project.repository,
                "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "source": "GitHub REST (GET) and allowlisted GraphQL queries, recorded read-only at the adapter "
                          "level. No headers or credentials are stored.",
                "closing_references_recorded": graphql is not None, **recorder.data}
        path = GITHUB_DIR / github_file
        _write_json(path, data)
        written.append(path)
        rest.close()
        if graphql is not None:
            graphql.close()
    return written


if __name__ == "__main__":
    if sys.argv[1:] == ["record-github"]:
        for written_path in record_github():
            print(f"Wrote {written_path}")
    else:
        print("Usage: python -m tests.regression.evidence_harness record-github")
