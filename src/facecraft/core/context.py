"""
Request-scoped context.

A leaf module on purpose: it imports nothing from facecraft and nothing heavy,
so both the logging layer and the web layer can depend on it without either
depending on the other. `logging_filters` reads the tenant id on every single
log record; making that read reach into `facecraft.api.auth` (which imports
FastAPI) would invert the dependency direction and risk raising inside
`logging` if that module were mid-import when a record was emitted.
"""

from __future__ import annotations

from contextvars import ContextVar

# Current request's tenant id, for log attribution.
#
# Set by `facecraft.api.auth.TenantAuthMiddleware`, read by
# `facecraft.core.logging_filters.TenantLogFilter`. "-" means "no request in
# scope" (startup, shutdown, the reaper thread).
current_tenant_id: ContextVar[str] = ContextVar("facecraft_tenant_id", default="-")
