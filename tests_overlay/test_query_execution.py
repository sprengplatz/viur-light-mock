"""Store-backed query execution in overlay mode.

The seam is ``Query._run_single_filter_query``, which every execution path goes
through (``run()`` for the single and the multi-query case, and ``iter()``).
Nothing is intercepted at that layer any more (Fix-Runde 1, Task 11 follow-up):
since the MongoDB driver migration, the overlay only replaces the *client*
(``transport._mongo_client``, see :func:`install_mongo_overlay`), one layer
further down. ``Query._run_single_filter_query`` runs for real, calling
viur's own ``transport.run_single_filter``, which builds a Mongo filter/sort
and hands it to the fake collection's ``find()``. Nothing about filter or sort
translation is restated here — it is viur's own code that runs.

Tests drive ``db.Query`` directly instead of ``skel.all()``. That is the honest
level for this package: it exercises the real query-building code (filter
parsing, operator normalisation, QueryDefinition) without needing project
skeletons, which only an application test suite has.
"""
import pytest

from viur.light_mock.overlay import install_mongo_overlay


def _seed(state, kind, id_, **values):
    """Insert a document directly into the fake Mongo store, bypassing
    ``db.put`` — mirrors what ``_FakeCollection`` holds: a plain dict with a
    string ``_id``, keyed by kind then by id."""
    doc = {"_id": str(id_), **values}
    state.store.setdefault(kind, {})[doc["_id"]] = doc
    return doc


def test_query_returns_seeded_entities_of_its_kind_only(monkeypatch):
    import viur.core.db as db
    state = install_mongo_overlay(monkeypatch)
    wanted = _seed(state, "thing", 1, x=1)
    _seed(state, "other", 1, x=1)

    assert db.Query("thing").run() == [wanted]


def test_query_on_an_empty_store_returns_an_empty_list(monkeypatch):
    import viur.core.db as db
    install_mongo_overlay(monkeypatch)

    assert db.Query("thing").run() == []


def test_equality_filter_selects_matching_entities(monkeypatch):
    import viur.core.db as db
    state = install_mongo_overlay(monkeypatch)
    wanted = _seed(state, "thing", 1, colour="red")
    _seed(state, "thing", 2, colour="blue")

    assert db.Query("thing").filter("colour =", "red").run() == [wanted]


def test_range_filters_combine_as_and(monkeypatch):
    import viur.core.db as db
    state = install_mongo_overlay(monkeypatch)
    _seed(state, "thing", 1, n=5)
    wanted = _seed(state, "thing", 2, n=15)
    _seed(state, "thing", 3, n=25)

    result = db.Query("thing").filter("n >", 10).filter("n <=", 20).run()

    assert result == [wanted]


def test_filter_on_a_multi_valued_property_matches_any_element(monkeypatch):
    """A Mongo array field matches an equality filter on any of its elements —
    the same any()-semantics the Datastore's multi-valued index used to give,
    now native to the backend instead of something the overlay restates."""
    import viur.core.db as db
    state = install_mongo_overlay(monkeypatch)
    # Three values, not two: so matching "second value" and "third value" are
    # separately exercised, not just "the only other value".
    wanted = _seed(state, "thing", 1, tags=["a", "b", "c"])
    _seed(state, "thing", 2, tags=["d"])

    assert db.Query("thing").filter("tags =", "b").run() == [wanted]
    assert db.Query("thing").filter("tags =", "c").run() == [wanted]


def test_key_filter_uses_the_id_field(monkeypatch):
    """``KEY_SPECIAL_PROPERTY`` is ``"_id"`` — a plain field on the document,
    not a pseudo-property synthesized from a ``.key`` attribute the way the
    Datastore's ``__key__`` was."""
    import viur.core.db as db
    state = install_mongo_overlay(monkeypatch)
    wanted = _seed(state, "thing", 1, x=1)
    _seed(state, "thing", 2, x=1)

    result = db.Query("thing").filter(f"{db.KEY_SPECIAL_PROPERTY} =", wanted["_id"])

    assert result.run() == [wanted]


def test_in_filter_matches_any_of_the_listed_values(monkeypatch):
    """``IN`` is a native single-query operator in viur-core 3.9 — it is not
    split into a multi-query — and Mongo's ``$in`` implements it, so the union
    comes for free."""
    import viur.core.db as db
    state = install_mongo_overlay(monkeypatch)
    red = _seed(state, "thing", 1, colour="red")
    blue = _seed(state, "thing", 2, colour="blue")
    _seed(state, "thing", 3, colour="green")

    result = db.Query("thing").filter("colour IN", ["red", "blue"]).run()

    assert len(result) == 2
    assert red in result and blue in result


def test_not_equal_filter_excludes_the_value(monkeypatch):
    import viur.core.db as db
    state = install_mongo_overlay(monkeypatch)
    _seed(state, "thing", 1, colour="red")
    kept = _seed(state, "thing", 2, colour="blue")

    assert db.Query("thing").filter("colour !=", "red").run() == [kept]


def test_multi_query_results_are_merged_and_deduplicated_by_viur(monkeypatch):
    """A list-valued external filter on a key bone makes viur build a real
    multi-query (``bones/key.py``): one QueryDefinition per key, no custom merge,
    so ``_merge_multi_query_results`` unions and de-duplicates above our seam.

    The point of this test is what it does *not* find: the same entity is matched
    by both sub-queries, yet appears once. Nothing in the overlay de-duplicates —
    if it did, this would be testing our code instead of viur's.
    """
    import viur.core.db as db
    state = install_mongo_overlay(monkeypatch)
    first = _seed(state, "thing", 1, n=1)
    second = _seed(state, "thing", 2, n=2)

    query = db.Query("thing")
    # Shaped exactly like bones/key.py builds it: a QueryDefinition per value.
    query.queries = [
        db.QueryDefinition("thing", {"n >=": 1}, []),   # matches both
        db.QueryDefinition("thing", {"n =": 2}, []),    # matches the second again
    ]
    result = query.run()

    assert len(result) == 2, "the overlapping hit must appear once, not twice"
    assert first in result and second in result


def test_relation_parent_jump_stays_in_the_store(monkeypatch):
    """``_fixKind`` (query.py) jumps from a ``viur-relations`` hit to its parent
    entity — the shape a relational filter produces. A relation document
    carries ``viur_src_kind`` and a ``src`` sub-document with the parent's
    ``_id`` (``bones/relational.py``); ``_fixKind`` reads exactly that and
    calls back into ``get()``, which still resolves to the in-memory store
    because the overlay replaced the *client* rather than the ``db``
    functions. No extra seam needed; pinning that here so a change of
    approach would show up."""
    import viur.core.db as db
    state = install_mongo_overlay(monkeypatch)
    parent = _seed(state, "thing", 1, n=1)
    _seed(
        state, "viur-relations", 1,
        src={"_id": parent["_id"], "kind": "thing"},
        viur_src_kind="thing",
    )

    # What RelationalBone.buildDBFilter does: rewrite the query onto viur-relations
    # while origKind stays the kind the caller asked for.
    query = db.Query("thing")
    query.kind = "viur-relations"
    query.queries = db.QueryDefinition("viur-relations", {}, [])

    assert query.run() == [parent]


def test_order_sorts_ascending_and_descending(monkeypatch):
    import viur.core.db as db
    state = install_mongo_overlay(monkeypatch)
    low = _seed(state, "thing", 1, n=1)
    high = _seed(state, "thing", 2, n=9)
    mid = _seed(state, "thing", 3, n=5)

    ascending = db.Query("thing").order(("n", db.SortOrder.Ascending)).run()
    descending = db.Query("thing").order(("n", db.SortOrder.Descending)).run()

    assert ascending == [low, mid, high]
    assert descending == [high, mid, low]


def test_order_is_applied_level_by_level(monkeypatch):
    import viur.core.db as db
    state = install_mongo_overlay(monkeypatch)
    a_late = _seed(state, "thing", 1, group="a", n=2)
    b_early = _seed(state, "thing", 2, group="b", n=1)
    a_early = _seed(state, "thing", 3, group="a", n=1)

    result = db.Query("thing").order(
        ("group", db.SortOrder.Ascending), ("n", db.SortOrder.Ascending)
    ).run()

    assert result == [a_early, a_late, b_early]


def test_an_entity_missing_the_sort_field_still_appears(monkeypatch):
    """A document missing the sort field still comes back — MongoDB sorts a
    missing field as though it held a value lower than any present one rather
    than omitting the document, unlike the Datastore this overlay used to
    stand in for."""
    import viur.core.db as db
    state = install_mongo_overlay(monkeypatch)
    with_field = _seed(state, "thing", 1, n=1)
    without_field = _seed(state, "thing", 2, other=1)

    result = db.Query("thing").order(("n", db.SortOrder.Ascending)).run()

    assert len(result) == 2
    assert with_field in result and without_field in result


# distinctOn (5 tests removed here, Fix-Runde 1): ``QueryDefinition.distinct``
# is set by ``Query.distinctOn()`` but never read again anywhere in
# ``viur/core/db/query.py`` or ``transport.py`` — grouping was never carried
# over from the retired Datastore path to the Mongo one. The five tests this
# file used to have here (grouping by one/several fields, applying before the
# limit, rejecting/accepting a sort order relative to the grouped fields)
# passed only because the old Datastore overlay's query seam reimplemented
# Datastore's grouped-projection-query semantics itself. Reproducing that in
# the Mongo fake would mean restating behaviour viur-core does not currently
# have — exactly what this suite exists to avoid (see the module docstring
# and test_seam_contracts.py). Removed rather than faked; see the Task 11
# report for this finding.


def test_limit_truncates_the_result(monkeypatch):
    import viur.core.db as db
    state = install_mongo_overlay(monkeypatch)
    for i in range(5):
        _seed(state, "thing", i, n=i)

    assert len(db.Query("thing").run(limit=2)) == 2


def test_a_query_without_an_explicit_limit_uses_the_configured_default(monkeypatch):
    """``run()`` falls back to ``QueryDefinition.limit``, which
    ``conf.db.query_default_limit`` seeds at 30. Application code calling a bare
    ``.fetch()`` therefore never sees more than 30 rows — a fake that ignored the
    limit would hide that."""
    import viur.core.db as db
    from viur.core.config import conf
    state = install_mongo_overlay(monkeypatch)
    for i in range(conf.db.query_default_limit + 5):
        _seed(state, "thing", i, n=i)

    assert len(db.Query("thing").run()) == conf.db.query_default_limit


def test_iter_pages_past_the_first_batch_and_terminates(monkeypatch):
    """``iter()`` pulls 100 at a time and loops while ``currentCursor`` is truthy
    (query.py). With the cursor always None it would stop after the first
    batch, so production code walking 250 entities would see 100 in tests and pass
    — the same shape of lie this whole seam exists to remove."""
    import viur.core.db as db
    state = install_mongo_overlay(monkeypatch)
    for i in range(250):
        _seed(state, "thing", i, n=i)

    seen = list(db.Query("thing").iter())

    assert len(seen) == 250


def test_a_cursor_resumes_where_the_previous_run_stopped(monkeypatch):
    """Round-trip through the public API, which is where the type asymmetry bites:
    ``getCursor()`` base64-encodes **bytes** while ``setCursor``
    decodes to **str**. The fake emits bytes and accepts either."""
    import viur.core.db as db
    state = install_mongo_overlay(monkeypatch)
    for i in range(5):
        _seed(state, "thing", i, n=i)

    first = db.Query("thing").order(("n", db.SortOrder.Ascending))
    page_one = first.run(limit=2)
    cursor = first.getCursor()

    assert cursor, "a truncated result must hand out a cursor"

    second = db.Query("thing").order(("n", db.SortOrder.Ascending))
    second.setCursor(cursor)
    page_two = second.run(limit=2)

    assert [e["n"] for e in page_one] == [0, 1]
    assert [e["n"] for e in page_two] == [2, 3]


def test_an_exhausted_query_still_hands_out_a_cursor_for_now(monkeypatch):
    """Cursors are transitional here: a plain offset into the result list, not
    yet the keyset a later task adds (see ``transport.run_single_filter``'s
    docstring). Unlike the Datastore this overlay used to stand in for,
    ``run()`` has no "no more results" signal — ``run_single_filter`` sets
    ``currentCursor`` whenever a batch was non-empty, whether or not another
    page would actually follow. (``iter()`` copes by making one further,
    empty-result round-trip — see
    ``test_iter_pages_past_the_first_batch_and_terminates`` — but a single
    ``run()`` cannot tell the difference.) Pinning the current behaviour
    rather than the wished-for one, so this test breaks the day the keyset
    rework changes it — which is the point.
    """
    import viur.core.db as db
    state = install_mongo_overlay(monkeypatch)
    for i in range(2):
        _seed(state, "thing", i, n=i)

    query = db.Query("thing")
    query.run(limit=10)

    assert query.getCursor() is not None


def test_count_counts_matching_entities(monkeypatch):
    import viur.core.db as db
    state = install_mongo_overlay(monkeypatch)
    for i in range(3):
        _seed(state, "thing", i, n=i)
    _seed(state, "other", 1, n=0)

    assert db.Query("thing").count() == 3


def test_count_applies_the_filters(monkeypatch):
    import viur.core.db as db
    state = install_mongo_overlay(monkeypatch)
    for i in range(5):
        _seed(state, "thing", i, n=i)

    assert db.Query("thing").filter("n >=", 3).count() == 2


# test_count_is_capped_by_up_to removed here (Fix-Runde 1): ``Query.count``
# accepts an ``up_to`` parameter but its body never reads it — the cap was
# lost somewhere between the Datastore-era aggregation query and the current
# ``count(qd.kind, _to_mongo_filter(...))`` call. Reproducing a cap in the
# fake would again restate behaviour production does not have. Flagged as a
# finding in the Task 11 report rather than silently dropped.


def test_db_count_takes_a_bare_kind(monkeypatch):
    """``db.count`` is public API and reachable without a Query at all."""
    import viur.core.db as db
    state = install_mongo_overlay(monkeypatch)
    for i in range(3):
        _seed(state, "thing", i, n=i)
    _seed(state, "other", 1, n=0)

    assert db.count(kind="thing") == 3


def test_count_ignores_grouping(monkeypatch):
    """Faithful, if for a blunter reason than it sounds: ``transport.count``
    builds its aggregation from the filters alone, and ``distinctOn`` is
    currently a no-op throughout the query engine (see the note above
    ``test_limit_truncates_the_result``) — so a grouped query counts rows,
    not groups, everywhere, not just here."""
    import viur.core.db as db
    state = install_mongo_overlay(monkeypatch)
    _seed(state, "thing", 1, group="a")
    _seed(state, "thing", 2, group="a")
    _seed(state, "thing", 3, group="b")

    assert db.Query("thing").distinctOn(["group"]).count() == 3


def test_relational_key_filter_navigates_into_a_denormalised_entity(monkeypatch):
    """Relational bones store a list of ``{"dest": <doc>, "rel": …}`` dicts,
    and viur filters them as ``bone.dest._id``. A flat, single-level lookup
    would never see that; the dotted path has to reach into the nested list,
    which is exactly what Mongo's own dot-notation over arrays of
    subdocuments does — no flattening step needed on our side any more."""
    import viur.core.db as db
    state = install_mongo_overlay(monkeypatch)
    target = _seed(state, "project", 7)
    other = _seed(state, "project", 8)
    wanted = _seed(
        state, "thing", 1,
        project=[{"dest": target, "rel": None}],
    )
    _seed(
        state, "thing", 2,
        project=[{"dest": other, "rel": None}],
    )

    result = db.Query("thing").filter(
        f"project.dest.{db.KEY_SPECIAL_PROPERTY} =", target["_id"]
    )

    assert result.run() == [wanted]
