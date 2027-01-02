"""Compare a Claude or Copilot model with the recorded llama3.2 outputs, on the same scenarios.

Usage: python -m tests.regression.compare_model [claude|copilot] [model] [--only TEXT] [--output FOLDER]
Example: python -m tests.regression.compare_model claude sonnet

Every scenario of both prompts is one short answer of that CLI, with your own sign-in and without tools. The text of
the scenarios (recorded Run For Win Issues and synthetic ones) is sent to that provider. GitHub responses are the
recorded ones. The baselines are only read: the answers and a report go to a new folder outside the repository.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterator

from app.adapters.cli_llm import CliLLMProvider
from app.config import DEFAULT_OLLAMA_MODEL, PROJECT_ROOT, is_within
from app.domain.errors import FactoryError
from app.ports.llm import LLMProvider
from tests.regression import evidence_harness, harness

TIMEOUT_S = 300.0
# Nothing else can work after one of these, so the rest of the scenarios is not tried.
STOP_CODES = frozenset({"LLM_UNAVAILABLE"})


@dataclass(frozen=True)
class Result:
    scenario: str
    why: str
    seconds: float
    baseline: dict[str, str]
    violations: dict[str, str] = field(default_factory=dict)
    guarantee_errors: tuple[str, ...] = ()
    error: str | None = None
    error_code: str | None = None
    output: str | None = None

    @property
    def fixed(self) -> list[str]:
        return [] if self.error else sorted(set(self.baseline) - set(self.violations))

    @property
    def new(self) -> list[str]:
        return sorted(set(self.violations) - set(self.baseline))


def _analysis(scenario: harness.Scenario, llm: LLMProvider) -> Result:
    started = time.monotonic()
    base = {"scenario": f"analysis {scenario.id}", "why": scenario.why,
            "baseline": harness.known_failures_for(scenario, DEFAULT_OLLAMA_MODEL)}
    try:
        outcome, calls = harness.analyze(scenario, llm)
    except FactoryError as exc:
        return Result(**base, seconds=time.monotonic() - started, error=exc.message, error_code=exc.code)
    return Result(**base, seconds=time.monotonic() - started, violations=harness.evaluate(scenario, outcome),
                  guarantee_errors=tuple(harness.factory_guarantee_errors(scenario, outcome, calls)),
                  output=outcome.raw_output)


def _evidence(scenario: evidence_harness.EvidenceScenario, llm: LLMProvider) -> Result:
    started = time.monotonic()
    base = {"scenario": f"evidence {scenario.id}", "why": scenario.why,
            "baseline": evidence_harness.known_failures_for(scenario, DEFAULT_OLLAMA_MODEL) or {}}
    check, reader = evidence_harness.run(scenario, llm)
    seconds = time.monotonic() - started
    if not check.raw_model_output:
        return Result(**base, seconds=seconds, error=check.error_message or "no answer", error_code=check.error_code)
    retrieval, violations = evidence_harness.evaluate(scenario, check)
    errors = evidence_harness.guarantee_errors(scenario, check, reader)
    return Result(**base, seconds=seconds, violations=violations, output=check.raw_model_output,
                  guarantee_errors=(*errors, *(f"{name}: {detail}" for name, detail in retrieval.items())))


def run(llm: LLMProvider, *, only: str = "") -> Iterator[Result]:
    jobs: list[tuple[str, Callable[[], Result]]] = [
        *((f"analysis {s.id}", lambda s=s: _analysis(s, llm)) for s in harness.all_scenarios()),
        *((f"evidence {s.id}", lambda s=s: _evidence(s, llm)) for s in evidence_harness.load_scenarios())]
    for name, job in jobs:
        if only not in name:
            continue
        result = job()
        yield result
        if result.error_code in STOP_CODES:
            return


def report(results: list[Result], model: str) -> str:
    answered = [r for r in results if r.error is None]
    lines = [f"# {model} compared with {DEFAULT_OLLAMA_MODEL}", "",
             f"- Scenarios answered: {len(answered)} of {len(results)} tried",
             f"- Quality checks missed by {DEFAULT_OLLAMA_MODEL} (recorded): {sum(len(r.baseline) for r in answered)}",
             f"- Quality checks missed by {model}: {sum(len(r.violations) for r in answered)}",
             f"- Factory guarantees broken: {sum(len(r.guarantee_errors) for r in results)}",
             f"- Time: {sum(r.seconds for r in results):.0f} s", "",
             f"| Scenario | {DEFAULT_OLLAMA_MODEL} misses | {model} misses | Seconds |", "|---|---|---|---|"]
    lines += [f"| {r.scenario} | {len(r.baseline)} | {'no answer' if r.error else len(r.violations)} "
              f"| {r.seconds:.0f} |" for r in results]
    for r in results:
        details = [f"- No answer: {r.error}"] if r.error else []
        details += [f"- **Guarantee broken:** {text}" for text in r.guarantee_errors]
        details += [f"- New miss `{name}`: {r.violations[name]}" for name in r.new]
        details += [f"- Also missed `{name}`: {r.violations[name]}" for name in sorted(r.violations) if name in r.baseline]
        details += [f"- Fixed `{name}`" for name in r.fixed]
        if details:
            lines += ["", f"## {r.scenario}", "", r.why, "", *details]
    return "\n".join(lines) + "\n"


def output_folder(value: str | None) -> Path:
    """A new folder outside the repository, so no baseline can ever be replaced."""
    parent = Path(value).resolve() if value else Path(tempfile.gettempdir()).resolve()
    if is_within(parent, PROJECT_ROOT):
        raise SystemExit("Choose an --output folder outside the repository.")
    parent.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=f"factory-compare-{datetime.now():%Y%m%d-%H%M%S}-", dir=parent))


def write(folder: Path, results: list[Result], text: str) -> Path:
    for result in results:
        if result.output:
            name = harness.model_slug(result.scenario)
            (folder / f"{name}.json").write_text(result.output, encoding="utf-8", newline="\n")
    path = folder / "report.md"
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def cli_provider(provider: str, model: str | None) -> CliLLMProvider:
    from app.services.development.agent import CopilotCliRunner
    from app.services.development.claude_agent import ClaudeCodeRunner
    from app.services.development.process import SubprocessRunner

    runner = SubprocessRunner()
    agent = ClaudeCodeRunner(runner, model=model) if provider == "claude" else CopilotCliRunner(runner, model=model)
    return CliLLMProvider(runner, agent, model=model, timeout_s=TIMEOUT_S)


def main(argv: list[str] | None = None, *, llm: LLMProvider | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("provider", nargs="?", choices=("claude", "copilot"), default="claude")
    parser.add_argument("model", nargs="?", help="default: sonnet for Claude, the CLI's default for Copilot")
    parser.add_argument("--only", default="", help="run only the scenarios whose name contains this text")
    parser.add_argument("--output", help="parent folder of the results (default: the temporary folder)")
    options = parser.parse_args(argv)
    folder = output_folder(options.output)
    llm = llm or cli_provider(options.provider, options.model or ("sonnet" if options.provider == "claude" else None))
    health = llm.check_health()
    if not health.ok:
        print(health.message)
        return 1
    results = []
    for result in run(llm, only=options.only):
        results.append(result)
        outcome = f"no answer ({result.error})" if result.error else f"{len(result.violations)} missed"
        print(f"{result.scenario}: {outcome}, {DEFAULT_OLLAMA_MODEL} missed {len(result.baseline)}, "
              f"{result.seconds:.0f} s", flush=True)
    if not results:
        print("No scenario matches --only.")
        return 1
    text = report(results, f"{options.provider} {llm.model}")
    path = write(folder, results, text)
    print(f"\n{text}\nSaved in {path}. The baselines were not changed.")
    return 1 if any(r.error or r.guarantee_errors for r in results) else 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")  # Spanish Issues on a Windows console
    raise SystemExit(main())
