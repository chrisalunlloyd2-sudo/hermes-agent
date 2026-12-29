"""Fair FIFO writer queue (opt02, #178203 item 2): unit + real-store integration tests.

Proves, in order:
* drop-in ``threading.Lock`` semantics (bool acquire, ``with``, ``locked()``, unheld release);
* strict FIFO serve order — no lock convoy, no barging past a queued waiter;
* bounded (non-patient) waits keep the old refusal budgets exactly;
* the patient front-wait makes a write FINISH behind a long holder instead of refusing
  (the kill pattern: 48 ``StoreContention`` kills in 24 h);
* patience never extends the queue-ahead wait (second in line still refuses on the caller
  deadline);
* a timed-out/abandoned ticket never stalls later waiters (the phantom-ticket regression);
* the front cap bounds a wedged holder even when the caller has no deadline at all;
* env parse/clamp matrix for ``VIPER_WRITE_QUEUE_FRONT_HOLD_MAX_S``;
* end-to-end: the real ``StoreHolder._execute_write`` path queues behind a long hold and
  commits, and the env cap restores the refuse path.
"""
from __future__ import annotations

import threading
import time

import pytest

from persistence.sqlite._state.fair_queue_lock import (
    DEFAULT_FRONT_HOLD_MAX_S,
    FairQueueLock,
    front_hold_max_s_from_env,
)
from persistence.sqlite._state.write import WriterMutexTimeout

_TOL = 0.30  # scheduler jitter allowance for elapsed-time bounds on Windows


def _hold_for(lock, seconds, ready=None):
    """Acquire *lock* in a fresh thread, hold it *seconds*, then release. ``ready`` is set
    once the lock is actually held."""
    def run():
        with lock:
            if ready is not None:
                ready.set()
            time.sleep(seconds)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def _wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return False


# --- unit: drop-in semantics -------------------------------------------------

def test_fair_queue_lock_matches_threading_lock_basic_semantics():
    lock = FairQueueLock()
    assert lock.locked() is False
    assert lock.acquire(blocking=False) is True
    assert lock.locked() is True
    assert lock.acquire(blocking=False) is False  # held: non-blocking refuses
    assert lock.acquire(timeout=0.05) is False  # bounded wait refuses on hold
    lock.release()
    assert lock.locked() is False
    with lock:  # context-manager form
        assert lock.locked() is True
    assert lock.locked() is False
    with pytest.raises(RuntimeError):
        lock.release()  # unheld release raises, like threading.Lock
    with pytest.raises(ValueError):
        lock.acquire(blocking=False, timeout=5)  # stdlib: no timeout on non-blocking
    with pytest.raises(ValueError):
        lock.acquire(timeout=-2)  # stdlib: negative timeout is invalid (except -1)
    assert lock.waiting == 0


def test_fifo_serve_order_without_barging():
    """Five waiters must be served in ticket order, and a late arrival must not barge.

    Order is made deterministic: each worker is started and we wait until its ticket is
    visibly queued (``waiting`` grows) before starting the next one.
    """
    lock = FairQueueLock()
    order: list[int] = []
    assert lock.acquire()  # main holds the gate while the line forms
    threads = []
    for slot in range(5):
        def worker(s=slot):
            assert lock.acquire(timeout=10)
            order.append(s)
            lock.release()

        t = threading.Thread(target=worker, daemon=True)
        threads.append(t)
        t.start()
        assert _wait_until(lambda k=slot: lock.waiting == k + 1), "worker never queued"

    assert lock.acquire(blocking=False) is False, "a non-blocking arrival barged past the line"
    lock.release()
    for t in threads:
        t.join(10)
    assert order == [0, 1, 2, 3, 4]
    assert lock.waiting == 0 and lock.locked() is False


def test_burst_no_starvation_and_clean_drain():
    """6 threads x 3 rounds: every acquisition granted, queue fully drained, no phantom
    tickets left behind (``waiting`` back to zero, lock free)."""
    lock = FairQueueLock()
    counts: dict[int, int] = {}
    started = threading.Barrier(6)

    def worker(slot):
        started.wait()
        for _ in range(3):
            assert lock.acquire(timeout=30)
            counts[slot] = counts.get(slot, 0) + 1
            lock.release()

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert sum(counts.values()) == 18, "an acquisition was refused under a burst"
    assert all(v == 3 for v in counts.values()), "uneven service: starvation"
    assert lock.locked() is False
    assert lock.waiting == 0


# --- unit: bounded (non-patient) waits are unchanged --------------------------

def test_bounded_wait_keeps_old_refusal_budget():
    lock = FairQueueLock()
    holder = _hold_for(lock, 0.4, ready=threading.Event())
    time.sleep(0.01)
    t0 = time.monotonic()
    assert lock.acquire(timeout=0.1) is False  # old semantics: deadline covers the whole wait
    elapsed = time.monotonic() - t0
    assert 0.08 <= elapsed <= 0.1 + _TOL, f"refused after {elapsed:.3f}s, expected ~0.1s"
    holder.join(5)


# --- unit: patient front-wait (the opt02 fix) ---------------------------------

def test_patient_front_wait_finishes_behind_long_holder():
    """THE kill pattern: patience 0.1 s, holder 0.5 s. Old code raised; patient waits and wins."""
    lock = FairQueueLock()
    ready = threading.Event()
    holder = _hold_for(lock, 0.5, ready=ready)
    assert ready.wait(2)
    t0 = time.monotonic()
    assert lock.acquire(timeout=0.1, patient_front_s=5.0) is True
    elapsed = time.monotonic() - t0
    assert elapsed >= 0.35, f"acquired in {elapsed:.3f}s — did not actually wait for the holder"
    lock.release()
    holder.join(5)


def test_patient_front_wait_does_not_extend_queue_ahead_wait():
    """Second in line: patience still rules the queue-ahead wait; only the FRONT wait is patient."""
    lock = FairQueueLock()
    ready = threading.Event()
    holder = _hold_for(lock, 0.8, ready=ready)
    assert ready.wait(2)

    front_done = threading.Event()

    def front():
        assert lock.acquire(timeout=10, patient_front_s=10.0)
        lock.release()
        front_done.set()

    t = threading.Thread(target=front, daemon=True)
    t.start()
    assert _wait_until(lambda: lock.waiting == 1), "front waiter never queued"

    t0 = time.monotonic()
    assert lock.acquire(timeout=0.2, patient_front_s=5.0) is False  # queued behind `front`
    elapsed = time.monotonic() - t0
    assert 0.15 <= elapsed <= 0.2 + _TOL, f"queue-ahead wait took {elapsed:.3f}s"
    t.join(5)
    holder.join(5)
    assert front_done.wait(5)
    assert lock.locked() is False


def test_abandoned_ticket_never_stalls_later_waiters():
    """Regression: the first draft deadlocked here — a timed-out ticket stayed at the front
    forever, so the next waiter's turn never came. A ticket must leave the queue exactly once."""
    lock = FairQueueLock()
    holder = _hold_for(lock, 0.4)
    assert _wait_until(lambda: lock.locked()), "holder never acquired"
    assert lock.acquire(timeout=None, patient_front_s=0.05) is False  # abandons at the FRONT
    assert lock.waiting == 0, "abandoned ticket still queued"
    t0 = time.monotonic()
    assert lock.acquire(timeout=5) is True  # must be served once the holder releases
    assert time.monotonic() - t0 < 2.0, "later waiter waited for a phantom ticket"
    lock.release()
    holder.join(5)


def test_front_cap_bounds_a_wedged_holder_even_without_a_caller_deadline():
    lock = FairQueueLock()
    holder = _hold_for(lock, 1.0)
    assert _wait_until(lambda: lock.locked())
    t0 = time.monotonic()
    assert lock.acquire(timeout=None, patient_front_s=0.15) is False
    elapsed = time.monotonic() - t0
    assert 0.12 <= elapsed <= 0.15 + _TOL, f"front cap fired at {elapsed:.3f}s"
    assert lock.waiting == 0
    holder.join(5)


# --- unit: env knob -----------------------------------------------------------

def test_front_hold_max_s_from_env_parse_and_clamp():
    key = "VIPER_WRITE_QUEUE_FRONT_HOLD_MAX_S"
    assert front_hold_max_s_from_env({}) == DEFAULT_FRONT_HOLD_MAX_S == 600.0
    assert front_hold_max_s_from_env({key: "12"}) == 12.0
    assert front_hold_max_s_from_env({key: "0.05"}) == 0.05  # floor: a tiny cap must be honoured
    assert front_hold_max_s_from_env({key: "0"}) == 0.05
    assert front_hold_max_s_from_env({key: "-3"}) == 0.05
    assert front_hold_max_s_from_env({key: "99999"}) == 3600.0
    assert front_hold_max_s_from_env({key: "garbage"}) == 600.0
    assert front_hold_max_s_from_env({key: "nan"}) == 600.0
    assert front_hold_max_s_from_env({key: "inf"}) == 600.0


# --- integration: the real write path -----------------------------------------

@pytest.fixture()
def opened_store(tmp_path):
    from persistence_assembly import open_persistence, profile_scope

    with open_persistence(profile_scope(home=tmp_path)) as store:
        yield store


def test_holder_wires_the_fair_queue_lock(opened_store):
    from tests.fixtures.storage_holder import raw_holder

    assert isinstance(raw_holder(opened_store)._lock, FairQueueLock)


def test_execute_write_queues_behind_long_holder_and_commits(opened_store):
    """opt02 core behavior: with patient_front=True the write WAITS out the holder and
    commits, where the old refuse-on-patience code raised WriterMutexTimeout at 0.1 s."""
    from tests.fixtures.storage_holder import raw_holder

    holder = raw_holder(opened_store)
    ready = threading.Event()
    hold_thread = _hold_for(holder._lock, 0.5, ready=ready)
    assert ready.wait(2)
    results: dict[str, object] = {}

    def writer():
        def apply(conn):
            conn.execute("CREATE TABLE IF NOT EXISTS opt02_probe (k TEXT)")
            conn.execute("INSERT INTO opt02_probe (k) VALUES ('queued')")

        try:
            holder._execute_write(apply, patience_s=0.1)  # patience < hold: old code refused here
            results["ok"] = True
        except WriterMutexTimeout:
            results["ok"] = False

    t = threading.Thread(target=writer, daemon=True)
    t.start()
    t.join(20)
    hold_thread.join(5)
    assert results.get("ok") is True, "patient write behind a 0.5 s holder refused — opt02 regression"
    with holder._read_ctx() as conn:
        rows = conn.execute("SELECT k FROM opt02_probe").fetchall()
    assert [row[0] for row in rows] == ["queued"]


def test_execute_write_refuses_when_front_cap_env_pulled_down(opened_store, monkeypatch):
    """Never-kill patience is a capped, env-controllable policy: the cap fires on a wedged
    holder and restores the refuse path (here the holder is this very thread, so only the
    cap can end the wait)."""
    from tests.fixtures.storage_holder import raw_holder

    monkeypatch.setenv("VIPER_WRITE_QUEUE_FRONT_HOLD_MAX_S", "0.05")
    holder = raw_holder(opened_store)
    t0 = time.monotonic()
    with holder._lock:  # a holder that cannot release while we wait on it
        with pytest.raises(WriterMutexTimeout):
            holder._execute_write(lambda conn: conn.execute("SELECT 1"), patience_s=5.0)
    assert time.monotonic() - t0 < 2.0, "front cap did not bound the wedged-holder wait"


# --- opt05: queue telemetry and slow-hold / slow-wait warnings ----------------

class _FakeDb:
    """Duck-typed holder for the telemetry path: db_path + _writer_owner only."""

    db_path = "C:/fake/state.db"
    _writer_owner = None


def test_queue_stats_count_grants_abandons_and_slowest_wait():
    """``FairQueueLock.stats()`` is the queue's own evidence: grants, abandonments, the
    slowest wait served and the live queue depth — no global instrumentation needed."""
    lock = FairQueueLock()
    assert lock.stats() == {"grants": 0, "abandons": 0, "slowest_wait_s": 0.0, "waiting": 0}

    assert lock.acquire(blocking=False) is True  # uncontended fast path also counts
    lock.release()
    assert lock.acquire(timeout=1.0) is True
    lock.release()
    stats = lock.stats()
    assert stats["grants"] == 2 and stats["abandons"] == 0 and stats["waiting"] == 0
    assert stats["slowest_wait_s"] < 0.5

    _hold_for_started = threading.Event()
    _hold_for(lock, 0.4, ready=_hold_for_started)
    assert _hold_for_started.wait(5), "holder never acquired the lock"
    assert lock.acquire(timeout=0.05) is False  # abandons its ticket
    stats = lock.stats()
    assert stats["abandons"] == 1 and stats["grants"] == 3  # two above + the holder's


def test_slow_hold_warns_with_site_and_queue_depth(monkeypatch, caplog):
    """A holder that stays past the threshold is named in a WARNING — this is the line that
    turns a 'compression commit took 600s' report into the offending write site."""
    from persistence.sqlite._state import write as w

    monkeypatch.setenv("VIPER_WRITE_QUEUE_SLOW_HOLD_S", "0.05")
    monkeypatch.setenv("VIPER_WRITE_QUEUE_SLOW_WAIT_S", "3600")
    monkeypatch.setattr(w, "_slow_logged_at", {})

    lock = FairQueueLock()
    with caplog.at_level("WARNING", logger="hermes_state"):
        with w.writer_mutex_until(lock, time.monotonic() + 5, db=_FakeDb()):
            time.sleep(0.12)
    assert any("held the in-process writer mutex" in r.getMessage() for r in caplog.records)


def test_slow_wait_warns_and_names_holder(monkeypatch, caplog):
    """A waiter that WINS after a long wait is logged too, with the holder it waited on."""
    from persistence.sqlite._state import write as w

    monkeypatch.setenv("VIPER_WRITE_QUEUE_SLOW_WAIT_S", "0.05")
    monkeypatch.setenv("VIPER_WRITE_QUEUE_SLOW_HOLD_S", "3600")
    monkeypatch.setattr(w, "_slow_logged_at", {})

    lock = FairQueueLock()
    db = _FakeDb()
    holder_ready = threading.Event()

    def hold():
        with w.writer_mutex_until(lock, time.monotonic() + 5, db=db):
            holder_ready.set()
            time.sleep(0.25)

    t = threading.Thread(target=hold, daemon=True)
    t.start()
    assert holder_ready.wait(5), "holder never started"
    with caplog.at_level("WARNING", logger="hermes_state"):
        with w.writer_mutex_until(lock, time.monotonic() + 5, db=db, patient_front=True):
            pass
    t.join(5)
    assert any("waited" in r.getMessage() and "writer mutex" in r.getMessage()
               for r in caplog.records), "slow waiter that won was not reported"

