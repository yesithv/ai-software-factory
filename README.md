# AI Software Factory

A local-first, human-supervised **AI Software Factory**. It takes a real GitHub Issue through AI analysis, your
approval, automated development and a pull request, and finally promotes the development branch to production. You
approve and merge; the Factory never does.

Current version: **v0.4.0**.

## How it works

```
GitHub Issue
  → AI analysis + Evidence Check        Factory (chosen model, read-only)
  → /approve <hash>                     you, on GitHub
  → Approved development                Factory (coding agent, isolated worktree, project checks)
  → Pull request to dev                 Factory's GitHub App bot, after your confirmation
  → Review and merge                    you, on GitHub
  → Promotion pull request dev → main   Factory's GitHub App bot, after your confirmation
  → Approve and merge                   you, on GitHub
  → Deployment                          the managed repository's GitHub Actions
```

The Factory is a standalone application. **Run For Win** (`yesithv/lego-custom-character`) is only the first managed
project in [projects.json](projects.json); any repository can be added from the **Projects** page. Approved
development currently supports Flutter projects.

## What it does and does not do

| Does | Does not (by design) |
|---|---|
| Reads open Issues and analyzes them with the model you choose (Ollama `llama3.2:latest` at first), one or a bounded batch | Treat AI output as confirmed requirements |
| Finds possible duplicates, resolved work and GitHub links ([Evidence Check](docs/features/evidence-check.md)) | Present a candidate as a confirmed duplicate or fix |
| Verifies your `/approve`, `/changes` or `/reject` comment for one exact proposal ([Approval Gate](docs/features/approval-gate.md)) | Infer approvals, or comment, label or close anything |
| Lets you choose the provider and model of each stage (Ollama, Claude or GitHub Copilot) in Settings | Change the model of an execution that is already queued |
| Develops an approved proposal with Claude Code or GitHub Copilot CLI and runs the checks itself ([Approved development](docs/features/approved-development.md)) | Run the agent in the Factory's folder, with the Factory's token or without a verified approval |
| After your confirmation, pushes one `factory/*` branch and opens a pull request to `dev` as a bot ([Pull requests](docs/features/pull-requests.md)) | Merge, approve, force-push or use your personal credentials to write |
| After your confirmation, opens the `dev` → `main` pull request with `Closes #N` for the Issues you tick ([Promotion](docs/features/promotion.md)) | Close Issues through the API: GitHub closes them when *you* merge |
| Shows the Issue's GitHub Project status and stores history in SQLite | Change Project fields or expose the web server beyond loopback |

The only cloud services are GitHub and the providers you choose in **Settings → Models by stage** for the
analysis and for development: Claude (it counts against your Claude plan) or GitHub Copilot (it uses AI credits from
your plan). With Ollama, a stage runs on this PC. The analysis starts with your local model.

## Quick start (Windows)

You need Python 3.11+ and Ollama. Approved development also needs Git, Flutter and a coding agent (Claude Code or GitHub Copilot CLI); pull
requests need a GitHub App. See [Getting started](docs/getting-started.md) for details.

```powershell
# Install (from the project folder)
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
Copy-Item .env.example .env      # never commit .env
ollama pull llama3.2

# Run, then open http://127.0.0.1:5000
.\.venv\Scripts\python.exe run.py

# Test (offline: GitHub and Ollama are faked)
.\.venv\Scripts\python.exe -m pytest -q
```

Then, in the UI: **Issues → Analyze** → comment `/approve <hash>` on GitHub → **Check approvals** →
**Start Approved Development** → **Open pull request** → merge on GitHub →
**Projects → <project> → Prepare promotion**. The [User guide](docs/user-guide.md) explains each step.

## Documentation

| I want to… | Read |
|---|---|
| Install and run | [Getting started](docs/getting-started.md) |
| Use the UI from Issue to production | [User guide](docs/user-guide.md) |
| Understand one feature | [Issue analysis](docs/features/issue-analysis.md), [Evidence Check](docs/features/evidence-check.md), [Approval Gate](docs/features/approval-gate.md), [Approved development](docs/features/approved-development.md), [Pull requests](docs/features/pull-requests.md), [Promotion](docs/features/promotion.md) |
| Change settings | [Configuration](docs/configuration.md) |
| Fix a problem | [Troubleshooting](docs/troubleshooting.md) |
| Work on the code | [Architecture](docs/architecture.md), [Testing](docs/testing.md), [Security](docs/security.md), [Coding agent rules](AGENTS.md) |
| Know what is missing | [Known limitations and roadmap](docs/limitations.md), [Technical debt](docs/TECH_DEBT.md) |
| See how it was built | [History](docs/history/README.md) |

Full index: [docs/README.md](docs/README.md).
