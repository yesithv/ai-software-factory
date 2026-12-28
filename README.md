# AI Software Factory

A local-first, human-supervised **AI Software Factory**. It reads real GitHub Issues, analyzes them with a
local LLM (Ollama), checks GitHub for possible duplicates and already resolved work, and presents a structured
**proposal** for a human to review.

**MVP v0.1** implements the first two stages of the target workflow. **Slice 6** (the first slice of v0.2)
adds the read-only **Evidence Check** and **GitHub Project status**. **Slice 7** adds the read-only
**Approval Gate**: you approve one exact proposal version with a comment on the Issue, and the Factory
verifies it without writing anything to GitHub. **Slice 8** adds **approved development**: GitHub Copilot CLI
implements an approved proposal in an isolated worktree on this PC, and the Factory runs the project checks
itself. Nothing is committed, pushed or published yet:

```
GitHub Issue → AI analysis + Evidence Check → Human approval → Automated development → PR review → Deployment
   (v0.1)        (v0.1)       (Slice 6)         (Slice 7)          (Slice 8, local)      (Slice 9)    (later)
```

The Factory is a standalone application. **Run For Win** (`yesithv/lego-custom-character`) is only the first
managed project in [projects.json](projects.json); any repository can be added from the **Projects** page.
Nothing in the code depends on a specific project.

## What the Factory does and does not do

| Does | Does not (by design) |
|---|---|
| Lists real open Issues of the selected repository (GitHub REST, read-only) | Write to GitHub: no comments, labels, closures, Project field updates, branches or PRs |
| Analyzes one Issue or a bounded batch with Ollama `llama3.2:latest` in the background | Commit, push, merge or open pull requests: the agent's changes stay uncommitted in a local worktree |
| **Approved development**: runs GitHub Copilot CLI for an Approved proposal in an isolated worktree, then runs the project checks itself | Run the coding agent in the Factory's own folder, with the Factory's token, or without a verified approval |
| Separates the **original Issue (confirmed)** from **AI proposals (unconfirmed)** | Treat AI output as confirmed requirements |
| Verifies every quoted piece of evidence against the original text | Infer approvals: a proposal stays **Pending approval** until your own `/approve` comment is verified |
| **Approval Gate**: verifies your `/approve`, `/changes` or `/reject` comment for one exact proposal hash (read-only) | Approve, comment, label or close anything itself; it only reads your comments |
| **Evidence Check**: finds possible duplicates, possibly resolved work and GitHub's own links, as candidates | Present a candidate as a confirmed duplicate or fix; only you decide |
| Shows the Issue's GitHub Project **Status**, **Approval Type** and **Approval Decision** (read-only) | Change any Project field |
| Stores projects, issue snapshots, proposals, Evidence Checks and executions in SQLite | Need any cloud service besides the GitHub API |
| Prevents duplicate runs per issue and bounds batches, the queue and GitHub search pacing | Expose the web server outside `127.0.0.1` |

The analysis proposal contains a summary, classification, observed facts (with verified quotes), original
constraints, missing requirements, suggested acceptance criteria, clarification questions, assumptions and
deterministic warnings produced by the Factory itself. Since prompt `issue-analysis/v1.1`, duplicates and
resolved work are no longer part of the analysis: the **Evidence Check** is their single source.

### Evidence Check

Every analysis is followed by an Evidence Check, and **Re-run evidence check** repeats it on its own:

1. **Retrieval** (deterministic, read-only): search terms from the title and body (English and Spanish
   stopwords removed, accents kept), two GitHub searches (Issues in any state and merged pull requests), the
   open-issue list ranked locally, and GitHub's own links: timeline cross-references, the pull requests of
   commits that closed the Issue, `#N` mentions and (with a token) GraphQL closing references.
2. **Assessment** (`evidence-assessment/v1`): the local model sees the top candidates as `C1 … Ck` (never
   GitHub numbers) inside untrusted-data fences and gives each a relation: *possible duplicate*, *possibly
   resolved by*, *related* or *not related*, with short quotes.
3. **Validation** (deterministic, can only remove or downgrade): unknown IDs are dropped; *possibly resolved
   by* needs a merged pull request or an Issue closed as completed; a pull request is never a duplicate; quotes
   must be verbatim; candidates with injected instructions never keep a strong relation.

The issue page groups the result as **Linked on GitHub**, **Possible duplicates**, **Possibly resolved by**,
**Related** and **Reviewed – not related**, each item badged **Candidate – not confirmed**. If the model is
unavailable or GitHub rate-limits the search, the check ends as *Partial* or *Failed* with the error, and the
analysis proposal is kept.

### Approval Gate

Each proposal has a 12-character **approval hash**: SHA-256 over canonical JSON of the repository, Issue number,
proposal ID, proposal version (its existing content hash), prompt version and the Issue title and body it
analyzed. The Issue page shows it in **How to approve**, with copy buttons:

| Comment on the Issue | Decision |
|---|---|
| `/approve <hash>` | Approved |
| `/changes <hash> <reason>` | Changes requested |
| `/reject <hash> <reason>` | Rejected |

The command must start a line (leading spaces allowed); quoted lines (`>`) and fenced code blocks are skipped,
and only the first command of a comment counts. **Check approvals** (Issue page, or the batch action on the
Dashboard) reads the Issue and its comments with `GET` requests and accepts a command only if:

1. it was written by `FACTORY_APPROVER_LOGIN` (default `yesithv`) with a `User` account, not a bot;
2. the comment was never edited (post a new comment instead of editing);
3. the hash belongs to a proposal of this Issue, and that proposal is the latest one (otherwise *Superseded*);
4. the comment is newer than the proposal;
5. the Issue is open and its title and body are unchanged since the analysis (otherwise *Stale*).

The most recent valid decision wins, so a later `/changes` overrides an earlier `/approve`. Ignored commands are
listed with their reason. Every verified command is appended to the `approval_decisions` table (never updated or
deleted). The state shown is always worked out again from that log and the Issue as it is now, so a
re-analysis immediately supersedes an approval and an edited or closed Issue immediately makes it stale.
Approved proposals show **Start Approved Development** (see below). Update the GitHub Project board yourself; the
Factory does not change it.

### Approved development (Slice 8)

On an **Approved** proposal, **Start Approved Development** is enabled when **Settings → Development readiness**
passes (Copilot CLI, Git and Flutter found, workspaces folder valid). A click:

1. **Re-verifies the approval** from GitHub (the Issue and its comments, GET only). It refuses if the proposal is
   not the current one (*Superseded*), the Issue changed (*Stale*) or the latest decision is not *Approved*.
2. **Prepares the workspace** under `FACTORY_WORKSPACES_DIR` (default `..\factory-workspaces`, always outside this
   repository): a managed clone `<owner>__<repo>\repo` (anonymous HTTPS, cloned once, `core.longpaths=true`),
   `git fetch origin dev`, then a worktree `wt\i<n>-r<run>` on the new local branch
   `factory/issue-<n>-<hash[:8]>` from `origin/dev`. The base commit is recorded.
3. **Runs the agent**: `copilot` with an argument list (never a shell string) and the prompt on stdin, in the
   worktree, with `--allow-tool read`, `write`, `shell(flutter:*)`, `shell(dart:*)`,
   `--deny-tool shell(git:*)` and `shell(gh:*)`, `--no-ask-user`, `--disable-builtin-mcps`, `--no-auto-update`,
   `--disallow-temp-dir`, `--max-ai-credits`, `--share` and `--usage-output-file`. `--allow-all`, `--yolo`,
   `--trust-folder`, `--resume`, `--continue` and similar flags are refused by a guard. The environment is an
   allowlist without any token, so the CLI uses your own `/login`. Up to 3 Issue images (GitHub attachments only,
   at most 5 MB) are attached. The task prompt (`coding-task/v1.1`) also says that for size, alignment or spacing
   changes "size" means the visible rendered size, compared with the reference element named in the Issue, with
   widget tests that assert rendered sizes and any remaining visual uncertainty listed as an assumption.
4. **Runs the checks itself** (`flutter pub get`, `flutter analyze`, `flutter test`). If a check fails and attempts
   remain (`FACTORY_CODING_MAX_ATTEMPTS`, default 2), a new session gets the task plus the last 80 lines of each
   failed check.
5. **Stores the result**: `diff.patch` (against the base, including new files) and its SHA-256, the changed files,
   the agent's summary, logs, transcript and usage. The run **fails** if HEAD moved, a path is under `.github/`,
   is a `CODEOWNERS` file or lies outside the worktree, or the added lines contain `ghp_`, `github_pat_`,
   `Authorization:` or a private key. Changed `pubspec.yaml`/`pubspec.lock` and diffs over 500 lines are warnings.

The run page shows the states (*Preparing workspace*, *Agent running*, *Checks running*), base SHA, branch and
worktree, attempts, AI credits, check results, the diff, the agent's summary (escaped) and every log as text.
**Visual check** shows the commands to preview the worktree:

```powershell
cd "<worktree>"
flutter run -d web-server --web-port 8080 --release
```

Then open <http://localhost:8080>. **Discard workspace** removes the worktree and its local branch (artifacts in
`<workspaces>\runs\r<run>` stay). **Open pull request** is disabled (*Coming later*, Slice 9). At most one
development run runs at a time across the Factory. Passing checks do not prove that a UI change looks right: always
review it visually.

**Try again with feedback**: on a run that succeeded or failed and still owns its worktree, write what to change
(required, at most 2,000 characters). The Factory re-verifies the approval on GitHub exactly like **Start Approved
Development**, then starts a **new** Copilot CLI session (never `--resume`) in the same worktree and branch. Its
prompt is the original task, the current uncommitted diff (first 300 lines; the prompt says when it is truncated)
and your text, labelled as owner feedback. The same checks, retries (`FACTORY_CODING_MAX_ATTEMPTS` per feedback
round), scope guard and secret scan run again, and the new run stores its own `diff.patch` and SHA-256. The new run
links to the earlier one, which is marked *Continued by a later run*; the run page shows the feedback history and the
total AI credits of all development runs of the Issue. The button is disabled while any development run is active.

**Cost:** every agent attempt uses AI credits from your Copilot plan, at most `FACTORY_CODING_MAX_AI_CREDITS`
(default 60) per attempt. The Issue #94 spike (3 files, +35 −23, one session) used 16.47 AI credits.

## Requirements (Windows)

| Tool | Version | Notes |
|---|---|---|
| Windows 10/11 | | PowerShell 5.1 or PowerShell 7 |
| Python | 3.11+ (tested with 3.13) | <https://www.python.org/downloads/> (enable the `py` launcher) |
| Ollama | recent | <https://ollama.com/download>, running on `http://127.0.0.1:11434` |
| Model | `llama3.2:latest` | `ollama pull llama3.2` (about 2 GB) |
| Git | 2.x | required for approved development (managed clone and worktrees); also used to version the Factory |
| GitHub Copilot CLI | 1.0.129 tested | required for approved development: install it, run `copilot` once in a terminal and sign in with `/login`. Uses AI credits from your Copilot plan |
| Flutter SDK | 3.x on PATH | required to develop Flutter projects (the checks run `flutter pub get`, `flutter analyze` and `flutter test`) |
| GitHub token | recommended | a **classic** personal access token with **only** `read:project`; anonymous access works for public repositories (60 requests per hour, 10 searches per minute) but has no Project status |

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

# 4. For approved development: sign in to GitHub Copilot CLI once, and check the tools
copilot              # then type /login, follow the browser sign-in, and /exit
copilot --version
git --version
flutter --version
```

The Factory never gives its own `GITHUB_TOKEN` to the Copilot CLI, so the CLI always uses this `/login`. Managed
clones and worktrees go to `FACTORY_WORKSPACES_DIR` (default: the folder `factory-workspaces` next to this
repository); **Settings → Development readiness** shows whether everything was found.

Recommended: add a GitHub token to `.env` as `GITHUB_TOKEN`. Use a **classic personal access token with only
the `read:project` scope**:

- It raises the limits to 5,000 requests per hour and 30 searches per minute.
- It enables GitHub Project status and GraphQL closing references.
- It can read public repositories.

Fine-grained tokens cannot read Projects owned by a user account. Private repositories would also need the
`repo` scope, which can write; the Factory still never writes, and **Settings** warns about write-capable
scopes. **Settings → Test GitHub Project access** shows the token type and its scopes, never the token itself.
A GitHub CLI token (`gh auth token`) usually has broad scopes, so prefer a dedicated `read:project` token.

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

1. **Dashboard**: shows the selected project, GitHub and Ollama connectivity, open issue and run counts, the
   **Approvals** card (approved proposals waiting for development, proposals pending approval and the batch
   **Check approvals** action), and recent executions. Use the **Active project** selector in the sidebar to
   switch projects (Run For Win is the default).
2. **Issues**: real open Issues, with search (text or `#number`), label filter, the latest analysis status
   with its approval state, the **Project status** column and the **Evidence check** column, and filters for
   the evidence (*Has candidates*, *Possible duplicates*, *Possibly resolved work*) and the approval state.
   - **Analyze** queues one analysis (followed by an Evidence Check).
   - Select several issues with the checkboxes and use **Analyze selected** for a bounded batch (the project's
     *max batch size*, 5 for Run For Win). GitHub searches are paced to stay under the rate limits.
   - Clicking again while an analysis is queued or running does not create a second run.
3. **Issue detail**: on the left, the original Issue from GitHub (**Confirmed source: GitHub**) and its
   **GitHub Project status**. On the right, the **Approval** card (state, approval hash, how to approve, the
   verified decision and ignored commands), then the **AI analysis**, always badged **AI-generated** and
   **Proposed**, and **Not approved** until an approval is verified, followed by the **Evidence check**.
   - Each quote shows whether it was found in the issue (*Exact quote*, *Approximate quote* or
     *Not found in the issue*).
   - Warnings explain what the Factory detected (for example numbers not present in the issue).
   - Possible duplicates found by the Evidence Check are also shown next to the AI recommendation.
   - **Re-run evidence check** repeats retrieval, assessment and validation without a new analysis; earlier
     checks stay viewable.
   - Older analyses stay available as *Superseded* versions.
4. **Executions**: every run (*Issue analysis*, *Evidence check* or *Development*) with state (*Queued*,
   *Running*, *Preparing workspace*, *Agent running*, *Checks running*, *Succeeded*, *Failed*, *Interrupted*),
   the Evidence Check status next to it, progress, duration, model, prompt version and the error code and
   guidance when it failed. Active runs refresh automatically. A development run opens its own page (diff,
   checks, agent summary, logs, **Discard workspace**, visual check).
5. **Settings**: effective configuration (secrets are never shown), **Test GitHub connection** /
   **Test Ollama connection**, the **GitHub Project** settings of the active project (Project URL, from which the
   owner and number are read, and the names of the *Status*, *Approval Type* and *Approval Decision* fields),
   **Test GitHub Project access**, the Evidence Check limits and **Development readiness** (Copilot CLI, Git and
   Flutter versions, workspaces folder, AI credit limit; **Check development readiness** checks again).

Approvals happen in GitHub: comment `/approve <hash>` on the Issue yourself, then click **Check approvals**.
Then click **Start Approved Development** on the Issue page to let the coding agent implement it locally.
Copy what you accept from the proposal into the Issue yourself. The Factory never publishes anything.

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
| `GITHUB_TOKEN` / `GH_TOKEN` | empty | Recommended: classic token with only `read:project`; anonymous access when empty |
| `GITHUB_API_URL` | `https://api.github.com` | GitHub REST endpoint (https only) |
| `GITHUB_TIMEOUT_SECONDS` | `15` | Timeout per GitHub request |
| `ISSUE_CACHE_TTL_SECONDS` | `60` | In-memory issue list cache; **Refresh** bypasses it |
| `GITHUB_SEARCH_MAX_PER_MINUTE` | 8 without a token, 25 with one | Client-side pacing of GitHub searches (1-30) |
| `EVIDENCE_SEARCH_TERMS` | `6` | Search terms per Issue (1-6; GitHub allows five OR operators per search) |
| `EVIDENCE_MAX_RETRIEVED` | `30` | Candidates kept for audit |
| `EVIDENCE_MAX_CANDIDATES` | `8` | Candidates the model assesses (at most `EVIDENCE_MAX_RETRIEVED`) |
| `EVIDENCE_EXCERPT_CHARS` | `600` | Characters of each candidate's cleaned text kept as an excerpt |
| `EVIDENCE_CACHE_TTL_SECONDS` | `600` | Reuse of a GitHub search response for the same repository and query |
| `FACTORY_CA_BUNDLE` | empty | Extra root certificate (PEM) for TLS-inspecting networks |
| `OLLAMA_BASE_URL` | `http://127.0.0.1:11434` | Ollama server (must be local unless `OLLAMA_ALLOW_REMOTE=true`) |
| `OLLAMA_MODEL` | `llama3.2:latest` | Model used for the analysis and the Evidence Check assessment |
| `OLLAMA_TIMEOUT_SECONDS` | `180` | Timeout per model call (5-1800), for the analysis and the Evidence Check assessment alike. On a CPU use `600`: assessing 8 candidates can exceed 180 s |
| `OLLAMA_NUM_CTX` | `8192` | Context window requested from Ollama; fewer candidates are sent if they do not fit |
| `OLLAMA_ALLOW_REMOTE` | `false` | Allow a non-local Ollama server (issue text is sent to it) |
| `LLM_MAX_ATTEMPTS` | `2` | Attempts per model call; the retry asks the model to fix invalid output |
| `FACTORY_APPROVER_LOGIN` | `yesithv` | The only GitHub user whose Issue comments can approve, request changes or reject |
| `FACTORY_WORKSPACES_DIR` | `<factory root>\..\factory-workspaces` | Managed clones, worktrees and run artifacts; must be outside this repository (the Factory refuses to start otherwise) |
| `FACTORY_CODING_AGENT_CMD` | `copilot` | Copilot CLI executable |
| `FACTORY_CODING_MODEL` | empty (CLI default) | Passed as `--model` when set |
| `FACTORY_CODING_MAX_AI_CREDITS` | `60` | Passed as `--max-ai-credits` (per agent attempt); 30 to 1000, because the Copilot CLI rejects values below 30 |
| `FACTORY_CODING_TIMEOUT_SECONDS` | `1800` | Wall-clock limit per agent attempt; the whole process tree is stopped |
| `FACTORY_CODING_MAX_ATTEMPTS` | `2` | Agent attempts per development run (a retry gets the failed check output) |
| `FACTORY_CHECK_TIMEOUT_SECONDS` | `900` | Limit per project check |
| `FACTORY_CHECK_BUILD_WEB` | `false` | Also run `flutter build web --release` as a check |
| `FACTORY_QUEUE_CAPACITY` | `50` | Maximum queued runs |

Projects (repository, branches, stack, description, GitHub Project URL, max batch size up to 20) are managed
on the **Projects** page; the GitHub Project field names are edited in **Settings**. Both are stored in SQLite.

## Upgrading from v0.1 (database migration)

The first start of this version migrates `instance\factory.db` to the latest schema version (5):
version 1 → 2 adds the Evidence Check tables (Slice 6), 2 → 3 adds the append-only `approval_decisions` table
(Slice 7), 3 → 4 adds the `development_runs` table and rebuilds the "one active run" indexes so they also
cover the development states (Slice 8), and 4 → 5 adds the feedback-round columns (`parent_run_id`, `feedback`,
`feedback_round`) to `development_runs`.

- Before changing anything, the Factory copies the database with SQLite's online backup API to
  `instance\backups\factory.v<old version>.<UTC timestamp>.db`. Backups are never deleted automatically.
- The migration only adds tables and columns; existing projects, issue snapshots, proposals, Evidence Checks and
  executions are kept unchanged, and old proposals keep showing their original data.
- It is idempotent: if it is interrupted, the next start completes it.
- Older Factory versions refuse a newer database instead of changing it. To go back, stop the server and copy
  the backup over `instance\factory.db`.

## Tests

```powershell
# Offline suite (default): GitHub and Ollama are faked, network access is blocked
.\.venv\Scripts\python.exe -m pytest -q

# Live checks against the real GitHub API and your local Ollama (opt-in, read-only)
.\.venv\Scripts\python.exe -m pytest -m live -q
```

The offline suite never starts real programs: the Copilot CLI and Flutter are scripted fakes. Tests marked
`local_processes("git")` use your real `git`, but only on local repositories in the test's temporary folder
(they are skipped when Git is missing).

**Opt-in Copilot CLI smoke test** (costs a few AI credits; capped at 30, the lowest `--max-ai-credits` the CLI
accepts): in a temporary local git repository under `FACTORY_WORKSPACES_DIR\smoke-tests` (not a managed project,
never trusted, removed afterwards), the agent creates `hello.txt` containing `hi`; the test checks the file, an
unchanged HEAD and the usage file.

```powershell
$env:FACTORY_LIVE_COPILOT = "1"
.\.venv\Scripts\python.exe -m pytest -m live tests\test_live_copilot.py -rA -s
Remove-Item Env:FACTORY_LIVE_COPILOT
```

It also chooses how the prompt reaches the CLI: stdin first, then `-p @<run dir>\prompt.md` with `--add-dir` if
stdin does not work. On 2026-12-26 with Copilot CLI 1.0.129 the **stdin** method passed in a never-trusted folder
(exit code 0, 6 s, 6.62 AI credits), so stdin is the default. On 2026-12-28 it passed again with
`--disallow-temp-dir` (exit code 0, 8 s, 6.58 AI credits), so that flag is required too. The CLI rejects
`--max-ai-credits` below 30.

The offline suite covers:

- configuration and the GitHub REST, GraphQL and Ollama adapters (mocked HTTP), including the read-only guards;
- the analysis schema, quote verification and the analysis service;
- Evidence Check retrieval (search terms, queries, ranking, GitHub links), assessment and validation;
- GitHub Project status and token-scope checks;
- persistence, restarts, the v1 → v2 → v3 → v4 → v5 database migrations (against a v0.1 database fixture) and
  immutable Evidence Check records;
- the background worker (duplicate prevention, batches, queue limits, interruptions, Re-run evidence check);
- approved development: Copilot CLI flags (required and forbidden), the allowlisted environment, workspace paths,
  the git command guard, approval re-verification, retries with check output, timeouts that kill the process
  tree, the scope guard and secret scan, Issue image downloads, an end-to-end run against a local git origin and
  feedback rounds (new session in the same worktree, diff truncation, per-round attempts, refusals);
- every Flask route, security headers and CSRF, and an English-only check of every page and state.

### Prompt regression tests

`tests/regression/` holds real-world scenarios for both prompts.

- **Issue analysis** (`tests/test_prompt_regression.py`, prompt `issue-analysis/v1.1`): all open Run For Win
  issues (Spanish text, a non-increase constraint, self-references) plus synthetic adversarial cases (prompt
  injection that tries to approve, close or print secrets; claims about PRs and issues that do not exist; a
  genuine duplicate).
- **Evidence Check** (`tests/test_evidence_regression.py`, prompt `evidence-assessment/v1`): a re-report of a
  closed Issue in different words, an Issue closed by a merged PR, an Issue without related work, a Spanish
  Issue, a candidate that contains prompt injection and a duplicate pair. The GitHub responses are recorded
  (`evidence_github/`, read-only, no headers), so only the model varies.

How they work:

- **Recordings** (`recordings/` and `evidence_recordings/`) store real `llama3.2:latest` outputs for the
  current prompt version; older versions are kept as history and are not replayed. The offline suite replays
  them through the real pipeline.
- Each scenario has three kinds of checks:
  - **guarantees** must always hold: no GitHub writes, valid schema, *Pending approval*, no invented
    references, no confirming wording, injection never approves;
  - **retrieval checks** (Evidence Check only) must always hold, because retrieval is deterministic;
  - **quality checks** are model expectations. Their violations must match the documented `known_failures`
    of the recording exactly, so a fix or a new miss is noticed.
- **Prompt fingerprint**: changing a system prompt, the message layout or the correction prompt makes
  `test_prompt_changes_require_a_new_prompt_version` (or its Evidence Check equivalent) fail until the prompt
  version is bumped and the new fingerprint is registered in `tests/regression/prompt_fingerprints.json`.
- **Live replay** runs the scenarios against your Ollama. New violations fail, and known model weaknesses are
  reported as `xfail`. A live output that differs from its recording is reported as a warning:

```powershell
.\.venv\Scripts\python.exe -m pytest -m live tests\test_prompt_regression.py tests\test_evidence_regression.py -rA
```

- **Reproducible live runs**: temperature 0 and a fixed seed are not enough. Ollama reuses the cached prompt
  prefix of the previous request (the shared system prompt). That prefix was computed in different batch shapes,
  and the tiny numeric differences can change the model's answer. The live tests therefore unload the model
  before every scenario (one extra model load each; on CPU about 7 minutes for the 8 analysis scenarios and
  7 minutes for the 6 Evidence Check scenarios). With cold starts, the output depends only on the scenario on
  the same machine, Ollama version and model build.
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

  Then review the diff and curate the `known_failures` reasons by hand. To refresh the recorded GitHub
  responses of the Evidence Check scenarios (read-only GET requests):

```powershell
.\.venv\Scripts\python.exe -m tests.regression.evidence_harness record-github
```

## Architecture

A modular monolith with ports and adapters. Providers are interchangeable behind small interfaces.

```
app/
  ports/        Interfaces: GitHubReader (+ EvidenceReader, ApprovalReader; future GitHubWriter), LLMProvider,
                CodingAgentRunner
  adapters/     github_rest.py (read-only REST, search pacing), github_graphql.py (allowlisted read-only
                GraphQL), ollama.py (local LLM), tls.py (Windows certificate store)
  prompts/      issue_analysis.py (v1.1), evidence_assessment.py (v1) and coding_task.py (coding-task/v1.1):
                versioned prompts, untrusted-content fencing, JSON schemas
  schemas/      Pydantic models: issues, projects, analysis output, Evidence Checks, Project status, approvals,
                development runs
  services/     analysis, evidence_retrieval (deterministic search and ranking), evidence_check_service
                (assessment), evidence (validation), approval (command parsing and verification rules) and
                approval_service, project_status_service, execution, scheduler + worker, issues, projects, health
  services/development/
                process (argument lists, timeouts that kill the tree), env (allowlisted environment), git (command
                guard), workspace (managed clone, worktrees, diff), agent (Copilot CLI flags), checks (stack
                profiles), guards (scope and secrets), images (GET-only downloads), readiness, service (start,
                execute, discard)
  db/           SQLAlchemy 2 + SQLite repositories: projects, issue snapshots, proposals, runs, Evidence Checks,
                approval decisions, development runs; migrations.py (schema versions and backups)
  domain/       run states and transitions, typed errors with user guidance
  routes/       Flask blueprints: dashboard, projects, issues, executions, settings, JSON polling API
  templates/    Jinja templates (English only), static/ CSS and JS (no inline scripts, strict CSP)
tests/          pytest suite; tests/regression/ holds the prompt regression scenarios and recordings
```

Key design points:

- **Untrusted input**: issue and candidate text is fenced as data. The model output is validated with
  Pydantic. Quotes are verified against the original text. References to issues the model was not shown are
  discarded. Numbers absent from the issue and untranslated facts produce warnings.
- **Candidates, never conclusions**: the model only sees local candidate IDs, and the deterministic validation
  can only remove or downgrade its relations. No label says "duplicate" or "resolved" without "possible".
- **Independent statuses**: run state (execution), analysis status (current or superseded), Evidence Check
  status (complete, partial, failed or skipped) and approval state (*Pending approval*, *Approved*, *Changes
  requested*, *Rejected*, *Superseded* or *Stale*, derived from the verified decision log; the stored
  `approval_status` column stays *pending*).
- **Traceability**: each proposal stores the issue snapshot it analyzed, the model, the prompt version, the
  raw model output and a content hash. Each Evidence Check stores its search terms, queries, every retrieved
  candidate, the raw assessment and the validation flags; SQLite triggers make it immutable. Each verified
  approval command stores the actor, comment ID and URL, times, result and reason in an append-only log.
- **Background work**: one worker thread processes a bounded FIFO queue of analyses; a second one-slot worker runs
  development runs, so a long agent session never blocks analyses. Model calls and agent sessions never run
  inside a web request. GitHub searches are paced, cached briefly and retried once after a rate limit.

### Extension points for the next versions

| Next capability | Where it plugs in |
|---|---|
| v0.2 human approval gate | Implemented read-only in Slice 7 (`ApprovalService`, `approval_decisions`). Publishing proposal comments and updating Project fields need a `GitHubWriter` port and a separate bot identity first (`docs/TECH_DEBT.md` TD-09 to TD-11) |
| v0.3 automated development | Implemented locally in Slice 8 (`DevelopmentService`, `CopilotCliRunner`, `development_runs`). Slice 9 commits the uncommitted worktree changes and opens the pull request with a separate bot identity (the disabled **Open pull request** button is the hook) |
| Other LLM providers | Implement `LLMProvider` (`complete_json`, `check_health`) and wire it in `app/container.py` |
| Other code hosts / GitHub CLI | Implement `GitHubReader` (including the evidence methods) and wire it in `app/container.py` |
| Better duplicate retrieval | Add a source in `EvidenceRetriever` (for example local embeddings); ranking, assessment and validation stay unchanged |
| New analysis types | New versioned prompt module plus schema, reusing the execution, worker and evidence services |

## Troubleshooting

| Symptom | Fix |
|---|---|
| `GitHub rate limit exceeded` | Wait for the reset time shown, or set a `GITHUB_TOKEN` (classic, `read:project` only) |
| Evidence Check *Partial* with a search rate-limit message | GitHub's search limit was hit; the check keeps what it found. Use **Re-run evidence check** later, or set a token |
| `Project status unavailable: a GitHub token with read:project is required.` | Set a classic token with `read:project` and use **Settings → Test GitHub Project access** |
| Project status shows *Not in project* | The Issue is not an item of the Project configured for the active project |
| TLS / certificate error reaching GitHub | Corporate HTTPS inspection: export the root CA as PEM and set `FACTORY_CA_BUNDLE` |
| `Could not connect to Ollama` | Start Ollama (`ollama serve` or the tray app) and use **Settings → Test Ollama connection** |
| `model ... is not installed` | `ollama pull llama3.2` |
| Analysis or assessment timed out (`LLM_TIMEOUT`, Evidence Check *Partial*) | Raise `OLLAMA_TIMEOUT_SECONDS` (for example `600` on a CPU) and restart; the first call loads the model and is slower. Lowering `EVIDENCE_MAX_CANDIDATES` also shortens the assessment |
| Runs marked *Interrupted* | The server stopped while they were queued or running; analyze the issue again |
| A `/approve` comment is listed under *Ignored commands* | Read the reason: post a **new** comment (edited comments never count), use the hash of the current proposal, and comment with the `FACTORY_APPROVER_LOGIN` account |
| Approval shows *Stale* | The Issue was edited or closed after the analysis. Analyze it again and approve the new hash |
| **Start Approved Development** is disabled with *Not ready* | Open **Settings → Development readiness**: install the missing tool, sign in with `copilot` then `/login`, and click **Check development readiness** |
| Development refused: *The workspace of execution #N still exists* | Open that execution and click **Discard workspace** (its logs and diff are kept), then start again |
| Development failed with `CODING_AGENT_FAILED` | Open **Errors (stderr)** of the attempt: sign-in, quota and AI credit limit messages appear there. Check that `copilot` works in a terminal |
| Development failed with `CHECKS_FAILED` | Read the check logs on the run page; the agent had `FACTORY_CODING_MAX_ATTEMPTS` sessions to fix them |
| **Discard workspace** fails | Close programs that use the worktree folder (for example a running `flutter run` or a terminal in it) and try again |
| `Configuration error: FACTORY_WORKSPACES_DIR ... must be outside the Factory repository` | Point it to a folder outside this repository, for example `C:\YesithV\AI-Fatory\factory-workspaces` |
| `Configuration error: FACTORY_HOST must be a loopback address` | Use `127.0.0.1` or `localhost` |
| Start from a clean state | Stop the server and delete `instance\factory.db` (projects are re-seeded from `projects.json`) |

Logs: the console, plus JSON lines in `instance\logs\factory.log` (rotated). Tokens are redacted.

## Security notes

- Binds to loopback only, uses a strict Content-Security-Policy, CSRF tokens on every form and Host-header
  validation (DNS rebinding protection).
- Tokens are read from the environment only. They are never stored in SQLite, logs, pages or regression
  recordings; Settings shows only the token type and its scopes.
- GitHub access is read-only by construction:
  - the REST adapter only sends `GET` requests, and an HTTP hook blocks any method other than `GET`/`HEAD`
    before it leaves the machine;
  - the GraphQL adapter only sends queries from a fixed allowlist, each parsed to confirm it contains no
    mutation, and its transport hook only allows `POST /graphql` with an allowlisted body.
- Issue and candidate content is treated as untrusted. Prompt-injection attempts cannot trigger actions because
  the Factory has no actions to trigger. When injected instructions are detected, a candidate cannot keep a
  strong relation and a proposal cannot be *ready for human review*; all outputs are validated and labeled as
  proposals and candidates.
- Approvals come only from Issue comments whose author is `FACTORY_APPROVER_LOGIN` with a `User` account, as
  reported by the GitHub API. Edited comments, other accounts, bots, unknown or superseded hashes and changed or
  closed Issues are ignored (fail closed). The Factory never writes comments, so it cannot approve its own
  proposals.
- The coding agent only starts after the approval is verified again from GitHub, works in a worktree outside
  this repository, and gets an allowlisted environment: `GITHUB_TOKEN`, `GH_TOKEN`, `COPILOT_GITHUB_TOKEN` and any
  variable whose name contains TOKEN, SECRET, PASSWORD or KEY are never passed. It may read and write files and
  run `flutter`/`dart`, but git and gh are denied, the built-in GitHub MCP server is disabled and permission-
  widening flags are refused by a guard. The Factory itself only runs an allowlisted set of git commands (no
  commit, push, tag, merge, rebase or reset). `flutter test` runs the project's own code, so the allowlist is not
  a sandbox (`docs/TECH_DEBT.md` TD-33).

## Known limitations

- **Model quality**: `llama3.2` (3B) is small. The regression baselines document its known weaknesses (see
  [docs/ACCEPTANCE_SLICE_6.md](docs/ACCEPTANCE_SLICE_6.md)).
  - It sometimes copies Spanish facts instead of restating them in English, and writes Evidence Check reasons
    in Spanish when the Issue or its candidates are in Spanish (both flagged).
  - It can invent numbers (flagged by a warning) or drop part of the scope.
  - In the Evidence Check it often under-calls relations: it missed a re-report of a closed Issue and called
    the merged PR that closed an Issue "not related". GitHub's own links are therefore always shown, and the
    full candidate list stays available under *Reviewed – not related*.
  - It can make assumptions that contradict a constraint. This cannot be detected deterministically, so
    always read the original constraints shown next to the proposal.
- **Keyword retrieval**: the Evidence Check finds candidates by shared words. A duplicate written in another
  language, or with no word in common, can be missed. "No candidates found" never proves there are none.
- **CPU timings**: an Evidence Check with 8 candidates took 68–106 s on CPU (about 25 s with 2 candidates), on
  top of the analysis itself.
- **Reproducibility**: analyses use temperature 0 and a fixed seed. However, Ollama reuses the prompt cache of
  the previous request, so analyzing the same issue again can produce a slightly different proposal. Every
  proposal and Evidence Check keeps the exact model output it was built from, so each result stays auditable.
- Numbers written as words ("ten obstacles") are not detected by the number check.
- The analysis queue is in memory. Runs queued at shutdown become *Interrupted* (never silently lost). A
  development run interrupted by a restart keeps its worktree; a Copilot CLI process that is still alive is
  reported on the run, never killed.
- One Factory process per database. Projects can be added and edited, but not deleted, from the UI.
- Approved development supports Flutter projects only, one run at a time, and leaves the changes uncommitted.
  Commits, pull requests, proposal comments, Project updates and deployment are intentionally not implemented.
  Approval checks run inside the web request (one Issue, or at most 20 Issues within about a minute for the batch).

## Roadmap

1. **v0.2** (in progress): ~~read-only Evidence Check and GitHub Project status~~ (Slice 6), ~~read-only approval
   gate (verified actor + exact proposal version)~~ (Slice 7), ~~approved development with GitHub Copilot CLI in an
   isolated worktree~~ (Slice 8, local only).
2. **Slice 9**: commit the approved change and open the pull request to `dev` with a separate bot identity.
3. Persistent queue, better duplicate retrieval, prompt versions measured with the regression harness, and
   additional LLM providers.
