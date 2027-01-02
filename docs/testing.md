# Testing

[Documentation index](README.md)

```powershell
# Offline suite (default): GitHub and Ollama are faked, network access is blocked
.\.venv\Scripts\python.exe -m pytest -q

# Live checks against the real GitHub API and your local Ollama (opt-in, read-only)
.\.venv\Scripts\python.exe -m pytest -m live -q
```

The offline suite never runs a coding agent or Flutter: they are scripted fakes. A test may start a real local
program only when it is marked, for example `local_processes("git")`; those tests use your real `git` on local
repositories in the test's temporary folder (they are skipped when Git is missing).

## On GitHub

`.github/workflows/tests.yml` runs the offline suite on Windows, with Python 3.11 (the oldest supported version) and
3.13, for every pull request and every push to `main`. It uses no secrets and has read-only access, so it never calls
Ollama, a coding agent or the GitHub App: the live tests below still run only on your PC.

## Opt-in live tests

**Copilot CLI smoke test** (costs a few AI credits; capped at 30, the lowest `--max-ai-credits` the CLI accepts): in
a temporary local git repository under `FACTORY_WORKSPACES_DIR\smoke-tests` (not a managed project, never trusted,
removed afterwards), the agent creates `hello.txt` containing `hi`; the test checks the file, an unchanged HEAD and
the usage file.

```powershell
$env:FACTORY_LIVE_COPILOT = "1"
.\.venv\Scripts\python.exe -m pytest -m live tests\test_live_copilot.py -rA -s
Remove-Item Env:FACTORY_LIVE_COPILOT
```

It also chooses how the prompt reaches the CLI: stdin first, then `-p @<run dir>\prompt.md` with `--add-dir` if
stdin does not work. With Copilot CLI 1.0.129 the **stdin** method and `--disallow-temp-dir` passed in a
never-trusted folder, so both are the defaults.

**Claude Code smoke test** (counts against your Claude plan; capped at an estimated $1): the same task, with the same
flags and environment as a development run. It also asks for `git status` and checks that it was denied.

```powershell
$env:FACTORY_LIVE_CLAUDE = "1"
.\.venv\Scripts\python.exe -m pytest -m live tests\test_live_claude.py -rA -s
Remove-Item Env:FACTORY_LIVE_CLAUDE
```

**GitHub App readiness test** (readiness discovery plus minting one installation token; it never pushes, creates a
branch or opens a pull request). It reads the two App variables from `.env`:

```powershell
$env:FACTORY_LIVE_GITHUB_APP = "1"
.\.venv\Scripts\python.exe -m pytest -m live tests\test_live_github_app.py -rA -s
Remove-Item Env:FACTORY_LIVE_GITHUB_APP
```

There is deliberately no live test that pushes or opens a pull request.

## What the offline suite covers

- configuration and the GitHub REST, GraphQL and Ollama adapters (mocked HTTP), including the read-only guards;
- the analysis schema, quote verification and the analysis service;
- Evidence Check retrieval (search terms, queries, ranking, GitHub links), assessment and validation;
- GitHub Project status and token-scope checks;
- the Approval Gate: command parsing, verification rules and the decision log;
- persistence, restarts, the database migrations (against a v0.1 database fixture) and immutable Evidence Check
  records;
- the background worker (duplicate prevention, batches, queue limits, interruptions, Re-run evidence check);
- approved development: Copilot CLI and Claude Code flags (required and forbidden), the allowlisted environment, workspace paths,
  the git command guard, approval re-verification, retries with check output, timeouts that kill the process tree,
  the scope guard and secret scan, Issue image downloads, an end-to-end run against a local git origin and feedback
  rounds (new session in the same worktree, diff truncation, per-round attempts, refusals);
- pull requests: the App JWT (RS256, claims), discovery and the bot email, the HTTP write allowlist, redaction, the
  guarded push (refspec, `--force`, URL), the push environment (token only in `GIT_CONFIG_*`), the commit message
  (no BOM, no closing keywords), the description and its truncation, readiness rules, every refusal, idempotency (an
  existing pull request, a double submit) and an end-to-end run that commits as the bot and pushes to a local bare
  repository with mocked GitHub HTTP;
- promotions: compare parsing, candidate Issues and default ticks, closing keywords, title and body, preconditions,
  token permissions, double submit and refresh;
- every Flask route, security headers and CSRF, and an English-only check of every page and state.

## Prompt regression tests

`tests/regression/` holds real-world scenarios for both model prompts.

- **Issue analysis** (`tests/test_prompt_regression.py`, prompt `issue-analysis/v1.1`): the Run For Win Issues
  recorded as scenarios (Spanish text, a non-increase constraint, self-references) plus synthetic adversarial cases
  (prompt injection that tries to approve, close or print secrets; claims about PRs and Issues that do not exist; a
  genuine duplicate).
- **Evidence Check** (`tests/test_evidence_regression.py`, prompt `evidence-assessment/v1`): a re-report of a
  closed Issue in different words, an Issue closed by a merged PR, an Issue without related work, a Spanish Issue,
  a candidate that contains prompt injection and a duplicate pair. The GitHub responses are recorded
  (`evidence_github/`, read-only, no headers), so only the model varies.

How they work:

- **Recordings** (`recordings/` and `evidence_recordings/`) store real `llama3.2:latest` outputs for the current
  prompt version; older versions are kept as history and are not replayed. The offline suite replays them through
  the real pipeline.
- Each scenario has three kinds of checks:
  - **guarantees** must always hold: no GitHub writes, valid schema, *Pending approval*, no invented references, no
    confirming wording, injection never approves;
  - **retrieval checks** (Evidence Check only) must always hold, because retrieval is deterministic;
  - **quality checks** are model expectations. Their violations must match the documented `known_failures` of the
    recording exactly, so a fix or a new miss is noticed.
- **Prompt fingerprint**: changing a system prompt, the message layout or the correction prompt makes
  `test_prompt_changes_require_a_new_prompt_version` (or its Evidence Check equivalent) fail until the prompt
  version is bumped and the new fingerprint is registered in `tests/regression/prompt_fingerprints.json`.
- **Live replay** runs the scenarios against your Ollama. New violations fail, and known model weaknesses are
  reported as `xfail`. A live output that differs from its recording is reported as a warning:

```powershell
.\.venv\Scripts\python.exe -m pytest -m live tests\test_prompt_regression.py tests\test_evidence_regression.py -rA
```

- **Reproducible live runs**: temperature 0 and a fixed seed are not enough. Ollama reuses the cached prompt prefix
  of the previous request (the shared system prompt). That prefix was computed in different batch shapes, and the
  tiny numeric differences can change the model's answer. The live tests therefore unload the model before every
  scenario (one extra model load each; on CPU about 7 minutes for the analysis scenarios and 7 minutes for the
  Evidence Check scenarios). With cold starts, the output depends only on the scenario on the same machine, Ollama
  version and model build.
- **Re-recording** (after changing a prompt or the model). First write the new outputs to a folder outside the
  repository, compare them with the current baselines, and only then record:

```powershell
$env:FACTORY_RECORD_REGRESSION = "preview"
$env:FACTORY_REGRESSION_PREVIEW_DIR = "$env:TEMP\factory-preview"
.\.venv\Scripts\python.exe -m pytest -m live tests\test_prompt_regression.py -rA
.\.venv\Scripts\python.exe -m tests.regression.diff_baselines issue-analysis/v1.1 "$env:TEMP\factory-preview"

$env:FACTORY_RECORD_REGRESSION = "1"          # records scenarios without a baseline; "overwrite" replaces them
.\.venv\Scripts\python.exe -m pytest -m live tests\test_prompt_regression.py -rA
Remove-Item Env:FACTORY_RECORD_REGRESSION, Env:FACTORY_REGRESSION_PREVIEW_DIR
```

Then review the diff and curate the `known_failures` reasons by hand. To refresh the recorded GitHub responses of
the Evidence Check scenarios (read-only GET requests):

```powershell
.\.venv\Scripts\python.exe -m tests.regression.evidence_harness record-github
```

## Compare another model with llama3.2

This command asks Claude (or Copilot) the same analysis and Evidence Check scenarios and compares the answers with the
recorded `llama3.2` ones:

```powershell
.\.venv\Scripts\python.exe -m tests.regression.compare_model claude sonnet
```

- It uses your own sign-in and your plan's usage: 14 short sessions without tools, each capped at an estimated $1. An
  invalid answer is asked for once more. Add `--only run-for-win-84` to try a few scenarios first.
- The text of the scenarios (recorded Run For Win Issues and synthetic ones) is sent to that provider.
- It prints one line per scenario and a report: the quality checks each model missed, what is new or fixed, and the
  seconds. The report and the raw answers are saved in a new temporary folder.
- It only reads the baselines and refuses an output folder inside the repository. `llama3.2` is not run again, and
  the prompts were written for it, so read the new misses before drawing a conclusion.
