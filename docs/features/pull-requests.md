# Pull requests

[Documentation index](../README.md)

The only GitHub writes of the Factory are made with a GitHub App's bot identity, after you confirm them in the UI.
For a developed Issue they are: **push one branch** and **open one pull request** to the development branch (`dev`
for Run For Win). The [promotion](promotion.md) adds one more pull request. The coding agent never commits or pushes.

## Open a pull request

1. On a succeeded development run, click **Open pull request**. It is enabled when local checks pass (all checks
   passed, no guard failed, `diff.patch` matches its SHA-256, this is the latest succeeded run of that approval,
   the App is configured); otherwise it stays disabled with the reason.
2. The **preview** (GitHub is only read) verifies the approval again (*Approved*, not *Stale* or *Superseded*,
   same hash), that no pull request exists for `<owner>:factory/issue-<n>-<hash8>` (one found is recorded and
   shown instead) and that the branch does not exist on GitHub (or see
   [Resume an interrupted pull request](#resume-an-interrupted-pull-request)), and checks pull request readiness. It shows the base and head branches, the run's base commit, how
   many commits the base branch moved since (then use GitHub's *Update branch*), the bot identity, the title, the description, the changed
   files, the commit message and the exact writes: *Push branch* and *Open a pull request to `dev`*.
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
     If the push succeeded but no pull request opened, click **Open pull request** again.
4. The run page and the Issue page show the **pull request card**: number and link, state, head SHA, the check runs
   of the head commit and **Refresh status** (GET only). After you merge on GitHub it shows **Merged into dev**
   with the project's **Dev site URL** and the repository's Actions page. The Issue stays open; the
   [promotion](promotion.md) to `main` closes it.

## Resume an interrupted pull request

If the Factory stops, or GitHub returns an error, after the push and before the pull request opens, click **Open pull
request** again. When the branch on GitHub is exactly the commit that the Factory recorded for the same run (same
approval hash, base branch, base commit and diff), the preview says *Exactly 1 write*: the Factory checks the approval
again and opens the pull request without another push.

Any other commit on that branch is refused, for example when somebody added a commit or another run pushed it. Check
what it contains, and delete the branch on GitHub only if you do not need it: the Factory never deletes a remote
branch and never pushes with `--force`.

## Pull request content

The description has the summary and acceptance criteria (from the approved proposal and the Issue's *Acceptance
criteria* list), changed files, the checks the Factory ran with durations, the agent's assumptions (escaped, at most
2,000 characters), the approval (hash, comment link, verification time), the Issue's development cost, the provenance
(run, base SHA, diff SHA-256), `Refs #<n>` and the line "Opened by AI Software Factory. Requires human review; the
Factory never merges." It is limited to 60,000 characters; untrusted text gets no @mentions, `#` references or
closing keywords.

## GitHub App setup

Once, by the owner:

1. Register an App under your account with Repository permissions **Contents: Read and write** and **Pull requests:
   Read and write** (Metadata: Read-only is mandatory) and nothing else; webhook inactive; installable only on this
   account.
2. Install it with "Only select repositories" on the managed repository.
3. Generate a private key and keep the `.pem` **outside** this repository and outside `FACTORY_WORKSPACES_DIR` (for
   example `C:\YesithV\AI-Fatory\secrets\factory-bot.pem`).
4. Set `FACTORY_GITHUB_APP_CLIENT_ID` (the `Iv...` client ID, used as the JWT issuer) and
   `FACTORY_GITHUB_APP_PRIVATE_KEY_PATH` in `.env` and restart.
5. Click **Settings → Pull request readiness → Check**.

The check shows the key file (path only), the App slug and bot login, the installation, a warning if the App is
installed on all repositories, and fails unless Contents and Pull requests are *write* (other permissions are
warnings). It uses the App JWT (RS256, 9 minutes) for `/app` and the repository's installation endpoint, and the
read-only REST adapter (owner token or anonymous) for `/users/{slug}[bot]`. It never mints an installation token.
A failed HTTP request shows its endpoint path and status. The key is read only to sign.
