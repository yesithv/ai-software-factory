# Getting started (Windows)

[Documentation index](README.md)

## Requirements

| Tool | Version | Notes |
|---|---|---|
| Windows 10/11 | | PowerShell 5.1 or PowerShell 7 |
| Python | 3.11+ (tested with 3.13) | <https://www.python.org/downloads/> (enable the `py` launcher) |
| Ollama | recent | <https://ollama.com/download>, running on `http://127.0.0.1:11434` |
| Model | `llama3.2:latest` | `ollama pull llama3.2` (about 2 GB) |
| Git | 2.x | required for approved development (managed clone and worktrees); also used to version the Factory |
| Coding agent | one of the two | required for approved development; choose it in **Settings → Models by stage** |
| – Claude Code | 2.1.248+ | `winget install Anthropic.ClaudeCode` (or see <https://code.claude.com/docs/en/setup>), run `claude` once in a terminal and sign in with your Claude plan. Counts against the plan's usage limits. Needs Git for Windows (Git Bash) to run the project checks |
| – GitHub Copilot CLI | 1.0.129 tested | install it, run `copilot` once in a terminal and sign in with `/login`. Uses AI credits from your Copilot plan |
| Flutter SDK | 3.x on PATH | required to develop Flutter projects (the checks run `flutter pub get`, `flutter analyze` and `flutter test`) |
| GitHub token | recommended | a **classic** personal access token with **only** `read:project`; anonymous access works for public repositories (60 requests per hour, 10 searches per minute) but has no Project status |
| GitHub App | required for pull requests and promotions | your own App with Contents and Pull requests (Read and write), installed only on the managed repository; see [GitHub App setup](features/pull-requests.md#github-app-setup) |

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

# 4. For approved development: sign in to your coding agent once, and check the tools
claude               # Claude Code: follow the browser sign-in, then /exit
claude auth status   # "loggedIn": true
# or, with GitHub Copilot CLI: copilot, then /login and /exit; copilot --version
git --version
flutter --version
```

Run the `pip install` command again after you update the Factory, so that new dependencies are installed.

The Factory never gives its own `GITHUB_TOKEN` (or an `ANTHROPIC_API_KEY`) to the coding agent, so the CLI always uses this sign-in.
Choose the provider and model of the analysis and of development in **Settings → Models by stage**. Managed
clones and worktrees go to `FACTORY_WORKSPACES_DIR` (default: the folder `factory-workspaces` next to this
repository); **Settings → Development readiness** shows whether everything was found.

## GitHub token

Recommended: add a GitHub token to `.env` as `GITHUB_TOKEN`. Use a **classic personal access token with only
the `read:project` scope**:

- It raises the limits to 5,000 requests per hour and 30 searches per minute.
- It enables GitHub Project status and GraphQL closing references.
- It can read public repositories.

Fine-grained tokens cannot read Projects owned by a user account. Private repositories would also need the
`repo` scope, which can write; the Factory still never writes with this token, and **Settings** warns about
write-capable scopes. **Settings → Test GitHub Project access** shows the token type and its scopes, never the token
itself. A GitHub CLI token (`gh auth token`) usually has broad scopes, so prefer a dedicated `read:project` token.

## Run

```powershell
.\.venv\Scripts\python.exe run.py
```

Then open <http://127.0.0.1:5000>. Stop the server with `Ctrl+C`.

The server is [waitress](https://docs.pylonsproject.org/projects/waitress/) (production WSGI server, no Flask
debug mode). It refuses to start if `FACTORY_HOST` is not a loopback address.

**From VS Code:** open the folder, select the `.venv` interpreter (already set in `.vscode/settings.json`)
and press `F5` with the **AI Software Factory** launch configuration. **Tests (offline)** runs the test suite.

## Database upgrades

The database is `instance\factory.db`. When a newer Factory starts, it migrates an older database to the current
schema version (9):

| Step | Adds |
|---|---|
| 1 → 2 | Evidence Check tables and the GitHub Project field names of each project |
| 2 → 3 | The append-only `approval_decisions` table |
| 3 → 4 | The `development_runs` table; the "one active run" indexes also cover the development states |
| 4 → 5 | Feedback-round columns (`parent_run_id`, `feedback`, `feedback_round`) on `development_runs` |
| 5 → 6 | The `pull_requests` table and the projects' `dev_site_url` column (filled for Run For Win) |
| 6 → 7 | The `promotions` table and the projects' `stable_site_url` column (filled for Run For Win) |
| 7 → 8 | The `estimated_cost_usd` column on `development_runs` (Claude Code) |
| 8 → 9 | The `stage_models` table: the provider and model chosen for each stage |

- Before changing anything, the Factory copies the database with SQLite's online backup API to
  `instance\backups\factory.v<old version>.<UTC timestamp>.db`. Backups are never deleted automatically.
- The migrations keep existing projects, issue snapshots, proposals, Evidence Checks and executions, and old
  proposals keep showing their original data.
- A migration is idempotent: if it is interrupted, the next start completes it.
- Older Factory versions refuse a newer database instead of changing it. To go back, stop the server and copy
  the backup over `instance\factory.db`.

Next: [User guide](user-guide.md).
