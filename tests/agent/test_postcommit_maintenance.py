"""Post-commit write maintenance (opt03 of #178203): the shared epilogue + FTS invariants.

Proves:
* ``maintain_after_commit`` is the single shared epilogue for ``StoreHolder._execute_write``
  (the inline cadence it replaced is gone) — checkpoint/merge fire exactly on their
  per-class cadence constants, with the increment inside the shared function;
* a committed write is immune to maintenance failures: the epilogue never raises and the
  write's success status is never replayed (#90734, #85079);
* the incremental FTS story holds end-to-end on a fresh store: message rows appended
  through the normal write path are MATCH-queryable without any rebuild, and a normal
  ranked search stays on the FTS route — the LIKE fallback is NOT triggered (no
  degeneration to a full-table scan).
"""
from __future__ import annotations

import pytest

from persistence.sqlite._state.write import maintain_after_commit


# --- unit: shared cadence epilogue -------------------------------------------

class _CadenceDb:
    """Duck-typed holder: the epilogue's full contract with no sqlite machinery."""

    def __init__(self):
        self._write_count = 0
        self._CHECKPOINT_EVERY_N_WRITES = 2
        self._FTS_MERGE_EVERY_N_WRITES = 3
        self.checkpoints = 0
        self.merges = 0

    def _try_wal_checkpoint(self) -> None:
        self.checkpoints += 1


def _fire_epilogue(db, times: int) -> None:
    for _ in range(times):
        maintain_after_commit(db)


def test_maintain_after_commit_fires_due_cadences_only(monkeypatch):
    seen = []
    monkeypatch.setattr("persistence.sqlite._schema._try_incremental_merge_fts",
                        lambda db: seen.append(db._write_count) or 0)
    db = _CadenceDb()

    _fire_epilogue(db, 7)  # writes 1..7

    # Checkpoint cadence (2): writes 2, 4, 6. Merge cadence (3): writes 3, 6.
    assert db.checkpoints == 3
    assert seen == [3, 6]
    assert db._write_count == 7  # the increment lives in the shared epilogue


def test_maintain_after_commit_absorbs_maintenance_failure_without_replaying_write(monkeypatch):
    seen = []
    monkeypatch.setattr("persistence.sqlite._schema._try_incremental_merge_fts",
                        lambda db: seen.append(db._write_count) or 0)
    db = _CadenceDb()

    def _third_checkpoint_fails():
        db.checkpoints += 1
        if db.checkpoints >= 3:
            raise OSError("wal busy past bound")
        return None

    monkeypatch.setattr(db, "_try_wal_checkpoint", _third_checkpoint_fails, raising=False)
    monkeypatch.setattr(type(db), "_try_wal_checkpoint", type(db)._try_wal_checkpoint, raising=False)
    db._try_wal_checkpoint = _third_checkpoint_fails

    maintain_after_commit(db)  # write 1
    maintain_after_commit(db)  # write 2: checkpoint ok
    maintain_after_commit(db)  # write 3: merge due, fires
    maintain_after_commit(db)  # write 4: checkpoint fails (3rd call) — caught
    maintain_after_commit(db)  # write 5: nothing due
    maintain_after_commit(db)  # write 6: checkpoint raises again; merge at 6 is skipped by the same guard

    assert db._write_count == 6
    assert seen == [3]  # write 3's merge fired; write 6's was skipped with the checkpoint, never the write


# --- integration: the real write path routes through the shared epilogue ------

@pytest.fixture()
def store_db(tmp_path):
    from persistence_assembly import open_persistence, profile_scope

    db = open_persistence(profile_scope(home=tmp_path))
    try:
        yield db
    finally:
        db.close()


def test_execute_write_routes_through_shared_epilogue(monkeypatch, store_db):
    from tests.fixtures.storage_seed import seed_messages, seed_session

    store_db._bound_store().holder()  # bind eagerly
    sqlite_store = store_db._bound_store()  # repositories hang off the SQLiteStore handle
    holder = sqlite_store.holder()  # cadence constants + epilogue live on the StoreHolder
    holder_cls = type(holder)

    checkpoint_calls = []
    merge_calls = []
    monkeypatch.setattr("persistence.sqlite._schema._try_incremental_merge_fts",
                        lambda db: merge_calls.append(holder._write_count) or 0)
    monkeypatch.setattr(holder_cls, "_CHECKPOINT_EVERY_N_WRITES", 2)
    monkeypatch.setattr(holder_cls, "_FTS_MERGE_EVERY_N_WRITES", 3)

    real_checkpoint = holder._try_wal_checkpoint

    def _counting_checkpoint():
        checkpoint_calls.append(holder._write_count)
        return real_checkpoint()

    monkeypatch.setattr(holder_cls, "_try_wal_checkpoint", lambda db: _counting_checkpoint())

    seed_session(sqlite_store, "opt03", "telegram")
    before = holder._write_count
    seed_messages(sqlite_store, "opt03", *[{"role": "user", "content": f"row {i}"} for i in range(7)])
    committed = holder._write_count - before

    assert committed == 7  # one increment per committed write, from the shared epilogue
    expected_checkpoints = [k for k in range(before + 1, before + 8) if k % 2 == 0]
    expected_merges = [k for k in range(before + 1, before + 8) if k % 3 == 0]
    assert checkpoint_calls == expected_checkpoints
    assert merge_calls == expected_merges


# --- integration: fresh-store FTS invariants ----------------------------------

def test_new_rows_match_queryable_without_rebuild_and_search_stays_on_fts_route(monkeypatch, store_db):
    from persistence.sqlite.conversation._store.search import search_messages
    from persistence.sqlite.conversation._store import search as _search_mod
    from tests.fixtures.storage_seed import seed_messages, seed_session

    def _like_fallback_must_not_run(*args, **kwargs):
        raise AssertionError("LIKE fallback ran: search degenerated off the FTS route")

    monkeypatch.setattr(_search_mod, "_search_messages_like_fallback", _like_fallback_must_not_run,
                        raising=False)

    store_db._bound_store()  # bind eagerly
    holder = store_db._bound_store().holder()  # search_messages takes a StoreHolder
    seed_session(store_db, "fts", "telegram")
    seed_messages(store_db, "fts",
                  {"role": "user", "content": "zebra quixotic banana"},
                  {"role": "user", "content": "plain rows here"})

    rows = search_messages(holder, "quixotic banana")  # ranked (bm25) route, default sort
    matches = " ".join(str(v) for row in rows[:2] for v in row.values())
    assert rows and "zebra" in matches  # row shape: snippet/text aliases, value-agnostic check
    assert search_messages(holder, "quixotic banana", sort="newest") != []
