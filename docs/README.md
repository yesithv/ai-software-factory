# Documentation

Start with the [project overview](../README.md). This folder has the detail.

## Using the Factory

| Document | Read it to |
|---|---|
| [Getting started](getting-started.md) | Install, configure a GitHub token, run, upgrade the database |
| [User guide](user-guide.md) | Follow a change from Issue to production and learn each page |
| [Configuration](configuration.md) | Look up every environment variable and project setting |
| [Troubleshooting](troubleshooting.md) | Fix a specific error |

## Features

| Document | Covers |
|---|---|
| [Issue analysis](features/issue-analysis.md) | The AI proposal and the checks applied to it |
| [Evidence Check](features/evidence-check.md) | Possible duplicates, resolved work and GitHub links |
| [Approval Gate](features/approval-gate.md) | `/approve`, `/changes`, `/reject` and verification |
| [Approved development](features/approved-development.md) | Claude Code or Copilot CLI in an isolated worktree, checks, feedback |
| [Pull requests](features/pull-requests.md) | The GitHub App, the push and the pull request to `dev` |
| [Promotion](features/promotion.md) | The pull request from `dev` to `main` |

## Engineering

| Document | Covers |
|---|---|
| [Architecture](architecture.md) | Layout, runs, database, extension points |
| [Security](security.md) | What the Factory can and cannot do, and how that is enforced |
| [Testing](testing.md) | Offline suite, live tests, prompt regression |
| [Known limitations and roadmap](limitations.md) | What to expect today |
| [Technical debt](TECH_DEBT.md) | Every accepted shortcut, with its status |
| [Roadmap phase 1 acceptance](ACCEPTANCE_V1_PHASE_1.md) | What the MVP audit verified, with its evidence and open gaps |
| [Coding agent rules](../AGENTS.md) | Rules for AI agents working on this repository |

## History

[history/](history/README.md) keeps the original specification, slice briefs and acceptance matrices. They record
what was asked and accepted at the time; they are **not** a description of the current behaviour.

## Keeping the documentation current

Write documentation in English and update it in the same commit as the code it describes. Each fact belongs in one
page; link to it instead of copying it.
