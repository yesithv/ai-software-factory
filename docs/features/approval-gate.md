# Approval Gate

[Documentation index](../README.md)

You approve, request changes on or reject **one exact proposal version** with a comment on the GitHub Issue. The
Factory verifies it with `GET` requests only; it never writes comments, labels or Project fields.

## Approval hash

Each proposal has a 12-character **approval hash**: SHA-256 over canonical JSON of the repository, Issue number,
proposal ID, proposal version (its content hash), prompt version and the Issue title and body it analyzed. The Issue
page shows it in **How to approve**, with copy buttons.

## Commands

| Comment on the Issue | Decision |
|---|---|
| `/approve <hash>` | Approved |
| `/changes <hash> <reason>` | Changes requested |
| `/reject <hash> <reason>` | Rejected |

The command must start a line (leading spaces allowed). Quoted lines (`>`) and fenced code blocks are skipped, and
only the first command of a comment counts.

## Verification

**Check approvals** (on the Issue page, or the batch action on the Dashboard, at most 20 Issues) reads the Issue and
its comments and accepts a command only if:

1. it was written by `FACTORY_APPROVER_LOGIN` (default `yesithv`) with a `User` account, not a bot;
2. the comment was never edited (post a new comment instead of editing);
3. the hash belongs to a proposal of this Issue, and that proposal is the latest one (otherwise *Superseded*);
4. the comment is newer than the proposal;
5. the Issue is open and its title and body are unchanged since the analysis (otherwise *Stale*).

The most recent valid decision wins, so a later `/changes` overrides an earlier `/approve`. Ignored commands are
listed with their reason.

## Decision log and states

Each command is appended to the `approval_decisions` table when it is first seen and whenever its outcome changes
(including when the comment is later removed). Rows are never updated or deleted.

The state shown is always worked out again from that log and the Issue as it is now:

*Pending approval*, *Approved*, *Changes requested*, *Rejected*, *Superseded* or *Stale*.

So a re-analysis immediately supersedes an approval, and an edited or closed Issue immediately makes it stale. A new,
edited or deleted comment takes effect at the next **Check approvals** (development and pull requests read the comments
again on their own).
Approved proposals show [**Start Approved Development**](approved-development.md). Update the GitHub Project board
yourself; the Factory does not change it.
