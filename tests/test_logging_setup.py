import logging
import sys

from app.logging_setup import ConsoleFormatter, JsonFormatter, RedactionFilter


def test_console_and_json_logs_redact_tokens_from_tracebacks():
    token = "gh" + "p_" + "z" * 36
    try:
        raise RuntimeError(f"Unexpected failure with token {token}")
    except RuntimeError:
        record = logging.LogRecord("factory.test", logging.ERROR, __file__, 1,
                                   "Request failed for %s", (token,), sys.exc_info())

    assert RedactionFilter().filter(record)
    for formatter in (ConsoleFormatter(), JsonFormatter()):
        output = formatter.format(record)
        assert token not in output
        assert "Request failed for [REDACTED]" in output
        assert "Unexpected failure with token [REDACTED]" in output
