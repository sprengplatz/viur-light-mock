"""Overlay mode — run a *real* viur-core against an in-memory backing store.

:func:`install_viur_core_mocks` (see :mod:`viur.light_mock.modules`) replaces the
whole ``viur.core.*`` hierarchy in ``sys.modules`` — the right tool for a package
that has no viur-core installed. An *application* test suite is the opposite
case: real viur-core is installed and the production code is built on the full
framework (prototypes, bones, compute, skeletons). There, faking the framework is
neither possible nor desirable; you only want to stop the process from reaching
outside itself — to the database, the request context, the task queue.

**Replace the client, not the functions.** This module used to also carry a
Datastore-flavoured stand-in for ``google.cloud.datastore.Client``, built on
the same principle: patch what viur's transport talks to, not the transport
functions themselves, so nothing about the contract is restated here and
nothing about it can drift. viur-core dropped its Datastore client entirely
with the MongoDB driver migration (Task 11), so that stand-in had no seam
left to attach to and was removed. What remains below is its MongoDB
counterpart, ``_FakeMongoClient`` and friends, installed by
:func:`install_mongo_overlay` — same principle, one backing store.
"""
from __future__ import annotations

import contextlib
import copy
import datetime
import types

from bson import ObjectId
from pymongo.errors import OperationFailure


def set_request(monkeypatch, **attrs) -> types.SimpleNamespace:
    """Make ``current.request.get()`` return a throwaway namespace.

    ``current.request`` is a real ``ContextVar`` in viur-core, whose instance
    attributes can't be monkeypatched. Replacing the *module attribute* with a
    stand-in that has ``.get()`` works for both the real ContextVar and the
    fake slot, and is undone after the test::

        set_request(monkeypatch, kwargs={"parententry": "..."})
    """
    import viur.core.current as current

    req = types.SimpleNamespace(**attrs)
    monkeypatch.setattr(current, "request", types.SimpleNamespace(get=lambda: req))
    return req


# --- MongoDB overlay ---------------------------------------------------------
#
# A stand-in for pymongo's ``Collection`` API, installed by
# :func:`install_mongo_overlay`. It evaluates Mongo filter operators itself
# instead of delegating to viur's own matcher — unlike the Datastore-flavoured
# stand-in this module used to also carry (see the module docstring), there is
# no viur-side matcher to delegate to here, and a translation bug should show
# up in this fake rather than only in production.


class MongoState:
    """Everything a test may inspect or steer on the Mongo fake."""

    def __init__(self):
        self.store: dict[str, dict[str, dict]] = {}
        self._commit_failures: list[Exception] = []
        self.indexes: dict[str, dict[str, dict]] = {}
        self.hint_order_broken: bool = False
        self.record_finds: bool = False
        self.finds: list[dict] = []

    def reset(self):
        self.store.clear()
        self._commit_failures.clear()
        self.indexes.clear()
        self.hint_order_broken = False
        self.record_finds = False
        self.finds.clear()

    def fail_commits_with(self, exc: Exception, times: int = 1):
        """Make the next *times* commits raise *exc* — for conflict/retry tests."""
        self._commit_failures.extend([exc] * times)

    def _pop_commit_failure(self):
        return self._commit_failures.pop(0) if self._commit_failures else None


def _resolve(doc, path: str):
    """Walk a dotted path. Lists fan out: a path through a list yields every
    element's value, which is how Mongo's array-any semantics fall out."""
    parts = path.split(".")
    values = [doc]
    for part in parts:
        nxt = []
        for v in values:
            if isinstance(v, list):
                for item in v:
                    if isinstance(item, dict) and part in item:
                        nxt.append(item[part])
            elif isinstance(v, dict) and part in v:
                nxt.append(v[part])
        values = nxt
        if not values:
            return []
    # Flatten one level of list values so equality matches any element, but
    # also keep the list itself alongside its elements: {"tags": "b"} must
    # match ["a", "b"] (any-element semantics) and {"tags": ["a", "b"]} must
    # match it too (exact list equality) — both readings have to survive.
    out = []
    for v in values:
        if isinstance(v, list):
            out.extend(v)
            out.append(v)  # keep the list itself for $all / exact list equality
        else:
            out.append(v)
    return out


def _cmp(a, b, op):
    """Compare two field values for ``$lt``/``$lte``/``$gt``/``$gte`` the way MongoDB does.

    MongoDB brackets comparison queries by BSON type: a range operator only ever
    matches values of the *same* type bracket as the operand. ``null`` is its own
    bracket, so ``{f: {"$gt": None}}`` matches **nothing** (there is no value
    "greater than null" inside the null bracket), ``{f: {"$gte": None}}`` matches
    exactly the documents whose ``f`` is null or missing, and a document whose ``f``
    is null never satisfies a range against a real value. The earlier version of
    this function treated ``None`` as "below everything" instead - which is
    MongoDB's *sort* order, not its *query* semantics - and thereby hid a
    keyset-pagination bug in viur-core that only mongomock exposed. Sorting is
    handled separately in ``_bson_type_key``; this function is queries only.
    """
    if b is None:
        return op in ("$lte", "$gte") and a is None
    if a is None:
        return False
    try:
        return {"$lt": a < b, "$lte": a <= b, "$gt": a > b, "$gte": a >= b}[op]
    except TypeError:
        return False  # different type brackets never compare


def _field_matches(values: list, cond) -> bool:
    if isinstance(cond, dict) and cond and all(k.startswith("$") for k in cond):
        for op, arg in cond.items():
            if op == "$in":
                if not any(v in arg for v in values):
                    return False
            elif op == "$nin":
                if any(v in arg for v in values):
                    return False
            elif op == "$ne":
                if any(v == arg for v in values):
                    return False
            elif op == "$all":
                lists = [v for v in values if isinstance(v, list)]
                if not any(all(x in lst for x in arg) for lst in lists):
                    return False
            elif op in ("$lt", "$lte", "$gt", "$gte"):
                # List values are excluded here on purpose: a range operator
                # compares scalars, and letting it fall through to the list
                # itself (kept in `values` for $all/exact-list matches above)
                # would compare a value against a list instead of an element.
                if not any(_cmp(v, arg, op) for v in values if not isinstance(v, list)):
                    return False
            else:
                raise NotImplementedError(f"fake mongo: operator {op}")
        return True
    return any(v == cond for v in values)


def _matches(doc: dict, flt: dict) -> bool:
    for key, cond in flt.items():
        if key == "$or":
            if not any(_matches(doc, sub) for sub in cond):
                return False
        elif key == "$and":
            if not all(_matches(doc, sub) for sub in cond):
                return False
        else:
            values = _resolve(doc, key)
            if cond is None:
                if values and any(v is not None for v in values):
                    return False
                continue
            if not values:
                if isinstance(cond, dict) and set(cond) <= {"$ne", "$nin"}:
                    # Ein fehlendes Feld verhaelt sich fuer Gleichheitsvergleiche
                    # wie ein explizites ``None`` (Mongos eigene Regel: "missing"
                    # und "null" sind fuer $eq/$ne/$in/$nin dieselbe Klammer).
                    # Es erfuellt $ne/$nin deshalb wie jeder andere Wert -
                    # *ausser* wenn ``None`` selbst zu den ausgeschlossenen
                    # Werten gehoert, denn dann IST das fehlende Feld genau der
                    # ausgeschlossene Wert. Ohne diese Ausnahme wuerde
                    # ``{feld: {"$ne": None}}`` (die Ersatzbedingung fuer
                    # ``$gt``-gegen-``None`` in den Keyset-Bedingungen von
                    # ``db.utils.after_condition``) ein fehlendes Feld
                    # faelschlich immer wieder treffen und die Keyset-Fortsetzung
                    # in eine Endlosschleife schicken - gegen mongomock verifiziert
                    # (``{v: {"$ne": None}}`` matcht dort weder "null" noch
                    # "missing").
                    if cond.get("$ne", False) is None or None in cond.get("$nin", ()):
                        return False
                    continue
                return False
            if not _field_matches(values, cond):
                return False
    return True


def _bson_type_key(v):
    """BSON-Typrang + vergleichbarer Wert fuer eine Sortierung, die nie ein
    ``TypeError`` wirft (Review Wichtig: ``_sort_docs`` stürzte ab, sobald ein
    Sortierfeld in einem Dokument ``None`` und in einem anderen ein ``int``
    war - ``5 < None`` ist in Python ein Fehler, in Mongo eine Typordnung).

    Reihenfolge deckungsgleich mit dem Core-Gegenstück ``db/order.py::_rank``
    (Review I2 des Abschluss-Reviews, ``tests/db/test_order.py::TestParityWithOverlay``
    belegt die Parität): null/fehlend < Zahlen < Strings < Objekte < Arrays <
    Binär < ObjectId < Bool < Datum < alles andere. Innerhalb eines Rangs ist
    der zweite Tupelwert immer vom selben Python-Typ, also niemals
    typübergreifend verglichen - ``min``/``max``/``sort`` über gemischte
    Werte vergleichen deshalb zuerst den Rang (immer ``int``, nie ``None``)
    und fallen nur bei Ranggleichheit auf den Wert selbst zurück.

    Der Listenzweig wird von ``_sort_docs`` selbst nie erreicht (das filtert
    Listenelemente vor der Reduktion heraus, s. dort) - er reduziert wie
    ``order.bson_sort_key`` mit dem kleinsten Element, damit ein direkter
    Aufruf mit einem rohen Listenwert (etwa im Paritätstest) dasselbe Ergebnis
    liefert wie die aufsteigende Sortierung im Core."""
    if v is None:
        return (0, 0)
    if isinstance(v, bool):  # vor int/float: bool ist in Python ein int-Subtyp
        return (7, v)
    if isinstance(v, (int, float)):
        return (1, v)
    if isinstance(v, str):
        return (2, v)
    if isinstance(v, dict):
        return (3, 0)
    if isinstance(v, list):
        scalars = [_bson_type_key(x) for x in v if not isinstance(x, list)]
        return min(scalars) if scalars else (0, 0)
    if isinstance(v, bytes):
        return (5, v)
    if isinstance(v, ObjectId):
        return (6, v.binary)
    if isinstance(v, datetime.datetime):
        return (8, v)
    return (9, str(v))  # Auffangbecken fuer alles Weitere - Ranggleichheit stabil per str()


def _sort_docs(docs: list[dict], sort_pairs) -> list[dict]:
    """Sortiert *docs* nach ``(feld, richtung)``-Paaren wie Mongos eigenes
    ``.sort()``/``$sort``. Eigene Funktion statt Teil von ``_FakeCursor``,
    weil ``_FakeCollection.aggregate``s ``$sort``-Stufe (fuer ``distinctOn``,
    Spec 6) dieselbe Sortierung braucht - die Behandlung fehlender
    Sortierfelder soll nicht zweimal gepflegt werden.

    Reverse über die Felder und verlass dich auf einen stabilen Sort: das
    unwichtigste Feld zuerst zu sortieren und sich rückwärts vorzuarbeiten,
    lässt Gleichstände eines früheren (wichtigeren) Feldes unangetastet von
    einem späteren - genau das, was ein einziger Mehrfeld-Sort in einem
    Durchgang täte.

    Ein fehlendes Feld sortiert wie ``null`` (MongoDB: "missing" und "null"
    liegen fuer Vergleiche in derselben Klammer) - aufsteigend zuerst,
    absteigend zuletzt, genau wie ein vorhandenes Feld mit Wert ``None``. Vor
    Fix-Runde 2 (Review I2) unterschied eine eigene ``present = v != []``-
    Tupelkomponente beide Faelle und sortierte ein fehlendes Feld strikt vor
    einem vorhandenen ``None`` - das entspricht nicht Mongos Regel und dem
    Core-Gegenstück (``db/order.py::is_sorted``), das fehlend und ``None``
    gleich behandelt. Ohne diese Komponente ergibt sich dieselbe Reihenfolge
    (fehlend zuerst/zuletzt) allein daraus, dass ein fehlendes Feld genau wie
    ein vorhandenes ``None`` auf ``_bson_type_key(None)`` reduziert wird -
    Rang 0, den niedrigsten. Tests
    ``test_missing_sort_field_comes_first_ascending`` und
    ``test_missing_sort_field_comes_last_descending`` in ``test_mongo_fake.py``
    legen die Richtung fest.

    Der Repräsentantenwert je Dokument (``min``/``max`` über die skalaren,
    nicht-Listen-Elemente von ``_resolve``) lief früher als roher Python-Wert
    in denselben Sortier-Tupel, sodass ``5 < None`` (oder umgekehrt) ein
    ``TypeError`` warf, sobald ein Feld in verschiedenen Dokumenten
    verschiedene Typen trug (Review Wichtig, s. ``_bson_type_key``). ``min``/
    ``max`` selbst laufen jetzt schon über ``_bson_type_key``-Tupel statt über
    Rohwerte, damit auch *innerhalb* eines mehrwertigen Feldes (einer Liste)
    kein typübergreifender Vergleich mehr nötig ist.
    """
    docs = list(docs)
    for field, direction in reversed(list(sort_pairs)):
        def _key(d, field=field, direction=direction):
            v = _resolve(d, field)
            scalars = [_bson_type_key(x) for x in v if not isinstance(x, list)]
            return (min(scalars) if direction == 1 else max(scalars)) if scalars else _bson_type_key(None)

        docs.sort(key=_key, reverse=(direction == -1))
    return docs


def _resolve_expr(doc: dict, expr):
    """Wertet einen einfachen Feldverweis (``"$feld"``, ``"$feld.unterfeld"``)
    innerhalb eines Aggregations-Dokuments aus - kein allgemeiner
    Ausdrucksauswerter, nur das Minimum, das ``$group``s ``_id``/``$first``
    in ``_FakeCollection.aggregate`` brauchen. Ein Nicht-``$``-Wert ist ein
    Literal und wird unverändert zurückgegeben (wie in echten
    Aggregations-Pipelines)."""
    if not (isinstance(expr, str) and expr.startswith("$")):
        return expr
    value = doc
    for part in expr[1:].split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value



def _to_bson_like(value):
    """Store values the way BSON would: datetimes become naive UTC with millisecond
    precision (tz-aware ones are converted to UTC first, naive ones are taken as UTC),
    recursively through dicts and lists. Without this the fake handed back whatever
    Python object was written and hid a real production bug: a tz-aware datetime came
    back naive from Firestore and every ``< utcNow()`` comparison raised TypeError."""
    if isinstance(value, datetime.datetime):
        if value.tzinfo is not None:
            value = value.astimezone(datetime.timezone.utc).replace(tzinfo=None)
        return value.replace(microsecond=(value.microsecond // 1000) * 1000)
    if isinstance(value, dict):
        return {k: _to_bson_like(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_to_bson_like(v) for v in value]
    return copy.deepcopy(value)


def _from_bson_like(value):
    """Read values the way a ``tz_aware=True`` client would: naive datetimes come back
    as aware UTC. Mirrors what ``viur.core.db.transport._mongo()`` configures."""
    if isinstance(value, datetime.datetime):
        return value.replace(tzinfo=datetime.timezone.utc) if value.tzinfo is None else value
    if isinstance(value, dict):
        return {k: _from_bson_like(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_from_bson_like(v) for v in value]
    return copy.deepcopy(value)

class _FakeCursor:
    def __init__(self, docs: list[dict], collection: "_FakeCollection | None" = None, flt: dict | None = None):
        self._docs = docs
        self._collection = collection
        self._filter = flt
        self._sort = None
        self._hint = None
        self._skip = 0
        self._limit = None
        self._recorded = False

    def sort(self, key_or_list, direction=None):
        self._sort = [(key_or_list, direction)] if isinstance(key_or_list, str) else list(key_or_list)
        return self

    def skip(self, n):
        self._skip = n
        return self

    def limit(self, n):
        self._limit = n or None
        return self

    def hint(self, index):
        """pymongo: index name or key list. Unknown index -> OperationFailure code 2, raised
        on iteration (like the server does)."""
        self._hint = list(index) if not isinstance(index, str) else index
        return self

    def _hint_keys(self) -> list[tuple[str, int]] | None:
        if self._hint is None or self._collection is None:
            return None
        info = self._collection.index_information()
        if isinstance(self._hint, str):
            if self._hint not in info:
                raise OperationFailure("hint provided does not correspond to an existing index", 2)
            return info[self._hint]["key"]
        for entry in info.values():
            if entry["key"] == self._hint:
                return entry["key"]
        raise OperationFailure("hint provided does not correspond to an existing index", 2)

    def __iter__(self):
        keys = self._hint_keys()
        state = self._collection._state if self._collection is not None else None
        if state is not None and not self._recorded:
            self._recorded = True
            if state.record_finds:
                # deepcopy: the caller's filter/sort/hint objects may still be mutated
                # after find() returns (e.g. a retry that reuses the same dict) - the
                # logged entry must not change retroactively along with them.
                state.finds.append({"collection": self._collection._name, "filter": copy.deepcopy(self._filter),
                                    "sort": copy.deepcopy(self._sort), "hint": copy.deepcopy(self._hint),
                                    "limit": self._limit})
        docs = list(self._docs)
        if self._sort:
            docs = _sort_docs(docs, self._sort)
        elif keys is not None and state is not None and not state.hint_order_broken:
            # Gemessenes Firestore-Verhalten: ohne sort() kommt die Schlüsselreihenfolge des Index.
            docs = _sort_docs(docs, keys)
        docs = docs[self._skip:]
        if self._limit is not None:
            docs = docs[:self._limit]
        return iter(_from_bson_like(docs))


class _FakeSession:
    """A session whose transaction snapshots the store and restores it on abort.

    Deliberately holds no state that the shared :class:`_FakeMongoClient` could
    expose: a session is its own object, and "the current transaction" lives on
    it, not on the client — see :class:`_FakeMongoClient` for why that matters.

    The snapshot is a deep copy of the *whole* store, not just the collections
    a transaction touches, and a rollback overwrites the whole store with it.
    Two sessions transacting concurrently in two threads can therefore
    clobber each other's rollback (or commit) instead of being isolated — a
    known, accepted limit of this in-memory fake, not real MongoDB behaviour;
    real cross-transaction isolation is out of scope for an overlay this
    small.
    """

    def __init__(self, state: MongoState):
        self._state = state
        self._snapshot = None

    @contextlib.contextmanager
    def start_transaction(self):
        self._snapshot = copy.deepcopy(self._state.store)
        try:
            yield
        except BaseException:
            self._rollback()
            raise
        if (exc := self._state._pop_commit_failure()) is not None:
            self._rollback()
            raise exc
        self._snapshot = None

    def _rollback(self):
        self._state.store.clear()
        self._state.store.update(self._snapshot)
        self._snapshot = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self._snapshot is not None:  # session ended mid-transaction: abort
            self._rollback()
        return False


class _FakeCollection:
    """Stand-in for ``pymongo.collection.Collection``, backed by a plain dict
    keyed by ``_id``. Reads return deep copies so a caller mutating a result
    can never reach back into the store — pymongo hands over BSON-decoded
    copies too."""

    def __init__(self, state: MongoState, name: str):
        self._state = state
        self._name = name

    @property
    def _docs(self) -> dict[str, dict]:
        return self._state.store.setdefault(self._name, {})

    def find(self, flt=None, projection=None, session=None):
        flt = flt or {}
        return _FakeCursor([d for d in self._docs.values() if _matches(d, flt)], collection=self, flt=flt)

    def find_one(self, flt=None, session=None):
        return next(iter(self.find(flt)), None)

    @property
    def _indexes(self) -> dict[str, dict]:
        return self._state.indexes.setdefault(self._name, {})

    def create_index(self, keys, session=None, **kwargs) -> str:
        """Stores ``sparse``/``partialFilterExpression``/``hidden``/``collation``
        from *kwargs* alongside the key list, like pymongo does - only when
        truthy, so ``index_information()`` mirrors the real driver's "only
        present if set" behaviour (Ruling D, Fix-Runde 1 + 2: these mark an
        index that does not cover every document, or one whose key order is
        not BSON order (``collation``), and ``db.indexes.existing()`` must
        skip them)."""
        keys = [(keys, 1)] if isinstance(keys, str) else [tuple(k) for k in keys]
        name = kwargs.get("name") or "_".join(f"{f}_{d}" for f, d in keys)
        entry = {"key": keys}
        for option in ("sparse", "partialFilterExpression", "hidden", "collation"):
            if kwargs.get(option):
                entry[option] = kwargs[option]
        self._indexes[name] = entry
        return name

    def index_information(self, session=None) -> dict:
        """Like MongoDB: the primary index ``_id_`` is always there, plus the indexes created.

        Firestore Enterprise handles this differently - there no ``_id`` index exists until one is
        declared and created, and it then shows up under its own name (``_id_1``).
        """
        info = {"_id_": {"key": [("_id", 1)], "v": 2}}
        info.update({name: {"v": 2, **entry} for name, entry in self._indexes.items()})
        return info

    def drop_index(self, name, session=None):
        if name not in self._indexes:
            raise OperationFailure(f"index not found with name [{name}]", 27)
        del self._indexes[name]

    def insert_one(self, doc, session=None):
        if doc["_id"] in self._docs:
            raise OperationFailure("E11000 duplicate key", code=11000)
        self._docs[doc["_id"]] = _to_bson_like(doc)

    def insert_many(self, docs, session=None):
        for d in docs:
            self.insert_one(d)

    def replace_one(self, flt, doc, upsert=False, session=None):
        # No UpdateResult is returned: nothing in viur reads one yet, and the
        # fake should not promise a shape no test pins down.
        existing = self.find_one(flt)
        if existing is None and not upsert:
            return
        _id = existing["_id"] if existing else doc["_id"]
        self._docs[_id] = _to_bson_like(doc)

    def update_one(self, flt, update, upsert=False, session=None):
        """Only ``{"$set": {path: value}}`` as ``viur.core.db.update`` sends it; dotted paths create the
        intermediate documents, like MongoDB. Returns an object with ``matched_count``."""
        (op, changes), = update.items()
        if op != "$set" or upsert:
            raise NotImplementedError(f"fake mongo: update_one with {op} / upsert={upsert}")
        existing = self.find_one(flt)
        if existing is None:
            return types.SimpleNamespace(matched_count=0, modified_count=0)
        doc = self._docs[existing["_id"]]
        for path, value in changes.items():
            *parents, leaf = path.split(".")
            target = doc
            for part in parents:
                target = target.setdefault(part, {})
            target[leaf] = _to_bson_like(value)
        return types.SimpleNamespace(matched_count=1, modified_count=1)

    def find_one_and_delete(self, flt, session=None):
        """Removes and returns the first matching document, or None."""
        existing = self.find_one(flt)
        if existing is not None:
            self._docs.pop(existing["_id"], None)
        return existing

    def delete_many(self, flt, session=None):
        for d in list(self.find(flt)):
            self._docs.pop(d["_id"], None)

    def count_documents(self, flt=None, session=None, limit=None):
        n = sum(1 for _ in self.find(flt))
        return min(n, limit) if limit else n

    def distinct(self, key, flt=None, session=None):
        seen = []
        for d in self.find(flt):
            for v in _resolve(d, key):
                if not isinstance(v, list) and v not in seen:
                    seen.append(v)
        return seen

    def aggregate(self, pipeline, session=None):
        """Stand-in fuer ``Collection.aggregate()`` - absichtlich kein
        allgemeiner Aggregations-Interpreter, sondern nur so viel, wie
        ``transport._find`` fuer ``distinctOn`` (Spec 6, Task 12) tatsaechlich
        braucht: ``$match``, ``$sort``, ``$group`` (nur mit ``$first``/
        ``"$$ROOT"``), ``$replaceRoot`` und ``$limit``. Jede andere Stufe
        oder jeder andere Akkumulator ist ein ``NotImplementedError`` statt
        eines still falschen Ergebnisses - eine Uebersetzungsluecke soll hier
        auffallen, nicht in Produktion."""
        docs = list(self._docs.values())
        for stage in pipeline:
            (op, spec), = stage.items()
            if op == "$match":
                docs = [d for d in docs if _matches(d, spec)]
            elif op == "$sort":
                docs = _sort_docs(docs, spec.items())
            elif op == "$group":
                id_spec = spec["_id"]
                accumulators = {k: v for k, v in spec.items() if k != "_id"}
                groups: dict = {}
                order = []
                for d in docs:
                    if isinstance(id_spec, dict):
                        key = tuple(_resolve_expr(d, expr) for expr in id_spec.values())
                    else:
                        key = _resolve_expr(d, id_spec)
                    if key in groups:
                        continue  # $first: nur das erste Dokument je Gruppe zaehlt
                    groups[key] = {}
                    order.append(key)
                    for name, acc in accumulators.items():
                        (accop, accexpr), = acc.items()
                        if accop != "$first":
                            raise NotImplementedError(f"fake mongo: $group accumulator {accop}")
                        groups[key][name] = copy.deepcopy(d) if accexpr == "$$ROOT" else _resolve_expr(d, accexpr)
                docs = [groups[k] for k in order]
            elif op == "$replaceRoot":
                field = spec["newRoot"]
                if not (isinstance(field, str) and field.startswith("$")):
                    raise NotImplementedError("fake mongo: $replaceRoot newRoot must be a field reference")
                docs = [d[field[1:]] for d in docs]
            elif op == "$limit":
                docs = docs[:spec]
            else:
                raise NotImplementedError(f"fake mongo: aggregate stage {op}")
        return _from_bson_like(docs)

    def bulk_write(self, requests, ordered=True, session=None):
        """Mirrors pymongo: errors are collected into ``BulkWriteError.details["writeErrors"]``
        (``index``, ``code``, ``errmsg``). ``ordered=True`` stops at the first error, ``ordered=False``
        applies every remaining operation first. A duplicate ``InsertOne`` is code 11000 — the case
        ``viur.core.db.transport.put`` relies on to resolve a check-then-insert race.

        pymongo.ReplaceOne / DeleteOne / InsertOne carry their arguments as ``_filter`` /
        ``_doc`` / ``_upsert`` — verified against the installed pymongo (4.18.1)."""
        from pymongo.errors import BulkWriteError
        errors, inserted, matched = [], 0, 0
        for index, req in enumerate(requests):
            name = type(req).__name__
            try:
                if name == "ReplaceOne":
                    self.replace_one(req._filter, req._doc, upsert=req._upsert)
                    matched += 1
                elif name == "DeleteOne":
                    for d in list(self.find(req._filter))[:1]:
                        self._docs.pop(d["_id"], None)
                elif name == "InsertOne":
                    self.insert_one(req._doc)
                    inserted += 1
                else:
                    raise NotImplementedError(f"fake mongo: bulk op {name}")
            except OperationFailure as exc:
                errors.append({"index": index, "code": exc.code, "errmsg": str(exc)})
                if ordered:
                    break
        if errors:
            raise BulkWriteError({"writeErrors": errors, "nInserted": inserted, "nMatched": matched,
                                  "nUpserted": 0, "nModified": matched, "nRemoved": 0, "writeConcernErrors": []})


class _FakeDatabase:
    def __init__(self, state: MongoState):
        self._state = state

    def __getitem__(self, name):
        return _FakeCollection(self._state, name)


class _FakeMongoClient:
    """No ``current_transaction`` on purpose: shared state on the client is
    exactly what made this module's earlier Datastore-flavoured stand-in
    unsafe across threads (see the module docstring — it is gone now). A
    ``MongoClient`` is built to be shared; a session is not, so "the current
    transaction" belongs on the session (see :class:`_FakeSession`) and
    nowhere else."""

    def __init__(self, state: MongoState):
        self._state = state
        self.options = type("O", (), {"retry_writes": False})()

    def __getitem__(self, name):
        return _FakeDatabase(self._state)

    def start_session(self):
        return _FakeSession(self._state)


def install_mongo_overlay(monkeypatch) -> MongoState:
    """Point ``viur.core.db.transport`` at an in-memory Mongo fake.

    The only overlay this module offers since the MongoDB driver migration
    retired viur-core's Datastore client (see the module docstring for the
    stand-in this replaced).
    """
    from viur.core.db import transport
    state = MongoState()
    monkeypatch.setattr(transport, "_mongo_client", _FakeMongoClient(state))
    return state
