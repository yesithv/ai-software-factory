# Slice 9 — Pull request to `dev` with a bot identity (closes the MVP)

> **Historical document.** It records what was requested at the time, not the current behaviour. See the
> [current documentation](../README.md).

**Branch:** `slice-9-pull-request`, created from `main` (`45be953`, Slice 8 merged).
**Rules:** follow `AGENTS.md`. Lightweight: plan of at most 15 lines, then build.
**Write authorization:** the owner authorizes exactly the two GitHub writes in §3 (push one `factory/*` branch and open one pull request), and only as code that runs after the owner's confirm click in the UI. The coding agent building this slice must never perform a real push, branch creation or pull request on GitHub. Tests mock HTTP and push to a local bare repository. Never open, print or copy the private key file or values from `.env`.

## Goal

From a succeeded development run, the owner clicks **Open pull request**, reviews a preview and confirms. The Factory then:

1. re-verifies the approval (GET only);
2. rebuilds the change from the stored `diff.patch` (SHA-256 checked) on the run's base commit;
3. commits it with the GitHub App bot identity;
4. pushes only that branch and opens a pull request to `dev` with "Refs #N";
5. shows the pull request, its checks and, after the owner merges it in GitHub, the dev site link.

The Factory never merges, approves, reviews, comments, closes Issues or touches `dev`/`main` directly. After this slice one full cycle works: Issue → analysis → approval → development → pull request → human merge → deploy to `/dev/`. That is the MVP (v0.3.0).

## Evidence from the Slice 8 demo (Issue #94, 2026-12-28)

- Execution #9 succeeded: 1 attempt, agent time 2 min 23 s, total 3 min 55 s, 18.7 AI credits (limit 60 per attempt). `flutter pub get`, `flutter analyze` and `flutter test` passed when the Factory ran them.
- Branch `factory/issue-94-d30b734c`, base `origin/dev` at `f1f1021dd3de`, approval hash `d30b734c1b26`.
- Visual check on `localhost:8080`: wallet, gem counter and roulette are now as tall as the Store tile (measured on a screenshot). The acceptance criteria added to the Issue body made the difference.
- Warning: "Image 1 not attached: it redirects to a host that is not allowed." The agent worked from the Issue text only.
- **Discard workspace** was clicked twice while a terminal running `flutter run` had its current folder inside the worktree. Result: `git worktree failed (exit code 255): error: failed to delete '.../wt/i94-r9': Invalid argument. Check your internet connection and that the repository and its development branch exist. ...` The worktree may now be partly deleted, and the hint about the internet connection is misleading.

## 1. Owner setup (done by the owner, not by the agent)

A GitHub App registered under the `yesithv` account:

- Repository permissions: **Contents: Read and write**, **Pull requests: Read and write**, Metadata: Read-only (mandatory). Everything else: No access.
- Webhook inactive. Installable "Only on this account". Installed with "Only select repositories" on `yesithv/lego-custom-character`.
- Private key `.pem` stored outside the Factory repository, for example `C:/YesithV/AI-Fatory/secrets/factory-bot.pem`.

## 2. Configuration (`.env`, documented in `.env.example` and README)

| Variable | Default | Purpose |
|---|---|---|
| `FACTORY_GITHUB_APP_CLIENT_ID` | empty | App client ID (`Iv...`), used as the JWT `iss` (GitHub recommends the client ID). |
| `FACTORY_GITHUB_APP_PRIVATE_KEY_PATH` | empty | Path to the `.pem`. Must exist and must resolve **outside** the Factory repository and outside `FACTORY_WORKSPACES_DIR`; otherwise readiness fails. |
| `FACTORY_PR_TIMEOUT_SECONDS` | `180` | Limit for the whole commit + push + pull request operation. |

- Everything else is discovered, so the owner configures only two values (see §3).
- Project setting `dev_site_url`: for Run For Win, default `https://yesithv.github.io/lego-custom-character/dev/`. Add it to the project registry, or as a project-level default if no editable field exists.
- New dependencies allowed: `PyJWT` and `cryptography`. Pin a minimum version and document them.

## 3. GitHub App writer (the only write path)

- New port `GitHubWriter` and adapter, separate from the read adapter. The REST read adapter stays GET/HEAD only.
- **JWT:**
  - RS256 with claims `iat = now - 60`, `exp = now + 540` and `iss = client ID`.
  - Read the key only to sign.
  - Never log, store or echo it.
  - Send the JWT only to `GET /app`, `GET /repos/{owner}/{repo}/installation`, and
    `POST /app/installations/{id}/access_tokens`.
- **Discovery** (all GET):
  - `GET /app` returns the slug.
  - `GET /repos/{owner}/{repo}/installation` returns the installation ID, `permissions` and `repository_selection`.
  - Bot identity: the read-only REST adapter calls `GET /users/{slug}[bot]` with the configured owner token
    or anonymously, never with the App JWT. Name: `{slug}[bot]`. Email: `{bot_user_id}+{slug}[bot]@users.noreply.github.com`.
    Use the bot **user** ID from this response, not the App ID, in readiness and pull request publication.
  - Other reads (remote branches, existing pull requests, approvals and check runs) stay on the read adapter.
  - Report failed HTTP calls in readiness and logs with the endpoint path and status, never headers or tokens.
- **Installation token:**
  - Request: `POST /app/installations/{id}/access_tokens`.
  - Body: `{"repositories": ["<repo>"], "permissions": {"contents": "write", "pull_requests": "write"}}`.
  - Keep the token in memory only, mint a fresh one per operation and drop it afterwards.
  - Treat installation tokens as opaque. The HTTP guard uses the credential's origin and repository scope, not
    its format or length. The writer makes no GET requests with the installation token.
- **Write allowlist** (enforced by unit tests), exactly:
  - `POST /app/installations/{id}/access_tokens`;
  - `POST /repos/{owner}/{repo}/pulls` (installation token scoped to the active project's repository);
  - the single guarded `git push` in §4.

  Any other method or path raises. No PATCH, PUT or DELETE. No merges, reviews, comments, labels or Project changes.
- **Headers:** use the same `Accept` and `X-GitHub-Api-Version` as the existing REST adapter.
- **Redaction:** strip the token, anything matching `ghs_`, `Bearer `, `basic `, and the key path's file content from every error, log line and UI message.

## 4. Building and publishing the change (Factory only, no coding agent)

**Preconditions** (checked when the preview opens and again on confirm):

- The development run state is `succeeded`, all checks passed and no guard failed.
- `diff.patch` exists and its SHA-256 equals the stored value.
- It is the latest succeeded development run for that Issue and approval hash (later feedback rounds win).
- The approval is re-verified on GitHub (GET): `Approved`, not `Stale` or `Superseded`, and its hash equals the run's approval hash.
- No pull request is recorded for this run.
  - The read adapter finds no pull request for `owner:branch` (`state=all`). If one exists, record it and show it instead (idempotent).
  - The remote branch does not exist (GET returns 404). If it exists without a pull request, refuse and say the owner must delete that branch on GitHub.
- Pull request readiness passes (§6).

**Steps:**

1. **Old worktree:**
   - If the run's development worktree is a valid git worktree, compute its diff SHA-256.
     - If it differs from the stored value, refuse: "The worktree changed after the run. Discard it or start a new run."
     - Otherwise remove the worktree and its local branch (same code as Discard).
   - If the folder is missing or is not a valid worktree, run `git worktree prune`, delete the local branch if present, and continue. The stored patch is the source of truth.
2. **New worktree:** clear any prior temporary publication worktree or stale registration and its local branch,
   run `git fetch origin dev`, then create a temporary worktree at the run's **base SHA** on branch
   `factory/issue-<n>-<hash8>` (the same name as the run).
3. **Apply:** run `git apply --check` on the stored patch, then `git apply --index`. If the check fails, refuse with the reason.
4. **Commit as the bot:**
   - Set `GIT_AUTHOR_NAME`, `GIT_AUTHOR_EMAIL`, `GIT_COMMITTER_NAME` and `GIT_COMMITTER_EMAIL` in the subprocess environment.
   - Use `-c commit.gpgsign=false` and `--no-verify`.
   - Write the message to a file as UTF-8 **without BOM**.
   - Subject: `<Issue title> (#<n>)`, at most 72 characters.
   - Body lines: `Refs #<n>`, `Approved proposal: <hash12>`, `Factory run: #<id>`, `Diff SHA-256: <sha>`.
   - Never `Fixes`, `Closes` or `Resolves`.
5. **Push:** `git push https://github.com/<owner>/<repo>.git HEAD:refs/heads/factory/issue-<n>-<hash8>`, as an argument list with `shell=False`.
   - Pass the token **only** through the subprocess environment, using `GIT_CONFIG_COUNT`, `GIT_CONFIG_KEY_n` and `GIT_CONFIG_VALUE_n`:
     - `http.https://github.com/.extraheader` = `AUTHORIZATION: basic <base64("x-access-token:" + token)>`;
     - `credential.helper` = empty string, which disables Git Credential Manager so the push can **never** fall back to the owner's stored credentials.
   - Also set `GIT_TERMINAL_PROMPT=0` and `GCM_INTERACTIVE=never`.
   - The token never appears in argv, a remote URL or `.git/config`.
   - Never `--force`. The only allowed refspec is `HEAD:refs/heads/factory/issue-<n>-<hash8>`.
6. **Pull request:** `POST /repos/{owner}/{repo}/pulls` with `head` = branch, `base` = the project's development branch (`dev`), the title and body from §5, and `draft: false`.
7. **Cleanup:** remove the temporary worktree and local branch in `finally`, even if opening the pull request fails
   after the push. A cleanup failure is a warning. The Factory never deletes the remote branch.
8. **Record:**
   - Create a run of kind `pull_request` linked to the development run, with the pull request number, URL, head SHA, bot login, timestamps and result.
   - Add a migration step after the current latest one; do not edit existing steps.
   - The operation may run synchronously within `FACTORY_PR_TIMEOUT_SECONDS`.

**Git allowlist:** extend it with `apply`, `commit` and the guarded `push` only. Update the argument guard and its tests. The Factory still never runs `merge`, `rebase`, `reset`, `tag` or `push --force`, and never pushes any ref other than `refs/heads/factory/issue-<n>-<hash8>`.

**Secret scan:** add `ghs_` and `-----BEGIN` to the diff scan patterns.

## 5. Pull request content (English)

- **Title:** `<Issue title> (#<n>)`.
- **Body sections:**
  - Summary (from the approved proposal).
  - Acceptance criteria (from the proposal and the Issue).
  - Changed files.
  - Checks run by the Factory, with results and durations.
  - Agent assumptions (escaped, truncated to 2,000 characters).
  - Approval: hash, link to the approval comment, verified at.
  - Cost: AI credits for the Issue.
  - Provenance: run ID, base SHA, diff SHA-256.
  - `Refs #<n>`.
  - The final line: "Opened by AI Software Factory. Requires human review; the Factory never merges."
- **Limits:** truncate the body to 60,000 characters. Never use closing keywords; closing the Issue is the owner's decision.

## 6. UI

- **Run page:**
  - **Open pull request** (currently disabled, *Coming later*) becomes enabled when the preconditions pass; otherwise it stays disabled with the reason.
  - When a pull request exists, the button is replaced by the pull request card.
- **Preview page:** shows the following, all escaped:
  - base branch, head branch, bot identity, title, body and changed files;
  - the exact GitHub writes that will happen: "Push branch `factory/issue-94-d30b734c`" and "Open a pull request to `dev`".

  It has two buttons, **Push branch and open pull request** and **Cancel**.
  - The confirm button is disabled after the first click.
  - Server-side, use one lock per run; a second request returns the existing result and never creates a second pull request.
- **Pull request card** (run page and Issue page):
  - number and link, state (open / closed / merged), head SHA;
  - check runs for the head commit (name, status and conclusion), read with the existing read-only adapter;
  - a **Refresh status** button (GET only).
  - When merged: "Merged into dev", plus links to `dev_site_url` and the repository's Actions page.
- **Settings → Pull request readiness** (read-only, with a **Check** button, not run on every page load). It shows:
  - key file found (path only, never its content);
  - App slug and bot login;
  - installed on the repository;
  - `repository_selection`: warn if `all`;
  - permissions: fail if `contents` or `pull_requests` is not `write`; warn on any permission besides metadata, contents and pull requests.
- **General:** English only; no horizontal overflow at 320, 768 and 1280 px.

## 7. Small fixes from the Slice 8 demo

1. **Discard workspace is idempotent:**
   - The button is disabled after the first click.
   - If the run is already discarded, show an info message.
   - If the folder is missing or not a valid worktree, run `git worktree prune`, delete the local branch and mark the run discarded.
2. **Discard error message:**
   - For worktree removal failures (for example "Invalid argument", "Permission denied" or "being used by another process"), never mention the internet connection or the repository.
   - Say instead: "Windows could not delete the workspace folder because a program is using it (for example a terminal running flutter run, or a terminal whose current folder is inside the workspace). Close it and click Discard workspace again."
   - Keep the raw git error in the logs.
3. **Visual check box:** add a last line: "When you finish, press q in that terminal and close it before Discard workspace."
4. **Image warning:** include the redirect target **host** (never the path or query string, which can hold signed tokens). Do not widen the allowlist in this slice; add a TECH_DEBT row.
5. **Version:** at the end of the slice, show 0.3.0 in the UI and in `pyproject.toml`.

## 8. Out of scope

Merging, approving or reviewing pull requests; comments on Issues or pull requests; labels; Project fields; closing Issues; updating the branch from `dev`; signed commits; webhooks; other repositories or stacks; triggering deployments.

## 9. Tests

- **Offline unit tests:**
  - JWT claims (`iss`, `iat`, `exp` at most 10 minutes) and RS256 with a test key generated in the test;
  - discovery parsing and the bot email format;
  - the write allowlist: any other method or path raises;
  - redaction;
  - push argv never contains the token;
  - push environment contains the extraheader, an empty `credential.helper`, `GIT_TERMINAL_PROMPT=0` and `GCM_INTERACTIVE=never`;
  - the refspec guard rejects `dev`, `main`, other refs and `--force`;
  - the commit message has no BOM and no closing keywords;
  - refusals: patch SHA mismatch, changed worktree, stale or superseded approval, an existing remote branch without a pull request, and a run that is not the latest;
  - an existing pull request is recorded and shown, not duplicated;
  - a double submit creates one pull request;
  - pull request body content and truncation;
  - readiness evaluation (fail and warn cases);
  - Discard idempotency and the new message;
  - the migration on a copy of a v-current database.
- **End-to-end with real git:**
  - a local bare repository acts as `origin`, with a `dev` branch;
  - build from a stored patch, commit as the bot and push;
  - assert the author, the committer and that exactly one new ref exists on the bare repository;
  - mock the HTTP calls.
- **Live tests:** do **not** add or run a live test that pushes or opens a pull request. You may add an opt-in readiness test (`FACTORY_LIVE_GITHUB_APP=1`: JWT GETs plus minting one token, which writes nothing to the repository), but do **not** run it. The owner verifies readiness in the demo.

## 10. Tech debt to add (next free IDs in `docs/TECH_DEBT.md`)

- Factory commits are not signed ("Verified"). The REST or GraphQL commit APIs could sign them later.
- The pull request branch starts at the run's base SHA. If `dev` moved, the owner uses "Update branch" on GitHub.
- Issue image redirect host not allowed (seen in execution #9); decide on the allowlist with evidence.
- Pull request status refresh is manual; there are no webhooks.
- The Issue stays open after the merge into `dev`; the owner closes it after promotion to `main`.

## 11. Acceptance demo (owner)

1. In `.env`, set the two variables from §2. Start the Factory. Go to **Settings → Pull request readiness → Check**. It shows *Ready* and the bot login `<slug>[bot]`.
2. Open execution #9 (Issue #94) and click **Open pull request**. Review the preview, then click **Push branch and open pull request**.
3. On GitHub, a pull request to `dev` appears:
   - authored by `<slug>[bot]`;
   - its body contains `Refs #94`;
   - the CI checks `test` and `build` run.
4. The owner reviews, approves and merges in GitHub. After **Refresh status**, the Factory shows *Merged* and the dev site link.
5. The dev site shows the four top-bar elements with the same height. Issue #94 is still open.
6. The offline suite is green, `docs/TECH_DEBT.md` is updated, and the README documents the App setup and the two variables.
