"""
Logging filters: keep tenant ids in the log, keep secrets out.

Two problems this solves.

1. uvicorn's access logger formats the raw request line, query string included.
   Even after ``?api_key=`` stops being accepted for authentication, a client
   that still sends it would have its key written to the container log in
   cleartext -- the exact failure the nginx ``$request`` log format had. The
   value is redacted at the logging layer, so it does not matter which component
   built the string.

2. Operators need to see *who* made a request. The tenant id is safe to log; the
   key never is. :class:`TenantLogFilter` attaches the current tenant id to
   every record as ``record.tenant``, so a format string can use
   ``%(tenant)s``.

Scope note: uvicorn's access logger formats through uvicorn's own
``AccessFormatter``, not ours, so ``tenant=`` appears on facecraft's own log
lines rather than on uvicorn access lines. The redaction filter still attaches
to ``uvicorn.access``, which is the part that matters for secrets.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Tuple

from facecraft.core.context import current_tenant_id

# Matches `api_key=` / `apikey=` / `api-key=` / `token=` / `access_token=` /
# `secret=` in a query string or URL, case-insensitively, up to the next
# separator.
_SECRET_QUERY_RE = re.compile(
    r"(?i)\b(api[-_]?key|access[-_]?token|token|secret)=([^&\s\"'#]+)"
)

REDACTED = r"\1=[REDACTED]"


def redact(text: str) -> str:
    """Replace secret-looking query values in ``text``."""
    return _SECRET_QUERY_RE.sub(REDACTED, text)


def _redact_any(value: Any) -> Any:
    return redact(value) if isinstance(value, str) else value


class RedactSecretsFilter(logging.Filter):
    """
    Redact credential-looking query parameters from log records.

    NOTE on mutation: a ``logging.Filter`` is the only hook that sees a record
    before every handler formats it, and the logging API gives it no way to
    return a replacement record -- editing ``record.msg`` / ``record.args`` in
    place is the documented mechanism. This is the one sanctioned exception to
    this codebase's no-mutation rule.

    The substitution MUST stay idempotent: :func:`install_log_filters` attaches
    this filter to both a logger and its handlers, so it can run more than once
    per record. ``redact(redact(s)) == redact(s)`` holds because the replacement
    text ``[REDACTED]`` contains no ``=``.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact(record.msg)

        if isinstance(record.args, tuple):
            record.args = tuple(_redact_any(a) for a in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: _redact_any(v) for k, v in record.args.items()}

        return True


class TenantLogFilter(logging.Filter):
    """Attach the current request's tenant id to every record as ``tenant``."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.tenant = current_tenant_id.get()
        return True


_TARGET_LOGGERS: Tuple[str, ...] = (
    "uvicorn",
    "uvicorn.access",
    "uvicorn.error",
    "facecraft",
)


def install_log_filters() -> None:
    """
    Install both filters on everything that can emit a request line.

    Note a subtlety in ``logging``: a filter attached to a *logger* runs only
    for records logged through that logger, not for records propagated up from
    its children. A filter attached to a *handler* runs for every record that
    reaches it, propagated or not. So both are done -- the named loggers get the
    filters directly (covering the case where they have no handler of their
    own), and every handler on them, and on root, gets them too.

    Idempotent: safe to call again on reload.
    """
    redactor = RedactSecretsFilter()
    tenant_filter = TenantLogFilter()

    def attach(target) -> None:
        existing = {type(f) for f in target.filters}
        if RedactSecretsFilter not in existing:
            target.addFilter(redactor)
        if TenantLogFilter not in existing:
            target.addFilter(tenant_filter)

    for name in _TARGET_LOGGERS:
        logger = logging.getLogger(name)
        attach(logger)
        for handler in logger.handlers:
            attach(handler)

    for handler in logging.getLogger().handlers:
        attach(handler)
