# Promotion (`dev` → `main`)

[Documentation index](../README.md)

After one or more Factory [pull requests](pull-requests.md) are merged into `dev` and the dev site looks right,
promote `dev` to `main` (production) from the Factory. The bot opens the promotion pull request because `main`
requires an approving review by the code owner, and GitHub never lets you approve your own pull request.

Branch names are the project's development and stable branches (`dev` and `main` for Run For Win).

## Steps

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
     checked with a GET (an open Issue, not a pull request; at most 20, with a warning beyond that);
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
