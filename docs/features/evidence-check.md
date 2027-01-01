# Evidence Check

[Documentation index](../README.md)

The Evidence Check looks for possible duplicates, work that may already be resolved and GitHub's own links. It is
read-only, and everything it finds is a **candidate**, never a confirmed duplicate or fix. After a successful analysis
the Factory runs an Evidence Check, and **Re-run evidence check** on the Issue page repeats it on its own.

## How it works

1. **Retrieval** (deterministic, read-only): search terms from the title and body (English and Spanish stopwords
   removed, accents kept), two GitHub searches (Issues in any state and merged pull requests), the open-Issue list
   ranked locally, and GitHub's own links: timeline cross-references, the pull requests of commits that closed the
   Issue, `#N` mentions and (with a token) GraphQL closing references.
2. **Assessment** (`evidence-assessment/v1`): the analysis model sees the top candidates labelled `C1 … Ck` (not by
   their GitHub number) inside untrusted-data fences and gives each a relation: *possible duplicate*, *possibly
   resolved by*, *related* or *not related*, with short quotes.
3. **Validation** (deterministic, can only remove or downgrade): unknown IDs are dropped; *possibly resolved by*
   needs a merged pull request or an Issue closed as completed; a pull request is never a duplicate; quotes must be
   verbatim (ignoring case and whitespace); candidates with injected instructions never keep a strong relation.

## Results

The Issue page groups the result as **Linked on GitHub**, **Possible duplicates**, **Possibly resolved by**,
**Related** and **Reviewed – not related**, each item badged **Candidate – not confirmed**. It also shows the search
queries and the time of the check.

| Status | Meaning |
|---|---|
| Complete | Retrieval finished without errors or incomplete results |
| Partial | A source or the model failed (for example a GitHub search rate limit or an Ollama timeout); what was found is kept |
| Failed | Nothing could be searched, or the check hit an unexpected error |
| Skipped | The Issue has no searchable words and no links |

A failed or partial check never discards the analysis proposal. Each check is stored as an immutable record.

The limits (`EVIDENCE_*`, `OLLAMA_NUM_CTX`) are listed in [Configuration](../configuration.md). Known weaknesses are
in [Known limitations](../limitations.md).
