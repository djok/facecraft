"""
Tenant-namespaced job storage.

Every job written by the API lives at::

    <output_dir>/tenants/<tenant_id>/<job_id>/

`tenant_id` is resolved from the API key by the auth layer (see
`facecraft.api.auth.get_tenant_id`); it is never taken from the request body,
from a query parameter, or from a client-supplied header. `job_id` is a full
UUID4 -- never truncated. The pre-1.1 code used `str(uuid.uuid4())[:8]`, which
is 32 bits: with the download route globbing `*.png` and returning the first
match, two tenants colliding on a job id would have served one the other's
portrait, with no attacker involved.

Both components end up in a filesystem path, so both are validated against a
strict allow-list here, and the resolved path is checked for containment inside
the output root before it is handed back. The regexes make traversal
impossible; the containment check catches what a regex cannot -- a symlink
planted inside the output volume.

Legacy layout
-------------
Before tenant namespacing, jobs were written flat at `<output_dir>/<8-hex>`.
Those directories can never collide with the new layout, which is rooted at the
reserved `tenants/` sub-directory. Reads and deletes fall back to the flat
location only for `DEFAULT_TENANT_ID` -- i.e. only for a deployment with no
auth or with the single scalar `FACECRAFT_API_KEY`. In a genuinely multi-tenant
deployment nobody can claim ownership of them, which is the correct outcome.
"""

from __future__ import annotations

import os
import re
import uuid
from pathlib import Path
from typing import Optional

# Tenant used when no API keys are configured at all (bare `docker run`), and
# for the legacy scalar FACECRAFT_API_KEY single-key deployment.
#
# `facecraft.core.apikeys` accepts the friendlier spelling "default" as an
# alias for this value, so `FACECRAFT_API_KEY=<k>` and
# `FACECRAFT_API_KEYS=default:<k>` are genuinely interchangeable -- which is
# what the deployment docs claim, and what keeps the legacy flat-directory
# fallback below reachable either way.
DEFAULT_TENANT_ID = "_default"

# Reserved sub-directory under output_dir that holds the per-tenant trees.
TENANT_ROOT_NAME = "tenants"

# Lower-case alnum plus `_` and `-`. Leading `_` is allowed so DEFAULT_TENANT_ID
# is itself valid. No dots and no slashes, so `.`, `..` and any traversal
# sequence are unrepresentable rather than merely filtered.
_TENANT_RE = re.compile(r"^[a-z0-9_][a-z0-9_-]{0,63}$")

# Canonical UUID4 string form, lower-case, as produced by `new_job_id()`.
_JOB_ID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)

# Pre-namespacing ids: `str(uuid.uuid4())[:8]`.
_LEGACY_JOB_ID_RE = re.compile(r"^[0-9a-f]{8}$")

# Characters permitted in a path component derived from an uploaded filename.
_UNSAFE_STEM_RE = re.compile(r"[^A-Za-z0-9._-]")

# Length caps. `safe_stem` produces a filename stem; `safe_component` produces a
# directory name that also appears in a batch download URL.
_MAX_STEM = 64
_MAX_COMPONENT = 96


def new_job_id() -> str:
    """Return a fresh job id: a full UUID4, never truncated."""
    return str(uuid.uuid4())


def is_valid_tenant_id(tenant_id: str) -> bool:
    """True if `tenant_id` is safe to use as a single path component."""
    return bool(tenant_id) and _TENANT_RE.match(tenant_id) is not None


def is_valid_job_id(job_id: str) -> bool:
    """True if `job_id` is a canonical UUID4 string."""
    return bool(job_id) and _JOB_ID_RE.match(job_id) is not None


def is_legacy_job_id(job_id: str) -> bool:
    """True if `job_id` is a pre-namespacing 8-hex-character id."""
    return bool(job_id) and _LEGACY_JOB_ID_RE.match(job_id) is not None


def _sanitise(raw: str, limit: int) -> str:
    """
    Reduce `raw` to a safe single path component of at most `limit` characters.

    Note the order: substitute, strip, truncate, THEN strip again. Stripping
    only before truncating is wrong -- truncation can reintroduce a trailing
    `.`, `_` or `-`, and the batch download route re-sanitises the component it
    receives back in the URL. A component that does not survive a second pass
    through this function is permanently undownloadable, which is what happened
    to any batch upload whose filename stem exceeded the cap and had a
    separator at the cut point.
    """
    base = os.path.basename(raw.replace("\\", "/"))
    return _UNSAFE_STEM_RE.sub("_", base).strip("._-")[:limit].strip("._-")


def safe_stem(filename: Optional[str], fallback: str = "photo") -> str:
    """
    Derive a filesystem-safe stem from a client-supplied filename.

    The uploaded filename is attacker-controlled. `os.path.basename` alone is
    not enough -- a Windows-style `..\\..\\x.png` survives it on POSIX -- so
    separators are normalised first and everything outside the allow-list is
    replaced. The result can never be `.`, `..`, empty, or contain a separator.

    Non-Latin filenames (the deployed client is a Bulgarian municipality, so
    `снимка.png` is the common case) reduce entirely to `fallback`. That is
    intentional and harmless: the download routes glob for `*.png` rather than
    reconstructing the name, and batch items are index-prefixed so two
    identically-sanitised names cannot collide.
    """
    if not filename:
        return fallback
    stem = Path(os.path.basename(filename.replace("\\", "/"))).stem
    return _sanitise(stem, _MAX_STEM) or fallback


def safe_component(name: Optional[str], fallback: str = "_") -> str:
    """
    Sanitise a single path component taken from a URL.

    Unlike `safe_stem` this does *not* strip an extension, so a component that
    legitimately contains a dot (`0_photo.v2`, produced by `safe_stem` from
    `photo.v2.png`) round-trips unchanged.
    """
    if not name:
        return fallback
    return _sanitise(name, _MAX_COMPONENT) or fallback


def is_contained(candidate: Path, root: Path) -> bool:
    """
    True if `candidate` resolves to a location inside `root`.

    `resolve()` follows symlinks, which is the point: this is the check that
    catches a symlink planted in the output volume, which no amount of pattern
    matching on the *name* can catch.
    """
    try:
        candidate.resolve().relative_to(root.resolve())
    except (ValueError, OSError):
        return False
    return True


def tenant_root(output_dir: Path, tenant_id: str) -> Path:
    """
    Return `<output_dir>/tenants/<tenant_id>`, validated.

    Raises ValueError if the tenant id is not a safe path component, or if an
    already-existing `tenants/` does not resolve inside `output_dir`.
    """
    if not is_valid_tenant_id(tenant_id):
        raise ValueError(f"invalid tenant id: {tenant_id!r}")

    parent = output_dir / TENANT_ROOT_NAME
    if parent.exists() and not is_contained(parent, output_dir):
        raise ValueError("tenant root escapes output directory")
    return parent / tenant_id


def job_dir_for_write(output_dir: Path, tenant_id: str, job_id: str) -> Path:
    """
    Return the directory a new job must be written to, creating it.

    Raises ValueError on an invalid tenant or job id, or if any component
    escapes `output_dir`.
    """
    if not is_valid_job_id(job_id):
        raise ValueError(f"invalid job id: {job_id!r}")

    root = tenant_root(output_dir, tenant_id)

    # Check every component that ALREADY EXISTS before creating anything.
    # Checking only after mkdir would mean a symlinked `tenants/` had already
    # had the job directory created at its target by the time we noticed. The
    # check exists to prevent a write outside the volume, so it has to run
    # before the write.
    for existing in (root.parent, root):
        if existing.exists() and not is_contained(existing, output_dir):
            raise ValueError("tenant root escapes output directory")

    path = root / job_id
    path.mkdir(parents=True, exist_ok=True)

    # Re-check after mkdir to close the race where a component was swapped for
    # a symlink between the check above and the create.
    if not is_contained(path, output_dir):
        raise ValueError("job directory escapes output directory")
    return path


def resolve_job_dir(
    output_dir: Path,
    tenant_id: str,
    job_id: str,
    *,
    allow_legacy: bool = True,
) -> Optional[Path]:
    """
    Resolve an existing job directory owned by `tenant_id`.

    Returns None when the job does not exist, when the id is malformed, or when
    it exists but belongs to a different tenant. The caller cannot tell those
    cases apart, and that is the point: a caller able to distinguish "wrong
    owner" from "no such job" would have an existence oracle over other
    tenants' job ids.

    `allow_legacy` permits a fallback to the flat pre-namespacing location
    `<output_dir>/<8-hex>`, and only for `DEFAULT_TENANT_ID`.
    """
    if is_valid_job_id(job_id):
        try:
            candidate = tenant_root(output_dir, tenant_id) / job_id
        except ValueError:
            return None
        if candidate.is_dir() and is_contained(candidate, output_dir):
            return candidate
        return None

    if allow_legacy and tenant_id == DEFAULT_TENANT_ID and is_legacy_job_id(job_id):
        candidate = output_dir / job_id
        if candidate.is_dir() and is_contained(candidate, output_dir):
            return candidate

    return None
