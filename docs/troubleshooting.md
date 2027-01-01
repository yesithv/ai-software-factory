# Troubleshooting

[Documentation index](README.md)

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
| Runs marked *Interrupted* | The server stopped while they were queued or running; analyze the Issue again |
| A `/approve` comment is listed under *Ignored commands* | Read the reason: post a **new** comment (edited comments never count), use the hash of the current proposal, and comment with the `FACTORY_APPROVER_LOGIN` account |
| Approval shows *Stale* | The Issue was edited or closed after the analysis. Analyze it again and approve the new hash |
| **Start Approved Development** is disabled with *Not ready* | Open **Settings → Development readiness**: install the missing tool, sign in with `claude` or `copilot` (then `/login`), and click **Check development readiness** |
| Development refused: *The workspace of execution #N still exists* | Open that execution and click **Discard workspace** (its logs and diff are kept), then start again |
| *The agent of execution #N is still running* | The Factory stopped while that agent worked. Wait for it to finish, or open Task Manager → **Details**, find the PID in the message and end that process. Then discard the workspace and start again |
| Development failed with `CODING_AGENT_FAILED` | Open **Errors (stderr)** of the attempt: sign-in, quota and spending limit messages appear there. Check that `claude` or `copilot` works in a terminal. If it reached the spending limit, raise `FACTORY_CODING_MAX_BUDGET_USD` (Claude) or `FACTORY_CODING_MAX_AI_CREDITS` (Copilot). If you have no usage left, choose another provider in **Settings → Models by stage** |
| Development failed with `CHECKS_FAILED` | Read the check logs on the run page; the agent had `FACTORY_CODING_MAX_ATTEMPTS` sessions to fix them |
| **Discard workspace** fails | Windows cannot delete the folder while a program uses it: press `q` in the terminal running `flutter run`, close terminals whose current folder is inside the worktree, then click **Discard workspace** again |
| **Open pull request** is disabled | Read the reason under the button. *Not configured*: set the two App variables and restart. A later succeeded run of the same approval must be published instead |
| Pull request refused: *The branch ... already exists on GitHub, and its commit ... is not one that the Factory recorded* | Somebody changed the branch, or another run pushed it. Check what it contains. If you do not need it, delete that branch on GitHub (the Factory never deletes branches or force-pushes), then open the pull request again |
| A pull request failed or was interrupted after the push | Click **Open pull request** again: the Factory continues from its own commit without pushing again |
| Pull request refused: *The worktree changed after the run* | Discard the workspace (the stored `diff.patch` is published) or start a new run |
| **Settings → Pull request readiness** shows *Not ready* | Follow the failed line: key file outside the repository and workspaces, App installed on the repository, Contents and Pull requests set to Read and write |
| `Configuration error: FACTORY_WORKSPACES_DIR ... must be outside the Factory repository` | Point it to a folder outside this repository, for example `C:\YesithV\AI-Fatory\factory-workspaces` |
| `Configuration error: FACTORY_HOST must be a loopback address` | Use `127.0.0.1` or `localhost` |
| Start from a clean state | Stop the server and delete `instance\factory.db` (and `factory.db-wal` / `factory.db-shm` if present); projects are re-seeded from `projects.json` |

Logs: the console, plus JSON lines in `instance\logs\factory.log` (rotated). Tokens are redacted.
