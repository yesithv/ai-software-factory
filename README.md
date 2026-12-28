# AI Software Factory

A local-first, human-supervised **AI Software Factory**. It reads real GitHub Issues, analyzes them with a
local LLM (Ollama), checks GitHub for possible duplicates and already resolved work, and presents a structured
**proposal** for a human to review.

**MVP v0.1** implements the first two stages of the target workflow. **Slice 6** (the first slice of v0.2)
adds the read-only **Evidence Check** and **GitHub Project status**. **Slice 7** adds the read-only
**Approval Gate**: you approve one exact proposal version with a comment on the Issue, and the Factory
verifies it without writing anything to GitHub. **Slice 8** adds **approved development**: GitHub Copilot CLI
implements an approved proposal in an isolated worktree on this PC, and the Factory runs the project checks
itself. **Slice 9** closes the MVP (**v0.3.0**): after your confirmation, the Factory commits that change as a
**GitHub App bot**, pushes one `factory/*` branch and opens a **pull request to `dev`**. You review and merge it on
GitHub; the Factory never merges. **Slice 10** (**v0.4.0**) adds the **promotion**: from the project page, the bot
opens one pull request from `dev` to `main` that closes the Issues you tick when you merge it:

```
GitHub Issue → AI analysis + Evidence Check → Human approval → Automated development → PR to dev → Human merge → Promotion PR dev → main → Human merge → Deployment
   (v0.1)        (v0.1)       (Slice 6)         (Slice 7)          (Slice 8, local)      (Slice 9)    (on GitHub)       (Slice 10)            (on GitHub)  (GitHub Actions)
```

The Factory is a standalone application. **Run For Win** (`yesithv/lego-custom-character`) is only the first
managed project in [projects.json](projects.json); any repository can be added from the **Projects** page.
Nothing in the code depends on a specific project.

## What the Factory does and does not do

| Does | Does not (by design) |
|---|---|
| Lists real open Issues of the selected repository (GitHub REST, read-only) | Write to GitHub outside the confirmed pull requests: no comments, labels, closures, Project field updates, merges or reviews |
| Analyzes one Issue or a bounded batch with Ollama `llama3.2:latest` in the background | Merge, approve, close the Issue or touch `dev`/`main` directly; never push with `--force` |
| **Approved development**: runs GitHub Copilot CLI for an Approved proposal in an isolated worktree, then runs the project checks itself | Run the coding agent in the Factory's own folder, with the Factory's token, or without a verified approval |
| **Pull requests**: after your confirmation, commits the stored diff as a GitHub App bot, pushes one `factory/*` branch and opens a pull request to `dev` (`Refs #N`) | Use your personal credentials to write, or let the coding agent commit or push |
| **Promotion**: after your confirmation, the bot opens one pull request from `dev` to `main` with `Closes #N` for the Issues you ticked | Close Issues through the API: GitHub closes them when *you* merge into `main` |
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

Then open <http://localhost:8080>. When you finish, press `q` in that terminal and close it before **Discard
workspace**. **Discard workspace** removes the worktree and its local branch (artifacts in `<workspaces>\runs\r<run>`
stay). It is idempotent: the button is disabled after the first click, a second click reports that the workspace
was already discarded, and a folder that is missing or no longer a valid worktree is cleaned up with
`git worktree prune`. If Windows cannot delete the folder because a program uses it, the message says so (never
"check your internet connection"); the raw git error is in the log. At most one development run runs at a time
across the Factory. Passing checks do not prove that a UI change looks right: always review it visually. Issue
images that redirect to a host outside the allowlist are not attached; the warning names that host (never the
path or query string).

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

### Pull requests (Slice 9)

The only GitHub writes of the Factory: **push one branch** and **open one pull request**, with a GitHub App's bot
identity, after you confirm them in the UI. The coding agent never commits or pushes.

1. On a succeeded development run, click **Open pull request**. It is enabled when local checks pass (all checks
   passed, no guard failed, `diff.patch` matches its SHA-256, this is the latest succeeded run of that approval,
   the App is configured); otherwise it stays disabled with the reason.
2. The **preview** (GitHub is only read) verifies the approval again (*Approved*, not *Stale* or *Superseded*,
   same hash), that no pull request exists for `<owner>:factory/issue-<n>-<hash8>` (one found is recorded and
   shown instead) and that the branch does not exist on GitHub (if it does without a pull request, delete it on
   GitHub), and checks pull request readiness. It shows the base and head branches, the bot identity, the title,
   the description, the changed files, the commit message and the exact writes: *Push branch* and *Open a pull
   request to `dev`*.
3. **Push branch and open pull request** checks everything again (one lock per run; a second click returns the
   same pull request) and, within `FACTORY_PR_TIMEOUT_SECONDS`:
   - removes the run's worktree (refused if its diff changed: "The worktree changed after the run"), or prunes
     it if it is already gone; the stored patch is the source of truth;
   - `git fetch origin dev`, a temporary worktree at the run's **base SHA** on `factory/issue-<n>-<hash8>`,
     `git apply --check` and `git apply --index` of `diff.patch`;
   - commits as `<slug>[bot]` (`<bot user id>+<slug>[bot]@users.noreply.github.com`) with `--no-verify`,
     `commit.gpgsign=false` and a message file without BOM: `<Issue title> (#<n>)`, then `Refs #<n>`, the approved
     proposal hash, the Factory run and the diff SHA-256 (never `Fixes`, `Closes` or `Resolves`);
   - mints a fresh installation token (Contents and Pull requests, this repository only) and runs
     `git push --no-verify https://github.com/<owner>/<repo>.git HEAD:refs/heads/factory/issue-<n>-<hash8>`. The
     token travels only in `GIT_CONFIG_*` environment variables (an `AUTHORIZATION: basic` extra header for
     github.com, an empty `credential.helper` so Git Credential Manager can never use your own credentials, and
     no hooks), never in argv, a remote URL or `.git/config`;
   - opens the pull request to `dev` (not a draft) using the repository-scoped installation token. It removes the
     temporary worktree and local branch even if the request fails, and clears any crash leftovers before retrying.
     If the push succeeded but no pull request opened, delete the remote branch on GitHub before retrying.
4. The run page and the Issue page show the **pull request card**: number and link, state, head SHA, the check runs
   of the head commit and **Refresh status** (GET only). After you merge on GitHub it shows **Merged into dev**
   with the project's **Dev site URL** and the repository's Actions page. The Issue stays open; the promotion to
   `main` closes it (see below).

The description has the summary and acceptance criteria (from the approved proposal and the Issue's *Acceptance
criteria* list), changed files, the checks the Factory ran with durations, the agent's assumptions (escaped,
at most 2,000 characters), the approval (hash, comment link, verification time), the Issue's AI credits, the
provenance (run, base SHA, diff SHA-256), `Refs #<n>` and the line "Opened by AI Software Factory. Requires human
review; the Factory never merges." It is limited to 60,000 characters; untrusted text gets no @mentions, `#`
references or closing keywords.

**GitHub App setup** (once, by the owner): register an App under your account with Repository permissions
**Contents: Read and write** and **Pull requests: Read and write** (Metadata: Read-only is mandatory) and nothing
else; webhook inactive; installable only on this account. Install it with "Only select repositories" on the
managed repository. Generate a private key and keep the `.pem` **outside** this repository and outside
`FACTORY_WORKSPACES_DIR` (for example `C:\YesithV\AI-Fatory\secrets\factory-bot.pem`). Set
`FACTORY_GITHUB_APP_CLIENT_ID` (the `Iv...` client ID, used as the JWT issuer) and
`FACTORY_GITHUB_APP_PRIVATE_KEY_PATH` in `.env`, restart, and click **Settings → Pull request readiness → Check**:
it shows the key file (path only), the App slug and bot login, the installation, a warning if the App is installed
on all repositories, and fails unless Contents and Pull requests are *write* (other permissions are warnings). The
check uses the App JWT (RS256, 9 minutes) for `/app` and the repository's installation endpoint, and the
read-only REST adapter (owner token or anonymous) for `/users/{slug}[bot]`. It never mints an installation
token. A failed HTTP request shows its endpoint path and status. The key is read only to sign.

### Promote dev to main (Slice 10)

After one or more Factory pull requests are merged into `dev` and the dev site looks right, promote `dev` to `main`
(production) from the Factory. The bot opens the promotion pull request because `main` requires an approving review
by the code owner, and GitHub never lets you approve your own pull request.

1. Open **Projects → <project>** (for example **Run For Win**). The **Promotion to main** card shows how many
   commits `dev` is ahead of `main` (GET compare), how many it is behind (information only: usually the merge
   commits of earlier promotions; the Factory never updates `dev` from `main`) and the latest promotion pull
   request. **Prepare promotion** is disabled with the reason when `dev` has nothing to promote, pull request
   readiness failed (or the App is not configured), a development, pull request or promotion run of the project is
   in progress, or a promotion pull request is still open.
2. **Prepare promotion** (GitHub is only read) checks pull request readiness, that no pull request from `dev` to
   `main` is open (one found is recorded and shown instead), reads the head SHA of `dev` and the commits, and shows:
   - the single write: *Open a pull request from `dev` to `main`*;
   - the `dev` head SHA (12 characters), ahead and behind;
   - the commits (short SHA, first line, author; at most 100, then "and N more");
   - **Issues to close**: open Issues whose Factory pull request was recorded as merged into `dev` (ticked when its
     change is among the commits of this promotion; otherwise listed unticked, for example when it is already on
     `main` or was reverted) and Issues referenced as `(#N)` or `Refs #N` in the commits (not ticked); each is
     checked with a GET (an open Issue, not a pull request; at most 20);
   - **Issues that will close anyway**: commit messages with closing keywords (`Fixes #N`, `closes: #N`,
     `Fixes owner/repo#N` or an Issue URL). GitHub closes them on the merge into `main` whatever you tick; closing
     keywords for other repositories are shown as a warning;
   - the title `Promote dev to main (YYYY-MM-DD)` and the description: `Closes #N` only for ticked Issues, `Refs #N`
     for the others, the commits, how to merge and "Opened by AI Software Factory. Requires human review; the
     Factory never merges." (at most 60,000 characters; the commit list is shortened first).
   After changing the ticks, **Update preview** renders the description again.
3. **Open promotion pull request** checks everything again (one lock per project; a second click returns the same
   pull request) and refuses with "dev moved since the preview. Prepare the promotion again." if `dev` has a new
   head commit. It mints an installation token with **Pull requests: write only** and sends one
   `POST /repos/{owner}/{repo}/pulls` with head `dev` and base `main`.
4. On GitHub, review and approve the pull request as code owner and **merge it with Create a merge commit**.
   Squash or rebase would copy dev's commits onto main with new SHAs and make the next promotion conflict. Because
   `main` is the default branch, the merge closes the ticked Issues.
5. **Check that `dev` still exists after the merge.** Back on the project page, **Refresh status** (GET only) shows
   the state, the checks of the head commit, *Merged into main* with links to the **Production site URL** and the
   Actions page, and for each ticked Issue *Closed* or *Still open* (with "Close it on GitHub"). After a merge it
   also reads the `dev` branch: if GitHub reports it deleted (for example by a branch-deletion workflow), a red
   warning asks you to open the pull request on GitHub and click **Restore branch**.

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
| GitHub App | required for pull requests | your own App with Contents and Pull requests (Read and write), installed only on the managed repository; see [Pull requests](#pull-requests-slice-9) |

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
   **Test GitHub Project access**, the Evidence Check limits, **Development readiness** (Copilot CLI, Git and
   Flutter versions, workspaces folder, AI credit limit; **Check development readiness** checks again) and **Pull
   request readiness** (GitHub App, key file path, installation and permissions; **Check** reads them from GitHub).

Approvals happen in GitHub: comment `/approve <hash>` on the Issue yourself, then click **Check approvals**.
Then click **Start Approved Development** on the Issue page to let the coding agent implement it locally, review
the run and click **Open pull request**. Review, approve and merge the pull request on GitHub yourself. When `dev`
is ready for production, open the project page (**Projects → <project>**) and use **Promotion to main**.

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
| `FACTORY_GITHUB_APP_CLIENT_ID` | empty | GitHub App client ID (`Iv...`), the JWT issuer; required for pull requests |
| `FACTORY_GITHUB_APP_PRIVATE_KEY_PATH` | empty | Absolute path of the App's `.pem`; must exist outside this repository and outside `FACTORY_WORKSPACES_DIR` (otherwise readiness fails). Only the path is ever shown |
| `FACTORY_PR_TIMEOUT_SECONDS` | `180` | Limit for the whole commit + push + pull request operation (30-1800) |
| `FACTORY_QUEUE_CAPACITY` | `50` | Maximum queued runs |

Projects (repository, branches, stack, description, GitHub Project URL, dev site URL, production site URL, max
batch size up to 20) are managed on the **Projects** page; the GitHub Project field names are edited in
**Settings**. Both are stored in SQLite.

New dependencies in v0.3: `PyJWT` (>= 2.10, signs the App JWT) and `cryptography` (>= 44, RS256). Run
`.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt` after updating.

## Upgrading from v0.1 (database migration)

The first start of this version migrates `instance\factory.db` to the latest schema version (7):
version 1 → 2 adds the Evidence Check tables (Slice 6), 2 → 3 adds the append-only `approval_decisions` table
(Slice 7), 3 → 4 adds the `development_runs` table and rebuilds the "one active run" indexes so they also
cover the development states (Slice 8), 4 → 5 adds the feedback-round columns (`parent_run_id`, `feedback`,
`feedback_round`) to `development_runs`, 5 → 6 adds the `pull_requests` table and the projects'
`dev_site_url` column (set to `https://yesithv.github.io/lego-custom-character/dev/` for Run For Win) (Slice 9), and
6 → 7 adds the `promotions` table and the projects' `stable_site_url` column (set to
`https://yesithv.github.io/lego-custom-character/` for Run For Win) (Slice 10).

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

**Opt-in GitHub App readiness test** (readiness discovery plus minting one installation token; it never
pushes, creates a branch or opens a pull request). It reads the two App variables from `.env`:

```powershell
$env:FACTORY_LIVE_GITHUB_APP = "1"
.\.venv\Scripts\python.exe -m pytest -m live tests\test_live_github_app.py -rA -s
Remove-Item Env:FACTORY_LIVE_GITHUB_APP
```

There is deliberately no live test that pushes or opens a pull request.

The offline suite covers:

- configuration and the GitHub REST, GraphQL and Ollama adapters (mocked HTTP), including the read-only guards;
- the analysis schema, quote verification and the analysis service;
- Evidence Check retrieval (search terms, queries, ranking, GitHub links), assessment and validation;
- GitHub Project status and token-scope checks;
- persistence, restarts, the v1 → v2 → v3 → v4 → v5 → v6 database migrations (against a v0.1 database fixture) and
  immutable Evidence Check records;
- the background worker (duplicate prevention, batches, queue limits, interruptions, Re-run evidence check);
- approved development: Copilot CLI flags (required and forbidden), the allowlisted environment, workspace paths,
  the git command guard, approval re-verification, retries with check output, timeouts that kill the process
  tree, the scope guard and secret scan, Issue image downloads, an end-to-end run against a local git origin and
  feedback rounds (new session in the same worktree, diff truncation, per-round attempts, refusals);
- pull requests: the App JWT (RS256, claims), discovery and the bot email, the HTTP write allowlist, redaction,
  the guarded push (refspec, `--force`, URL), the push environment (token only in `GIT_CONFIG_*`), the commit
  message (no BOM, no closing keywords), the description and its truncation, readiness rules, every refusal,
  idempotency (an existing pull request, a double submit) and an end-to-end run that commits as the bot and pushes
  to a local bare repository with mocked GitHub HTTP;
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
  ports/        Interfaces: GitHubReader (+ EvidenceReader, ApprovalReader, PullRequestReader, PromotionReader),
                GitHubWriter, LLMProvider, CodingAgentRunner
  adapters/     github_rest.py (read-only REST, search pacing), github_graphql.py (allowlisted read-only
                GraphQL), github_app.py (the only writer: App JWT, installation token, pull request; HTTP
                allowlist), ollama.py (local LLM), tls.py (Windows certificate store)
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
  services/pull_request/
                content (title, description, commit message; no closing keywords), readiness (App, key file,
                installation, permissions), service (preconditions, preview, publish with one lock per run,
                status refresh)
  services/promotion/
                content (closing keywords and references in commits, title and description), service (card,
                preconditions, preview, open with one lock per project, status refresh)
  db/           SQLAlchemy 2 + SQLite repositories: projects, issue snapshots, proposals, runs, Evidence Checks,
                approval decisions, development runs, pull requests, promotions; migrations.py (schema versions and
                backups)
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
| v0.2 human approval gate | Implemented read-only in Slice 7 (`ApprovalService`, `approval_decisions`). Publishing proposal comments and updating Project fields would use the `GitHubWriter` port and the App's bot identity, with new allowlist entries (`docs/TECH_DEBT.md` TD-09, TD-10) |
| v0.3 automated development and pull requests | Implemented in Slices 8 and 9 (`DevelopmentService`, `PullRequestService`, `GitHubAppWriter`, `development_runs`, `pull_requests`) |
| v0.4 promotion to the stable branch | Implemented in Slice 10 (`PromotionService`, `promotions`, the writer's head/base allowlist) |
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
| **Discard workspace** fails | Windows cannot delete the folder while a program uses it: press `q` in the terminal running `flutter run`, close terminals whose current folder is inside the worktree, then click **Discard workspace** again |
| **Open pull request** is disabled | Read the reason under the button. *Not configured*: set the two App variables and restart. A later succeeded run of the same approval must be published instead |
| Pull request refused: *The branch ... already exists on GitHub, without a pull request* | Delete that branch on GitHub (the Factory never deletes branches or force-pushes), then open the pull request again |
| Pull request refused: *The worktree changed after the run* | Discard the workspace (the stored `diff.patch` is published) or start a new run |
| **Settings → Pull request readiness** shows *Not ready* | Follow the failed line: key file outside the repository and workspaces, App installed on the repository, Contents and Pull requests set to Read and write |
| `Configuration error: FACTORY_WORKSPACES_DIR ... must be outside the Factory repository` | Point it to a folder outside this repository, for example `C:\YesithV\AI-Fatory\factory-workspaces` |
| `Configuration error: FACTORY_HOST must be a loopback address` | Use `127.0.0.1` or `localhost` |
| Start from a clean state | Stop the server and delete `instance\factory.db` (projects are re-seeded from `projects.json`) |

Logs: the console, plus JSON lines in `instance\logs\factory.log` (rotated). Tokens are redacted.

## Security notes

- Binds to loopback only, uses a strict Content-Security-Policy, CSRF tokens on every form and Host-header
  validation (DNS rebinding protection).
- Tokens are read from the environment only. They are never stored in SQLite, logs, pages or regression
  recordings; Settings shows only the token type and its scopes.
- GitHub reads are read-only by construction:
  - the REST adapter only sends `GET` requests, and an HTTP hook blocks any method other than `GET`/`HEAD`
    before it leaves the machine;
  - the GraphQL adapter only sends queries from a fixed allowlist, each parsed to confirm it contains no
    mutation, and its transport hook only allows `POST /graphql` with an allowlisted body.
- GitHub writes go only through the GitHub App writer, after the owner's confirm click. Its HTTP hook allows exactly
  the discovery GETs, `POST /app/installations/{id}/access_tokens` and `POST /repos/{owner}/{repo}/pulls`; anything
  else (merges, reviews, comments, labels, Projects, PATCH, PUT, DELETE) raises before it is sent. The hook also
  reads the JSON body: a token request may name only the project's repository and at most Contents and Pull
  requests, and a pull request must go from `factory/issue-<n>-<hash8>` to the project's development branch or from
  the development branch to its stable branch (the promotion, whose token has Pull requests: write only). The only git
  write is `git push --no-verify <repo URL> HEAD:refs/heads/factory/issue-<n>-<hash8>` (never `--force`, never
  another ref). The private key is read only to sign the JWT; JWTs and installation tokens stay in memory for one
  operation, are passed to git only through environment variables, and are redacted (`ghs_`, `Bearer`, `basic`,
  PEM blocks) from every log line, error and page.
- Issue and candidate content is treated as untrusted. Prompt-injection attempts cannot trigger actions because
  the Factory has no actions to trigger. When injected instructions are detected, a candidate cannot keep a
  strong relation and a proposal cannot be *ready for human review*; all outputs are validated and labeled as
  proposals and candidates.
- Approvals come only from Issue comments whose author is `FACTORY_APPROVER_LOGIN` with a `User` account, as
  reported by the GitHub API. Edited comments, other accounts, bots, unknown or superseded hashes and changed or
  closed Issues are ignored (fail closed). The Factory never writes comments, so it cannot approve its own
  proposals; its only writes (branch and pull request) are made by the App's bot, never with your account.
- The coding agent only starts after the approval is verified again from GitHub, works in a worktree outside
  this repository, and gets an allowlisted environment: `GITHUB_TOKEN`, `GH_TOKEN`, `COPILOT_GITHUB_TOKEN` and any
  variable whose name contains TOKEN, SECRET, PASSWORD or KEY are never passed. It may read and write files and
  run `flutter`/`dart`, but git and gh are denied, the built-in GitHub MCP server is disabled and permission-
  widening flags are refused by a guard. The Factory itself only runs an allowlisted set of git commands (no tag,
  merge, rebase or reset; `apply`, `commit` and the single guarded `push` only when you open a pull request).
  `flutter test` runs the project's own code, so the allowlist is not a sandbox (`docs/TECH_DEBT.md` TD-33). The diff
  secret scan also refuses `ghs_` tokens and any `-----BEGIN` block.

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
- Approved development supports Flutter projects only, one run at a time. Pull requests start at the run's base
  commit (use *Update branch* on GitHub if `dev` moved), are not signed (*Verified*), and their status is refreshed
  by hand. Proposal comments, Project updates, merges and deployments are intentionally not done by the Factory.
  Approval checks and pull requests run inside the web request (one Issue, at most 20 Issues within about a
  minute for the approval batch, `FACTORY_PR_TIMEOUT_SECONDS` for a pull request).
- Promotions: the Factory never updates `dev` from `main` (behind > 0 is only shown), shows links instead of a
  production deployment status, and only checks after a merge whether `dev` still exists. GitHub closes the ticked
  Issues because `main` is the default branch; GitHub lists at most 250 commits of a comparison, so keywords and
  references in later commits are not read (a warning says so).

## Roadmap

1. ~~**v0.2**: read-only Evidence Check and GitHub Project status (Slice 6), read-only approval gate (verified actor +
   exact proposal version) (Slice 7)~~.
2. ~~**v0.3 (MVP)**: approved development with GitHub Copilot CLI in an isolated worktree (Slice 8) and the pull
   request to `dev` with a GitHub App bot identity (Slice 9)~~.
3. ~~**v0.4**: the promotion pull request from `dev` to `main`, opened by the bot, closing the ticked Issues on the
   owner's merge (Slice 10)~~.
4. Persistent queue, better duplicate retrieval, prompt versions measured with the regression harness, signed
   commits, webhooks for pull request status, and additional LLM providers.
