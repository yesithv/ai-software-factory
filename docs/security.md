# Security

[Documentation index](README.md)

## Web application

Binds to loopback only, uses a strict Content-Security-Policy, CSRF tokens on every form and Host-header validation
(DNS rebinding protection).

## Secrets

Tokens are read from the environment only. They are never stored in SQLite, logs, pages or regression recordings;
Settings shows only the token type and its scopes. Log lines and errors are redacted (`ghp_`, `github_pat_`, `ghs_`,
JSON Web Tokens, `Bearer`, `basic` and PEM blocks).

## GitHub reads

Read-only by construction:

- the REST adapter only sends `GET` requests, and an HTTP hook blocks any method other than `GET`/`HEAD` before it
  leaves the machine;
- the GraphQL adapter only sends queries from a fixed allowlist, each parsed to confirm it contains no mutation, and
  its transport hook only allows `POST /graphql` with an allowlisted body.

## GitHub writes

Writes go only through the GitHub App writer, after your confirm click:

- Its HTTP hook allows exactly the discovery GETs, `POST /app/installations/{id}/access_tokens` and
  `POST /repos/{owner}/{repo}/pulls`; anything else (merges, reviews, comments, labels, Projects, PATCH, PUT,
  DELETE) raises before it is sent.
- The hook also reads the JSON body: a token request may name only the project's repository and at most Contents and
  Pull requests, and a pull request must go from `factory/issue-<n>-<hash8>` to the project's development branch, or
  from the development branch to its stable branch (the promotion, whose token has Pull requests: write only).
- The only git write to GitHub is `git push --no-verify <repo URL> HEAD:refs/heads/factory/issue-<n>-<hash8>` (never
  `--force`, never another ref).
- The private key is read only to sign the JWT. JWTs and installation tokens stay in memory for one operation and
  reach git only through environment variables.

The Factory never approves, merges, closes, labels or comments.

## Untrusted content and prompt injection

Issue and candidate text is untrusted. The analysis and assessment models have no tools, and their output is
validated and labeled as proposals and candidates. Every action (development, pull request, promotion) needs your
click, and development and pull requests also need an approval verified from GitHub. When injected instructions are
detected, a candidate cannot keep a strong relation and a proposal cannot be *ready for human review*.

The coding agent does read the Issue and the approved proposal, so a paraphrased injection could still steer its
edits inside the worktree. Review every diff ([TECH_DEBT](TECH_DEBT.md) TD-15, TD-43).

## Approvals

Approvals come only from Issue comments whose author is `FACTORY_APPROVER_LOGIN` with a `User` account, as reported
by the GitHub API. Edited comments, other accounts, bots, unknown or superseded hashes and changed or closed Issues
are ignored (fail closed). Edited or deleted comments take effect at the next **Check approvals**; until then the page
shows the decision recorded earlier. **Start Approved Development** and pull requests always read the comments again.
The Factory never writes comments, so it cannot approve its own proposals; its writes are made by the App's bot,
never with your account.

## Coding agent

- It starts only after the approval is verified again from GitHub, works in a worktree outside this repository and
  gets an allowlisted environment: `GITHUB_TOKEN`, `GH_TOKEN`, `COPILOT_GITHUB_TOKEN` and any variable whose name
  contains TOKEN, SECRET, PASSWORD or KEY are never passed. That includes `ANTHROPIC_API_KEY`: Claude Code uses your own sign-in.
- It may read and write files and run `flutter`/`dart`; git and gh are denied, MCP servers are
  disabled and permission-widening flags are refused by a guard. Claude Code cannot use the web and its file tools are confined to the worktree
  ([Agent permissions](features/approved-development.md#agent-permissions)).
- The Issue, the approved proposal and the project files the agent reads are sent to the provider chosen in
  **Settings → Models by stage** (Anthropic or GitHub). With Ollama they stay on this PC.
- The analysis with Claude or Copilot sends them the Issue text and the related Issues and pull requests. It runs without
  any tool, in an empty temporary folder, so text in an Issue cannot make it read files or run commands.
- Readiness reads `claude auth status` only to know whether you are signed in; the account it prints is never shown
  or logged.
- The Factory itself only runs an allowlisted set of git commands (no tag, merge, rebase or reset; `apply`, `commit`
  and the single guarded `push` only when you open a pull request).
- The diff secret scan refuses `ghp_`, `github_pat_`, `ghs_`, `Authorization:`, `-----BEGIN` blocks and private
  keys.
- `flutter test` runs the project's own code, so the allowlist is not a sandbox (TD-33).
