"""
Facecraft - AI Portrait Processing API

Main FastAPI application entry point.
"""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from facecraft import __version__
from facecraft.core.config import settings
from facecraft.core.retention import (
    retention_policy_description,
    start_reaper,
    stop_reaper,
)
from facecraft.core.apikeys import TenantConfigError, get_key_store
from facecraft.core.logging_filters import install_log_filters
from facecraft.api.auth import TenantAuthMiddleware
from facecraft.api.routes import health_router, process_router
from facecraft.api.dependencies import init_processor


def _configure_logging() -> None:
    """
    Give facecraft's own loggers a handler.

    uvicorn configures only its own logger tree, so without this the root logger
    has no handler and every logging.info() from the app is silently dropped
    (logging's lastResort handler only emits WARNING and above). Honours the
    already-existing but previously unused FACECRAFT_LOG_LEVEL.

    The level is applied to the `facecraft` logger, NOT to root: raising it to
    DEBUG must not also turn on DEBUG for torch, PIL, urllib3 and rembg. On an
    image-processing service PIL alone emits per-chunk debug output for every
    upload, which is both a flood and an unnecessary write of file metadata to
    the log. Nothing here touches root's handlers either, so an operator's own
    logging setup (uvicorn --log-config, gunicorn) is left intact.

    tenant= identifies who made the request; the key that identified them is
    never logged. `defaults` supplies a placeholder for records that never
    passed through TenantLogFilter, so the format string can never raise a
    KeyError.
    """
    # getLevelNamesMapping (3.11+) returns only real levels. The obvious
    # getattr(logging, name) resolves FACECRAFT_LOG_LEVEL=basic_format to
    # logging.BASIC_FORMAT -- a str, which setLevel rejects with ValueError,
    # killing startup on a typo.
    level = logging.getLevelNamesMapping().get(settings.log_level.upper(), logging.INFO)

    formatter = logging.Formatter(
        fmt="%(asctime)s %(levelname)s [%(name)s] tenant=%(tenant)s %(message)s",
        defaults={"tenant": "-"},
    )

    app_logger = logging.getLogger("facecraft")
    app_logger.setLevel(level)
    if not app_logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(formatter)
        app_logger.addHandler(handler)
    # Do not also hand these records to root's (possibly uvicorn-owned) handlers.
    app_logger.propagate = False

    # Attaches %(tenant)s and redacts any credential that turns up in a logged
    # query string. Must come after the handler above exists.
    install_log_filters()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager."""
    # Startup
    _configure_logging()

    print("=" * 60)
    print("Facecraft - AI Portrait Processing API")
    print(f"Version: {__version__}")
    print("=" * 60)

    # Build the key store here so a malformed key configuration kills startup
    # instead of silently serving unauthenticated. Logs tenant ids, never keys.
    #
    # The re-raise is what makes this an abort rather than a warning: an
    # operator who mistyped FACECRAFT_API_KEYS must get a dead container with a
    # readable reason, not a live one quietly serving every request as the
    # default tenant with no authentication at all. TenantConfigError never
    # carries key material, so printing it is safe.
    try:
        key_store = get_key_store()
    except TenantConfigError as exc:
        print("=" * 60)
        print("FATAL: invalid API key / tenant configuration")
        print(f"  {exc}")
        print("Refusing to start. Fix FACECRAFT_API_KEY / FACECRAFT_API_KEYS /")
        print("FACECRAFT_API_KEYS_FILE, or unset all three to run without auth.")
        print("=" * 60)
        raise

    if key_store.enabled:
        print(
            f"Auth: ENABLED - {key_store.key_count} key(s), "
            f"tenants: {', '.join(key_store.tenant_ids)}"
        )
        print(f"Docs (/docs, /openapi.json): {'protected' if settings.protect_docs else 'public'}")
    else:
        print("Auth: DISABLED - no API keys configured, single shared tenant")

    # Initialize processor (loads models)
    try:
        processor = init_processor()
        print(f"Device: {settings.get_device()}")
        print(f"Face alignment: {'enabled' if processor.has_face_alignment else 'disabled'}")
        print(f"Face enhancement: {'enabled' if processor.has_face_enhancement else 'disabled'}")
        print("Models loaded successfully")
    except Exception as e:
        print(f"Warning: Error initializing processor: {e}")

    # Start the retention reaper. It sweeps immediately and then on a fixed
    # interval, in a worker thread, so startup is not blocked by filesystem I/O
    # and the request path is never delayed by a sweep.
    print(retention_policy_description())
    reaper_task = start_reaper()

    print("=" * 60)
    print("Server ready for requests!")
    print("=" * 60)

    try:
        yield
    finally:
        # Shutdown
        print("Shutting down...")
        await stop_reaper(reaper_task)


# Create FastAPI application
app = FastAPI(
    title="Facecraft API",
    description="""
## AI Portrait Processing API

Professional portrait/headshot processing with AI-powered:
- **Background removal** using u2net_human_seg model
- **Face detection** and alignment using dlib
- **Face quality enhancement** using CodeFormer
- **Photo enhancement** (exposure, white balance, sharpening)
- **Oval mask** with feathered edges

### Quick Start

Upload an image to `/api/v1/process` to get a professionally processed portrait.

### Output Formats

- **PNG** with transparent background (when oval mask enabled)
- **JPEG** with solid background (max 99KB for AD compatibility)
    """,
    version=__version__,
    docs_url="/docs",
    redoc_url=None,  # Disabled as per user request
    openapi_url="/openapi.json",
    lifespan=lifespan,
)

# Middleware order matters here, and it is the reverse of what it reads like:
# Starlette wraps each newly added middleware *around* the ones already added,
# so the LAST one added is the OUTERMOST and runs first.
#
# Auth is added first and CORS second, which puts CORS on the outside. That is
# deliberate:
#   * a browser preflight (OPTIONS) never carries X-API-Key, so if auth ran
#     first every cross-origin request would fail at the preflight with 401;
#   * a 401/403 produced by auth still gets CORS headers attached on the way
#     out, so a browser client can read the status instead of seeing an opaque
#     network error.
app.add_middleware(
    TenantAuthMiddleware,
    protect_docs=settings.protect_docs,
)

# CORS middleware (outermost - see note above)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include routers
app.include_router(health_router)
app.include_router(process_router)


# Root endpoint redirects to docs
@app.get("/", include_in_schema=False)
async def root():
    """Redirect to API documentation."""
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url="/docs")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "facecraft.main:app",
        host=settings.host,
        port=settings.port,
        reload=settings.debug,
        workers=settings.workers
    )
