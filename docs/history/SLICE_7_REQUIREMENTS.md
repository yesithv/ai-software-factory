# Slice 7 — Approval Gate (read-only)

> **Historical document.** It records what was requested at the time, not the current behaviour. See the
> [current documentation](../README.md).

**Branch:** `slice-7-approval-gate`, created from `main` after Slice 6 is merged.
**Rules:** follow `AGENTS.md`. Lightweight: plan of at most 15 lines, then build.

## Goal

The owner can **approve**, **request changes on** or **reject** one exact proposal version from GitHub, and the Factory verifies that decision **without writing anything to GitHub**. An approved proposal becomes the input for Slice 8 (coding agent).

This implements the spec v0.2 Approval Gate (verified actor, decision type, Issue, proposal hash, timestamp, unchanged proposal, fail closed) with the smallest safe mechanism: a comment that the **owner** writes on the Issue, read through the existing GET-only REST adapter. Publishing proposal comments and updating Project fields are postponed (`docs/TECH_DEBT.md` TD-09, TD-10).

## 1. Proposal hash

- Each proposal has an `approval_hash`: the first 12 hex characters of SHA-256 over canonical JSON (`sort_keys=True`, compact separators, UTF-8) of: repository, Issue number, proposal id and version, prompt version, the Issue snapshot title and body, and the proposal payload.
- Compute it deterministically from stored data. Do not change stored proposal payloads. If proposals already carry a content hash, reuse it.

## 2. Commands (in an Issue comment written by the owner)

| Command | Decision |
|---|---|
| `/approve <hash>` | `approved` |
| `/changes <hash> <reason>` | `changes_requested` |
| `/reject <hash> <reason>` | `rejected` |

- The command must start a line (leading spaces allowed). The command is case-insensitive; the hash must match exactly.
- Ignore lines inside quotes (`>`) and fenced code blocks.
- One decision per comment: the first command line counts.

## 3. Verification (all must pass; otherwise the comment is **ignored**, with a reason)

1. The author's `user.login` equals `FACTORY_APPROVER_LOGIN` (default `yesithv`) and `user.type` is `User`.
2. The comment was not edited (`updated_at` equals `created_at`). Edited comments are ignored; the owner posts a new one.
3. The hash belongs to a proposal for this Issue.
4. That proposal is the latest one for the Issue; otherwise the decision is **Superseded**.
5. The comment was created after the proposal.
6. The Issue is still open and its current title and body equal the proposal's snapshot; otherwise the decision is **Stale**.
7. Among valid decisions for the latest proposal, the most recent comment wins (a later `/changes` overrides an earlier `/approve`).

Read comments with `GET /repos/{owner}/{repo}/issues/{number}/comments` (paginated). No new token scope is needed.

## 4. Persistence

- Migration v2 → v3 through `app/db/migrations.py` (backup first, idempotent).
- New append-only table `approval_decisions`: project, Issue number, proposal id and version, `approval_hash`, decision, actor login, comment id, comment URL, comment created time, verified time, result (`accepted` / `ignored`) and reason.
- Never update or delete rows.

## 5. Running the check

- **Check approvals** button on the Issue detail page, and a batch **Check approvals** action on the dashboard for Issues with pending proposals.
- Reuse the existing background run mechanism (run kind `approval_check`) if that is simplest; a synchronous single-Issue check with a timeout is acceptable.

## 6. UI

- Proposal state badge: `Pending approval`, `Approved`, `Changes requested`, `Rejected`, `Superseded`, `Stale`. Keep **Proposed / Not approved** until an approval is verified.
- "How to approve" box: the three commands with this proposal's hash, copy buttons and a link to the Issue on GitHub.
- Show the verified decision: actor, time and a link to the comment.
- List ignored commands with their reason (wrong author, edited, unknown hash, superseded, stale).
- Approved proposals show a disabled **Start Approved Development** button labelled **Coming later** (hook for Slice 8).
- Dashboard: count of approved proposals waiting for development. Issue list: filter by approval state.
- Note on approved proposals: "Update the Project board manually (automation coming later)."

## 7. Out of scope

- Any GitHub write (comments, labels, Project fields, closing Issues).
- Prompt changes, live Ollama runs, baseline re-recording.
- More than one approver.

## 8. Tests (offline)

- Parser and verifier: valid approve, changes and reject; wrong author; bot user; edited comment; unknown hash; superseded proposal; Issue edited; Issue closed; quoted and code-block commands ignored; a later decision overrides an earlier one; the first command wins within one comment; case-insensitive commands.
- Adapter: comments are read with GET only, including pagination.
- Migration v2 → v3: backup created, idempotent, existing rows untouched.
- UI: English only; all states render at 320, 768 and 1280 px without overflow.

## 9. Acceptance demo

1. Analyze a small open Issue. The proposal shows its hash and the three commands.
2. The owner comments `/approve <hash>` on that Issue on GitHub.
3. **Check approvals** → the proposal shows **Approved**, with actor and link.
4. Re-analyzing the Issue marks the old approval as **Superseded**.
5. Ignored cases (wrong hash, edited comment, other author) are covered by tests; showing one in the demo is optional.
6. Offline suite green; adapter tests prove there are no write calls; `docs/TECH_DEBT.md` updated.
