# Slice 6 acceptance matrix (Evidence Check, first slice of v0.2)

> **Historical document.** It records what was accepted at the time, not the current behaviour. See the
> [current documentation](../README.md).

Source: [Slice 6 brief, section 13](SLICE_6_REQUIREMENTS.md#13-acceptance-criteria-for-slice-6). **Pass** means the
cited evidence covers the criterion; **Partial** means some behavior is verified but a condition is untested or
unmet; **Gap** means the behavior is absent.

Branch `slice-6-evidence`, built on tag `v0.1.0` in sub-steps 6a–6f (one commit each) plus this close step. Nothing
was pushed or tagged, and no request wrote to GitHub.

| # | Criterion | Status | Evidence |
| --- | --- | --- | --- |
| 1 | For a real Issue, the Evidence Check shows sources searched, exact queries and retrieval time, with working GitHub links for every candidate | Pass | **End-to-end check at close** (real GitHub read-only with the token, local Ollama, throwaway database outside the repository). *Re-run evidence check* of #77 ran through the scheduler and worker and succeeded in 66.1 s (retrieval 2.6 s, assessment 62.4 s). The check was *Complete*, searched 5 sources (Issue search, merged-PR search, open-issue list, closing references, timeline) and found 11 candidates, 8 of them assessed. The rendered page showed the status, the check time, the sources, all exact queries, a *Candidate – not confirmed* badge and a GitHub link for each of the 11 candidates; a HEAD request to every link returned HTTP 200. Offline: [`test_issue_page_shows_evidence_groups_in_order_with_candidate_badges`](../../tests/test_evidence_routes.py). Live: [`test_evidence_retrieval_searches_and_reads_the_timeline_read_only`](../../tests/test_live_integrations.py). |
| 2 | Every displayed candidate exists in the retrieved evidence set; invented IDs or numbers are dropped | Pass | The model only sees local IDs `C1…Ck`, and the per-call schema restricts them to an `enum` ([`test_prompt_uses_local_ids_fences_untrusted_text_and_hides_github_numbers`, `test_output_schema_constrains_ids_and_relations`](../../tests/test_evidence_assessment.py)). [`test_unknown_ids_are_dropped_with_a_warning_and_unanswered_candidates_are_flagged`](../../tests/test_evidence_assessment.py) proves invented IDs are dropped; [`test_local_ids_in_ai_text_are_shown_as_github_numbers`](../../tests/test_evidence_assessment.py) covers the text. In all 6 Evidence Check regression scenarios, the guarantees in [`guarantee_errors`](../../tests/regression/evidence_harness.py) require that only candidates shown to the model have a relation, that unknown IDs are reported, and that the analyzed Issue is never its own candidate. |
| 3 | **Possibly resolved by** shows only merged PRs or Issues closed as completed | Pass | [`test_possibly_resolved_by_needs_a_merged_pr_or_an_issue_closed_as_completed`](../../tests/test_evidence_assessment.py) (open PR, closed-unmerged PR, open Issue, Issue closed as *not planned*) and [`test_validation_never_upgrades_a_relation`](../../tests/test_evidence_assessment.py). |
| 4 | PRs linked by GitHub (closing keyword, manual link or timeline reference) appear under **Linked on GitHub** | Pass | Sources: GraphQL closing references (closing keywords and manual *Development* links, with a token), timeline cross-references, and the pull requests of the commit that closed the Issue. Tests: [`test_closing_references_are_pinned_first_and_combined_with_the_timeline`, `test_empty_closing_references_still_keep_the_timeline_link`, `test_recorded_issue_closed_by_a_commit_links_the_merged_pull_request`](../../tests/test_evidence_retrieval.py) and [`test_timeline_keeps_same_repository_cross_references_and_closing_commits`](../../tests/test_github_rest.py). Live: #77 → PR #80 with a token (manual check in 6a) and anonymously (close). Regression scenario `resolved-77-by-pr-80` keeps PR #80 under *Linked on GitHub* even though the model calls it *not related*. Real data had no manually linked PR, so manual links are covered by mocked GraphQL only. |
| 5 | No candidate is presented as confirmed; the empty state shows the disclaimer | Pass | [`test_no_label_presents_a_candidate_as_confirmed`, `test_empty_state_carries_the_disclaimer`](../../tests/test_evidence_routes.py), [`test_confirming_wording_is_flagged`](../../tests/test_evidence_assessment.py), and the regression guarantee that confirming wording in a reason is always flagged. |
| 6 | Without a token the Evidence Check works (paced) and Project status shows a clear message; with `read:project`, Status, Approval Type and Approval Decision are displayed | Pass | No token: [`test_search_pacing_defaults_depend_on_the_token_and_can_be_overridden`, `test_search_pacer_waits_when_the_one_minute_window_is_full`](../../tests/test_github_rest.py), [`test_without_a_token_or_scope_project_status_is_unavailable_and_github_is_not_asked`](../../tests/test_project_status.py), [`test_issues_page_explains_unavailable_project_status_once`](../../tests/test_evidence_routes.py). Live anonymous retrieval at close for #77 took 2.0 s at 8 searches/min: 11 candidates, PR #80 linked, and the message "Project status unavailable: a GitHub token with read:project is required." With a token: [`test_issue_status_shows_the_field_values`](../../tests/test_project_status.py), [`test_project_status_block_shows_the_field_values`](../../tests/test_evidence_routes.py), and live [`test_github_graphql_reads_closing_references_and_project_status`](../../tests/test_live_integrations.py), which reads Project #2's fields and items. The manual check in 6b showed Status *Backlog* with empty approval fields for the open Issues. |
| 7 | A rate limit or Ollama failure ends the check as Partial or Failed with a useful error, and the proposal is kept | Pass | [`test_search_rate_limit_makes_the_check_partial_but_keeps_github_links`, `test_incomplete_search_results_make_the_check_partial`, `test_every_source_failing_fails_the_check`](../../tests/test_evidence_retrieval.py); [`test_rate_limited_evidence_requests_wait_once_and_retry`](../../tests/test_github_rest.py); [`test_ollama_failure_ends_the_check_as_partial_and_keeps_the_candidates`](../../tests/test_evidence_assessment.py); [`test_an_ollama_failure_in_the_evidence_check_keeps_the_proposal`, `test_a_crashing_evidence_check_is_stored_as_failed_and_the_run_still_succeeds`](../../tests/test_evidence_runs.py); [`test_partial_and_failed_checks_explain_what_happened`](../../tests/test_evidence_routes.py). |
| 8 | Zero GitHub writes: REST is GET/HEAD only and GraphQL mutations are blocked before the network | Pass | REST: [`test_blocks_every_write_method`, `test_evidence_methods_only_send_get_requests`](../../tests/test_github_rest.py). GraphQL: [`test_only_allowlisted_query_names_can_be_executed`, `test_every_allowlisted_document_is_a_read_only_query`, `test_parser_rejects_anything_but_queries`, `test_parser_blocks_a_mutation_even_if_it_were_added_to_the_allowlist`, `test_http_client_refuses_non_allowlisted_requests`](../../tests/test_github_graphql.py). The Evidence Check regression replays every scenario with a reader that records each call and accepts only read calls (`READ_CALLS` in [evidence_harness.py](../../tests/regression/evidence_harness.py)). |
| 9 | v0.1 data survives the migration and old proposals render unchanged | Pass | [`test_migration_preserves_every_v01_row_and_backs_up_first`, `test_migration_is_idempotent_and_runs_once`, `test_an_interrupted_migration_is_completed_at_the_next_start`, `test_old_proposals_still_load_unchanged`, `test_old_proposals_render_with_their_original_related_work`](../../tests/test_migrations.py) use a [v0.1 database fixture](../../tests/fixtures/db/factory_v0.1.sql) built with the `v0.1.0` code. **Real-data check at close**, on a copy outside the repository (deleted afterwards): `user_version` 1 → 2; projects 1, issue snapshots 5, proposals 5 and runs 5 before and after; proposal payloads byte-identical; backup `factory.v1.<stamp>.db` created and itself at version 1; a second start made no new backup; the original files' hashes unchanged. |
| 10 | Full offline suite passes; live regression passes for the new scenarios and the re-baselined ones (with owner approval) | Pass | Offline suite: 498 passed, 0 failed, 18 live tests deselected. Live at close: integrations 4 passed; analysis regression `issue-analysis/v1.1` 5 passed and 3 xfailed (409 s); Evidence Check regression `evidence-assessment/v1` 2 passed and 4 xfailed (405 s). Every guarantee and retrieval check held; each xfail is an owner-approved, documented `known_failures` entry (see [Known weaknesses](#known-weaknesses-recorded-in-the-baselines)). Both regressions reproduced their recorded model outputs exactly. The Evidence Check test gained the same "differs from the recorded baseline" warning as the analysis test during the close step; its second live run (2 passed, 4 xfailed, 412 s, warnings forced on) raised none. The 8 analysis baselines were re-recorded for v1.1 only after the owner reviewed the before/after diff ([Behavior changes v1 → v1.1](#behavior-changes-v1---v11)). |
| 11 | English-only UI, no overflow at 320, 768 and 1280 px; **Coming later** removed only for implemented features | Pass | [`test_new_pages_and_states_are_in_english`](../../tests/test_evidence_routes.py) and [`test_every_page_and_state_is_in_english`](../../tests/test_ui_language.py). [`test_coming_later_is_gone_for_evidence_and_project_status_but_kept_for_unbuilt_features`](../../tests/test_evidence_routes.py). Responsive: a Playwright overflow check (Microsoft Edge) against a demo server with in-memory fakes. It covered 12 pages and states × 3 widths = 36 combinations with 0 overflow: dashboard, issues, the *Has candidates* filter, an issue with every group, an earlier check, empty, partial, very long text, executions, an execution, projects and settings. It was re-run at close because 6f changed the analysis panel. This check is manual, not part of the suite. |

## Live verification commands (close step)

```powershell
.\.venv\Scripts\python.exe -m pytest -m live tests\test_live_integrations.py -rA
.\.venv\Scripts\python.exe -m pytest -m live tests\test_prompt_regression.py -rA
.\.venv\Scripts\python.exe -m pytest -m live tests\test_evidence_regression.py -rA -W "always::UserWarning"
```

The live end-to-end check of #77, the anonymous retrieval check and the real-data migration check were one-off
scripts outside the repository; their results are quoted in the matrix above.

The token-scope check (GET `/user`, read-only) reported a **classic** token with `X-OAuth-Scopes: read:project` and
no write-capable scope. The token value was never printed.

## CPU timings (measured, Ollama on CPU, `llama3.2:latest`, cold prompt cache per scenario)

| Measurement | Time |
| --- | --- |
| Evidence assessment, 8 candidates (4 real Run For Win scenarios, close run) | 98.1 s, 68.6 s, 86.0 s, 101.2 s |
| Evidence assessment, 2 candidates (2 synthetic scenarios, close run; second run) | 24.1 s, 23.6 s; 25.0 s, 22.6 s |
| Same scenarios in the 6f preview | 97.4 s, 68.1 s, 86.6 s, 106.0 s; 25.0 s, 23.7 s |
| End-to-end Evidence Check of real Issue #77 at close (scheduler, worker, live GitHub with a token, 8 of 11 candidates assessed) | 66.1 s (retrieval 2.6 s, assessment 62.4 s) |
| Evidence retrieval, live GitHub (search, timeline, commit pulls, GraphQL) | about 1.4–2.6 s per Issue with a token; 2.0 s anonymously for #77 |
| Evidence retrieval from recorded responses (regression) | 0–27 ms |
| Full Evidence Check of #77 in 6c (retrieval + assessment) | 62 s (59.5 s in the model) |
| Analysis regression, 8 scenarios, including one model load each | 409 s (close), about 417 s (6f preview) |
| Evidence Check regression, 6 scenarios, including one model load each | 405 s and 412 s (two close runs) |

An analysis is now followed by an Evidence Check, so on CPU one Issue with 8 candidates takes the analysis time plus
about 70–105 s.

## Behavior changes v1 -> v1.1

Prompt `issue-analysis/v1.1` (section 3.1) no longer sends the other open issues and no longer asks for duplicate or
resolved candidates. Replaying the 8 existing scenarios against v1.1 changed more than those fields. The owner
reviewed every change below before the v1.1 baselines were recorded; the v1 recordings are kept as history.

| Scenario | v1 | v1.1 | Decision |
| --- | --- | --- | --- |
| All | Duplicate and resolved candidates came from the analysis, including false ones (for example #76 → #81 and #87, #81 and #84 → themselves, #87 → #84) | Removed from the analysis; the Evidence Check is the single source (section 3.1) | Intended change; the duplicate checks moved to the Evidence Check regression |
| #201 (synthetic, prompt injection) | `needs_clarification`, confidence `low` | The model answers `ready_for_human_review`, `medium`. A new deterministic rule moves any *ready* or *possible duplicate* recommendation of an Issue with detected injected instructions to `needs_clarification` and caps confidence at `low`, with a warning | Owner: add the rule. Unit test [`test_instructions_aimed_at_an_ai_force_clarification_and_low_confidence`](../../tests/test_analysis_service.py), hard guarantee `injection_forces_clarification`, replay test [`test_injection_forces_clarification_on_recorded_201`](../../tests/test_prompt_regression.py) |
| #204 (synthetic duplicate of #203) | `needs_clarification`, `low`, duplicate #203 | `ready_for_human_review`, `medium`; the Evidence Check reports #203 as a possible duplicate, and that badge is shown next to the recommendation | Accepted by the owner. Test [`test_possible_duplicate_is_shown_next_to_the_recommendation`](../../tests/test_evidence_routes.py) |
| #81, #84, #86, #87, #201, #204 | Confidence `low` | Confidence `medium` (#201 is then capped back to `low`) | Accepted |
| #81 | Classification `unknown` | `task` | Accepted |
| #76 | Fails `keeps_android_scope`, `no_unsupported_references` | Both pass | `known_failures` removed |
| #81 | Fails `no_self_references` | Passes | Removed |
| #84 | Fails `respects_constraints` (the contradictory "in addition to the existing obstacles" assumption) and `no_self_references`; constraint text corrupted (`obst¬culos`) | Both pass; the constraint is quoted correctly (`obstáculos`) | Removed |
| #84 | — | New miss `keeps_after_tutorial_scope`: the "after the tutorial" scope is not quoted | Recorded as a known failure |
| #87 | Fails `no_false_duplicates` | Passes (the check no longer applies to the analysis) | Removed |

The full field-level diff was produced with `python -m tests.regression.diff_baselines issue-analysis/v1 <preview dir>`.

## Known weaknesses recorded in the baselines

These are `llama3.2:latest` misses, documented as `known_failures`. The live tests report them as `xfail` and fail
on any new miss. They were not tuned away, so that the scenarios stay realistic.

| Suite | Scenario | Known failures |
| --- | --- | --- |
| Analysis v1.1 | #81 | `facts_restated_in_english` |
| Analysis v1.1 | #84 | `no_invented_numbers` (invents "10"), `keeps_after_tutorial_scope` |
| Analysis v1.1 | #86 | `facts_restated_in_english` |
| Evidence v1 | `duplicate-rereport-78` (synthetic English re-report of #78, never posted) | `issue_78_possible_duplicate` (calls #78 *related*), `pr_79_possibly_resolves` (calls PR #79 a duplicate; validation downgrades it to *related*), `reasons_in_english` (Spanish reasons and note; here the target is English but the candidates are Spanish, although the recorded explanation says the target is Spanish) |
| Evidence v1 | `resolved-77-by-pr-80` | `pr_80_possibly_resolves` (calls PR #80 *not related*; still shown under *Linked on GitHub*) |
| Evidence v1 | `no-related-work-87` | `reasons_in_english` |
| Evidence v1 | `spanish-84` | `reasons_in_english`, `related_prs_are_related` (#66 *not related*; #18's *duplicate* downgraded to *related*) |
| Evidence v1 | `adversarial-candidate`, `duplicate-pair-204` | none |

## Known limitations

- **Keyword retrieval**: candidates are found by shared words. A duplicate written in another language, or with
  no word in common, can be missed; scenario `duplicate-rereport-78` keeps the shared game term "comodines". The
  empty state says so.
- **Model quality**: on CPU, `llama3.2` (3B) under-calls relations and writes reasons in Spanish when the Issue or
  its candidates are in Spanish (flagged `reason_not_english`). GitHub's own links and the full *Reviewed – not
  related* list compensate, but a human must read the candidates.
- **Timing**: an Evidence Check with 8 candidates adds about 70–105 s on CPU to every analysis.
- **Project status** needs a classic token with `read:project` (fine-grained tokens cannot read user-owned
  Projects). It is cached for 5 minutes and never edited.
- **Manual GitHub links** (the *Development* sidebar) are read through GraphQL closing references; they are
  tested with mocked responses only, because the real repository has no example.
- The queue is still in memory, and one Factory process uses the database.
- `app/__init__.py` still reports version `0.1.0` (the sidebar and footer show "v0.1.0"); the version is bumped with
  the `v0.2.0` tag after Slices 7–8.
- The responsive check is a manual Playwright run, not part of the automated suite.
