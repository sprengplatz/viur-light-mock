"""Tests for overlay mode — a real viur-core wired to an in-memory Mongo fake.

``install_mongo_overlay`` swaps the *Mongo client* (``transport._mongo_client``),
so everything asserted here is produced by viur's own ``db`` functions running
for real. See ``test_seam_contracts.py`` for the contract-parity proof, and
``conftest.py`` for why this lives in its own test root.

``viur.core.db`` is imported *inside* each test rather than at module level, so
each test states plainly which viur it expects — the package's other test root
installs the stand-ins into ``sys.modules`` and never restores them.
"""
from viur.light_mock.overlay import install_mongo_overlay, set_request


def test_put_then_get_round_trips_through_the_in_memory_store(monkeypatch):
    import viur.core.db as db
    install_mongo_overlay(monkeypatch)

    db.put("thing", {"_id": "1", "x": 42})

    assert db.get("thing", "1") == {"_id": "1", "x": 42}


def test_delete_removes_the_document(monkeypatch):
    import viur.core.db as db
    state = install_mongo_overlay(monkeypatch)
    db.put("thing", {"_id": "2"})

    db.delete("thing", "2")

    assert db.get("thing", "2") is None
    assert "2" not in state.store.get("thing", {})


def test_run_in_transaction_runs_inline_and_returns_result(monkeypatch):
    import viur.core.db as db
    install_mongo_overlay(monkeypatch)
    seen = []

    def txn(a, b):
        seen.append((a, b))
        return a + b

    result = db.run_in_transaction(txn, 2, 3)

    assert result == 5
    assert seen == [(2, 3)]


def test_set_request_makes_current_request_get_return_the_namespace(monkeypatch):
    import viur.core.current as current
    req = set_request(monkeypatch, kwargs={"parententry": "abc"})

    assert current.request.get() is req
    assert current.request.get().kwargs["parententry"] == "abc"
