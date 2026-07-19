"""
Authentication and tenant resolution.

Where auth lives, and why
-------------------------
Authentication is enforced *in the application*, by the middleware below, and
the tenant is derived *only* from the presented key.

The alternative was to keep the key check in nginx and have nginx inject a
trusted tenant header. That was rejected. It puts the trust boundary in a
per-deployment file outside this repository, and it fails open in the worst
possible way: anyone who reached the container directly -- a second proxy, a
compose-network neighbour, a published port, `kubectl port-forward` -- could
send `X-Tenant-Id: victim` with no credential at all and be believed. This is a
public image; that trap would ship to every stranger who runs it.

So a client-supplied tenant header is never read for identity, anywhere. Both
names a proxy might plausibly use are enumerated in
:data:`UNTRUSTED_TENANT_HEADERS` purely so that one arriving can be logged as an
anomaly, and so a future reader cannot mistake either for a supported input.
The bundled nginx strips both at the edge and injects neither.

Credential transport
--------------------
The ``X-API-Key`` request header, and nothing else. The ``?api_key=`` query
parameter is gone: nginx's ``log_format`` included ``$request``, so a key passed
that way was written to the container log in cleartext, and to every access log
and browser history in between. When auth is enabled, a request whose query
string carries ``api_key`` is rejected with 400 so a client using the old form
fails loudly instead of silently continuing to leak.

Status codes
------------
401 when no credential was presented, 403 when one was presented and it is not
in the key store. The distinction is load-bearing for the deployed client: it
maps 401 to "missing API key" and 403 to "invalid API key" and shows the
operator different messages. The bundled nginx preserves it by checking only for
the *presence* of the header (401) and leaving validity entirely to this layer
(403), so the two layers never disagree about which one the caller sees.
"""

from __future__ import annotations

import logging
from typing import Iterable, Optional

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

from facecraft.core.apikeys import Tenant, get_key_store
from facecraft.core.context import current_tenant_id
from facecraft.core.tenancy import DEFAULT_TENANT_ID, is_valid_tenant_id

logger = logging.getLogger("facecraft.auth")

API_KEY_HEADER = "X-API-Key"

# Query parameter that used to carry the credential. Only ever looked for so it
# can be rejected.
LEGACY_QUERY_PARAM = "api_key"

# Header names a proxy might inject to assert a tenant. NONE is ever read for
# identity -- the tenant comes from the key. They are enumerated only so a
# forged one is logged. `X-Facecraft-Tenant` is the name the bundled nginx
# config knows about; seeing either on a request means the proxy set it, or
# somebody reached port 8000 directly and is trying to.
UNTRUSTED_TENANT_HEADERS = frozenset({"X-Tenant-Id", "X-Facecraft-Tenant"})

# Container probes. Open unconditionally: Docker/Kubernetes liveness and
# readiness checks carry no credentials, and a probe that started answering 401
# would get the container restart-looped.
PROBE_PATHS = frozenset({"/health", "/ready"})

# Interactive docs and the schema. Protected when auth is enabled (they are not
# probes and they enumerate the API surface), open when it is not.
DOC_PATHS = frozenset({"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"})

# Tenant used when no key material is configured at all. Deliberately the same
# id the storage layer treats as the legacy/default tenant, so a bare
# `docker run` and the existing single-key deployment behave identically.
_ANONYMOUS_TENANT = Tenant(id=DEFAULT_TENANT_ID, name="anonymous (auth disabled)")


class TenantAuthMiddleware(BaseHTTPMiddleware):
    """
    Authenticate every request and attach the resolved tenant to
    ``request.state.tenant``.

    A middleware rather than a per-route dependency because it is a single
    choke point: it covers ``/docs`` and ``/openapi.json``, which FastAPI
    generates and which cannot carry a dependency, and it covers any route
    added later without anyone remembering to opt in. Routes then read the
    already-resolved tenant through :func:`get_tenant_id`.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        protect_docs: bool = True,
        exempt_paths: Optional[Iterable[str]] = None,
    ) -> None:
        super().__init__(app)
        self._protect_docs = protect_docs
        self._exempt_paths = frozenset(exempt_paths) if exempt_paths else PROBE_PATHS

    def _is_exempt(self, path: str) -> bool:
        # Normalise the trailing slash. A probe or proxy hitting `/health/` must
        # not get a 401 before FastAPI's redirect_slashes can run, or the
        # container restart-loops -- exactly the failure this exemption exists
        # to prevent.
        normalised = path.rstrip("/") or "/"
        if path in self._exempt_paths or normalised in self._exempt_paths:
            return True
        if (path in DOC_PATHS or normalised in DOC_PATHS) and not self._protect_docs:
            return True
        return False

    async def dispatch(self, request: Request, call_next):
        store = get_key_store()
        path = request.url.path

        if not store.enabled:
            # Unconfigured deployment: no authentication, one implicit tenant.
            return await self._call(request, _ANONYMOUS_TENANT, call_next)

        if self._is_exempt(path):
            # Probes get the anonymous tenant; nothing downstream needs more.
            return await self._call(request, _ANONYMOUS_TENANT, call_next)

        if LEGACY_QUERY_PARAM in request.query_params:
            # Never log request.url here: it contains the leaked key.
            logger.warning(
                "Rejected request to %s carrying the removed '%s' query parameter",
                path,
                LEGACY_QUERY_PARAM,
            )
            return JSONResponse(
                status_code=400,
                content={
                    "detail": (
                        f"The '{LEGACY_QUERY_PARAM}' query parameter is no longer "
                        f"accepted because it leaks the key into access logs. Send "
                        f"the key in the {API_KEY_HEADER} header instead."
                    )
                },
            )

        forged = sorted(h for h in UNTRUSTED_TENANT_HEADERS if h in request.headers)
        if forged:
            logger.warning(
                "Ignoring client-supplied tenant header(s) %s on %s; the tenant is "
                "derived from the API key only",
                ", ".join(forged),
                path,
            )

        presented = request.headers.get(API_KEY_HEADER)
        if presented is None or not presented.strip():
            return JSONResponse(
                status_code=401,
                content={"detail": f"Missing {API_KEY_HEADER} header"},
            )

        # Stripped here but not by any proxy in front, so " <key> " is accepted
        # by the app and would be rejected by a stricter edge. Harmless -- the
        # app is the authority -- but do not mint keys with surrounding
        # whitespace.
        tenant = store.resolve(presented.strip())
        if tenant is None:
            # The key itself is never logged.
            logger.warning("Rejected invalid API key for %s %s", request.method, path)
            return JSONResponse(status_code=403, content={"detail": "Invalid API key"})

        return await self._call(request, tenant, call_next)

    async def _call(self, request: Request, tenant: Tenant, call_next):
        request.state.tenant = tenant
        # Deliberately NOT reset in a `finally`. BaseHTTPMiddleware returns as
        # soon as the response headers exist, while the body (a FileResponse of
        # a portrait) streams afterwards and uvicorn writes its access-log line
        # later still. Resetting here would blank tenant= on precisely the
        # download records worth attributing. Each request runs in its own task
        # with its own copied Context, so the value cannot bleed into another
        # request -- it dies with the task.
        current_tenant_id.set(tenant.id)
        return await call_next(request)


def get_tenant(request: Request) -> Tenant:
    """FastAPI dependency: the authenticated tenant for this request."""
    tenant = getattr(request.state, "tenant", None)
    if tenant is None:
        # Only reachable if the middleware was not installed. Fail closed rather
        # than silently defaulting to a tenant nobody authenticated as.
        logger.error("TenantAuthMiddleware is not installed; refusing request")
        raise HTTPException(status_code=500, detail="Authentication not configured")
    return tenant


def get_tenant_id(request: Request) -> str:
    """
    FastAPI dependency: the validated tenant id for this request.

    This is the seam the storage layer depends on. Guarantees:

      * returns a ``str`` satisfying :func:`tenancy.is_valid_tenant_id`;
      * an unconfigured deployment and a single scalar ``FACECRAFT_API_KEY``
        deployment both resolve to ``DEFAULT_TENANT_ID``, which is what keeps
        the legacy flat-directory fallback and the existing client working;
      * never derived from a request body, query parameter, or client-supplied
        header -- only from the presented API key.
    """
    tenant_id = get_tenant(request).id
    if not is_valid_tenant_id(tenant_id):
        # Unreachable: ids are validated when the key store is built. Kept as a
        # hard stop because this value becomes a filesystem path component.
        logger.error("Invalid tenant id resolved: %r", tenant_id)
        raise HTTPException(status_code=500, detail="Invalid tenant configuration")
    return tenant_id
