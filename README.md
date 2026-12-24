# AI Software Factory

A local-first, human-supervised **AI Software Factory**. It reads real GitHub Issues, analyzes them with a
local LLM (Ollama) and presents a structured **proposal** for a human to review.

**MVP v0.1** implements the first two stages of the target workflow:

```
GitHub Issue → AI analysis → Human approval → Automated development → PR review → Deployment
   (v0.1)        (v0.1)        (v0.2)            (v0.3)                (later)      (later)
```

The Factory is a standalone application. **Run For Win** (`yesithv/lego-custom-character`) is only the first
managed project in [projects.json](projects.json); any repository can be added from the **Projects** page.
Nothing in the code depends on a specific project.

## What v0.1 does and does not do

| Does | Does not (by design) |
|---|---|
| Lists real open Issues of the selected repository (GitHub REST, read-only) | Write to GitHub: no comments, labels, closures, branches or PRs |
| Analyzes one Issue or a bounded batch with Ollama `llama3.2:latest` in the background | Modify repository code or run a coding agent |
| Separates the **original Issue (confirmed)** from **AI proposals (unconfirmed)** | Treat AI output as confirmed requirements |
| Verifies every quoted piece of evidence against the original text | Infer approvals; every proposal stays **Pending approval** |
| Stores projects, issue snapshots, proposals and executions in SQLite | Need any cloud service besides the GitHub API |
| Prevents duplicate runs per issue and bounds batches and the queue | Expose the web server outside `127.0.0.1` |

The analysis proposal contains a summary, classification, observed facts (with verified quotes), original
constraints, missing requirements, suggested acceptance criteria, clarification questions, assumptions,
risks, a test strategy, duplicate and possibly-resolved candidates (only issues present in the evidence
context) and deterministic warnings produced by the Factory itself.

## Requirements (Windows)

| Tool | Version | Notes |
|---|---|---|
| Windows 10/11 | | PowerShell 5.1 or PowerShell 7 |
| Python | 3.11+ (tested with 3.13) | <https://www.python.org/downloads/> (enable the `py` launcher) |
| Ollama | recent | <https://ollama.com/download>, running on `http://127.0.0.1:11434` |
| Model | `llama3.2:latest` | `ollama pull llama3.2` (about 2 GB) |
| Git | optional | only to version the Factory itself |
| GitHub token | optional | anonymous access works for public repositories (60 requests per hour) |

## Setup

Run these commands in PowerShell from the project folder (for example `C:\YesithV\AI-Fatory\ai-software-factory`):

```powershell
# 1. Create a virtual environment and install dependencies (runtime + tests)
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt

# 2. Create your local configuration (never commit .env)
Copy-Item .env.example .env

# 3. Make sure Ollama runs and has the model
ollama pull llama3.2
ollama list          # llama3.2:latest must be listed
```

Optional: add a **read-only** GitHub token to `.env` to get 5,000 requests per hour and access to private
repositories. Use a fine-grained token with *Issues: Read* and *Metadata: Read* only. If you use the GitHub CLI,
you can reuse its token for the current session instead of storing one:

```powershell
$env:GITHUB_TOKEN = (gh auth token)
```

## Run

```powershell
.\.venv\Scripts\python.exe run.py
```

Then open <http://127.0.0.1:5000>. Stop the server with `Ctrl+C`.

The server is [waitress](https://docs.pylonsproject.org/projects/waitress/) (production WSGI server, no Flask
debug mode). It refuses to start if `FACTORY_HOST` is not a loopback address.

**From VS Code:** open the folder, select the `.venv` interpreter (already set in `.vscode/settings.json`)
and press `F5` with the **AI Software Factory** launch configuration.

## Using the Factory

1. **Dashboard**: shows the selected project, GitHub and Ollama connectivity, open issue and run counts, and
   recent executions. Use the **Active project** selector in the sidebar to switch projects (Run For Win is
   the default).
2. **Issues**: real open Issues, with search (text or `#number`), label filter and the latest analysis status.
   - **Analyze** queues one analysis.
   - Select several issues with the checkboxes and use **Analyze selected** for a bounded batch (the project's
     *max batch size*, 5 for Run For Win).
   - Clicking again while an analysis is queued or running does not create a second run.
3. **Issue detail**: on the left, the original Issue from GitHub (**Confirmed source: GitHub**). On the right,
   the **AI analysis**, always badged **AI-generated**, **Proposed** and **Not approved**, with a
   **Pending approval** notice.
   - Each quote shows whether it was found in the issue (*Exact quote*, *Approximate quote* or
     *Not found in the issue*).
   - Warnings explain what the Factory detected (for example numbers not present in the issue).
   - Older analyses stay available as *Superseded* versions.
4. **Executions**: every run with state (*Queued*, *Running*, *Succeeded*, *Failed*, *Interrupted*), progress,
   duration, model, prompt version and the error code and guidance when it failed. Active runs refresh
   automatically.
5. **Settings**: effective configuration (secrets are never shown) and **Test GitHub connection** /
   **Test Ollama connection** buttons.

Approvals happen in GitHub in v0.1: copy what you accept from the proposal into the Issue yourself. The
Factory never publishes anything.

## Configuration

All settings are environment variables, read from `.env` at start-up (real environment variables win).

| Variable | Default | Purpose |
|---|---|---|
| `FACTORY_HOST` | `127.0.0.1` | Bind address; only loopback addresses are accepted |
| `FACTORY_PORT` | `5000` | HTTP port |
| `FACTORY_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `FACTORY_SECRET_KEY` | generated | Session/CSRF key; generated once in `instance\.secret_key` |
| `FACTORY_INSTANCE_PATH` | `.\instance` | SQLite database (`factory.db`), logs and secret key |
| `FACTORY_PROJECTS_FILE` | `.\projects.json` | Seed projects, imported only while the database has no projects |
| `FACTORY_DATABASE_URL` | SQLite in the instance folder | SQLAlchemy URL override |
| `GITHUB_TOKEN` / `GH_TOKEN` | empty | Optional read-only token; anonymous access when empty |
| `GITHUB_API_URL` | `https://api.github.com` | GitHub REST endpoint (https only) |
| `GITHUB_TIMEOUT_SECONDS` | `15` | Timeout per GitHub request |
| `ISSUE_CACHE_TTL_SECONDS` | `60` | In-memory issue list cache; **Refresh** bypasses it |
| `FACTORY_CA_BUNDLE` | empty | Extra root certificate (PEM) for TLS-inspecting networks |
| `OLLAMA_BASE_URL` | `http://127.0.0.1:11434` | Ollama server (must be local unless `OLLAMA_ALLOW_REMOTE=true`) |
| `OLLAMA_MODEL` | `llama3.2:latest` | Model used for Issue Analysis |
| `OLLAMA_TIMEOUT_SECONDS` | `180` | Timeout per model call |
| `OLLAMA_ALLOW_REMOTE` | `false` | Allow a non-local Ollama server (issue text is sent to it) |
| `LLM_MAX_ATTEMPTS` | `2` | Attempts per analysis; the retry asks the model to fix invalid output |
| `FACTORY_QUEUE_CAPACITY` | `50` | Maximum queued analyses |

Projects (repository, branches, stack, description, GitHub Project URL, max batch size up to 20) are managed
on the **Projects** page and stored in SQLite.

## Tests

```powershell
# Offline suite (default): GitHub and Ollama are faked, network access is blocked
.\.venv\Scripts\python.exe -m pytest -q

# Live checks against the real GitHub API and your local Ollama (opt-in, read-only)
.\.venv\Scripts\python.exe -m pytest -m live -q
```

The offline suite covers configuration, the GitHub and Ollama adapters (mocked HTTP), the analysis schema,
evidence verification, the analysis service, persistence and restarts, the background worker (duplicate
prevention, batches, queue limits, interruptions), every Flask route, security headers and CSRF, and an
English-only check of every page and state.

### Prompt regression tests

`tests/regression/` holds real-world scenarios: all open Run For Win issues (Spanish text, a non-increase
constraint, self-references, a near-duplicate) plus synthetic adversarial cases (prompt injection that tries
to approve, close or print secrets; claims about PRs and issues that do not exist; a genuine duplicate).

- **Recordings** (`tests/regression/recordings/`) store real `llama3.2:latest` outputs for the current prompt
  version. The offline suite replays them through the real analysis pipeline. Every Factory guarantee must hold
  (no GitHub writes, valid schema, *Pending approval*, no invented references), and the quality-check
  violations must match the documented `known_failures` of that recording exactly.
- **Prompt fingerprint**: changing the system prompt, the message layout or the correction prompt makes
  `test_prompt_changes_require_a_new_prompt_version` fail until `PROMPT_VERSION` is bumped and the new
  fingerprint is registered in `tests/regression/prompt_fingerprints.json`.
- **Live replay** runs the scenarios against your Ollama. New violations fail, and known model weaknesses are
  reported as `xfail`. A live output that differs from its recording is reported as a warning:

```powershell
.\.venv\Scripts\python.exe -m pytest -m live tests\test_prompt_regression.py -rA
```

- **Reproducible live runs**: temperature 0 and a fixed seed are not enough. Ollama reuses the cached prompt
  prefix of the previous request (the shared system prompt). That prefix was computed in different batch shapes,
  and the tiny numeric differences can change the model's answer. The live test therefore unloads the model
  before every scenario (one extra model load each, about 8 minutes for all 8 scenarios on CPU). With cold
  starts, the output depends only on the scenario on the same machine, Ollama version and model build. For
  example, the cold baseline for #84 is identical to the first analysis made through the UI.
- **Re-recording** (after changing the prompt or model). It only records scenarios without a baseline unless
  you pass `overwrite`. Then review the diff and curate the `known_failures` reasons:

```powershell
$env:FACTORY_RECORD_REGRESSION = "1"          # or "overwrite" to replace existing recordings
.\.venv\Scripts\python.exe -m pytest -m live tests\test_prompt_regression.py -rA
Remove-Item Env:FACTORY_RECORD_REGRESSION
```

## Architecture

A modular monolith with ports and adapters. Providers are interchangeable behind small interfaces.

```
app/
  ports/        Interfaces: GitHubReader (+ future GitHubWriter), LLMProvider, CodingAgentRunner (v0.3)
  adapters/     github_rest.py (read-only REST), ollama.py (local LLM), tls.py (Windows certificate store)
  prompts/      issue_analysis.py: versioned prompt, untrusted-content fencing, JSON schema
  schemas/      Pydantic models: issues, projects, analysis output and stored proposals
  services/     analysis (validation + evidence checks), execution, scheduler + worker, issues, projects, health
  db/           SQLAlchemy 2 + SQLite repositories: projects, issue snapshots, proposals, runs
  domain/       run states and transitions, typed errors with user guidance
  routes/       Flask blueprints: dashboard, projects, issues, executions, settings, JSON polling API
  templates/    Jinja templates (English only), static/ CSS and JS (no inline scripts, strict CSP)
tests/          pytest suite; tests/regression/ holds the prompt regression scenarios and recordings
```

Key design points:

- **Untrusted input**: issue text is fenced as data. The model output is validated with Pydantic. Quotes are
  verified against the original issue. References to issues outside the evidence context are discarded.
  Numbers absent from the issue and untranslated facts produce warnings.
- **Three independent statuses**: run state (execution), analysis status (current or superseded) and
  approval status (always *pending* in v0.1).
- **Traceability**: each proposal stores the issue snapshot it analyzed, the model, the prompt version, the
  raw model output and a content hash.
- **Background work**: one worker thread processes a bounded FIFO queue. Model calls never run inside a web
  request.

### Extension points for the next versions

| Next capability | Where it plugs in |
|---|---|
| v0.2 human approval gate | `approval_status` on proposals plus the content hash. A gate must verify the GitHub actor and the exact proposal version. `GitHubWriter` port for idempotent proposal comments |
| v0.3 automated development | `CodingAgentRunner` port (for example GitHub Copilot CLI in an isolated worktree), triggered only for approved, hash-matched proposals |
| Other LLM providers | Implement `LLMProvider` (`complete_json`, `check_health`) and wire it in `app/container.py` |
| Other code hosts / GitHub CLI | Implement `GitHubReader` and wire it in `app/container.py` |
| New analysis types | New versioned prompt module plus schema, reusing the execution, worker and evidence services |

## Troubleshooting

| Symptom | Fix |
|---|---|
| `GitHub rate limit exceeded` | Wait for the reset time shown, or set a read-only `GITHUB_TOKEN` |
| TLS / certificate error reaching GitHub | Corporate HTTPS inspection: export the root CA as PEM and set `FACTORY_CA_BUNDLE` |
| `Could not connect to Ollama` | Start Ollama (`ollama serve` or the tray app) and use **Settings → Test Ollama connection** |
| `model ... is not installed` | `ollama pull llama3.2` |
| Analysis timed out | Raise `OLLAMA_TIMEOUT_SECONDS`; the first call loads the model and is slower |
| Runs marked *Interrupted* | The server stopped while they were queued or running; analyze the issue again |
| `Configuration error: FACTORY_HOST must be a loopback address` | Use `127.0.0.1` or `localhost` |
| Start from a clean state | Stop the server and delete `instance\factory.db` (projects are re-seeded from `projects.json`) |

Logs: the console, plus JSON lines in `instance\logs\factory.log` (rotated). Tokens are redacted.

## Security notes

- Binds to loopback only, uses a strict Content-Security-Policy, CSRF tokens on every form and Host-header
  validation (DNS rebinding protection).
- Tokens are read from the environment only. They are never stored in SQLite, logs or pages.
- GitHub access is read-only by construction: the REST adapter only sends `GET` requests, and an HTTP hook
  blocks any method other than `GET`/`HEAD` before it leaves the machine.
- Issue content is treated as untrusted. Prompt-injection attempts cannot trigger actions because v0.1 has no
  actions to trigger, and the outputs are validated and labeled as proposals.

## Known limitations (v0.1)

- **Model quality**: `llama3.2` (3B) is small. The prompt regression baseline documents its known weaknesses.
  - It sometimes copies Spanish facts instead of restating them in English (flagged by a warning).
  - It can invent numbers (flagged by a warning).
  - It can reference the analyzed issue itself, or list other open issues as "resolved" without any pull
    request evidence (both discarded).
  - It can propose semantic false duplicates, drop part of the scope (for example the platform) or make
    assumptions that contradict a constraint. These cannot be detected deterministically, so always read the
    original constraints shown next to the proposal.
- **Reproducibility**: analyses use temperature 0 and a fixed seed. However, Ollama reuses the prompt cache of
  the previous request, so analyzing the same issue again can produce a slightly different proposal. Every
  proposal keeps the exact model output it was built from (failed runs keep theirs in the execution history),
  so each result stays auditable.
- Numbers written as words ("ten obstacles") are not detected by the number check.
- The analysis queue is in memory. Runs queued at shutdown become *Interrupted* (never silently lost).
- One Factory process per database. Projects can be added and edited, but not deleted, from the UI.
- GitHub Project status (GraphQL) and pull request evidence are not read yet. They are shown as **Coming later**.
- Approvals, comments, development and deployment are intentionally not implemented.

## Roadmap

1. **v0.2**: approval gate (authenticated actor + exact proposal version), optional proposal comment on the
   Issue through `GitHubWriter`, GitHub Project status via GraphQL, pull request evidence.
2. **v0.3**: coding agent (`CodingAgentRunner`, for example GitHub Copilot CLI) in an isolated worktree for
   approved proposals, with PR creation left to human review.
3. Persistent queue, prompt v2 measured with the regression harness, and additional LLM providers.
