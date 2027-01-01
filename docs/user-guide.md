# User guide

[Documentation index](README.md)

## One change, from Issue to production

| Step | Where | What you do | Details |
|---|---|---|---|
| 1. Analyze | Factory, **Issues** | **Analyze** one Issue or a batch | [Issue analysis](features/issue-analysis.md), [Evidence Check](features/evidence-check.md) |
| 2. Approve | GitHub, then Factory | Comment `/approve <hash>` on the Issue, then **Check approvals** | [Approval Gate](features/approval-gate.md) |
| 3. Develop | Factory, Issue page | **Start Approved Development**, review the run | [Approved development](features/approved-development.md) |
| 4. Pull request | Factory, run page | **Open pull request**, review the preview, confirm | [Pull requests](features/pull-requests.md) |
| 5. Merge into `dev` | GitHub | Review, approve and merge; check the dev site | |
| 6. Promote | Factory, project page | **Prepare promotion**, tick the Issues, confirm | [Promotion](features/promotion.md) |
| 7. Merge into `main` | GitHub | Approve and merge with **Create a merge commit** | |

The sidebar has an **Active project** selector (Run For Win is the default). Deployment is done by the managed
repository's own GitHub Actions, not by the Factory.

## Pages

### Dashboard

The selected project, GitHub and Ollama connectivity, open Issue and run counts, the **Approvals** card (approved and
pending proposals and the batch **Check approvals** action), the latest development run, recent executions, recently
updated Issues and the Factory pipeline.

### Projects

Add and edit managed repositories. Projects cannot be deleted from the UI. The page of one project shows the
**Promotion to main** card. See [Configuration](configuration.md#project-settings).

### Issues

Real open Issues with search (text or `#number`), a label filter, the latest analysis status with its approval
state, and the **Project status** and **Evidence check** columns. Filters:

| Filter | Options |
|---|---|
| AI analysis | New or changed since analysis, Analyzed and up to date, Analysis in progress |
| Evidence check | Has candidates, Possible duplicates, Possibly resolved work |
| Approval | Pending approval, Approved, Changes requested, Rejected, Stale |

- **Analyze** queues one analysis; when it succeeds, an Evidence Check follows.
- Select several Issues with the checkboxes and use **Analyze selected** for a bounded batch (the project's
  *max batch size*, 5 for Run For Win). GitHub searches are paced to stay under the rate limits.
- Clicking again while an analysis is queued or running does not create a second run.

### Issue detail

On the left, the original Issue from GitHub (**Confirmed source: GitHub**) and its **GitHub Project status**. On the
right:

1. The **Approval** card: state, approval hash, how to approve, the verified decision and ignored commands.
2. The **AI analysis**, always badged **AI-generated** and **Proposed**, and **Not approved** until an approval is
   verified. Older analyses stay available as *Superseded* versions.
3. The **Evidence check**, with **Re-run evidence check**. Earlier checks stay viewable.

After development, the page also shows the latest development run and the pull request card.

### Executions

Every run (*Issue analysis*, *Evidence check*, *Development*, *Pull request* or *Promotion*) with its state (*Queued*,
*Running*, *Preparing workspace*, *Agent running*, *Checks running*, *Succeeded*, *Failed*, *Interrupted*), the
Evidence Check status, start time, duration, model and result or error code. Filter by state, project or batch.
Active runs refresh automatically. The execution detail page adds the prompt version and error guidance. A development
run opens its own page (diff, checks, agent summary, logs, **Discard workspace**, visual check,
**Open pull request**).

### Settings

The effective configuration (secrets are never shown) and these checks:

| Section | Action |
|---|---|
| GitHub (read-only) | **Test GitHub connection** |
| Ollama (local LLM) | **Test Ollama connection** |
| GitHub Project (read-only) | Project URL and field names of the active project; **Test GitHub Project access** |
| Evidence check | The search and model limits |
| Models by stage | The provider and model of the Issue analysis and of development; a change applies to new executions |
| Development readiness | Coding agent (with its sign-in, for Claude Code), Git and Flutter versions, workspaces folder, spending limit; **Check development readiness** |
| Pull request readiness | GitHub App, key file path, installation and permissions; **Check** reads them from GitHub |
