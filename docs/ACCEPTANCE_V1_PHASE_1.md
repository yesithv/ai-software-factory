# Roadmap phase 1 acceptance: audit and close the MVP

[Documentation index](README.md)

Audited on 2026-12-31 against `main` at `f33b581` (v0.4.0). Phase goal: a reliable, complete cycle from a real Issue
to a pull request that the owner merges into `dev`, with observable evidence.

**Pass** means that the cited evidence covers the requirement. **Partial** means that some behaviour is verified, but
a condition is untested or unmet. **Gap** means that the behaviour is missing. The gaps found in the audit are
listed under [Corrections](#corrections).

## Result

The phase is **not accepted yet**. The cycle works and was completed with a real Issue. The gaps in the
recovery from interruptions (G1–G4) are corrected; the cycle must still be repeated with a real Issue.

| Specific acceptance criterion | Status | Evidence |
|---|---|---|
| A real, low-risk Issue traverses the cycle, with recorded decisions, passing checks and a pull request to `dev`; the Factory never merges it | Pass | [Real cycle](#real-cycle-issue-94). It will be repeated after the corrections |
| Interrupted work resumes or safely restarts without duplicate destructive actions | Pass | A half-finished pull request resumes without another push (G1), and a live agent blocks new work in its place (G4) |
| All claims have evidence | Pass | This document; [what was not verified](#not-verified) is listed |

## Real cycle: Issue 94

Read on 2026-12-31 from GitHub and from a temporary copy of the owner's database (deleted afterwards).

| Stage | Evidence |
|---|---|
| Approval | `/approve d30b734c1b26` by `yesithv` on [Issue 94](https://github.com/yesithv/lego-custom-character/issues/94), recorded as *accepted*. The earlier approval `49ccae955d20` was later recorded as *ignored (superseded)* |
| Development | Execution 9 *succeeded* in about 4 minutes: Copilot CLI 1.0.129, `claude-sonnet-5.5`, 18.7 AI credits |
| Pull request, first attempt | Execution 10 *failed* with `WriteNotAllowed` **after** the branch was pushed. This was G1 on real data, now corrected |
| Pull request, second attempt | Execution 11 opened [PR 95](https://github.com/yesithv/lego-custom-character/pull/95) as `yesithv-factory-github-bot[bot]` |
| GitHub checks | `test` and `build` succeeded on PR 95 |
| Human merge | `yesithv` approved and merged PR 95 into `dev` on 2026-12-28 |
| Promotion | [PR 96](https://github.com/yesithv/lego-custom-character/pull/96), opened by the bot, approved and merged into `main` by `yesithv`; GitHub closed Issue 94 |

## Stages and approval gates

| Stage | Status | Evidence |
|---|---|---|
| Issue intake | Pass | `test_lists_open_issues_and_filters_pull_requests`, `test_follows_pagination_until_no_next_link` |
| Analysis and evidence | Pass | `test_successful_analysis_produces_traced_pending_proposal`; [Slice 6 acceptance](history/ACCEPTANCE_SLICE_6.md). Model quality is accepted debt (TD-01, TD-13) |
| Approval verification | Pass | `test_valid_decisions_of_the_owner_are_accepted`, `test_commands_from_other_accounts_or_edited_comments_are_ignored`, `test_start_rereads_the_comments_from_github` |
| Isolated worktree and agent | Pass | `test_approved_development_end_to_end`, `test_worktrees_must_be_under_the_workspaces_folder` |
| Project checks | Pass | `test_failed_checks_start_one_new_session_with_their_output`, `test_checks_failing_after_the_last_attempt_fail_the_run` |
| Diff and patch | Pass | `test_protected_paths_and_secrets_fail_the_scope_guard`, `test_refusals_push_nothing` |
| Pull request creation | Pass | `test_open_pull_request_end_to_end`; PR 95 |
| Human merge | Pass | The writer has no merge endpoint: `test_the_writer_allowlist_is_credential_and_repository_scoped`. `dev` and `main` of Run For Win require one approval, `test` and `build` |

## Failures and interruptions

**Recoverable** means that the owner can continue from the Factory. **Blocked** means that the Factory stops on purpose
until the owner fixes the cause.

| Situation | Status | Resulting state | Evidence |
|---|---|---|---|
| Restart with queued analyses | Pass | Recoverable: *Interrupted*, analyze again | `test_runs_left_in_the_memory_queue_are_interrupted_by_a_restart` |
| Restart during development, agent ended | Pass | Recoverable: discard the workspace, then start again | `test_an_interrupted_run_can_be_discarded_and_started_again` |
| Restart during development, agent still alive | Pass | Blocked until that process ends; the message names it and the Factory never ends it | `test_a_workspace_is_not_discarded_while_its_agent_is_alive`, `test_another_issue_does_not_start_while_an_interrupted_agent_is_alive`, `test_only_a_process_that_can_be_the_agent_blocks` |
| Restart while opening a pull request, before the push | Pass | Recoverable: open it again | `test_a_restart_before_the_push_can_be_retried_safely` |
| Restart or GitHub error after the push | Pass | Recoverable: open it again and the Factory continues from its own commit without a push. Blocked when the branch holds any other commit | `test_a_restart_after_the_push_resumes_the_pull_request`, `test_a_restart_after_the_push_never_pushes_or_opens_twice`, `test_a_pushed_branch_is_resumed_only_for_the_same_commit_and_a_valid_approval` |
| Pull request already open on GitHub | Pass | Recoverable: recorded, not duplicated | `test_an_existing_pull_request_is_recorded_and_shown_not_duplicated` |
| Duplicate requests | Pass | One run and one pull request | `test_second_click_while_queued_does_not_create_another_run`, `test_only_one_development_run_at_a_time`, `test_a_double_submit_opens_one_pull_request` |
| Stale or superseded approval | Pass | Blocked: approve the current proposal | `test_start_refuses_a_stale_approval`, `test_start_refuses_a_superseded_approval`, `test_an_issue_changed_after_approval_stops_before_the_workspace` |
| `dev` moved after the run | Pass | Not blocked: the preview shows how many commits `dev` moved | `test_the_preview_warns_when_the_development_branch_moved`, `test_a_failed_comparison_does_not_block_the_pull_request` |
| Missing token or GitHub App configuration | Pass | Blocked, with the setting to fix | `test_without_a_token_or_scope_project_status_is_unavailable_and_github_is_not_asked`, `test_settings_readiness_without_configuration` |
| Ollama not available | Pass | Recoverable: the error is recorded, analyze again | `test_llm_failure_is_recorded_with_code_and_no_proposal`, `test_complete_json_maps_failures_to_error_codes` |
| Agent fails or times out | Pass | Recoverable: feedback round, or discard and start again | `test_an_agent_error_fails_the_run`, `test_an_agent_timeout_stops_the_run_without_checks` |
| Agent not signed in | Pass (Claude Code), **Partial G5** (Copilot CLI) | Claude Code: blocked before the run starts. Copilot CLI: the run fails with the steps to fix it, because the CLI has no command that reports its sign-in | `test_a_signed_out_claude_never_starts_a_run`, `test_an_agent_without_a_sign_in_fails_with_the_steps_to_fix_it` |
| GitHub rate limit | Pass | Recoverable: nothing is written, try again later | `test_rate_limit_that_persists_or_needs_a_long_wait_is_reported`, `test_a_rate_limit_before_the_pull_request_writes_nothing_and_can_be_retried` |
| Refused pull request message | Pass | It speaks only about the current attempt | `test_a_refusal_never_denies_an_earlier_push` |

## Data, secrets and boundaries

| Area | Status | Evidence |
|---|---|---|
| Migrations back up first, are idempotent and keep every row | Pass | `test_migration_preserves_every_v01_row_and_backs_up_first`, `test_migration_is_idempotent_and_runs_once`, `test_an_interrupted_migration_is_completed_at_the_next_start`. The owner's database is at schema 7 and passes SQLite's integrity check |
| Secrets stay out of logs, pages, arguments and the agent's environment | Pass | `test_console_and_json_logs_redact_tokens_from_tracebacks`, `test_settings_page_never_shows_token`, `test_push_argv_never_contains_the_token_and_the_environment_carries_it`, `test_agent_checks_and_git_never_receive_the_factory_token` |
| Secrets in the agent's changes | Partial | Pattern-based scan only (TD-39); accepted until roadmap phase 4 |
| No writes in read-only stages | Pass | `test_blocks_every_write_method`, `test_parser_blocks_a_mutation_even_if_it_were_added_to_the_allowlist`, `test_the_writer_blocks_requests_before_they_are_sent` |
| Command allowlists | Pass | `test_git_guard_rejects_everything_else`, `test_git_guard_rejects_other_refs_force_and_other_commits`, `test_forbidden_agent_flags_are_rejected`. `flutter` still runs project code (TD-33) |
| Audit trail | Pass | `test_a_deleted_command_no_longer_counts_and_the_log_is_append_only`, `test_evidence_checks_are_immutable_and_a_rerun_adds_a_record` |

## Corrections

| ID | Priority | Correction | Debt | Issue |
|---|---|---|---|---|
| G1 | High | Resume a pull request when the branch on GitHub is the commit recorded for the same run (done) | TD-51, TD-53, TD-55 | [#3](https://github.com/yesithv/ai-software-factory/issues/3) |
| G4 | High | Refuse to discard or start while the agent of an interrupted run is alive (done) | TD-34 | [#4](https://github.com/yesithv/ai-software-factory/issues/4) |
| G2 | Medium | Show in the preview how many commits `dev` moved (done) | TD-47 | [#5](https://github.com/yesithv/ai-software-factory/issues/5) |
| G3 | Medium | Say exactly what was and was not pushed (done) | TD-64 | [#6](https://github.com/yesithv/ai-software-factory/issues/6) |
| G5 | Medium | Check the agent's sign-in in readiness (done for Claude Code) | TD-65 | [#7](https://github.com/yesithv/ai-software-factory/issues/7) |

## Not verified

- The fields of the real GitHub Project: reading them needs the owner's `read:project` token. Use
  **Settings → Test GitHub Project access**.
- Live Ollama, Claude Code, Copilot CLI and GitHub App calls: they were not run in this audit. The evidence is the real cycle above.
- The appearance of the UI: only its content is tested (TD-21).

## How to reproduce

```powershell
.\.venv\Scripts\python.exe -m pytest -q -rx
```

Result on 2027-01-01 (Linux, Python 3.13): 1124 passed, 1 skipped (Windows only), 22 live tests deselected.
