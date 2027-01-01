# Working rules for coding agents — AI Software Factory

These rules apply to every chat and every slice. The owner (@yesithv) wants a **lightweight process**: small, working increments that move the Factory towards its first complete cycle as fast as possible.

## Goal

The first MVP cycle (GitHub Issue → AI analysis + evidence check → **human approval verified from GitHub** → coding agent in an isolated checkout → tests → PR to `dev` opened with a separate bot identity) is complete since v0.3.0; v0.4.0 adds the promotion PR from `dev` to `main`.
Keep changes small and demoable.

## Sources of truth

- Current behaviour: the code, then `README.md` and `docs/` (start at `docs/README.md`).
- Brief of the slice in progress: `docs/SLICE_<N>_REQUIREMENTS.md`; move it to `docs/history/` when it closes.
- Original spec and closed briefs (history, not current behaviour): `docs/history/`.
- Known debt: `docs/TECH_DEBT.md`. Read it before planning. Do not fix debt unless the brief asks for it.

## Environment

Windows, PowerShell, Python 3.13, Ollama `llama3.2:latest` on CPU (live model runs take minutes). Use the commands documented in `README.md`.

## Hard safety rules (never break)

1. The Factory writes to GitHub only through the GitHub App writer, and only to: mint an installation token, push one new `factory/issue-<n>-<hash8>` branch (never `--force`), open one pull request from that branch to `dev`, and open one promotion pull request from `dev` to `main`. Everything else is read-only: the REST adapter is GET/HEAD only, and GraphQL runs only allowlisted queries, never mutations. The Factory never approves, merges, closes, labels or comments; the owner merges.
2. You never push, tag, rewrite history, delete branches or change remotes. The owner does that.
3. Never print, log, store or commit secrets. `.env` stays ignored. Before each commit, scan new or changed fixtures and recordings for `ghp_`, `github_pat_`, `Authorization`, `Bearer` and local user paths.
4. Never modify `instance/factory.db` directly. Schema changes go through `app/db/migrations.py` (backup first). Real-data checks run on a temporary copy outside the repo, deleted afterwards.
5. All UI text is English (en-US).
6. All LLM output is a proposal. Validation may only downgrade a recommendation, never upgrade it.

## Lightweight process

- **Branch:** one per slice, `slice-<N>-<short-name>`, created from up-to-date `main`.
- **Start:** post a plan of at most 15 lines (files, approach, risks) and **continue without waiting** for approval.
- **Decide defaults yourself.** No question wizards. List the assumptions you made in the final summary.
- **Stop and ask only if:**
  - a hard safety rule or a hard guarantee would fail;
  - a secret is found;
  - the work needs a GitHub write, a new token or a new token scope;
  - real user data would be migrated, changed or deleted;
  - the brief is contradictory or impossible as written.
- **Not a reason to stop:** quality changes in llama3.2 output (wording, confidence, classification). Record them as `known_failures` and, if they matter, in `docs/TECH_DEBT.md`.
- **Live Ollama regression** only when a prompt changes. Otherwise run the offline suite only.
- **Commits:** at least one per slice, Conventional Commits, offline suite green in every commit.
- **Commit messages never contain a BOM:** use `git commit -m`, or a message file written without BOM (`[System.IO.File]::WriteAllText(path, text, (New-Object System.Text.UTF8Encoding $false))`).
- **Tech debt:** anything postponed, simplified or knowingly weak gets a row in `docs/TECH_DEBT.md` in the same commit.
- **Docs:** written in English and updated in the same commit as the code they describe.
- **Done means demoable:** each slice ends with something the owner can see working in the UI.

## Project facts

- Offline tests never start real programs: an autouse fixture blocks them unless a test opts in with
  `@pytest.mark.local_processes("git")`; the `app` fixture injects the scripted `FakeProcessRunner`.
- Copilot CLI 1.0.129 rejects `--max-ai-credits` below 30 (`FACTORY_CODING_MAX_AI_CREDITS` accepts 30–1000). The prompt
  goes through stdin; the opt-in live smoke test (`FACTORY_LIVE_COPILOT=1`) confirmed it, also with `--disallow-temp-dir`.
- Models by stage: `app/services/stage_models.py` is the only place that builds an LLM provider or a coding agent. A run
  executes with the provider and model recorded on it, never with the current choice.
- Claude Code: never add `--bare` (it ignores the owner's plan sign-in). The `result`
  event is not always the last line of `stream-json`, and `claude auth status` prints the account's email (never log it).
- The owner's global git config sets `safe.bareRepository=explicit`: tests that read a local bare repository must pass
  `--git-dir=<bare>` (see `bare_git` in `tests/test_pull_request.py`); pushing to it by absolute path works.

## End-of-slice summary (max 15 lines)

1. What works now and how to see it in the UI.
2. Tests run and their results.
3. Assumptions made and debt added (TD IDs).
4. Output of `git --no-pager log --oneline main..HEAD` and `git status --short`.
