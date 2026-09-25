"""Shared TLS context for Grayline's outbound HTTPS fetches.

Points verification at certifi's CA bundle when certifi is installed, so TLS
succeeds regardless of the host's OS/Python cert store. A freshly (re)installed
Python — classically the python.org installer on macOS, which never runs its
"Install Certificates.command" automatically — ships with no usable system CA
bundle, and every urllib HTTPS call then dies with:

    [SSL: CERTIFICATE_VERIFY_FAILED] unable to get local issuer certificate

certifi carries its own bundle, so pinning to certifi.where() immunizes every
squad member's box against that reinstall trap. If certifi isn't available we
fall back to the stdlib default context (same behavior as before) rather than
disabling verification — we never trade a cert error for an insecure fetch.

Usage:  urllib.request.urlopen(req, timeout=..., context=ssl_ctx.context())
"""

from __future__ import annotations

import logging
import ssl

log = logging.getLogger("grayline.ssl_ctx")

_CTX: ssl.SSLContext | None = None


def context() -> ssl.SSLContext:
    """Cached, verifying TLS context — certifi's CA bundle if present, else default."""
    global _CTX
    if _CTX is None:
        try:
            import certifi
            _CTX = ssl.create_default_context(cafile=certifi.where())
            log.debug("TLS context using certifi bundle: %s", certifi.where())
        except Exception as e:
            _CTX = ssl.create_default_context()
            log.debug("certifi unavailable (%s); using default TLS context", e)
    return _CTX
