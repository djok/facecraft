"""
API key -> tenant map.

Facecraft is published as a public image that strangers `docker run` with no
configuration at all, so authentication is *opt-in*: when no key material is
configured the key store reports ``enabled = False`` and every request is
attributed to the single default tenant.

Key material can be supplied three ways, and they are merged:

1. ``FACECRAFT_API_KEY`` -- a single scalar key (the pre-existing setting).
   Bound to :data:`facecraft.core.tenancy.DEFAULT_TENANT_ID`. This is what
   keeps the current single-key deployment working with no client change and
   no data migration: the tenant it resolves to is the same one the legacy
   flat-directory fallback is keyed on.

2. ``FACECRAFT_API_KEYS`` -- a compact, comma-separated list of
   ``<tenant-id>:<key>`` pairs::

       FACECRAFT_API_KEYS=veliko-tarnovo:s3cr3t...,gabrovo:0th3r...

   An entry with no ``:`` is bound to the default tenant, and the tenant id
   ``default`` is an accepted alias for ``_default`` -- so
   ``FACECRAFT_API_KEY=<k>`` and ``FACECRAFT_API_KEYS=default:<k>`` are
   genuinely interchangeable, which is what the deployment docs claim.

   A tenant may appear more than once to give it several valid keys. That is
   how a key is rotated with no downtime: add the new one, redeploy, move the
   client over, drop the old one. Keys therefore may not contain ``,``. They
   may contain ``:``, because only the first ``:`` separates.

3. ``FACECRAFT_API_KEYS_FILE`` -- path to a JSON file, for deployments that
   would rather mount a secret than put it in the environment (Docker/Swarm
   secrets, Kubernetes secret volumes). Two shapes are accepted::

       {"tenants": {"veliko-tarnovo": {"name": "Obshtina V. Tarnovo",
                                       "keys": ["k1", "k2"]}}}

       {"veliko-tarnovo": ["k1", "k2"]}

Nothing in this module logs a key, puts a key in an exception message, or keeps
a key in memory after construction -- only SHA-256 digests are retained.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Dict, Mapping, Optional, Tuple

from facecraft.core.tenancy import DEFAULT_TENANT_ID, is_valid_tenant_id

logger = logging.getLogger("facecraft.apikeys")

# Short keys are a footgun. A floor, not a policy -- the public image should not
# force a particular key format on someone experimenting locally.
MIN_KEY_LENGTH = 16

# Operator-facing spellings that mean "the default tenant". `_default` is the
# internal id (DEFAULT_TENANT_ID) that the scalar FACECRAFT_API_KEY binds to and
# that `tenancy.resolve_job_dir`'s legacy flat-directory fallback is keyed on;
# `default` is the spelling an operator naturally writes. Normalising the latter
# onto the former is what makes the two configuration forms equivalent instead
# of silently creating a second, distinct tenant whose jobs land elsewhere.
DEFAULT_TENANT_ALIASES = frozenset({"default", DEFAULT_TENANT_ID})


class TenantConfigError(RuntimeError):
    """Malformed key/tenant configuration. Never contains key material."""


@dataclass(frozen=True)
class Tenant:
    """An authenticated caller identity."""

    id: str
    name: str

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.id


def _digest(key: str) -> bytes:
    return hashlib.sha256(key.encode("utf-8")).digest()


@dataclass(frozen=True)
class KeyStore:
    """
    Immutable key -> tenant map.

    Keys are indexed by their SHA-256 digest, never by their plaintext.

    Two reasons:

    * A dict lookup is not constant time, but a lookup keyed on a *digest*
      leaks nothing usable -- turning observed bucket behaviour into the key
      would mean inverting SHA-256. The plaintext key is never a dict key and
      never sits in a hash table an attacker can probe.
    * The accept/reject decision itself uses :func:`hmac.compare_digest`, which
      takes time independent of how many leading bytes match. ``==`` on
      str/bytes short-circuits at the first differing byte; with enough samples
      that difference lets an attacker extend a guessed prefix one byte at a
      time and recover the key without ever getting a 200 back.
    """

    _by_digest: Mapping[bytes, Tuple[bytes, Tenant]]
    enabled: bool

    @property
    def tenant_ids(self) -> Tuple[str, ...]:
        return tuple(sorted({t.id for _, t in self._by_digest.values()}))

    @property
    def key_count(self) -> int:
        return len(self._by_digest)

    def resolve(self, presented_key: str) -> Optional[Tenant]:
        """
        Return the tenant owning ``presented_key``, or None if none does.

        Only meaningful when ``enabled`` is True.
        """
        candidate = _digest(presented_key)
        entry = self._by_digest.get(candidate)
        if entry is None:
            # Keep the miss path's work comparable to the hit path's.
            hmac.compare_digest(candidate, candidate)
            return None
        stored, tenant = entry
        if not hmac.compare_digest(candidate, stored):
            return None
        return tenant


def _validate_tenant_id(tenant_id: str, source: str) -> str:
    """Normalise and validate a configured tenant id."""
    tenant_id = tenant_id.strip()
    if tenant_id in DEFAULT_TENANT_ALIASES:
        return DEFAULT_TENANT_ID
    if not is_valid_tenant_id(tenant_id):
        raise TenantConfigError(
            f"Invalid tenant id {tenant_id!r} (from {source}): must match "
            r"^[a-z0-9_][a-z0-9_-]{0,63}$ -- lowercase alphanumerics, '_' or '-', "
            "max 64 characters. A tenant id becomes a filesystem path component, "
            "so it is validated, not sanitised."
        )
    return tenant_id


def _add_key(
    acc: Dict[bytes, Tuple[bytes, Tenant]],
    tenant: Tenant,
    key: str,
    source: str,
) -> Dict[bytes, Tuple[bytes, Tenant]]:
    """Return a NEW mapping with ``key`` bound to ``tenant``. Never mutates ``acc``."""
    key = key.strip()
    if not key:
        raise TenantConfigError(f"Empty API key for tenant {tenant.id!r} (from {source})")
    if len(key) < MIN_KEY_LENGTH:
        raise TenantConfigError(
            f"API key for tenant {tenant.id!r} (from {source}) is shorter than "
            f"{MIN_KEY_LENGTH} characters. Generate one with: openssl rand -hex 32"
        )

    digest = _digest(key)
    existing = acc.get(digest)
    if existing is not None and existing[1].id != tenant.id:
        raise TenantConfigError(
            f"The same API key is configured for two tenants ({existing[1].id!r} "
            f"and {tenant.id!r}); refusing to start"
        )
    return {**acc, digest: (digest, tenant)}


def _parse_compact(
    raw: str,
    acc: Dict[bytes, Tuple[bytes, Tenant]],
) -> Dict[bytes, Tuple[bytes, Tenant]]:
    """Parse ``tenant:key,tenant:key`` into a new accumulator."""
    source = "FACECRAFT_API_KEYS"
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        if ":" in entry:
            raw_tenant, _, key = entry.partition(":")
            tenant_id = _validate_tenant_id(raw_tenant, source)
        else:
            tenant_id, key = DEFAULT_TENANT_ID, entry
        acc = _add_key(acc, Tenant(id=tenant_id, name=tenant_id), key, source)
    return acc


def _parse_file(
    path: Path,
    acc: Dict[bytes, Tuple[bytes, Tenant]],
) -> Dict[bytes, Tuple[bytes, Tenant]]:
    """Parse the JSON key file into a new accumulator."""
    if not path.exists():
        raise TenantConfigError(f"FACECRAFT_API_KEYS_FILE does not exist: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise TenantConfigError(f"FACECRAFT_API_KEYS_FILE is not valid JSON: {exc}") from None
    except OSError as exc:
        raise TenantConfigError(f"FACECRAFT_API_KEYS_FILE is unreadable: {exc}") from None

    if not isinstance(raw, dict):
        raise TenantConfigError("FACECRAFT_API_KEYS_FILE must contain a JSON object")

    # Detect the shape explicitly. `raw.get("tenants", raw)` is ambiguous: it
    # misreads a tenant legitimately named "tenants", and it SILENTLY DISCARDS
    # every top-level tenant in a file that mixes both shapes -- for a key file,
    # a silently dropped tenant is an outage with no error message.
    if "tenants" in raw and isinstance(raw["tenants"], dict):
        extra = set(raw) - {"tenants"}
        if extra:
            raise TenantConfigError(
                "FACECRAFT_API_KEYS_FILE mixes the nested {'tenants': {...}} shape with "
                f"top-level tenant keys ({', '.join(sorted(extra))}), which would be "
                "silently ignored. Use one shape or the other."
            )
        tenants = raw["tenants"]
    else:
        tenants = raw

    source = str(path)
    for raw_tenant, spec in tenants.items():
        tenant_id = _validate_tenant_id(str(raw_tenant), source)
        if isinstance(spec, list):
            name, keys = tenant_id, spec
        elif isinstance(spec, str):
            name, keys = tenant_id, [spec]
        elif isinstance(spec, dict):
            name = str(spec.get("name") or tenant_id)
            keys = spec.get("keys", [])
            if isinstance(keys, str):
                keys = [keys]
            if not isinstance(keys, list):
                raise TenantConfigError(
                    f"'keys' for tenant {tenant_id!r} must be a string or a list"
                )
        else:
            raise TenantConfigError(
                f"Tenant {tenant_id!r} must map to a key, a list of keys, or an object"
            )

        tenant = Tenant(id=tenant_id, name=name)
        for key in keys:
            if not isinstance(key, str):
                raise TenantConfigError(f"Keys for tenant {tenant_id!r} must be strings")
            acc = _add_key(acc, tenant, key, source)
    return acc


def _is_blank_path(value: Optional[Path]) -> bool:
    """
    True if ``value`` should be treated as "not configured".

    pydantic coerces ``FACECRAFT_API_KEYS_FILE=""`` to ``Path("")``, which is
    ``Path(".")`` -- truthy, and ``.exists()`` is True because it is the current
    directory. Without this guard the common compose idiom
    ``FACECRAFT_API_KEYS_FILE: "${FACECRAFT_API_KEYS_FILE:-}"`` turns an unset
    variable into "read the working directory as JSON", which raises
    IsADirectoryError -> TenantConfigError -> a container that will not boot.
    """
    return value is None or str(value).strip() in ("", ".")


def build_key_store(
    *,
    api_key: Optional[str] = None,
    api_keys: Optional[str] = None,
    api_keys_file: Optional[Path] = None,
) -> KeyStore:
    """
    Build the key store.

    Raises :class:`TenantConfigError` on malformed configuration, so a
    misconfigured deployment fails at startup instead of quietly serving
    without authentication.
    """
    acc: Dict[bytes, Tuple[bytes, Tenant]] = {}

    if not _is_blank_path(api_keys_file):
        acc = _parse_file(Path(api_keys_file), acc)  # type: ignore[arg-type]
    if api_keys and api_keys.strip():
        acc = _parse_compact(api_keys, acc)
    if api_key and api_key.strip():
        acc = _add_key(
            acc,
            Tenant(id=DEFAULT_TENANT_ID, name=DEFAULT_TENANT_ID),
            api_key,
            "FACECRAFT_API_KEY",
        )

    return KeyStore(_by_digest=MappingProxyType(dict(acc)), enabled=bool(acc))


@lru_cache(maxsize=1)
def get_key_store() -> KeyStore:
    """Cached key store built from application settings."""
    from facecraft.core.config import settings

    store = build_key_store(
        api_key=settings.api_key,
        api_keys=settings.api_keys,
        api_keys_file=settings.api_keys_file,
    )
    if store.enabled:
        logger.info(
            "API authentication ENABLED: %d key(s) across tenant(s): %s",
            store.key_count,
            ", ".join(store.tenant_ids),
        )
    else:
        logger.warning(
            "API authentication DISABLED: no FACECRAFT_API_KEY, FACECRAFT_API_KEYS or "
            "FACECRAFT_API_KEYS_FILE configured. Every request is attributed to tenant "
            "%r and there is no isolation between callers. Do not expose this instance "
            "to an untrusted network.",
            DEFAULT_TENANT_ID,
        )
    return store
