# Issue analysis

[Documentation index](../README.md)

**Analyze** reads one Issue from GitHub and asks the model chosen in **Settings → Models by stage** (Ollama with
`llama3.2:latest` at first) for a
structured **proposal**, using the versioned prompt `issue-analysis/v1.1`. It runs in the background. The proposal
is never treated as a confirmed requirement, and the original Issue is never changed.

## What the proposal contains

Summary, classification (bug, feature, story, task or unknown), observed facts with verified quotes, original
constraints, missing information, suggested acceptance criteria, clarification questions, assumptions, confidence, a
recommendation and deterministic warnings produced by the Factory itself.

Duplicates and resolved work are not part of the analysis: the [Evidence Check](evidence-check.md) is their single
source.

## Checks the Factory applies to the model output

- The output must match the JSON schema (Pydantic). An invalid answer is sent back for correction
  (`LLM_MAX_ATTEMPTS`); if it is still invalid, the run fails and nothing is stored as a proposal.
- Each quote is searched in the Issue: *Exact quote*, *Approximate quote* or *Not found in the issue*.
- Warnings flag numbers that do not appear in the Issue, references to Issues or pull requests the model was not
  shown, facts copied instead of restated in English, and an Issue body longer than 12,000 characters (only the
  beginning is analyzed).
- Statements that contradict a "do not add more / do not increase" constraint are moved to **Conflicts with issue
  constraints**.
- Text that looks like instructions to an AI system is flagged; the recommendation cannot then be *Ready for human
  review*, and the confidence is set to low.

## Traceability

Each proposal stores the Issue snapshot it analyzed, the model, the prompt version, the raw model output and a
content hash, which the [approval hash](approval-gate.md#approval-hash) is built on.
