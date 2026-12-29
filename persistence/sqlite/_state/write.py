"""SessionDB write phases: local mutex patience and post-commit maintenance."""
from contextlib import contextmanager
import logging
import sqlite3
import sys
import threading
import time

logger = logging.getLogger("hermes_state")

# One holder line per database per window: under a real stall every queued writer times out at
# once, and N identical lines would bury the one that names the holder.
_OWNER_LOG_INTERVAL_S = 30.0
_owner_log_lock = threading.Lock()
_owner_logged_at: dict[str, float] = {}


class WriterMutexTimeout(sqlite3.OperationalError):
    """The local writer is busy, not a damaged database or a provider failure.

    Carries SQLITE_BUSY so every caller that retries or defers on lock contention
    (``is_sqlite_lock_error``, ``classify_persistence_error`` -> ``"locked"``) treats it the same
    way; the type and the ``in-process`` wording tell it apart from a foreign SQLite writer, which
    surfaces as the ``another Hermes process held the state.db write lock`` error instead."""

    def __init__(self, message: str):
        super().__init__(message)
        self.sqlite_errorcode = sqlite3.SQLITE_BUSY
        self.sqlite_errorname = "SQLITE_BUSY"


_WRAPPER_NAMES = frozenset({"_write_sql", "_write_rowcount"})


def write_site(fn):
    """Where this write comes from, as code objects (no frame: locals are never retained): the
    caller of ``_execute_write`` (or of the generic ``_write_sql``/``_write_rowcount`` wrappers)
    and the write callback. Formatted only when a waiter has to name the holder."""
    caller = None
    try:
        frame = sys._getframe(2)  # 0: here, 1: _execute_write, 2: its caller
        if frame.f_code.co_name in _WRAPPER_NAMES and frame.f_back is not None:
            frame = frame.f_back
        caller = frame.f_code
    except ValueError:  # call stack shallower than expected: the callback alone names the write
        frame = None
    finally:
        frame = None
    return caller, getattr(fn, "__code__", None)


_READ_WRAPPER_NAMES = frozenset({"_read_ctx", "_read_ctx_gen", "_read_ctx_with_timeout", "__enter__", "_query_one", "_query_all", "_read_sql", "_read_one", "_read_all", "_read_retrying_ioerr"})


def read_site():
    """Where a writer-lock fallback read comes from, as a ``(caller, None)`` code-object tuple
    (same shape as ``write_site``; no frames retained)."""
    caller = None
    frame = None
    try:
        frame = sys._getframe(1)
        while frame is not None and frame.f_code.co_name in _READ_WRAPPER_NAMES:
            frame = frame.f_back
        if frame is not None:
            caller = frame.f_code
    except ValueError:
        caller = None
    finally:
        frame = None
    return caller, None


def _describe_code(code) -> str:
    module = (getattr(code, "co_filename", "") or "?").rsplit("/", 1)[-1].removesuffix(".py")
    return f"{module}:{getattr(code, 'co_qualname', None) or getattr(code, 'co_name', '?')}"


def describe_site(site) -> str:
    """``module:qualname`` of the recorded caller (and callback): code locations, never arguments."""
    if not isinstance(site, tuple):
        return "?"
    caller, callback = site
    parts = [_describe_code(code) for code in (caller, callback) if code is not None]
    return " -> ".join(parts) or "?"


@contextmanager
def writer_mutex_until(lock, deadline, *, db=None, site=None, patient_front=False):
    """Queue on the state.db writer mutex in FIFO order (FairQueueLock).

    With ``db``, the holder (thread name, write callback, acquire time) is recorded on
    ``db._writer_owner`` while held, so a refused waiter can name it. Only code locations are
    recorded: no SQL, parameters or frame locals.

    Default (``patient_front=False``) reproduces the old bounded wait: the caller deadline
    covers waiting for earlier queue tickets and for the current holder alike, then
    ``WriterMutexTimeout`` raises. ``patient_front=True`` (the write path, opt02 #178203)
    keeps the deadline as the bound on reaching the front of the writer queue, but once
    first in line waits for the current holder up to
    ``VIPER_WRITE_QUEUE_FRONT_HOLD_MAX_S`` (default 600 s) instead of refusing — a long
    holder (a multi-minute compaction write) makes patient writes finish rather than
    raising and killing every queued session. A genuinely wedged holder still trips the
    front cap and raises like before."""
    acquire_kwargs = {}
    if patient_front:
        from persistence.sqlite._state.fair_queue_lock import front_hold_max_s_from_env
        acquire_kwargs = {"patient_front_s": front_hold_max_s_from_env()}
    if not lock.acquire(timeout=max(0.0, deadline - time.monotonic()), **acquire_kwargs):
        if db is not None:
            _log_writer_owner(db, site)
        raise WriterMutexTimeout(
            "database is locked (in-process state.db writer mutex exceeded write patience)"
        )
    if db is not None:
        db._writer_owner = (threading.current_thread().name, site, time.monotonic())
    try:
        yield
    finally:
        if db is not None:
            db._writer_owner = None
        lock.release()


def _log_writer_owner(db, waiter_site) -> None:
    """One rate-limited WARNING naming who holds the writer mutex a waiter just gave up on."""
    key = str(getattr(db, "db_path", "?"))
    now = time.monotonic()
    with _owner_log_lock:
        if now - _owner_logged_at.get(key, -_OWNER_LOG_INTERVAL_S) < _OWNER_LOG_INTERVAL_S:
            return
        _owner_logged_at[key] = now
    owner = getattr(db, "_writer_owner", None)
    if owner is None:
        holder = "an untracked holder (a read served on the writer connection, a checkpoint or maintenance)"
    else:
        name, site, since = owner
        holder = f"thread {name!r} in {describe_site(site)} (held for {now - since:.1f}s)"
    logger.warning(
        "%s: in-process writer mutex unavailable within write patience for %s on thread %r; held by %s. "
        "Not a foreign SQLite writer; the refused write is retried or deferred by its caller. "
        "Logged at most once per %.0fs per database.",
        getattr(getattr(db, "db_path", None), "name", key), describe_site(waiter_site),
        threading.current_thread().name, holder, _OWNER_LOG_INTERVAL_S,
    )


def maintain_after_commit(db):
    """Count committed writes and run due maintenance after releasing the writer mutex.

    The shared write epilogue (``StoreHolder._execute_write`` success path, opt03 of
    #178203). Same cadences as before the call was moved here: one best-effort PASSIVE
    checkpoint per ``db._CHECKPOINT_EVERY_N_WRITES`` commits and one bounded FTS5 merge
    pass per ``_FTS_MERGE_EVERY_N_WRITES`` (merge, never 'optimize': a merge stops after
    ~max_pages output pages and holds the lock for milliseconds, while 'optimize' takes
    9-18 s per index on a 10 GB database and stays on the admin optimize-storage path).
    Never raises: the write is already committed here, so no maintenance failure — even a
    bare SystemError from the sqlite3 layer under cross-thread errmsg scrambling (#90734,
    #85079) — may escape and make the caller replay an ambiguous, possibly-durable write."""
    db._write_count += 1
    try:
        if db._write_count % db._CHECKPOINT_EVERY_N_WRITES == 0:
            db._try_wal_checkpoint()
        if db._write_count % db._FTS_MERGE_EVERY_N_WRITES == 0:
            from persistence.sqlite._schema import _try_incremental_merge_fts
            _try_incremental_merge_fts(db)
    except BaseException as exc:  # health: allow BLE001 -- a committed write must never be replayed
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        logger.warning("Post-commit maintenance failed after write %d on %r: %s",
                       db._write_count, db, exc)
