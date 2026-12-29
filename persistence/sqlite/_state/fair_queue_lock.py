"""Fair FIFO writer queue lock (#178203 item 2 / opt02): writers wait in line, never get killed.

The state.db writer mutex was a plain ``threading.Lock``: unfair (lock convoy under bursts;
a new arrival could barge ahead of writers already waiting) and refuse-on-patience
(``writer_mutex_until`` raised ``WriterMutexTimeout`` the moment the caller deadline passed),
so one long holder — a multi-minute compaction commit — starved every queued writer: 48
``StoreContention`` / ``write patience exceeded`` kills in 24 h (2026-12-27/28).

This lock is a drop-in replacement with two additions:

* **FIFO fairness** — waiters take an opaque ticket and queue in issue order; a ticket may
  take the lock only when it is at the FRONT of the queue and no holder owns it. A burst of
  writers can no longer barge past the writers already in line. Bounded call sites
  (checkpoint ~1 s, read-fallback ~5 s, coordination lease renewal) keep their exact old
  refusal budgets: the ``timeout`` passed to :meth:`acquire` still bounds the whole wait,
  both phases.

* **Patient front-wait (opt-in, write path only)** — ``writer_mutex_until(...,
  patient_front=True)`` splits the wait into the two phases a writer actually makes:
  phase 1, queue-ahead (waiting for earlier tickets to clear), stays bounded by the write
  patience; phase 2, front (first in line, waiting for the current holder to release), is
  bounded only by a generous safety cap — default 600 s, env
  ``VIPER_WRITE_QUEUE_FRONT_HOLD_MAX_S`` — because the holder always releases from a
  ``finally``. A 5-minute compaction holder now makes queued patient writes *finish* instead
  of killing every session that touched the store during the stall.

The safety cap is the last resort for a genuinely wedged holder (an unreachable bug): past it
the front waiter gives up and the caller raises ``WriterMutexTimeout`` exactly like the old
refuse path, so the gateway can never hang forever on the writer mutex.

Correctness rule that the ticket arithmetic this replaced got wrong twice: a ticket leaves
the queue EXACTLY ONCE — on grant, on timeout, or on abandonment (queue-ahead refusal). A
timed-out waiter therefore cannot leave a phantom ticket that blocks every later waiter.
"""
from __future__ import annotations

import os
import threading
import time
from collections import deque
from types import TracebackType
from typing import Mapping, Optional, Type

DEFAULT_FRONT_HOLD_MAX_S = 600.0
# The cap exists to bound a WEDGED holder, not to be a meaningful patience of its own: a tiny
# env value (tests, emergency rollback) must be honoured, so the floor is small. The ceiling
# keeps "patient" bounded. Out-of-range/unparseable env values fall back to the default.
_FRONT_HOLD_MIN_S = 0.05
_FRONT_HOLD_MAX_CEIL_S = 3600.0


def front_hold_max_s_from_env(env: Optional[Mapping[str, str]] = None) -> float:
    """The patient front-wait safety cap in seconds (default 600).

    ``VIPER_WRITE_QUEUE_FRONT_HOLD_MAX_S`` is a float; an unparseable or non-finite value
    falls back to the default, and the result is clamped to [0.05, 3600] so a caller can
    never make the patient wait unbounded.
    """
    env = os.environ if env is None else env
    raw = env.get("VIPER_WRITE_QUEUE_FRONT_HOLD_MAX_S")
    if raw is None:
        return DEFAULT_FRONT_HOLD_MAX_S
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_FRONT_HOLD_MAX_S
    if value != value or value in (float("inf"), float("-inf")):  # NaN / inf
        return DEFAULT_FRONT_HOLD_MAX_S
    return max(_FRONT_HOLD_MIN_S, min(value, _FRONT_HOLD_MAX_CEIL_S))


class FairQueueLock:
    """A fair, FIFO ``threading.Lock`` replacement with an optional patient front-wait.

    API-compatible with the uses in this package: ``with lock:``, ``lock.acquire()``,
    ``lock.acquire(timeout=...)`` (returns bool), ``lock.release()``, ``lock.locked()``;
    plus ``lock.waiting`` (queue depth, for metrics and tests).

    Fairness: a non-blocking acquire never barges: it succeeds only when the lock is free
    AND no ticket is queued ahead of it.
    """

    __slots__ = ("_cv", "_held", "_queue", "grants", "abandons", "slowest_wait_s")

    def __init__(self) -> None:
        self._cv = threading.Condition()
        self._held = False
        self._queue: deque[object] = deque()
        # Cheap lock-local metrics (opt05, #178203 item 2): the write path exports these so a
        # stall can be attributed to queueing before anyone has to reproduce it live.
        self.grants = 0
        self.abandons = 0
        self.slowest_wait_s = 0.0

    # -- introspection ---------------------------------------------------------

    def stats(self) -> dict[str, float]:
        """Snapshot of the queue metrics: grants, abandonments and the slowest wait served."""
        with self._cv:
            return {"grants": self.grants, "abandons": self.abandons,
                    "slowest_wait_s": self.slowest_wait_s, "waiting": len(self._queue)}

    def locked(self) -> bool:
        """``True`` while a holder owns the lock. ``threading.Lock.locked()`` semantics."""
        with self._cv:
            return self._held

    @property
    def waiting(self) -> int:
        """How many acquirers are queued (the holder, if any, is not counted)."""
        with self._cv:
            return len(self._queue)

    # -- acquire / release -----------------------------------------------------

    def _wait_locked(self, boundary: Optional[float]) -> bool:
        """Wait inside the held condition; ``False`` when *boundary* (a monotonic deadline or
        ``None`` for unbounded) has passed. A spurious wake re-enters the caller's loop."""
        if boundary is None:
            self._cv.wait()
            return True
        remaining = boundary - time.monotonic()
        if remaining <= 0:
            return False
        self._cv.wait(remaining)
        return True

    def acquire(self, blocking: bool = True, timeout: Optional[float] = None,
                *, patient_front_s: Optional[float] = None) -> bool:
        """Acquire in FIFO order; return ``True`` on success.

        ``timeout`` (with ``blocking=True``) bounds *both* wait phases and reproduces plain
        ``threading.Lock`` semantics (``-1`` = wait forever). ``patient_front_s`` (opt-in;
        the write path only) instead bounds ONLY the wait for the current holder once this
        waiter is first in line — never-kill mode for long holders; queue-ahead waits stay
        bounded by ``timeout``.
        """
        if not blocking:
            if timeout not in (None, -1):
                raise ValueError("cannot specify a timeout for a non-blocking acquire")
            with self._cv:
                if self._held or self._queue:
                    return False  # fairness: never barge in front of a queued ticket
                self._held = True
                self.grants += 1
                return True
        if timeout is not None and timeout < 0:
            if timeout == -1:
                timeout = None
            else:
                raise ValueError("timeout value must be positive")
        deadline = None if timeout is None else time.monotonic() + timeout
        front_deadline = (None if patient_front_s is None
                          else time.monotonic() + max(0.0, patient_front_s))
        started = time.monotonic()
        ticket = object()
        with self._cv:
            self._queue.append(ticket)
            try:
                # Phase 1: reach the front of the line. Queue-ahead waits are always bounded
                # by the caller deadline — patience buys no extra queue-ahead time.
                while self._queue[0] is not ticket:
                    if not self._wait_locked(deadline):
                        return False
                # Phase 2: first in line. Wait for the current holder, bounded by the caller
                # deadline normally, or by the patient front cap on the write path.
                boundary_after_front = front_deadline if patient_front_s is not None else deadline
                while self._held:
                    if not self._wait_locked(boundary_after_front):
                        return False
                # Grant: this ticket's one and only departure from the queue.
                self._held = True
                self._queue.popleft()
                self.grants += 1
                waited = time.monotonic() - started
                if waited > self.slowest_wait_s:
                    self.slowest_wait_s = waited
                self._cv.notify_all()  # the new front must learn it is now first in line
                return True
            finally:
                # Timeout / abandonment path: drop the ticket so later waiters skip past it.
                # (On grant the ticket is already popped; ``remove`` then finds nothing.)
                try:
                    self._queue.remove(ticket)
                except ValueError:
                    pass
                else:
                    self.abandons += 1
                    self._cv.notify_all()

    def release(self) -> None:
        with self._cv:
            if not self._held:
                raise RuntimeError("release() of an unheld FairQueueLock")
            self._held = False
            self._cv.notify_all()

    # -- context manager -------------------------------------------------------

    def __enter__(self) -> "FairQueueLock":
        self.acquire()
        return self

    def __exit__(self, exc_type: Optional[Type[BaseException]], exc: Optional[BaseException],
                 tb: Optional[TracebackType]) -> None:
        self.release()
