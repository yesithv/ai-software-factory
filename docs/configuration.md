# Configuration

[Documentation index](README.md)

Global settings are environment variables, read from `.env` at start-up (real environment variables win). Start from
[.env.example](../.env.example). An invalid number or unsafe value stops the Factory with a `Configuration error`
message; a true/false setting is on only for `1`, `true`, `yes` or `on`. Secrets are never stored in the database or
shown in the UI.

## Web server and storage

| Variable | Default | Purpose |
|---|---|---|
| `FACTORY_HOST` | `127.0.0.1` | Bind address; only loopback addresses are accepted |
| `FACTORY_PORT` | `5000` | HTTP port |
| `FACTORY_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `FACTORY_SECRET_KEY` | generated | Session/CSRF key; generated once in `instance\.secret_key` |
| `FACTORY_INSTANCE_PATH` | `.\instance` | SQLite database (`factory.db`), logs and secret key |
| `FACTORY_PROJECTS_FILE` | `.\projects.json` | Seed projects, imported only while the database has no projects |
| `FACTORY_DATABASE_URL` | SQLite in the instance folder | SQLite URL override (`sqlite:///...`) |
| `FACTORY_QUEUE_CAPACITY` | `50` | Maximum queued analysis runs (1-500) |

## GitHub

| Variable | Default | Purpose |
|---|---|---|
| `GITHUB_TOKEN` / `GH_TOKEN` | empty | Recommended: classic token with only `read:project`; anonymous access when empty |
| `GITHUB_API_URL` | `https://api.github.com` | GitHub REST endpoint (https only) |
| `GITHUB_TIMEOUT_SECONDS` | `15` | Timeout per GitHub request (1-120) |
| `ISSUE_CACHE_TTL_SECONDS` | `60` | In-memory Issue list cache (0-3600); **Refresh** bypasses it |
| `GITHUB_SEARCH_MAX_PER_MINUTE` | 8 without a token, 25 with one | Client-side pacing of GitHub searches (1-30) |
| `FACTORY_CA_BUNDLE` | empty | Extra root certificate (PEM) for TLS-inspecting networks |

## Evidence Check

| Variable | Default | Purpose |
|---|---|---|
| `EVIDENCE_SEARCH_TERMS` | `6` | Search terms per Issue (1-6; GitHub allows five OR operators per search) |
| `EVIDENCE_MAX_RETRIEVED` | `30` | Candidates kept for audit (1-100) |
| `EVIDENCE_MAX_CANDIDATES` | `8` | Candidates the model assesses (1-20, at most `EVIDENCE_MAX_RETRIEVED`) |
| `EVIDENCE_EXCERPT_CHARS` | `600` | Characters of each candidate's cleaned text kept as an excerpt (100-4000) |
| `EVIDENCE_CACHE_TTL_SECONDS` | `600` | Reuse of a GitHub search response for the same repository and query (0-86400) |

## Ollama

| Variable | Default | Purpose |
|---|---|---|
| `OLLAMA_BASE_URL` | `http://127.0.0.1:11434` | Ollama server (must be local unless `OLLAMA_ALLOW_REMOTE=true`) |
| `OLLAMA_MODEL` | `llama3.2:latest` | Model used for the analysis and the Evidence Check assessment |
| `OLLAMA_TIMEOUT_SECONDS` | `180` | Timeout per model call (5-1800), for the analysis and the Evidence Check assessment alike. On a CPU use `600`: assessing 8 candidates can exceed 180 s |
| `OLLAMA_NUM_CTX` | `8192` | Context window requested from Ollama (2048-131072); fewer candidates are sent if they do not fit |
| `OLLAMA_ALLOW_REMOTE` | `false` | Allow a non-local Ollama server (Issue text is sent to it) |
| `LLM_MAX_ATTEMPTS` | `2` | Attempts per model call (1-5); a retry asks the model to fix invalid output |

The model is called with temperature 0 and a fixed seed. A dropped local connection is retried once.

## Models by stage

**Settings → Models by stage** chooses the provider and model of the *Issue analysis* (also used by the Evidence
Check) and of *Development*. The choice is stored in the database and applies to new executions without a restart; an
execution that is already queued or running keeps its model.

| Provider | Analysis | Development | Models offered |
|---|---|---|---|
| Ollama | Local model | Claude Code with the local model; it needs tool use and a context window of at least 64k tokens (set it in Ollama) | The ones installed in Ollama |
| Claude | Claude Code without tools, with your sign-in | Claude Code | `opus`, `sonnet`, `haiku`, `fable` (always the latest of each family) |
| GitHub Copilot | Copilot CLI without tools, with your sign-in | Copilot CLI | The ones that `copilot help config` lists; your plan decides which ones work |

*Another model name* accepts any other model of the selected provider. Saving also checks that the provider is
installed (and, for Claude, signed in); no model is called. Ollama's `:cloud` models need `OLLAMA_ALLOW_REMOTE=true`,
because they do not run on this PC. Until you save a choice, the analysis uses `OLLAMA_MODEL` and development uses
`FACTORY_CODING_AGENT` and `FACTORY_CODING_MODEL`.

| Variable | Default | Purpose |
|---|---|---|
| `FACTORY_ANALYSIS_TIMEOUT_SECONDS` | `300` | Limit for one answer of Claude or Copilot in the analysis (30-1800); Ollama uses `OLLAMA_TIMEOUT_SECONDS` |

## Approval and development

| Variable | Default | Purpose |
|---|---|---|
| `FACTORY_APPROVER_LOGIN` | `yesithv` | The only GitHub user whose Issue comments can approve, request changes or reject |
| `FACTORY_WORKSPACES_DIR` | `<factory root>\..\factory-workspaces` | Managed clones, worktrees and run artifacts; must be absolute and outside this repository (the Factory refuses to start otherwise) |
| `FACTORY_CODING_AGENT` | `copilot` | Starting agent, until you choose one in Settings: `copilot`, `claude` or `ollama` (Claude Code with a local model) |
| `FACTORY_CODING_AGENT_CMD` | `copilot` or `claude` | Executable of the starting agent (name on PATH or full path) |
| `FACTORY_CODING_MODEL` | CLI default (Copilot), `opus` (Claude), `OLLAMA_MODEL` (Ollama) | Starting model, until you choose one in Settings |
| `FACTORY_CODING_MAX_AI_CREDITS` | `60` | Copilot only. Passed as `--max-ai-credits` (per agent attempt); 30 to 1000, because the Copilot CLI rejects values below 30 |
| `FACTORY_CODING_MAX_BUDGET_USD` | `5` | Claude only. Passed as `--max-budget-usd` (per agent attempt); 0.5 to 100. Claude Code compares it with its own estimate at API prices, so spending can pass it slightly |
| `FACTORY_CODING_TIMEOUT_SECONDS` | `1800` | Wall-clock limit per agent attempt (60-14400); the whole process tree is stopped |
| `FACTORY_CODING_MAX_ATTEMPTS` | `2` | Agent attempts per development run (1-5); a retry gets the failed check output |
| `FACTORY_CHECK_TIMEOUT_SECONDS` | `900` | Limit per project check (30-7200) |
| `FACTORY_CHECK_BUILD_WEB` | `false` | Also run `flutter build web --release` as a check |

## Pull requests

| Variable | Default | Purpose |
|---|---|---|
| `FACTORY_GITHUB_APP_CLIENT_ID` | empty | GitHub App client ID (`Iv...`), the JWT issuer; required for pull requests and promotions |
| `FACTORY_GITHUB_APP_PRIVATE_KEY_PATH` | empty | Absolute path of the App's `.pem`; must exist outside this repository and outside `FACTORY_WORKSPACES_DIR` (otherwise readiness fails). Only the path is ever shown |
| `FACTORY_PR_TIMEOUT_SECONDS` | `180` | Limit for the whole commit + push + pull request operation (30-1800) |

## Project settings

Projects are managed on the **Projects** page and stored in SQLite: repository, development and stable branches,
stack, description, GitHub Project URL, dev site URL, production site URL and max batch size (up to 20). The GitHub
Project field names (*Status*, *Approval Type*, *Approval Decision*) are edited in **Settings**.

[projects.json](../projects.json) only seeds an empty database; editing it later has no effect.
