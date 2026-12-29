# Slice 8 — Approved development with a coding agent (local, no PR)

> **Historical document.** It records what was requested at the time, not the current behaviour. See the
> [current documentation](../README.md).

**Branch:** `slice-8-coding-agent`, created from `main` (v0.2.0).
**Rules:** follow `AGENTS.md`. Lightweight: plan of at most 15 lines, then build.

## Goal

On a proposal with a verified **Approved** decision, **Start Approved Development** works end to end on this PC:

1. Re-verify the approval.
2. Create an isolated git worktree from up-to-date `origin/dev` of the managed repository.
3. Run GitHub Copilot CLI non-interactively with narrow permissions.
4. Let the Factory itself run the project checks.
5. Show the diff, check results, agent summary and cost in the UI.

Nothing is pushed, no PR is opened and nothing is written to GitHub. Opening the PR with a separate bot identity is Slice 9.

## Evidence from the manual spike (Issue #94, 2026-12-26)

- Copilot CLI 1.0.129 on Windows, logged in with the owner's account.
- Run settings: `-p`, `--allow-tool` for `read`, `write`, `shell(flutter:*)` and `shell(dart:*)`, plus `--deny-tool shell(git:*)`, `--no-ask-user` and `--attachment` with the Issue image.
- Result: exit code 0 in about 2 minutes, 16.47 AI credits, 3 files changed (+35 −23).
- The agent introduced a syntax error, saw it in `flutter analyze`, and fixed it in the same session.
- Final state: `flutter analyze` clean, `flutter test` 398/398 passing (397 before, plus 1 new test).
- The agent searched for "roulette/wheel" before editing. Those words appear only in the image, so the attachment was used.
- **Pitfall 1:** in Windows PowerShell 5.1, a `-p` argument that contains double quotes is split and fails with "Invalid command format". Never build a command string; see §3.
- **Pitfall 2:** after the run the CLI warned "Permission settings were not preserved". Never use `--resume` or `--continue`; every attempt is a new session with the full flag set.
- **Pitfall 3:** on this PC `flutter run -d chrome` and `flutter run -d edge` fail to launch the browser. Visual checks use `-d web-server` (see TD below).

## 1. Configuration (`.env`, documented in `.env.example` and README)

| Variable | Default | Purpose |
|---|---|---|
| `FACTORY_WORKSPACES_DIR` | `<factory root>\..\factory-workspaces` | Managed clone and worktrees. Must resolve **outside** the Factory repository; refuse to start otherwise. |
| `FACTORY_CODING_AGENT_CMD` | `copilot` | Copilot CLI executable. |
| `FACTORY_CODING_MODEL` | empty (CLI default) | Passed as `--model` when set. |
| `FACTORY_CODING_MAX_AI_CREDITS` | `60` | Passed as `--max-ai-credits`. |
| `FACTORY_CODING_TIMEOUT_SECONDS` | `1800` | Wall-clock limit per agent attempt. |
| `FACTORY_CODING_MAX_ATTEMPTS` | `2` | Agent attempts per development run (see §4). |
| `FACTORY_CHECK_TIMEOUT_SECONDS` | `900` | Limit per project check. |

Project checks are per project: Run For Win uses `flutter pub get`, `flutter analyze` and `flutter test`. `flutter build web --release` is optional and off by default.

## 2. Workspace

- **Managed clone:** at `<workspaces>\<owner>__<repo>\repo`, cloned once over anonymous HTTPS (a public read), with `core.longpaths=true`. Never use the owner's own checkout.
- **Each run:**
  1. `git fetch origin dev`.
  2. `git worktree add -b factory/issue-<n>-<approval_hash[:8]> <workspaces>\<owner>__<repo>\wt\i<n>-r<run_id> origin/dev`.
  3. Record the base commit SHA.
- **Allowed git commands for the Factory:** clone, fetch, worktree add, worktree remove, status, diff, rev-parse and branch -D (local only). The Factory **never** runs commit, push, tag, merge, rebase or reset. Add an argument guard and tests that reject anything else.
- **Per-run artifacts:** stored in `<workspaces>\runs\r<run_id>\`, outside the worktree: `task.md`, attachments, `stdout.log`, `stderr.log`, `session.md`, `usage.json`, `checks\*.log` and `diff.patch`.
- **Discard workspace** removes the worktree and its local branch. Artifacts are kept.

## 3. Running the agent

- **Subprocess:** use an argument list, `shell=False`, with `cwd` set to the worktree. Pass the prompt through **stdin** (piped input is non-interactive). If the installed CLI does not accept that, fall back to `-p` with a short instruction that references `@<run_dir>\task.md`, plus `--add-dir <run_dir>`. Choose the method with the opt-in live smoke test and document it.
- **Required flags:** `--allow-tool read`, `--allow-tool write`, `--allow-tool "shell(flutter:*)"`, `--allow-tool "shell(dart:*)"`, `--deny-tool "shell(git:*)"`, `--deny-tool "shell(gh:*)"`, `--no-ask-user`, `--disable-builtin-mcps`, `--no-auto-update`, `--max-ai-credits <N>`, `--share <run_dir>\session.md` and `--usage-output-file <run_dir>\usage.json`. Add `--model` only when it is configured, and one `--attachment` per downloaded image.
- **Forbidden flags:** `--allow-all`, `--yolo`, `--allow-all-tools`, `--allow-all-paths`, `--allow-all-urls`, `--allow-url`, `--trust-folder`, `--resume`, `--continue` and `--share-gist`. Enforce this with a unit test.
- **Environment:** build it from an allowlist (PATH, SystemRoot, windir, ComSpec, PATHEXT, USERPROFILE, HOMEDRIVE, HOMEPATH, APPDATA, LOCALAPPDATA, TEMP, TMP, PROGRAMDATA, ProgramFiles*, NUMBER_OF_PROCESSORS, PROCESSOR_*, OS, plus PUB_CACHE, FLUTTER_ROOT and JAVA_HOME when present). Never pass `GITHUB_TOKEN`, `GH_TOKEN`, `COPILOT_GITHUB_TOKEN`, or any name containing TOKEN, SECRET, PASSWORD or KEY. The CLI then uses the owner's `/login` credentials. This resolves TD-12.
- **Task prompt (`task.md`):** the rules first, then the data inside clear delimiters, marked as untrusted:
  - Rules: minimal change; follow the existing style; add or update tests where sensible; do not use git; run `flutter analyze` and `flutter test` and fix the failures you introduced; end with the changed files, the test results and any assumptions.
  - Data: repository, Issue number and title; the Issue body with markup stripped and image URLs listed; and, from the approved proposal, summary, constraints, acceptance criteria and clarification questions.
  - If the proposal includes clarification questions, tell the agent to choose the most reasonable interpretation consistent with the Issue text and list it as an assumption. It must not stop.
- **Issue images (best effort, GET only):** download at most 3 images from the Issue body. Accept only `https://github.com/user-attachments/` and `https://*.githubusercontent.com/` URLs, with `image/*` content type and at most 5 MB each. Store them in the run dir and attach them. If a download fails, record a warning and continue. This partially resolves TD-29.
- **Timeout:** on timeout, kill the whole process tree and mark the attempt `timeout`.

## 4. Checks, retry and guards (the Factory does not trust the agent's summary)

1. After each attempt, the Factory runs the project checks itself in the worktree and stores the logs.
2. If a check fails and attempts remain, it starts **one new session** whose prompt contains the original task plus the last 80 lines of each failed check.
3. **Scope guard:** the run fails if any of these is true:
   - HEAD moved from the base commit;
   - a changed path is under `.github/`, is a `CODEOWNERS` file, or lies outside the worktree;
   - the diff contains `ghp_`, `github_pat_`, `Authorization:` or `BEGIN .*PRIVATE KEY`.
4. The run gets warnings, not a failure, when `pubspec.yaml` or `pubspec.lock` changes or the diff exceeds 500 changed lines.
5. **Result:** store `diff.patch` (`git diff` against base, including new files) and its SHA-256 as the immutable development result. Leave the changes **uncommitted**; Slice 9 commits them with the bot identity.

## 5. Approval and runs

- **Approval guard:** **Start Approved Development** first re-runs the approval check for the Issue (GET only). It proceeds only if the latest proposal is still `Approved` and not `Stale` or `Superseded`; otherwise it refuses with the reason. This addresses TD-25 at start time.
- **Concurrency:** at most one development run at a time across the Factory, and at most one per Issue.
- **Run record:** use run kind `development`. States: `queued`, `preparing_workspace`, `agent_running`, `checks_running`, then `succeeded`, `failed` or `interrupted`. Record approval hash, base SHA, branch, worktree path, CLI version, model and AI credits (from `usage.json`), attempts, exit codes, durations, check results, warnings, diff SHA-256 and artifact paths.
- **Migration v3 → v4:** through `app/db/migrations.py` (backup first, idempotent).
- **Restart:** an interrupted run keeps its worktree for inspection. Record the child PID and, on the next start, report it if the process is still alive. Do not kill unknown processes.

## 6. UI

- **Approved proposal:** **Start Approved Development** becomes enabled when the readiness checks pass: CLI, git and Flutter found (versions shown), workspaces dir valid. Otherwise it stays disabled with the reason.
- **Development run page:**
  - progress states;
  - base `dev` SHA, branch and worktree path;
  - attempts, duration and AI credits;
  - check results with the last log lines;
  - changed files and a unified diff viewer (escaped text);
  - the agent's final summary (escaped);
  - warnings and guard failures;
  - transcript and logs viewable as escaped text;
  - **Discard workspace**;
  - **Open pull request**, disabled and labelled *Coming later*.
- **Visual check box:** show the exact commands to preview the worktree locally:

  ```
  cd <worktree>
  flutter run -d web-server --web-port 8080 --release
  ```

  Then open http://localhost:8080.
- **Other surfaces:** the Issue page and dashboard show the latest development run state. Settings shows a read-only **Development readiness** section.
- **General:** English only; no overflow at 320, 768 and 1280 px.

## 7. Small fix promised from Slice 7 testing

The Ollama adapter retries **once** after a connection error (connection refused or reset), not after a timeout. A VPN change on this PC sometimes drops the local connection.

## 8. Out of scope

Commits, push, PR, the GitHub App, Project field updates, comments, other projects or stacks, parallel runs, and a persistent queue.

## 9. Tests

- **Offline (fakes for git, CLI and Flutter runners):**
  - argument list (required and forbidden flags);
  - environment scrubbing;
  - path validation (workspaces outside the repo; worktree under the workspaces dir);
  - git command guard;
  - approval re-verification refusals (not approved, stale, superseded);
  - retry with failure context, and the maximum number of attempts;
  - timeout kills the tree;
  - scope guard cases;
  - diff secret scan;
  - image download allowlist and size limit;
  - migration v3 → v4;
  - routes;
  - English UI and responsive check.
- **Opt-in live smoke test** (`FACTORY_LIVE_COPILOT=1`; costs AI credits): in a temporary local git repo (not the game), ask the agent to create `hello.txt` containing `hi`, with `--max-ai-credits 10`. Assert that the file exists, HEAD is unchanged and `usage.json` exists. This test also confirms the prompt-passing method and that a never-trusted folder works without `--trust-folder`. **If the CLI refuses to work in an untrusted folder, stop and report:** that is a blocker.

## 10. Tech debt to add (next IDs)

- Local visual preview from the UI: build and serve the worktree with one click. Today it is a manual `-d web-server` command, because Chrome and Edge launch fails on this PC.
- `shell(flutter:*)` and `shell(dart:*)` can run arbitrary project code, so the allowlist is not a hard boundary. Evaluate the CLI `--sandbox` option on Windows; today isolation relies on the worktree and the scrubbed environment.
- Orphaned agent processes if the Factory crashes mid-run (reported, not killed).
- AI credit consumption per run: show totals per month; consider a budget limit.
- The in-memory queue (TD-07) is still accepted; long development runs are lost on restart.

## 11. Acceptance demo

1. Issue #94 shows **Approved**. Click **Start Approved Development**.
2. The run passes through its states and succeeds in a few minutes. The diff touches the home page and roulette button files; `flutter analyze` and `flutter test` pass; AI credits are shown.
3. Using the visual check commands, the owner opens the game at http://localhost:8080 and compares the icons with the Issue image.
4. **Discard workspace** removes the worktree; the artifacts remain.
5. Offline suite green; `docs/TECH_DEBT.md` updated; the README documents prerequisites (Copilot CLI installed and logged in with `/login`, Flutter, git) and the AI credit cost.
