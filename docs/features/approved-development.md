# Approved development

[Documentation index](../README.md)

On an **Approved** proposal, the coding agent implements the change in an isolated worktree on this PC, and the
Factory runs the project checks itself. Nothing is pushed or published by this step. **Settings →
Models by stage** chooses the agent and its model: Claude Code, GitHub Copilot CLI, or Claude Code with a local Ollama
model ([details](../configuration.md#models-by-stage)).

**Start Approved Development** is enabled when **Settings → Development readiness** passes (coding agent, Git and
Flutter found, Claude Code signed in, workspaces folder valid), no development run is active and no earlier workspace of the Issue is left.
Only Flutter projects are supported.

## What a click does

1. **Re-verifies the approval** from GitHub (the Issue and its comments, GET only). It refuses if the proposal is
   not the current one (*Superseded*), the Issue changed (*Stale*) or the latest decision is not *Approved*.
2. **Prepares the workspace** under `FACTORY_WORKSPACES_DIR` (default `..\factory-workspaces`, always outside this
   repository): a managed clone `<owner>__<repo>\repo` (anonymous HTTPS, cloned once, `core.longpaths=true`),
   `git fetch origin <development branch>` (`dev` for Run For Win), then a worktree `wt\i<n>-r<run>` on the new
   local branch `factory/issue-<n>-<hash[:8]>` from that branch. The base commit is recorded.
3. **Runs the agent** with an argument list (never a shell string) and the prompt on stdin, in the worktree. Its
   permissions are described in [Agent permissions](#agent-permissions). For the Copilot CLI: `--allow-tool read`, `write`, `shell(flutter:*)`, `shell(dart:*)`,
   `--deny-tool shell(git:*)` and `shell(gh:*)`, `--no-ask-user`, `--disable-builtin-mcps`, `--no-auto-update`,
   `--disallow-temp-dir`, `--max-ai-credits`, `--share` and `--usage-output-file`. `--allow-all`, `--yolo`,
   `--trust-folder`, `--resume`, `--continue` and similar flags are refused by a guard. For both agents, the environment is an
   allowlist without any token, so the CLI uses your own `/login`. Up to 3 Issue images (GitHub attachments only,
   at most 5 MB) are attached. The task prompt (`coding-task/v1.1`) also says that for size, alignment or spacing
   changes "size" means the visible rendered size, compared with the reference element named in the Issue, with
   widget tests that assert rendered sizes and any remaining visual uncertainty listed as an assumption.
4. **Runs the checks itself** (`flutter pub get`, `flutter analyze`, `flutter test`, plus
   `flutter build web --release` when `FACTORY_CHECK_BUILD_WEB=true`). If a check fails and attempts remain
   (`FACTORY_CODING_MAX_ATTEMPTS`, default 2), a new session gets the task plus the last 80 lines of each failed
   check.
5. **Stores the result**: `diff.patch` (against the base, including new files) and its SHA-256, the changed files,
   the agent's summary, logs, transcript and usage. The run **fails** if HEAD moved, the worktree is no longer on
   the run's branch, a path is under `.github/`, is a `CODEOWNERS` file or lies outside the worktree, or the added
   lines contain `ghp_`, `github_pat_`, `ghs_`, `Authorization:`, a `-----BEGIN` block or a private key. Changed
   `pubspec.yaml`/`pubspec.lock`, binary files and diffs over 500 changed lines are warnings.

## Agent permissions

Both agents may read and write files in the worktree and run `flutter` and `dart`; git and gh are denied. Claude Code
runs as `claude -p` with:

| Flag | Effect |
|---|---|
| `--restricted` | File tools work only in the worktree (and the folder with the Issue images); the settings files of the user and the project are ignored |
| `--safe-mode`, `--strict-mcp-config` | No hooks, plugins, skills or MCP servers, so a repository cannot widen the permissions |
| `--tools Read,Edit,Write,Glob,Grep,Bash` | No web access and no subagents |
| `--permission-mode dontAsk` with `--allowedTools` for `flutter` and `dart` | Every other command is denied, also inside a compound command (`flutter test && git push`) |
| `--disallowedTools` for git, gh and MCP | Denied by name too |
| `--max-budget-usd`, `--no-session-persistence` | Spending limit per attempt; the session cannot be resumed |

A guard accepts only these flags with these values. `--safe-mode` also skips the project's `CLAUDE.md`, so the prompt
asks the agent to read it as a file, below the Factory's rules. The transcript is `session.jsonl`; a session that
reports an error, or ends without a result, fails the run even if its exit code is 0.

## The run page

It shows the states (*Preparing workspace*, *Agent running*, *Checks running*), base SHA, branch and worktree,
attempts, cost, check results, the diff, the agent's summary (escaped) and every log as text.

**Visual check** shows the commands to preview the worktree:

```powershell
cd "<worktree>"
flutter run -d web-server --web-port 8080 --release
```

Then open <http://localhost:8080>. When you finish, press `q` in that terminal and close it before **Discard
workspace**. Passing checks do not prove that a UI change looks right: always review it visually.

**Discard workspace** removes the worktree and its local branch (artifacts in `<workspaces>\runs\r<run>` stay). It
is idempotent: the button is disabled after the first click, a second click reports that the workspace was already
discarded, and a folder that is missing or no longer a valid worktree is cleaned up with `git worktree prune`. If
Windows cannot delete the folder because a program uses it, the message says so; the raw git error is in the log.

At most one development run runs at a time across the Factory. Issue images that redirect to a host outside the
allowlist are not attached; the warning names that host (never the path or query string).

## Try again with feedback

On a run that succeeded or failed and still owns its worktree, write what to change (required, at most 2,000
characters). The Factory re-verifies the approval on GitHub exactly like **Start Approved Development**, then starts
a **new** agent session (never `--resume`) in the same worktree and branch. Its prompt is the original task,
the current uncommitted diff (first 300 lines; the prompt says when it is truncated) and your text, labelled as
owner feedback. The same checks, retries (`FACTORY_CODING_MAX_ATTEMPTS` per feedback round), scope guard and secret
scan run again, and the new run stores its own `diff.patch` and SHA-256. The new run links to the earlier one, which
is marked *Continued by a later run*; the run page shows the feedback history and the total cost of all
development runs of the Issue. The button is disabled while any development run is active.

## Cost

**Claude Code** counts against your Claude plan's usage limits, at most `FACTORY_CODING_MAX_BUDGET_USD` (default 5) per
attempt. The amounts shown are its own estimates at API prices, not a bill.

**Ollama** costs nothing, so there is no spending limit; the time limit still applies.

**Copilot CLI** uses AI credits from your Copilot plan, at most `FACTORY_CODING_MAX_AI_CREDITS` (default 60)
per attempt. For example, the first manual trial on Run For Win Issue #94 (3 files, +35 −23, one session) used
16.47 AI credits. AI credits and dollars are never converted or added.

Next: [Pull requests](pull-requests.md).
