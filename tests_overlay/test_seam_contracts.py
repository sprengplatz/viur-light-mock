"""Proof that the overlay inherits viur's CRUD contracts instead of restating them.

``install_mongo_overlay`` replaces the Mongo *client* (``transport._mongo_client``),
so viur's own ``get``/``put``/``delete``/``run_in_transaction`` execute for
real — branching, return shapes and all. Nothing here should be satisfied by
code we wrote; every assertion below is what ``viur/core/db/transport.py``
does, and it passes because that very code runs.

That is the whole point, and it is worth pinning: an earlier version of the
overlay (against viur-core's now-retired Datastore client) hand-faked these
functions, and seven contracts had silently drifted apart. Two directions of
failure, both harmful:

* fake more permissive than production -> green test, broken live;
* fake narrower than production -> red test on code that works live, so the
  path could not be tested at all.

If a test in this file starts failing, the client fake has stopped standing in
for the real one faithfully — not that a contract "changed".

Fix-Runde 1 (Task 11 follow-up) trimmed this file: several tests here used to
pin behaviour of ``allocate_ids``/``AllocateIDs`` and the Datastore client's
``is_partial``/``completed_key`` machinery, none of which exists any more —
the MongoDB driver migration replaced key allocation with plain
``objectid.new_id()`` strings generated inline by ``put``, and dropped the
client-side query/aggregation guards along with the Datastore client itself.
See the git history of this file (or the Task 11 report) for what was removed
and why.
"""
from viur.light_mock.overlay import install_mongo_overlay


def test_batch_get_omits_misses_rather_than_padding_with_none(monkeypatch):
    """``get`` returns only what it found, so the result can be shorter
    than the input.

    Consequence, reproduced on purpose: viur's own
    ``if not all(db.get([...])): return []`` guard in ``RelationalBone``
    (relational.py) cannot detect a missing key — the list holds only
    truthy documents. A fake that padded with ``None`` would make that guard
    appear to work, hiding a real viur bug behind green tests.
    """
    import viur.core.db as db
    state = install_mongo_overlay(monkeypatch)
    found = {"_id": "1"}
    db.put("thing", found)

    result = db.get("thing", ["1", "2"])

    assert result == [found]


def test_batch_get_keeps_the_input_order(monkeypatch):
    import viur.core.db as db
    state = install_mongo_overlay(monkeypatch)
    first = {"_id": "1", "x": 1}
    second = {"_id": "2", "x": 2}
    db.put("thing", first)
    db.put("thing", second)

    assert db.get("thing", ["2", "1"]) == [second, first]


def test_put_accepts_a_list_of_documents(monkeypatch):
    """Real ``put`` routes a list through ``bulk_write``."""
    import viur.core.db as db
    state = install_mongo_overlay(monkeypatch)
    first = {"_id": "1"}
    second = {"_id": "2"}

    db.put("thing", [first, second])

    assert state.store["thing"]["1"] == first
    assert state.store["thing"]["2"] == second


def test_put_assigns_an_id_when_none_is_given(monkeypatch):
    """A document without an ``_id`` is fine — ``put`` assigns one before
    writing, the same way an incomplete Datastore key used to be completed on
    write, except there is no separate allocation step any more: the id is
    generated inline (``objectid.new_id()``)."""
    import viur.core.db as db
    state = install_mongo_overlay(monkeypatch)
    doc = {"name": "unassigned"}

    db.put("thing", doc)

    assert doc["_id"]
    assert state.store["thing"][doc["_id"]] == doc


def test_delete_accepts_a_list_of_ids(monkeypatch):
    """Real ``delete`` routes a list through ``delete_many``."""
    import viur.core.db as db
    state = install_mongo_overlay(monkeypatch)
    db.put("thing", {"_id": "1"})
    db.put("thing", {"_id": "2"})

    db.delete("thing", ["1", "2"])

    assert state.store["thing"] == {}


def test_run_in_transaction_runs_inline(monkeypatch):
    """Regression guard, trimmed to one spelling: viur-core no longer has a
    deprecated ``RunInTransaction`` alias to also cover (removed alongside
    the Datastore client), but the inline-execution contract itself —
    ``Skeleton.write`` depends on it — still needs pinning."""
    import viur.core.db as db
    install_mongo_overlay(monkeypatch)
    calls = []

    assert db.run_in_transaction(lambda a: calls.append(a) or a, 1) == 1
    assert calls == [1]


def test_is_in_transaction_reflects_the_fake_session(monkeypatch):
    """``db.utils.is_in_transaction`` looks up ``transport._current_session``
    fresh on every call rather than caching a module-level binding (see its
    docstring) — specifically so this stays true no matter which client or
    session object backs it. Pinning the observable behaviour here: true
    inside the transaction the fake session opens, false again after."""
    import viur.core.db as db
    install_mongo_overlay(monkeypatch)
    seen = []

    db.run_in_transaction(lambda: seen.append(db.is_in_transaction()))

    assert seen == [True]
    assert db.is_in_transaction() is False
