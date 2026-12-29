# Slice 10 — Promotion pull request (`dev` → `main`) opened by the bot

> **Historical document.** It records what was requested at the time, not the current behaviour. See the
> [current documentation](../README.md).

**Branch:** `slice-10-promotion`, created from `main` (`80669e6`, v0.3.0).
**Rules:** follow `AGENTS.md`. Lightweight: plan of at most 15 lines, then build.
**Write authorization:** the owner authorizes exactly **one** new GitHub write: `POST /repos/{owner}/{repo}/pulls` with head = the project's development branch and base = its stable branch, sent with the GitHub App installation token, and only as code that runs after the owner's confirm click in the UI. No push, no branch creation, no other write. The coding agent building this slice must never send a real request to GitHub. Tests mock HTTP. Never open, print or copy the private key file or values from `.env`.

## Goal

After an Issue's change is merged into `dev`, the owner promotes `dev` to `main` (production) from the Factory:

1. The Factory shows what `dev` has that `main` does not (commits and Issues), read-only.
2. The owner ticks which Issues the promotion delivers and confirms.
3. The bot opens one pull request `dev` → `main` whose body has `Closes #N` for each ticked Issue.
4. The owner reviews, approves and merges in GitHub. GitHub closes the ticked Issues because `main` is the default branch.
5. The Factory shows the merge, the production site link and whether each Issue is now closed.

The Factory never merges, approves, closes Issues through the API, or touches `dev`/`main` directly. A human merge is what closes the Issues.

**First use:** promote Issue #94 (PR #95 by the bot, merged into `dev` in `3189cc3`, dev site verified) and close #94.

## Why the bot must open it

- `main-protection` requires a pull request, an approving review and the checks `test`, `build` and `PR a main solo desde dev`. `.github/CODEOWNERS` is `* @yesithv`. `main` has **no bypass**.
- GitHub does not let an author approve their own pull request. A promotion PR opened by `yesithv` can never be approved, so it can never be merged.
- The bot (GitHub App `yesithv-factory-github-bot`, installed only on `yesithv/lego-custom-character`, Contents and Pull requests read and write) already opened PR #95. A PR it opens can be approved by the owner as code owner.

## Evidence (2026-12-28)

- PR #95 "Ajustar el íconos (#94)": created by `yesithv-factory-github-bot[bot]`, approved and merged by `yesithv` into `dev` (`3189cc3`). Checks: `test`, `build`, GitGuardian passed; `deploy` and `PR a main solo desde dev` skipped (normal for a PR to `dev`).
- The Factory recorded it (run #11) and showed "Merged into dev" after **Refresh status**.
- The head branch was deleted after the merge, apparently by the workflow `Borrar rama mezclada`. Its behaviour for head `dev` is **unknown**. Deleting `dev` would be serious.
- Earlier, `dev` was ahead of `main` and also 2 commits behind it (merge commits of earlier promotions).

## 1. UI

- **Project page (Run For Win) → new card "Promotion to main":**
  - `dev` ahead / behind `main` (from GET compare); behind > 0 is info only;
  - the latest promotion pull request, if any, with its state;
  - **Prepare promotion** button. Disabled with the reason when: ahead = 0, pull request readiness fails, or a development or pull request run of this project is active.
- **Promotion preview page** (nothing written yet):
  - the exact single write: "Open a pull request from `dev` to `main`";
  - `dev` head SHA (12 chars) and ahead/behind;
  - commits: short SHA, first line, author (max 100, then "and N more");
  - **Issues to close** (checkboxes, see §2);
  - **Issues that will close anyway**: closing keywords already in commit messages (see §2);
  - the rendered title and body;
  - buttons **Open promotion pull request** (double-submit safe) and **Cancel**.
- **Promotion card after confirm:** pull request link, state, checks on the head SHA (GET), **Refresh status**.
  - When merged: "Merged into main", links to the production site (`stable_site_url`) and to the Actions page.
  - For every ticked Issue, its state after refresh: *Closed* or *Still open*. If still open, show "Close it on GitHub" with the Issue link.
  - After a merge, check that the development branch still exists (GET branch). If it returns 404, show a red warning: "The dev branch was deleted after the merge. Open the pull request on GitHub and click Restore branch."
- **General:** English only; no horizontal overflow at 320, 768 and 1280 px.

## 2. Issues and closing keywords

- **Candidates** (verify each with GET: it is an Issue, not a pull request, and it is open; max 20):
  - Issues with a Factory pull request recorded as merged into the development branch: **ticked by default** (for example #94);
  - Issue numbers referenced as `(#N)` or `Refs #N` in the compare commits: **not ticked** by default.
- **Closing keywords already present:** detect `\b(close[sd]?|fix(e[sd])?|resolve[sd]?)\s*:?\s+#(\d+)\b` (case-insensitive) in the compare commit messages. List them as "will also close when merged into main". They cannot be unticked; the owner must know before merging.
- The body has `Closes #N` **only** for Issues the owner ticked. Unticked candidates appear as `Refs #N`.

## 3. Pull request content

- **Title:** `Promote dev to main (YYYY-MM-DD)`, owner's local date.
- **Body** (English, max 60,000 characters; truncate the commit list first):
  - one-line summary: N commits from `dev` at `<sha12>`;
  - `## Issues closed by this promotion`: `Closes #N — <title>` per ticked Issue;
  - `## Issues that commit messages will also close` (if any);
  - `## Other Issues referenced`: `Refs #N — <title>`;
  - `## Commits`;
  - `## How to merge`: "Use **Create a merge commit**. Squash or rebase would copy dev's commits onto main with new SHAs and make the next promotion conflict.";
  - footer: "Opened by AI Software Factory. Requires human review; the Factory never merges."

## 4. Writer, allowlist and preconditions

- **Allowlist:** `POST /repos/{owner}/{repo}/pulls` with the installation token is allowed only when the JSON body's (head, base) is either (`factory/issue-<n>-<hash8>`, development branch) or (development branch, stable branch) of the configured project. Validate the body before sending; anything else raises `WriteNotAllowed`. Update the table-driven allowlist test with both allowed pairs and blocked pairs (for example (`main`, `dev`), (`dev`, `dev`), (`feature/x`, `main`)).
- **Token for promotion:** mint it with `permissions: {"pull_requests": "write"}` only (least privilege), scoped to the repository.
- **Reads** (GET, read-only adapter): `compare/{stable}...{dev}`, open pull requests with head `{owner}:{dev}` and base `{stable}`, Issues, branch, check runs.
- **Preconditions** (checked on preview and again on confirm):
  - pull request readiness passes;
  - ahead > 0;
  - no open pull request with head `dev` and base `main`. If one exists, record it and show it instead (idempotent);
  - the `dev` head SHA on confirm equals the one shown in the preview. Otherwise refuse: "dev moved since the preview. Prepare the promotion again.";
  - no active development or pull request run for the project.
- **Record:** a new run kind `promotion` (manual) and a promotion record: pull request number and URL, head SHA, ticked Issues, Issues closed by commit keywords, state, last read. Use a new migration step after the latest (backup first, as usual).
- **Project field:** `stable_site_url`, editable. The migration fills `https://yesithv.github.io/lego-custom-character/` for Run For Win only.

## 5. Small items

1. **AGENTS.md rule 1:** the owner authorizes replacing rule 1 with exactly:
   `1. The Factory writes to GitHub only through the GitHub App writer, and only to: mint an installation token, push one new factory/issue-<n>-<hash8> branch (never --force), open one pull request from that branch to dev, and open one promotion pull request from dev to main. Everything else is read-only: the REST adapter is GET/HEAD only, and GraphQL runs only allowlisted queries, never mutations. The Factory never approves, merges, closes, labels or comments; the owner merges.`
   Keep the code formatting of the current rule (backticks around branch names and `--force`).
2. **README:** a short section "Promote dev to main", including "merge with Create a merge commit" and "check that dev still exists after the merge".
3. **Version:** 0.4.0 in the UI and `pyproject.toml`.

## 6. Out of scope

Merging; closing Issues through the API; comments, labels, Project fields; updating `dev` from `main`; tags or GitHub Releases in the game repository; deployment status beyond links; webhooks; other repositories.

## 7. Tests

- **Offline unit tests:** compare parsing (ahead, behind, commits); candidate Issues and default ticks; closing keyword detection (including `Fixes: #12`, `closes #3`, and no match for `#94` alone or `Refs #94`); title and body rendering and truncation; allowlist table; token permissions for promotion; preconditions (ahead 0, existing open PR recorded not duplicated, dev moved, active run); double submit opens one pull request; refresh with merged state, Issue states and the dev-deleted warning; migration on a copy of a current database.
- **End-to-end:** through the real writer `httpx` client and its event hooks with `httpx.MockTransport` (no network): mint token → POST pulls (dev → main) → refresh.
- **Live tests:** do not add or run any live test that opens a pull request.

## 8. Tech debt to add (next free IDs in `docs/TECH_DEBT.md`)

- The Factory does not sync `main` back into `dev` (behind > 0 is shown only).
- No production deployment status; links only.
- The branch-deletion workflow of the game repository is not inspected by the Factory; only a post-merge check of `dev` exists.
- Issues are closed by GitHub only because `main` is the default branch; another default branch would need a different approach.

## 9. Acceptance demo (owner)

1. Start the Factory. **Settings → Pull request readiness → Check** shows *Ready*.
2. Project **Run For Win** → **Promotion to main** → **Prepare promotion**. The preview lists the commits from `dev`, including "Ajustar el íconos (#94)" and the merge of PR #95. #94 is ticked.
3. Click **Open promotion pull request**. On GitHub, a pull request `main` ← `dev` appears, created by `yesithv-factory-github-bot[bot]`, with `Closes #94`. The checks `test`, `build` and `PR a main solo desde dev` run and pass.
4. The owner approves it as code owner and merges it with **Create a merge commit**.
5. Issue #94 is closed by GitHub. The production site shows the four top-bar elements with the same height. `dev` still exists.
6. **Refresh status** in the Factory shows "Merged into main", the production link and #94 *Closed*.
7. Offline suite green, `docs/TECH_DEBT.md` updated, README updated, UI shows 0.4.0.
