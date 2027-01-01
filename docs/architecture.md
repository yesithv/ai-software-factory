# Architecture

[Documentation index](README.md)

A modular monolith with ports and adapters (Flask, SQLite, Jinja). Providers are interchangeable behind small
interfaces.

```
GitHub (read) ──► services ──► Ollama (local model), Claude Code or Copilot CLI (analysis)
                     │  ├────► Claude Code or Copilot CLI in an isolated worktree
                     │  └────► GitHub App writer (branch push, pull requests)
                     ▼
               SQLite (instance\factory.db)
                     ▲
              Flask routes and templates (127.0.0.1)
```

## Layout

```
app/
  ports/        Interfaces: GitHubReader (+ EvidenceReader, ApprovalReader, PullRequestReader, PromotionReader),
                GitHubWriter, LLMProvider, CodingAgentRunner
  adapters/     github_rest.py (read-only REST, search pacing), github_graphql.py (allowlisted read-only
                GraphQL), github_app.py (the only writer: App JWT, installation token, pull request; HTTP
                allowlist), ollama.py (local LLM), tls.py (Windows certificate store)
  prompts/      issue_analysis.py (issue-analysis/v1.1), evidence_assessment.py (evidence-assessment/v1) and
                coding_task.py (coding-task/v1.1): versioned prompts, untrusted-content fencing, JSON schemas
  schemas/      Pydantic models: issues, projects, analysis output, Evidence Checks, Project status, approvals,
                development runs, pull requests, promotions
  services/     analysis, evidence_retrieval (deterministic search and ranking), evidence_check_service
                (assessment), evidence (validation), approval (command parsing and verification rules) and
                approval_service, project_status_service, execution, scheduler + worker, issues, projects, health
  services/development/
                process (argument lists, timeouts that kill the tree), env (allowlisted environment), git (command
                guard), workspace (managed clone, worktrees, diff), agent and claude_agent (CLI flags), checks (stack
                profiles), guards (scope and secrets), images (GET-only downloads), readiness, service (start,
                execute, discard)
  services/pull_request/
                content (title, description, commit message; no closing keywords), readiness (App, key file,
                installation, permissions), service (preconditions, preview, publish with one lock per run,
                status refresh)
  services/promotion/
                content (closing keywords and references in commits, title and description), service (card,
                preconditions, preview, open with one lock per project, status refresh)
  db/           SQLAlchemy 2 + SQLite repositories; migrations.py (schema versions and backups)
  domain/       run states and transitions, typed errors with user guidance
  routes/       Flask blueprints: dashboard, projects, issues, executions, settings, JSON polling API
  templates/    Jinja templates (English only); static/ CSS and JS (no inline scripts, strict CSP)
  container.py  Wires adapters, repositories and services
tests/          pytest suite; tests/regression/ holds the prompt regression scenarios and recordings
```

## Runs

Every operation is an **execution** (run) of one kind: issue analysis, Evidence Check, development, pull request or
promotion.

- Analyses and Evidence Checks: *queued → running → succeeded / failed / interrupted*.
- Development: *queued → preparing workspace → agent running ⇄ checks running → succeeded / failed / interrupted*.
- At most one active run per Issue and kind, and one active development run across the Factory.
- One worker thread processes a bounded FIFO queue of analyses; a second one-slot worker runs development, so a long
  agent session never blocks analyses. Model calls for analyses and agent sessions never run inside a web request.
- Approval checks, pull requests and promotions run inside the web request.

The pages poll `GET /api/runs?ids=…` and `GET /api/runs/<id>` (read-only JSON) to follow active runs.

## Database

SQLite with WAL mode and foreign keys, schema version 9 (see
[database upgrades](getting-started.md#database-upgrades)).

| Table | Content |
|---|---|
| `projects` | Managed repositories |
| `stage_models` | The provider and model chosen for each stage (analysis, development) |
| `issue_snapshots` | The Issue text an analysis or Evidence Check was based on (a re-run linked to a proposal reuses that proposal's snapshot) |
| `proposals` | AI analysis proposals |
| `runs` | Execution history |
| `evidence_checks`, `evidence_candidates` | Immutable Evidence Check records (SQLite triggers reject updates) |
| `approval_decisions` | Append-only log of verified approval commands (SQLite triggers reject updates) |
| `development_runs` | Approval hash, workspace, attempts, checks, guards, diff SHA-256, feedback rounds |
| `pull_requests` | Branch and pull request of each development run, with the last status read |
| `promotions` | Promotion pull requests, the Issues they close and the last status read |

## Design rules

- **Untrusted input**: Issue and candidate text is fenced as data. Model output is validated with Pydantic. Quotes
  are verified against the original text.
- **Candidates, never conclusions**: the model only sees local candidate IDs, and deterministic validation can only
  remove or downgrade its relations.
- **Independent statuses**: run state (execution), analysis status (current or superseded), Evidence Check status
  and approval state (derived from the verified decision log; the stored `approval_status` column stays *pending*).
- **Traceability**: proposals keep the Issue snapshot, model, prompt version, raw output and content hash; Evidence
  Checks keep their queries, candidates and validation flags; approvals keep actor, comment and result.
- **GitHub searches** are paced, cached briefly and retried once after a short rate limit.

## Extension points

| Capability | Where it plugs in |
|---|---|
| Publishing proposal comments or updating Project fields (not built) | The `GitHubWriter` port with the App's bot identity and new allowlist entries ([TECH_DEBT](TECH_DEBT.md) TD-09, TD-10) |
| Other LLM providers | Implement `LLMProvider` (`complete_json`, `check_health`) and wire it in `app/container.py` |
| Other code hosts / GitHub CLI | Implement `GitHubReader` (including the evidence methods) and wire it in `app/container.py` |
| Other coding agents | Implement `CodingAgentRunner` |
| Better duplicate retrieval | Add a source in `EvidenceRetriever` (for example local embeddings) |
| New analysis types | A new versioned prompt module plus schema, reusing the execution, worker and evidence services |
