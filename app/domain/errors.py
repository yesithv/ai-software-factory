"""Domain errors with stable codes and English, user-facing guidance."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ErrorInfo:
    title: str
    guidance: str


ERROR_CATALOG: dict[str, ErrorInfo] = {
    "GITHUB_AUTH_REQUIRED": ErrorInfo(
        "GitHub authentication failed",
        "The configured GitHub token was rejected. Create a new classic personal access token with only the "
        "read:project scope (enough for public repositories), set it in GITHUB_TOKEN and restart the Factory.",
    ),
    "GITHUB_TOKEN_REQUIRED": ErrorInfo(
        "GitHub token required",
        "Add a classic personal access token with the read:project scope to GITHUB_TOKEN in .env and restart the "
        "Factory. Fine-grained tokens cannot read Projects owned by a user account.",
    ),
    "GITHUB_SCOPE_MISSING": ErrorInfo(
        "GitHub token scope missing",
        "The token cannot read GitHub Projects. Create a classic personal access token with the read:project "
        "scope, set it in GITHUB_TOKEN and restart the Factory.",
    ),
    "GITHUB_FORBIDDEN": ErrorInfo(
        "GitHub denied access",
        "GitHub refused the request. Check that the token can read this repository's issues, or that the "
        "repository is public if you are using anonymous access.",
    ),
    "GITHUB_NOT_FOUND": ErrorInfo(
        "Repository or issue not found",
        "Check the repository name in Projects. Private repositories require a GITHUB_TOKEN with read access; "
        "anonymous access only works for public repositories.",
    ),
    "GITHUB_RATE_LIMITED": ErrorInfo(
        "GitHub rate limit reached",
        "Wait until the rate limit resets, or set GITHUB_TOKEN to raise the limit from 60 to 5,000 requests per hour.",
    ),
    "GITHUB_UNAVAILABLE": ErrorInfo(
        "GitHub is unreachable",
        "Check your internet connection or proxy settings (HTTPS_PROXY), then click Refresh.",
    ),
    "LLM_UNAVAILABLE": ErrorInfo(
        "The analysis model is not available",
        "With Ollama: start it (run 'ollama serve' or open the Ollama app) and confirm OLLAMA_BASE_URL. With Claude or "
        "Copilot: check that you are signed in and have usage left. Or choose another model in Settings → Models by "
        "stage. Then run the analysis again.",
    ),
    "LLM_MODEL_NOT_FOUND": ErrorInfo(
        "Model not available in Ollama",
        "Download the model with 'ollama pull <model>' or choose another one in Settings → Models "
        "by stage.",
    ),
    "LLM_TIMEOUT": ErrorInfo(
        "The model took too long to respond",
        "Large issues or a busy machine can slow the model down. Increase OLLAMA_TIMEOUT_SECONDS (Ollama) "
        "or FACTORY_ANALYSIS_TIMEOUT_SECONDS (Claude and Copilot), or try again later.",
    ),
    "LLM_INVALID_OUTPUT": ErrorInfo(
        "The model returned an invalid analysis",
        "The response did not match the required structure, so it was discarded and nothing was saved as a "
        "proposal. Run the analysis again; if it keeps failing, try another model.",
    ),
    "DUPLICATE_RUN": ErrorInfo(
        "An analysis is already in progress",
        "This issue already has a queued or running analysis. Wait for it to finish.",
    ),
    "BATCH_LIMIT_EXCEEDED": ErrorInfo(
        "Too many issues selected",
        "Select fewer issues. The maximum batch size is configured per project.",
    ),
    "QUEUE_FULL": ErrorInfo(
        "The analysis queue is full",
        "Wait for the queued analyses to finish (see Executions), then try again.",
    ),
    "INTERRUPTED_BY_RESTART": ErrorInfo(
        "Interrupted by an application restart",
        "The Factory stopped while this run was pending. Start it again (a development run keeps its worktree for "
        "inspection; discard it first).",
    ),
    "INVALID_INPUT": ErrorInfo(
        "Invalid input",
        "Correct the highlighted values and try again.",
    ),
    "APPROVAL_COMMENTS_INCOMPLETE": ErrorInfo(
        "Approvals could not be verified",
        "Nothing was recorded, so the proposal stays Not approved. Continue the discussion in a new Issue and "
        "analyze that one.",
    ),
    "APPROVAL_NOT_VALID": ErrorInfo(
        "The proposal is not approved",
        "Development starts only for the current proposal while its approval is verified from GitHub. Approve the "
        "current proposal hash with a new /approve comment, click Check approvals, then start again.",
    ),
    "DEVELOPMENT_NOT_READY": ErrorInfo(
        "This PC is not ready for development",
        "Open Settings → Development readiness: install the coding agent and sign in to it, install Git and "
        "the project's toolchain, and set FACTORY_WORKSPACES_DIR to a folder outside the Factory repository.",
    ),
    "DEVELOPMENT_BUSY": ErrorInfo(
        "A development run is already in progress",
        "Only one development run can run at a time. Wait for it to finish (see Executions), then start again.",
    ),
    "AGENT_STILL_RUNNING": ErrorInfo(
        "The agent of an interrupted run is still running",
        "The Factory never ends it for you, and nothing was changed. Try again when that process has ended.",
    ),
    "WORKSPACE_EXISTS": ErrorInfo(
        "An earlier workspace still exists",
        "Open the earlier development run and click Discard workspace (its artifacts are kept), then start again.",
    ),
    "WORKSPACE_FAILED": ErrorInfo(
        "The workspace could not be prepared",
        "Check your internet connection and that the repository and its development branch exist. Close programs "
        "that use the workspace folder (for example a running flutter run), then try again.",
    ),
    "WORKSPACE_IN_USE": ErrorInfo(
        "The workspace folder is in use",
        "Close the program that uses the folder (a terminal running flutter run, or a terminal whose current folder "
        "is inside the workspace), then click Discard workspace again. The run's logs, transcript and diff are kept.",
    ),
    "PULL_REQUEST_NOT_READY": ErrorInfo(
        "Pull requests are not ready",
        "Open Settings → Pull request readiness and click Check. Set FACTORY_GITHUB_APP_CLIENT_ID and "
        "FACTORY_GITHUB_APP_PRIVATE_KEY_PATH in .env (the key must be outside the Factory repository and the "
        "workspaces folder), install the GitHub App on the repository with Contents and Pull requests set to Read "
        "and write, then restart the Factory.",
    ),
    "PULL_REQUEST_REFUSED": ErrorInfo(
        "The pull request cannot be opened",
        "This attempt pushed nothing. Fix the reason shown above (for example approve the current proposal again, or start a "
        "new development run), then open the pull request again.",
    ),
    "PULL_REQUEST_FAILED": ErrorInfo(
        "The pull request could not be opened",
        "Read the message above, fix the cause and open the pull request again. If the branch was already pushed, the "
        "Factory continues from it without pushing again.",
    ),
    "PROMOTION_REFUSED": ErrorInfo(
        "The promotion cannot be opened",
        "Nothing was written to GitHub. Fix the reason shown above, then prepare the promotion again from the "
        "project page.",
    ),
    "PROMOTION_FAILED": ErrorInfo(
        "The promotion pull request could not be opened",
        "Read the message above. Check Settings → Pull request readiness (the App needs Pull requests: Read and "
        "write), then prepare the promotion again. If a pull request from the development branch to the stable "
        "branch already exists on GitHub, Prepare promotion records it instead of opening another one.",
    ),
    "GITHUB_APP_AUTH_FAILED": ErrorInfo(
        "GitHub rejected the App credentials",
        "Check FACTORY_GITHUB_APP_CLIENT_ID and that FACTORY_GITHUB_APP_PRIVATE_KEY_PATH points to a current private "
        "key of that App (generate a new one in the App settings if needed), then restart the Factory. Check that "
        "this PC's clock is correct.",
    ),
    "ISSUE_CHANGED": ErrorInfo(
        "The Issue changed after the approval",
        "The Issue was edited or closed, so the approved proposal no longer matches it. Analyze the Issue again and "
        "approve the new proposal.",
    ),
    "CODING_AGENT_FAILED": ErrorInfo(
        "The coding agent failed",
        "Read the agent's logs below (stderr shows sign-in, quota and spending limit errors). Check that "
        "'copilot' or 'claude' (the one in Settings) works in a terminal and that you are signed in with /login, or choose another model "
        "in Settings → Models by stage. Then discard the workspace and "
        "start again.",
    ),
    "CODING_AGENT_TIMEOUT": ErrorInfo(
        "The coding agent took too long",
        "The agent's process tree was stopped. Increase FACTORY_CODING_TIMEOUT_SECONDS if the task is large, then "
        "discard the workspace and start again.",
    ),
    "CHECKS_FAILED": ErrorInfo(
        "The project checks failed",
        "The Factory ran the checks itself after the last agent attempt and they did not pass. Review the check "
        "logs and the diff; discard the workspace and start again, or fix the change by hand.",
    ),
    "SCOPE_GUARD_FAILED": ErrorInfo(
        "The change broke a safety rule",
        "The agent committed, switched branches, touched protected files (.github/, CODEOWNERS) or added something "
        "that looks like a secret. The change must not be used: review it, then discard the workspace.",
    ),
    "INTERNAL_ERROR": ErrorInfo(
        "Unexpected error",
        "Something went wrong inside the Factory. Check instance/logs/factory.log for details.",
    ),
}


def error_info(code: str | None) -> ErrorInfo:
    return ERROR_CATALOG.get(code or "INTERNAL_ERROR", ERROR_CATALOG["INTERNAL_ERROR"])


class FactoryError(Exception):
    """Base class for expected, user-explainable failures."""

    default_code = "INTERNAL_ERROR"

    def __init__(self, message: str, *, code: str | None = None, detail: str | None = None):
        super().__init__(message)
        self.message = message
        self.code = code or self.default_code
        self.detail = detail

    @property
    def info(self) -> ErrorInfo:
        return error_info(self.code)


class GitHubError(FactoryError):
    default_code = "GITHUB_UNAVAILABLE"
    status_code: int | None = None


class LLMError(FactoryError):
    default_code = "LLM_UNAVAILABLE"


class InputError(FactoryError):
    default_code = "INVALID_INPUT"


class DevelopmentError(FactoryError):
    """A development run cannot start or did not finish; the code selects the guidance shown to the owner."""

    default_code = "INTERNAL_ERROR"


class PullRequestError(FactoryError):
    """A pull request cannot be opened (a refused precondition) or its publication failed."""

    default_code = "PULL_REQUEST_FAILED"


class InvalidModelOutput(LLMError):
    """The model answered, but not with a schema-valid analysis. Keeps the raw output for debugging."""

    default_code = "LLM_INVALID_OUTPUT"

    def __init__(self, message: str, *, raw_output: str | None = None, attempts: int = 0, detail: str | None = None):
        super().__init__(message, detail=detail)
        self.raw_output = raw_output
        self.attempts = attempts


class PolicyViolation(RuntimeError):
    """Raised when code attempts an operation that the Factory's safety policy forbids."""


class ReadOnlyViolation(PolicyViolation):
    """Raised if any code path attempts a GitHub write operation (forbidden in v0.1)."""


class WriteNotAllowed(PolicyViolation):
    """Raised when the GitHub App writer is asked for a request outside its write allowlist (Slice 9)."""
