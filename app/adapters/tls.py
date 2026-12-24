"""TLS trust configuration for outbound HTTPS (GitHub).

Corporate networks often inspect TLS with a private root CA that is installed in the operating
system trust store but not in certifi's bundle. The Factory therefore trusts the OS store *and*
certifi by default, plus an optional extra CA bundle (FACTORY_CA_BUNDLE). Verification is never
disabled.
"""

from __future__ import annotations

import ssl
from functools import lru_cache
from pathlib import Path

import certifi


@lru_cache(maxsize=4)
def build_ssl_context(extra_ca_bundle: Path | None = None) -> ssl.SSLContext:
    context = ssl.create_default_context()  # loads the operating system trust store
    context.load_verify_locations(cafile=certifi.where())
    if extra_ca_bundle is not None:
        context.load_verify_locations(cafile=str(extra_ca_bundle))
    return context


def is_certificate_error(exc: BaseException) -> bool:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(current):
            return True
        current = current.__cause__ or current.__context__
    return False
