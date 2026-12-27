"""Approval Gate (Slice 7): command parsing, verification, the append-only log, routes and UI.

GitHub is faked and only read: every recorded call must be a read.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy.exc import DatabaseError

from app.domain.errors import GitHubError
from app.services.approval import parse_command
from tests.conftest import analyze, make_comment, make_issue, set_csrf
from tests.test_ui_language import assert_english


def svc(app):
    return app.extensions["factory"]


def current_ref(app, number: int = 84):
    return next(ref for ref in svc(app).proposals.approval_refs("demo", number) if ref.is_current)


def check(client, number: int = 84):
    return client.post(f"/issues/{number}/approvals", data={"csrf_token": set_csrf(client)}, follow_redirects=True)


def view(app, number: int = 84, proposal_id: str | None = None):
    services = svc(app)
    proposal = (services.proposals.get("demo", proposal_id) if proposal_id
                else services.proposals.latest("demo", number))
    return services.approvals.view("demo", proposal, services.github.get_issue("octo/demo", number))


def only_reads(fake_github) -> bool:
    return all(call[0] in fake_github.READ_CALLS for call in fake_github.calls)


def record_count(app) -> int:
    with svc(app).db.engine.connect() as connection:
        return connection.exec_driver_sql("SELECT count(*) FROM approval_decisions").scalar()


# ---------------------------------------------------------------- parser


@pytest.mark.parametrize("body, expected", [
    ("/approve abc123def456", ("approved", "abc123def456", "")),
    ("Looks good.\n   /APPROVE abc123def456 thanks", ("approved", "abc123def456", "")),
    ("/Changes abc123def456 Split the scope, please", ("changes_requested", "abc123def456", "Split the scope, please")),
    ("/reject abc123def456", ("rejected", "abc123def456", "")),
    ("/reject abc123def456 Not now\n/approve abc123def456", ("rejected", "abc123def456", "Not now")),
    ("> /approve abc123def456\n/changes abc123def456 Later", ("changes_requested", "abc123def456", "Later")),
    ("```\n/approve abc123def456\n```\n/reject abc123def456 No", ("rejected", "abc123def456", "No")),
    ("~~~~ text\n/approve abc123def456\n~~~\n/approve x\n~~~~\n/changes h Why", ("changes_requested", "h", "Why")),
    ("/approve", ("approved", "", "")),
])
def test_parser_finds_the_first_command_line_outside_quotes_and_code(body, expected):
    command = parse_command(body)
    assert (command.decision, command.approval_hash, command.note) == expected


@pytest.mark.parametrize("body", ["", "LGTM", "Please /approve abc123def456", "/approved abc123def456",
                                  "> /approve abc123def456", "  > > /approve abc123def456",
                                  "```bash\n/approve abc123def456\n```", "```\n/approve abc123def456"])
def test_parser_ignores_text_quotes_code_blocks_and_other_words(body):
    assert parse_command(body) is None


# ---------------------------------------------------------------- verification through the service


@pytest.mark.parametrize("command, state, note", [
    ("/approve {h}", "approved", ""),
    ("/changes {h} Split the scope", "changes_requested", "Split the scope"),
    ("/REJECT {h}  Not a priority ", "rejected", "Not a priority"),
])
def test_valid_decisions_of_the_owner_are_accepted(client, app, fake_github, command, state, note):
    analyze(client)
    fake_github.comments[84] = [make_comment(1, "Thanks!\n" + command.format(h=current_ref(app).approval_hash))]
    html = check(client).get_data(as_text=True)
    result = view(app)
    assert result.state == state
    assert (result.decision.actor_login, result.decision.note, result.decision.comment_id) == ("yesithv", note, 1)
    assert "Approval check of issue #84:" in html and "@yesithv" in html and "issuecomment-1" in html
    assert only_reads(fake_github) and ("comments", "octo/demo", 84) in fake_github.calls


@pytest.mark.parametrize("comment_kwargs, reason", [
    ({"login": "octocat"}, "wrong_author"),
    ({"login": None, "user_type": None}, "not_a_user"),
    ({"login": "github-actions[bot]", "user_type": "Bot"}, "not_a_user"),
    ({"login": "yesithv", "user_type": "Bot"}, "not_a_user"),
    ({"edited": True}, "edited"),
])
def test_commands_from_other_accounts_or_edited_comments_are_ignored(client, app, fake_github, comment_kwargs,
                                                                     reason):
    analyze(client)
    fake_github.comments[84] = [make_comment(1, f"/approve {current_ref(app).approval_hash}", **comment_kwargs)]
    html = check(client).get_data(as_text=True)
    result = view(app)
    assert result.state == "pending" and result.decision is None
    assert [entry.reason for entry in result.ignored] == [reason]
    assert "Ignored commands" in html and "no valid decision found" in html


def test_unknown_hash_and_a_comment_older_than_the_proposal_are_ignored(client, app, fake_github):
    analyze(client)
    ref = current_ref(app)
    fake_github.comments[84] = [
        make_comment(1, f"/approve {ref.approval_hash}", created_at=ref.created_at - timedelta(minutes=1)),
        make_comment(2, "/approve 000000000000"),
        make_comment(3, f"/approve {ref.approval_hash.upper()}"),  # the hash must match exactly
    ]
    check(client)
    result = view(app)
    assert result.state == "pending"
    assert sorted(entry.reason for entry in result.ignored) == ["before_proposal", "unknown_hash", "unknown_hash"]


def test_a_later_decision_overrides_an_earlier_one(client, app, fake_github):
    analyze(client)
    h = current_ref(app).approval_hash
    fake_github.comments[84] = [make_comment(1, f"/approve {h}"), make_comment(2, f"/changes {h} Add the levels")]
    html = check(client).get_data(as_text=True)
    result = view(app)
    assert result.state == "changes_requested" and result.decision.comment_id == 2
    assert [entry.record.comment_id for entry in result.overridden] == [1]
    assert "1 earlier decision overridden by a newer one" in html

    fake_github.comments[84].append(make_comment(3, f"/approve {h}"))
    check(client)
    assert view(app).state == "approved" and view(app).decision.comment_id == 3


def test_reanalysis_supersedes_an_approval(client, app, fake_github):
    analyze(client)
    first = current_ref(app)
    fake_github.comments[84] = [make_comment(1, f"/approve {first.approval_hash}")]
    check(client)
    assert view(app).state == "approved"

    analyze(client)
    second = current_ref(app)
    assert second.approval_hash != first.approval_hash
    assert view(app).state == "pending"  # the new proposal is not approved by the old comment
    assert view(app, proposal_id=first.proposal_id).state == "superseded"
    assert [entry.reason for entry in view(app).ignored] == ["superseded"]

    fake_github.comments[84].append(make_comment(2, f"/approve {first.approval_hash}"))  # old hash, new comment
    check(client)
    assert view(app).state == "pending"
    assert {entry.reason for entry in view(app).ignored} == {"superseded"}
    old_page = client.get(f"/issues/84/proposals/{first.proposal_id}").get_data(as_text=True)
    assert "Superseded." in old_page and "Approve the current proposal" in old_page


@pytest.mark.parametrize("changed", [
    make_issue(84, "Replace lateral obstacles with jump obstacles", "Do not add more obstacles. Also add 3 levels."),
    make_issue(84, "Replace lateral obstacles with jump obstacles", "Do not add more obstacles.", state="closed"),
])
def test_an_edited_or_closed_issue_makes_the_proposal_stale(client, app, fake_github, changed):
    analyze(client)
    h = current_ref(app).approval_hash
    fake_github.comments[84] = [make_comment(1, f"/approve {h}")]
    check(client)
    assert view(app).state == "approved"

    fake_github.issues[0] = changed
    assert view(app).state == "stale"  # fails closed at once, before the next check
    html = check(client).get_data(as_text=True)
    assert "the proposal is Stale" in html
    fake_github.comments[84].append(make_comment(2, f"/approve {h}"))
    check(client)
    result = view(app)
    assert result.state == "stale" and result.decision is None
    assert {entry.reason for entry in result.ignored} == {"stale"}


def test_a_deleted_command_no_longer_counts_and_the_log_is_append_only(client, app, fake_github):
    analyze(client)
    fake_github.comments[84] = [make_comment(1, f"/approve {current_ref(app).approval_hash}")]
    check(client)
    assert record_count(app) == 1
    check(client)
    check(client)
    assert record_count(app) == 1  # repeated checks only add records when an outcome changes

    fake_github.comments[84] = []
    check(client)
    result = view(app)
    assert result.state == "pending" and [entry.reason for entry in result.ignored] == ["removed"]
    assert record_count(app) == 2
    for statement in ("UPDATE approval_decisions SET result = 'accepted'", "DELETE FROM approval_decisions"):
        with pytest.raises(DatabaseError, match="immutable"):
            with svc(app).db.engine.begin() as connection:
                connection.exec_driver_sql(statement)


def test_approval_hash_is_stable_and_stored_proposals_are_not_changed(client, app, fake_github):
    analyze(client)
    before = svc(app).proposals.latest("demo", 84).model_dump_json()
    ref = current_ref(app)
    assert len(ref.approval_hash) == 12 and int(ref.approval_hash, 16) >= 0
    assert ref.proposal_version == svc(app).proposals.latest("demo", 84).content_hash
    fake_github.comments[84] = [make_comment(1, f"/approve {ref.approval_hash}")]
    check(client)
    assert current_ref(app).approval_hash == ref.approval_hash
    assert svc(app).proposals.latest("demo", 84).model_dump_json() == before


def test_check_without_a_proposal_or_with_a_github_error_records_nothing(client, app, fake_github):
    html = check(client).get_data(as_text=True)
    assert "has no AI proposal to approve yet" in html
    assert not any(call[0] == "comments" for call in fake_github.calls)

    analyze(client)
    fake_github.comments_error = GitHubError("GitHub rate limit exceeded.", code="GITHUB_RATE_LIMITED")
    html = check(client).get_data(as_text=True)
    assert "GitHub rate limit exceeded." in html
    assert record_count(app) == 0 and view(app).state == "pending"


def test_check_requires_a_csrf_token(client, fake_github):
    assert client.post("/issues/84/approvals").status_code == 400
    assert not any(call[0] == "comments" for call in fake_github.calls)


# ---------------------------------------------------------------- UI


def test_proposal_shows_its_hash_and_the_three_commands(client, app):
    analyze(client)
    h = current_ref(app).approval_hash
    html = client.get("/issues/84").get_data(as_text=True)
    for text in ("How to approve", f"/approve {h}", f"/changes {h} &lt;reason&gt;", f"/reject {h} &lt;reason&gt;",
                 "Pending approval", "Not approved", "Check approvals", "@yesithv", 'data-copy="/approve ' + h,
                 "https://github.com/octo/demo/issues/84"):
        assert text in html, text
    assert "Start Approved Development" not in html


def test_approved_proposal_shows_the_decision_and_the_start_development_button(client, app, fake_github):
    analyze(client)
    fake_github.comments[84] = [make_comment(1, f"/approve {current_ref(app).approval_hash}")]
    check(client)
    html = client.get("/issues/84").get_data(as_text=True)
    assert "Not approved" not in html
    for text in ("Approved on GitHub.", "View the comment on GitHub", "Verified by the Factory",
                 "Change the decision", "Start Approved Development", "Costs AI credits",
                 "Update the Project board manually (automation coming later)."):
        assert text in html, text
    assert f'name="approval_hash" value="{current_ref(app).approval_hash}"' in html
    assert 'action="/issues/84/develop"' in html and "Coming later" not in html


def test_issue_list_filters_by_approval_state_and_dashboard_counts_approved(client, app, fake_github):
    analyze(client, 84)
    analyze(client, 86)
    fake_github.comments[84] = [make_comment(1, f"/approve {current_ref(app, 84).approval_hash}")]
    response = client.post("/issues/approvals", data={"csrf_token": set_csrf(client), "next": "/"},
                           follow_redirects=True)
    html = response.get_data(as_text=True)
    assert "Checked approvals of 2 Issues: 1 approved, 1 pending approval." in html
    assert "Approved proposals waiting for development" in html
    assert {call[2] for call in fake_github.calls if call[0] == "comments"} == {84, 86}

    approved = client.get("/issues/?approval=approved").get_data(as_text=True)
    assert "#84" in approved and "#86" not in approved
    assert 'title="Approval state verified from GitHub comments">Approved<' in approved
    pending = client.get("/issues/?approval=pending").get_data(as_text=True)
    assert "#86" in pending and "#84" not in pending
    assert only_reads(fake_github)


def test_batch_check_without_proposals_explains_what_to_do(client):
    html = client.post("/issues/approvals", data={"csrf_token": set_csrf(client)},
                       follow_redirects=True).get_data(as_text=True)
    assert "No open Issue has an up-to-date AI proposal to check." in html


def test_every_approval_state_is_in_english(client, app, fake_github):
    analyze(client)
    first = current_ref(app)
    fake_github.comments[84] = [make_comment(1, f"/changes {first.approval_hash} Add the levels"),
                                make_comment(2, "/approve 000000000000", login="octocat")]
    assert_english(client, "/issues/84/approvals", method="post", data={"csrf_token": set_csrf(client)})
    for body in (f"/reject {first.approval_hash} Not now", f"/approve {first.approval_hash}"):
        fake_github.comments[84].append(make_comment(len(fake_github.comments[84]) + 1, body))
        assert_english(client, "/issues/84/approvals", method="post", data={"csrf_token": set_csrf(client)})
    for path in ("/", "/issues/", "/issues/?approval=approved"):
        assert_english(client, path)
    analyze(client)
    assert_english(client, f"/issues/84/proposals/{first.proposal_id}")
    fake_github.issues[0] = make_issue(84, "Replace lateral obstacles", "Changed.")
    assert_english(client, "/issues/84")
