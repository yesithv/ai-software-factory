# Known limitations and roadmap

[Documentation index](README.md) · Full list of accepted debt: [TECH_DEBT.md](TECH_DEBT.md)

## Model quality

`llama3.2` (3B) is small. The regression baselines document its known weaknesses (see the
[Slice 6 acceptance matrix](history/ACCEPTANCE_SLICE_6.md)).

- It sometimes copies Spanish facts instead of restating them in English, and writes Evidence Check reasons in
  Spanish when the Issue or its candidates are in Spanish (both flagged).
- It can invent numbers (flagged by a warning) or drop part of the scope.
- In the Evidence Check it often under-calls relations: it missed a re-report of a closed Issue and called the merged
  PR that closed an Issue "not related". GitHub's own links are therefore always shown, and every retrieved candidate
  stays visible on the Issue page.
- It can make assumptions that contradict a constraint. Only "do not add more / do not increase" constraints are
  checked automatically, so always read the original constraints shown next to the proposal.

## Factory

- **Keyword retrieval**: the Evidence Check finds candidates by shared words. A duplicate written in another
  language, or with no word in common, can be missed. "No candidates found" never proves there are none.
- **CPU timings**: an Evidence Check with 8 candidates took 68–106 s on CPU (about 25 s with 2 candidates), on top
  of the analysis itself.
- **Reproducibility**: analyses use temperature 0 and a fixed seed. However, Ollama reuses the prompt cache of the
  previous request, so analyzing the same Issue again can produce a slightly different proposal. Proposals and
  Evidence Checks keep the raw model output they were built from (up to 20,000 characters), so results stay auditable.
- Numbers written as words ("ten obstacles") are not detected by the number check.
- The analysis queue is in memory. Runs queued at shutdown become *Interrupted* (never silently lost). A development
  run interrupted by a restart keeps its worktree; a coding agent process that is still alive is never killed, but
  its workspace cannot be discarded and no development starts until it ends.
- One Factory process per database. Projects can be added and edited, but not deleted, from the UI.
- Approved development supports Flutter projects only, one run at a time.
- Pull requests start at the run's base commit (use *Update branch* on GitHub if `dev` moved), are not signed
  (*Verified*), and their status is refreshed by hand.
- Proposal comments, Project updates, merges and deployments are intentionally not done by the Factory.
- Approval checks, pull requests and promotions run inside the web request (the batch approval check covers at most
  20 Issues within about a minute; a pull request is bounded by `FACTORY_PR_TIMEOUT_SECONDS`).
- Promotions: the Factory never updates `dev` from `main` (behind > 0 is only shown), shows links instead of a
  production deployment status, and only checks after a merge whether `dev` still exists. GitHub closes the ticked
  Issues because `main` is the default branch; GitHub lists at most 250 commits of a comparison, so keywords and
  references in later commits are not read (a warning says so).

## Roadmap

Delivered:

| Version | Content |
|---|---|
| v0.1 | GitHub Issues, local AI analysis, execution history |
| v0.2 | Evidence Check and GitHub Project status (Slice 6), read-only Approval Gate (Slice 7) |
| v0.3 | Approved development with Copilot CLI (Slice 8), pull request to `dev` with a GitHub App bot (Slice 9) |
| v0.4 | Promotion pull request from `dev` to `main` (Slice 10) |

In development: Claude Code as a coding agent, and the provider and model of each stage chosen in Settings.

Next ideas (not committed): a persistent queue, better duplicate retrieval, prompt versions measured with the
regression harness, signed commits, webhooks for pull request status and additional LLM providers.

The original briefs are in [history](history/README.md).
