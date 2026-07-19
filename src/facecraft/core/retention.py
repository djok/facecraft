"""
Retention: age-based deletion of processed outputs and stray uploads.

Facecraft storage is ephemeral by design. Uploads are unlinked by the request
handler as soon as processing finishes, but the *output* -- an enhanced,
face-centred portrait of a real person -- is kept so the client can download
it. Nothing removed it until now: ``cleanup_old_files`` ran exactly once, in
lifespan startup, so on a container up for 71 days it ran once in 71 days and
the outputs accumulated forever. The old function also only ever unlinked
FILES, never the job directories they left empty.

This module provides:

* :func:`sweep_once` -- a blocking, idempotent sweep of the storage roots.
* :func:`start_reaper` / :func:`stop_reaper` -- a periodic asyncio task that
  runs the sweep off the event loop and survives its own failures.

Design notes
------------
*Layout agnostic.* The sweep walks the storage roots with :func:`os.walk` and
makes no assumption about job layout. The flat ``processed/<job_id>/`` tree and
the namespaced ``processed/tenants/<tenant_id>/<job_id>/`` tree are both
handled, at any depth.

*Ageing by mtime.* There is no persistent job metadata to age against, so file
mtime is the clock. That is sound here: every file in a job directory is
written once, during the single processing run that created the job, and never
rewritten -- downloads only read. So each file's mtime is its job's creation
time to within the duration of one processing run, and all files of a job
expire together.

*Directory mtimes are snapshotted before anything is deleted.* A directory's
mtime changes whenever a child is added OR removed, so a mtime read during the
deletion pass cannot distinguish "this sweep just emptied it" from "a request
created it a second ago". Reading every directory's mtime up front, before the
first unlink, makes the grace check below mean what it says.

*Empty-directory grace.* ``process_single_photo`` creates the job directory and
only then runs the (potentially minutes-long) processing, so a job directory is
legitimately empty for a while. Pruning it out from under an in-flight request
would make that request fail on write. A directory is therefore removed only if
it is empty AND nothing has touched it for :data:`EMPTY_DIR_GRACE_SECONDS`.
This applies uniformly -- including to ``tenants/<id>/`` and ``tenants/``
itself, which are precisely the directories a concurrent
``job_dir_for_write`` is creating into.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from facecraft.core.config import settings

logger = logging.getLogger("facecraft.retention")


# An empty directory younger than this is assumed to belong to an in-flight
# request. Comfortably above the 300s proxy_read_timeout in front of the
# service, so even the slowest legitimate job is safe.
EMPTY_DIR_GRACE_SECONDS = 900

# Floor on the sweep interval, so FACECRAFT_CLEANUP_INTERVAL_MINUTES=0.1 (which
# pydantic coerces to 0) or a very small value cannot turn the reaper into a hot
# loop over the filesystem.
MIN_INTERVAL_SECONDS = 60

# How long shutdown waits for the reaper before abandoning it. A sweep parked in
# `asyncio.to_thread` cannot be cancelled until the worker thread returns, so an
# unbounded await here would hold shutdown open for the whole remaining duration
# of a sweep -- and on the first post-deploy sweep, which walks 71 days of
# accumulated jobs, that is long enough for Docker to SIGKILL us mid-deletion.
STOP_TIMEOUT_SECONDS = 10.0

REAPER_TASK_NAME = "facecraft-retention-reaper"

# Directories the sweep must never be pointed at. FACECRAFT_OUTPUT_DIR is
# operator-supplied and unvalidated, and the sweep now deletes recursively on a
# timer rather than once at startup, so a plausible typo (or a compose file that
# mounts a volume one level too high) would otherwise mean unlinking
# /app/models/codeformer.pth, the dlib predictor, and the installed package --
# hourly, silently, with no volume mount and therefore no backup.
#
# Compared drive-agnostically (see `_anchorless`), so this holds on the Linux
# container it is written for and does not silently pass on a developer's
# Windows checkout, where Path("/app").resolve() becomes "C:/app".
_FORBIDDEN_ROOTS = frozenset(
    ("/", "/app", "/usr", "/etc", "/var", "/home", "/root", "/bin", "/lib", "/opt")
)

# Set during shutdown so an in-flight sweep can bail out of its walk.
_cancel = threading.Event()


@dataclass(frozen=True)
class SweepReport:
    """Immutable summary of one sweep."""

    files_deleted: int = 0
    dirs_deleted: int = 0
    bytes_freed: int = 0
    errors: int = 0
    duration_ms: int = 0

    def merged_with(self, other: "SweepReport") -> "SweepReport":
        """Return a NEW report combining this one with ``other``."""
        return SweepReport(
            files_deleted=self.files_deleted + other.files_deleted,
            dirs_deleted=self.dirs_deleted + other.dirs_deleted,
            bytes_freed=self.bytes_freed + other.bytes_freed,
            errors=self.errors + other.errors,
            duration_ms=self.duration_ms + other.duration_ms,
        )

    @property
    def touched_anything(self) -> bool:
        return bool(self.files_deleted or self.dirs_deleted or self.errors)


def _anchorless(path: Path) -> str:
    """
    Return `path` as a posix string with its drive/anchor stripped.

    "/app" on Linux and "C:/app" on Windows both reduce to "/app", so the
    forbidden-root check means the same thing wherever it runs.
    """
    parts = path.parts
    if not parts:
        return "/"
    return "/" + "/".join(parts[1:])


def is_safe_root(root: Path) -> bool:
    """
    False if `root` is a system directory, a filesystem root, or an ancestor of
    the models directory.

    A mistyped FACECRAFT_OUTPUT_DIR must fail loudly, not quietly eat the model
    files the container cannot re-download offline.
    """
    try:
        resolved = root.resolve()
    except OSError:
        return False

    if resolved.parent == resolved:
        return False
    if _anchorless(resolved) in _FORBIDDEN_ROOTS:
        return False

    try:
        models = settings.models_dir.resolve()
    except OSError:
        return True

    # Unsafe if the sweep root IS the models directory or contains it.
    return not (models == resolved or resolved in models.parents)


def _snapshot_dir_mtimes(root_str: str) -> Tuple[List[Tuple[str, List[str]]], Dict[str, float]]:
    """
    Walk `root_str` once, bottom-up, and record every directory's mtime BEFORE
    anything is mutated.

    Returns the materialised walk and the pre-mutation mtime map. `os.walk` with
    ``topdown=False`` has to traverse the whole tree before yielding its first
    result anyway, so materialising it costs no extra traversal.
    """
    walked: List[Tuple[str, List[str]]] = [
        (dirpath, filenames)
        for dirpath, _dirnames, filenames in os.walk(root_str, topdown=False, followlinks=False)
    ]

    pre_mtimes: Dict[str, float] = {}
    for dirpath, _filenames in walked:
        try:
            pre_mtimes[dirpath] = os.stat(dirpath).st_mtime
        except OSError:
            # Vanished or unreadable. Absent from the map means "unknown", which
            # the grace check below treats as brand new, i.e. keep it.
            pass

    return walked, pre_mtimes


def sweep_directory(
    root: Path,
    max_age_seconds: float,
    now: Optional[float] = None,
    *,
    cancel: Optional[threading.Event] = None,
) -> SweepReport:
    """
    Delete files under ``root`` older than ``max_age_seconds``, then remove the
    directories that this leaves empty.

    ``root`` itself is never removed and symlinked directories are never
    followed. Missing entries are ignored: a concurrent request, a second
    worker, or the client's own DELETE may legitimately have removed the same
    path first.
    """
    started = time.time()
    now = started if now is None else now
    cutoff = now - max_age_seconds

    files_deleted = 0
    dirs_deleted = 0
    bytes_freed = 0
    errors = 0

    if not root.exists():
        return SweepReport(duration_ms=int((time.time() - started) * 1000))

    root_str = str(root)
    walked, pre_mtimes = _snapshot_dir_mtimes(root_str)

    for dirpath, filenames in walked:
        if cancel is not None and cancel.is_set():
            # Shutdown. The sweep is idempotent and runs again on next boot, so
            # abandoning it mid-walk loses nothing but the remaining work.
            logger.info("retention: sweep aborted at %s (shutdown)", dirpath)
            break

        for name in filenames:
            file_path = Path(dirpath) / name
            try:
                stat_result = file_path.stat()
                if stat_result.st_mtime > cutoff:
                    continue
                size = stat_result.st_size
                file_path.unlink()
            except FileNotFoundError:
                continue
            except OSError as exc:
                errors += 1
                logger.warning("retention: could not delete file %s: %s", file_path, exc)
                continue

            files_deleted += 1
            bytes_freed += size
            logger.debug("retention: deleted %s (%d bytes)", file_path, size)

        if dirpath == root_str:
            # Never remove the storage root itself; the app expects it to exist.
            continue

        dir_path = Path(dirpath)
        try:
            if any(dir_path.iterdir()):
                continue
            # The grace check uses the mtime captured BEFORE this sweep deleted
            # anything, so "we just emptied it" and "a request created it a
            # second ago" are distinguishable. An unknown pre-mtime means the
            # directory appeared after the sweep started: treat it as brand new
            # and keep it.
            if now - pre_mtimes.get(dirpath, now) < EMPTY_DIR_GRACE_SECONDS:
                continue
            dir_path.rmdir()
        except FileNotFoundError:
            continue
        except OSError as exc:
            errors += 1
            logger.warning("retention: could not remove directory %s: %s", dir_path, exc)
            continue

        dirs_deleted += 1
        logger.debug("retention: removed empty directory %s", dir_path)

    return SweepReport(
        files_deleted=files_deleted,
        dirs_deleted=dirs_deleted,
        bytes_freed=bytes_freed,
        errors=errors,
        duration_ms=int((time.time() - started) * 1000),
    )


def sweep_once(max_age_hours: Optional[int] = None) -> SweepReport:
    """
    Sweep both storage roots once. Blocking; call via ``asyncio.to_thread``
    from async code.

    ``FACECRAFT_CLEANUP_ENABLED=false`` disables this outright, and does so
    even when an explicit ``max_age_hours`` is passed. That is the correct
    precedence for a master switch: the documented way to stage this rollout is
    to deploy with the switch off, confirm the startup policy line, then enable
    -- and a kill switch that only covers one of two entry points is not a kill
    switch.
    """
    if not settings.cleanup_enabled:
        logger.debug("retention: disabled (FACECRAFT_CLEANUP_ENABLED=false), nothing swept")
        return SweepReport()

    age_hours = settings.cleanup_age_hours if max_age_hours is None else max_age_hours
    if age_hours <= 0:
        logger.debug("retention: disabled (cleanup_age_hours=%s), nothing swept", age_hours)
        return SweepReport()

    max_age_seconds = age_hours * 3600
    now = time.time()

    report = SweepReport()
    for root in (settings.output_dir, settings.upload_dir):
        if not is_safe_root(root):
            logger.error(
                "retention: REFUSING to sweep %s -- it is a system directory or contains "
                "the models directory (%s). Check FACECRAFT_OUTPUT_DIR / "
                "FACECRAFT_UPLOAD_DIR.",
                root,
                settings.models_dir,
            )
            continue
        report = report.merged_with(
            sweep_directory(root, max_age_seconds, now, cancel=_cancel)
        )
    return report


def retention_policy_description() -> str:
    """One-line, human-readable statement of the effective retention policy."""
    if not settings.cleanup_enabled:
        return "Retention: DISABLED (FACECRAFT_CLEANUP_ENABLED=false) - files are kept forever"
    if settings.cleanup_age_hours <= 0:
        return (
            f"Retention: DISABLED (FACECRAFT_CLEANUP_AGE_HOURS={settings.cleanup_age_hours}) "
            "- files are kept forever"
        )
    if settings.cleanup_interval_minutes <= 0:
        return (
            f"Retention: age {settings.cleanup_age_hours}h but sweeps DISABLED "
            f"(FACECRAFT_CLEANUP_INTERVAL_MINUTES={settings.cleanup_interval_minutes})"
        )
    return (
        f"Retention: outputs and uploads older than {settings.cleanup_age_hours}h are "
        f"deleted; sweep every {settings.cleanup_interval_minutes} min; "
        f"roots={settings.output_dir}, {settings.upload_dir}"
    )


def _effective_interval_seconds() -> Optional[int]:
    """Sweep interval in seconds, or ``None`` if the reaper should not run."""
    if not settings.cleanup_enabled:
        return None
    if settings.cleanup_age_hours <= 0:
        return None
    if settings.cleanup_interval_minutes <= 0:
        return None
    return max(MIN_INTERVAL_SECONDS, settings.cleanup_interval_minutes * 60)


async def _reaper_loop(interval_seconds: int, max_age_hours: int) -> None:
    """
    Sweep immediately, then every ``interval_seconds``, forever.

    The sweep runs in a worker thread so its filesystem I/O never blocks the
    event loop and never delays a request. Any failure is logged and the loop
    continues -- a reaper that dies on the first transient EACCES is exactly the
    failure mode this module exists to prevent. ``CancelledError`` derives from
    ``BaseException``, so ``except Exception`` lets shutdown-time cancellation
    propagate untouched.
    """
    while True:
        try:
            report = await asyncio.to_thread(sweep_once, max_age_hours)
            if report.touched_anything:
                logger.info(
                    "retention sweep: %d file(s), %d empty dir(s) removed, "
                    "%.2f MiB freed, %d error(s), %d ms",
                    report.files_deleted,
                    report.dirs_deleted,
                    report.bytes_freed / (1024 * 1024),
                    report.errors,
                    report.duration_ms,
                )
            else:
                logger.debug("retention sweep: nothing to delete (%d ms)", report.duration_ms)
        except Exception:
            logger.exception("retention sweep failed; retrying in %ds", interval_seconds)

        # Jitter so multiple workers do not sweep in lockstep.
        jitter = random.uniform(0, min(60.0, interval_seconds * 0.1))
        await asyncio.sleep(interval_seconds + jitter)


def start_reaper() -> Optional[asyncio.Task]:
    """
    Start the periodic reaper. Returns the task, or ``None`` if retention is
    disabled by configuration.

    The caller must keep the returned reference: asyncio holds only a weak
    reference to a running task, so dropping it can get the reaper garbage
    collected mid-flight.
    """
    _cancel.clear()

    interval_seconds = _effective_interval_seconds()
    if interval_seconds is None:
        logger.warning(
            "retention: reaper NOT started - processed portraits will accumulate in %s "
            "until the container is recreated",
            settings.output_dir,
        )
        return None

    task = asyncio.create_task(
        _reaper_loop(interval_seconds, settings.cleanup_age_hours),
        name=REAPER_TASK_NAME,
    )
    logger.info("retention: reaper started (every %ds)", interval_seconds)
    return task


async def stop_reaper(
    task: Optional[asyncio.Task],
    timeout: float = STOP_TIMEOUT_SECONDS,
) -> None:
    """
    Cancel the reaper and wait for it, but never longer than ``timeout``.

    Safe to call with ``None``. The cancel flag is set first so a sweep already
    running in a worker thread can bail out of its walk; ``task.cancel()`` alone
    cannot interrupt it, because a task parked in ``asyncio.to_thread`` only
    observes cancellation once the thread returns.
    """
    if task is None or task.done():
        return

    _cancel.set()
    task.cancel()

    # asyncio.wait does not re-raise, so an outer cancellation of the shutdown
    # itself propagates normally instead of being swallowed here.
    done, _pending = await asyncio.wait({task}, timeout=timeout)
    if not done:
        logger.warning(
            "retention: reaper did not stop within %.0fs (sweep still running in its "
            "worker thread); abandoning it",
            timeout,
        )
        return

    try:
        task.result()
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.exception("retention: reaper raised while shutting down")
    logger.info("retention: reaper stopped")
