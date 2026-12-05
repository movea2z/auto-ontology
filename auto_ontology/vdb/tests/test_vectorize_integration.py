# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES.
# All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Offline integration tests for the Cloudflare Vectorize backend.

These exercise the full :class:`~auto_ontology.vdb.vectorize.VectorizeVDB`
lifecycle (write -> retrieval -> delete) against an in-memory fake Cloudflare
client with brute-force cosine k-NN, so the pgvector -> Vectorize migration is
validated without a live index, a live database, or the Cloudflare SDK.

The fake mirrors the cloudflare SDK 5.x surface VectorizeVDB uses:
``cf.vectorize.indexes`` (get / create / query / upsert / delete /
delete_by_ids / list_vectors / metadata_index.create, every method taking
``account_id``) and
``cf.accounts.list``. The upsert body is ndjson with the embedding under
``values``, matching the real REST endpoint.

Coverage maps to the Phase 2 tasks that were blocked on Phase 0 task 4:

* Task 11 -- write/retrieval round-trip, stable catalog ids, delete-by-database.
* Task 12 -- ``metadata_filter_format == "dict"`` contract, ``where`` filter
  forwarded to Vectorize ``where`` syntax, and the ``{"text", "metadata",
  "_distance"}`` hit shape.
* Task 13 -- Vectorize retrieval matches an independent brute-force cosine
  oracle on synthetic embeddings (recall preserved).

Run directly (``python auto_ontology/vdb/tests/test_vectorize_integration.py``)
or under pytest.
"""

from __future__ import annotations

import json
import math
import os
import random
import sys
import types
from unittest import mock

_REPO_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)
sys.path.insert(0, _REPO_ROOT)

from auto_ontology.utils.embedding import EmbedParams  # noqa: E402
from auto_ontology.utils.retriever import Retriever  # noqa: E402
from auto_ontology.vdb.vectorize import VectorizeVDB  # noqa: E402


# ---------------------------------------------------------------------------
# Fake Cloudflare client: in-memory Vectorize index with brute-force cosine k-NN.
# ---------------------------------------------------------------------------


def _cos_sim(a: list[float], b: list[float]) -> float | None:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return None
    return dot / (na * nb)


def _matches(metadata: dict, filt: dict | None) -> bool:
    """Apply the flat Vectorize filter syntax produced by ``_to_filter``."""
    if not filt:
        return True
    for col, cond in filt.items():
        val = metadata.get(col)
        if "$eq" in cond and val != cond["$eq"]:
            return False
        if "$in" in cond and val not in cond["$in"]:
            return False
    return True


class _FakeIndex:
    """In-memory Cloudflare Vectorize index."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.rows: dict[str, dict] = {}  # id -> {"vector", "metadata"}
        self.queries: list[dict] = []  # query kwargs, for assertions
        self.delete_batches: list[int] = []  # delete_by_ids payload sizes

    def upsert(self, body) -> None:
        # The real endpoint takes ndjson (bytes via the SDK's raw content
        # path): one JSON vector object per line, embedding under "values".
        if isinstance(body, bytes):
            body = body.decode("utf-8")
        for line in body.splitlines():
            if not line.strip():
                continue
            v = json.loads(line)
            self.rows[v["id"]] = {
                "vector": [float(x) for x in v["values"]],
                "metadata": dict(v.get("metadata") or {}),
            }

    def query(self, *, vector, top_k: int = 10, filter=None):
        q = [float(x) for x in vector]
        self.queries.append({"vector": q, "top_k": top_k, "filter": filter})
        q_norm = math.sqrt(sum(x * x for x in q))
        scored = []
        for rid, row in self.rows.items():
            if not _matches(row["metadata"], filter):
                continue
            # A zero-norm query has no cosine direction; rank all filtered
            # rows equally rather than skipping them.
            if q_norm == 0:
                score = 0.0
            else:
                s = _cos_sim(q, row["vector"])
                if s is None:
                    continue
                score = s
            scored.append((score, rid, row))
        scored.sort(key=lambda t: t[0], reverse=True)
        matches = [
            types.SimpleNamespace(id=rid, score=score, metadata=row["metadata"])
            for score, rid, row in scored[:top_k]
        ]
        return types.SimpleNamespace(count=len(matches), matches=matches)

    def delete(self) -> None:
        self.rows.clear()

    def delete_by_ids(self, ids) -> None:
        self.delete_batches.append(len(ids))
        for rid in ids:
            self.rows.pop(rid, None)

    def list_vectors(self):
        return types.SimpleNamespace(
            count=len(self.rows),
            is_truncated=False,
            total_count=len(self.rows),
            vectors=[types.SimpleNamespace(id=rid) for rid in self.rows],
            next_cursor=None,
        )


class _FakeMetadataIndexes:
    """``cf.vectorize.indexes.metadata_index`` (SDK 5.x)."""

    def __init__(self) -> None:
        self.created: list[dict] = []

    def create(self, index_name, *, account_id, index_type, property_name, **_kw):
        self.created.append(
            {
                "index_name": index_name,
                "index_type": index_type,
                "property_name": property_name,
            }
        )
        return types.SimpleNamespace()


class _FakeIndexes:
    """``cf.vectorize.indexes`` — every method takes ``account_id`` (SDK 5.x)."""

    def __init__(self) -> None:
        self._by_name: dict[str, _FakeIndex] = {}
        self.created: list[dict] = []
        self.metadata_index = _FakeMetadataIndexes()

    def get(self, index_name, *, account_id):
        if index_name not in self._by_name:
            raise KeyError(f"index {index_name} not found")  # SDK raises on 404
        return types.SimpleNamespace(name=index_name)

    def create(self, *, account_id, name, config):
        self._by_name[name] = _FakeIndex(name)
        self.created.append({"name": name, "config": config})
        return types.SimpleNamespace(name=name)

    def query(self, index_name, *, account_id, vector, top_k=10, filter=None, **_kw):
        return self._by_name[index_name].query(
            vector=vector, top_k=top_k, filter=filter
        )

    def upsert(self, index_name, *, account_id, body, **_kw):
        self._by_name[index_name].upsert(body)
        return types.SimpleNamespace(mutation_id="fake")

    def delete(self, index_name, *, account_id, **_kw):
        self._by_name.pop(index_name, None)
        return types.SimpleNamespace(mutation_id="fake")

    def delete_by_ids(self, index_name, *, account_id, ids, **_kw):
        self._by_name[index_name].delete_by_ids(ids)
        return types.SimpleNamespace(mutation_id="fake")

    def list_vectors(self, index_name, *, account_id, **_kw):
        return self._by_name[index_name].list_vectors()


class _FakeAccounts:
    def list(self):
        return [types.SimpleNamespace(id="acct-test")]


class _FakeCloudflare:
    def __init__(self) -> None:
        self.vectorize = types.SimpleNamespace(indexes=_FakeIndexes())
        self.accounts = _FakeAccounts()


def _vdb(client: _FakeCloudflare | None = None, **kwargs) -> VectorizeVDB:
    return VectorizeVDB(
        reset=False,
        collection_name="semantic_layer",
        dimension=kwargs.pop("dimension", 1024),
        metric="cosine",
    )


def _embedding(dim: int, seed: int) -> list[float]:
    rng = random.Random(seed)
    return [rng.gauss(0, 1) for _ in range(dim)]


def _record(dim: int, *, database_name, document_type, content, label, seed) -> dict:
    return {
        "document_type": document_type,
        "text": content,
        "metadata": {
            "embedding": _embedding(dim, seed),
            "database_name": database_name,
            "label": label,
            "content": content,
        },
    }


def _patch_client(client: _FakeCloudflare):
    return mock.patch.object(VectorizeVDB, "_client", return_value=client)


# ---------------------------------------------------------------------------
# Task 11 -- write/retrieval round-trip, stable catalog ids, delete-by-database
# ---------------------------------------------------------------------------


def test_write_retrieval_roundtrip():
    cf = _FakeCloudflare()
    with _patch_client(cf):
        vdb = _vdb(cf)
        vdb.create_index()
        written = vdb.write_to_index(
            [
                _record(
                    1024,
                    database_name="prod",
                    document_type="Term",
                    content="revenue by region",
                    label="Term",
                    seed=1,
                ),
                _record(
                    1024,
                    database_name="prod",
                    document_type="Term",
                    content="weather forecast",
                    label="Term",
                    seed=2,
                ),
            ]
        )
        assert written == 2

        hits = vdb.retrieval([_embedding(1024, 1)], top_k=2)[0]
        assert len(hits) == 2
        assert hits[0]["text"] == "revenue by region"  # self match ranks first
        assert hits[0]["_distance"] < 1e-6  # identical vector -> distance ~0
        assert hits[1]["_distance"] > hits[0]["_distance"]  # lower is closer


def test_catalog_id_is_stable_across_reembeds():
    cf = _FakeCloudflare()
    with _patch_client(cf):
        vdb = _vdb(cf)
        vdb.create_index()
        vdb.write_to_index(
            [
                _record(
                    1024,
                    database_name="prod",
                    document_type="Term",
                    content="revenue by region",
                    label="Term",
                    seed=1,
                )
            ]
        )
        # Re-embed the same catalog entry with a fresh embedding vector: the id
        # derives from stable metadata (database_name/document_type/content),
        # not the embedding, so it must overwrite, not duplicate.
        vdb.write_to_index(
            [
                _record(
                    1024,
                    database_name="prod",
                    document_type="Term",
                    content="revenue by region",
                    label="Term",
                    seed=99,
                )
            ]
        )
        idx = cf.vectorize.indexes._by_name["semantic_layer"]
        assert len(idx.rows) == 1


def test_delete_by_database_removes_only_that_database():
    cf = _FakeCloudflare()
    with _patch_client(cf):
        vdb = _vdb(cf)
        vdb.create_index()
        vdb.write_to_index(
            [
                _record(
                    1024,
                    database_name="prod",
                    document_type="Term",
                    content="revenue by region",
                    label="Term",
                    seed=1,
                ),
                _record(
                    1024,
                    database_name="dev",
                    document_type="Term",
                    content="weather forecast",
                    label="Term",
                    seed=2,
                ),
            ]
        )
        deleted = vdb.delete_by_database("prod")
        assert len(deleted) == 1
        idx = cf.vectorize.indexes._by_name["semantic_layer"]
        assert len(idx.rows) == 1  # dev remains

        hits = vdb.retrieval([_embedding(1024, 2)], top_k=5)[0]
        assert all(h["metadata"]["database_name"] == "dev" for h in hits)


def test_delete_by_database_multi_round_over_top_k_cap():
    # Vectorize rejects top_k > 100 (API error 40011), so enumeration is
    # capped at _COUNT_CAP per round; a match set larger than the cap must
    # be deleted across multiple rounds.
    from auto_ontology.vdb import vectorize as vdb_module

    orig_sleep = vdb_module._DELETE_PROPAGATION_SLEEP
    vdb_module._DELETE_PROPAGATION_SLEEP = 0.0
    try:
        cf = _FakeCloudflare()
        with _patch_client(cf):
            vdb = _vdb(cf)
            vdb.create_index()
            n = vdb_module._COUNT_CAP + 50
            vdb.write_to_index(
                [
                    _record(
                        1024,
                        database_name="big",
                        document_type="Term",
                        content=f"row {i}",
                        label="Term",
                        seed=i,
                    )
                    for i in range(n)
                ]
            )
            idx = cf.vectorize.indexes._by_name["semantic_layer"]
            assert len(idx.rows) == n
            deleted = vdb.delete_by_database("big")
            assert len(deleted) == n
            assert idx.rows == {}
            # Round 1 hits the cap exactly; round 2 covers the remainder.
            assert [q["top_k"] for q in idx.queries] == [
                vdb_module._COUNT_CAP,
                vdb_module._COUNT_CAP,
            ]
    finally:
        vdb_module._DELETE_PROPAGATION_SLEEP = orig_sleep


def test_delete_by_database_surfaces_query_failure():
    # A filtered enumeration failure must surface; a silent [] once masked
    # a real API error (top_k above the 100 cap) as "nothing to delete".
    cf = _FakeCloudflare()
    with _patch_client(cf):
        vdb = _vdb(cf)
        vdb.create_index()
        idx = cf.vectorize.indexes._by_name["semantic_layer"]

        def boom(**_kwargs):
            raise RuntimeError("40011: max top K is 100")

        idx.query = boom
        try:
            vdb.delete_by_database("prod")
        except RuntimeError:
            pass
        else:
            raise AssertionError("query failure was silently swallowed")


def test_delete_ids_batches_at_api_limit():
    # Vectorize rejects delete payloads above 100 ids (API error 40007),
    # so _delete_ids must split larger id lists into capped batches.
    cf = _FakeCloudflare()
    with _patch_client(cf):
        vdb = _vdb(cf)
        vdb.create_index()
        idx = cf.vectorize.indexes._by_name["semantic_layer"]
        ids = [f"vz-{i:032x}" for i in range(250)]
        ok = vdb._delete_ids(ids, "batched")
        assert ok == ids
        assert idx.delete_batches == [100, 100, 50]


# ---------------------------------------------------------------------------
# Task 12 -- filter contract, where forwarding, hit shape
# ---------------------------------------------------------------------------


def test_metadata_filter_format_is_dict():
    cf = _FakeCloudflare()
    with _patch_client(cf):
        vdb = _vdb(cf)
    assert vdb.metadata_filter_format == "dict"


def test_where_is_forwarded_as_vectorize_filter():
    cf = _FakeCloudflare()
    with _patch_client(cf):
        vdb = _vdb(cf)
        vdb.create_index()
        vdb.write_to_index(
            [
                _record(
                    1024,
                    database_name="prod",
                    document_type="Term",
                    content="revenue by region",
                    label="Term",
                    seed=1,
                ),
                _record(
                    1024,
                    database_name="dev",
                    document_type="Term",
                    content="weather forecast",
                    label="Term",
                    seed=2,
                ),
            ]
        )
        vdb.retrieval([_embedding(1024, 1)], top_k=5, where={"database_name": "prod"})
        sent = cf.vectorize.indexes._by_name["semantic_layer"].queries[-1]["filter"]
        assert sent == {"database_name": {"$eq": "prod"}}


def test_metadata_index_created_for_filterable_property():
    # Vectorize only filters on properties that have a metadata index; the
    # backend must create one for database_name before any write.
    cf = _FakeCloudflare()
    with _patch_client(cf):
        vdb = _vdb(cf)
        vdb.create_index()
        assert {
            "index_name": "semantic_layer",
            "index_type": "string",
            "property_name": "database_name",
        } in cf.vectorize.indexes.metadata_index.created


def test_list_where_becomes_vectorize_in():
    cf = _FakeCloudflare()
    with _patch_client(cf):
        vdb = _vdb(cf)
        vdb.create_index()
        vdb.write_to_index(
            [
                _record(
                    1024,
                    database_name="prod",
                    document_type="Term",
                    content="revenue by region",
                    label="Term",
                    seed=1,
                )
            ]
        )
        vdb.retrieval(
            [_embedding(1024, 1)], top_k=5, where={"label": ["Term", "Column"]}
        )
        sent = cf.vectorize.indexes._by_name["semantic_layer"].queries[-1]["filter"]
        assert sent == {"label": {"$in": ["Term", "Column"]}}


def test_hit_shape_matches_pgvector_contract():
    cf = _FakeCloudflare()
    with _patch_client(cf):
        vdb = _vdb(cf)
        vdb.create_index()
        vdb.write_to_index(
            [
                _record(
                    1024,
                    database_name="prod",
                    document_type="Term",
                    content="revenue by region",
                    label="Term",
                    seed=1,
                )
            ]
        )
        hits = vdb.retrieval([_embedding(1024, 1)], top_k=1)[0]
        assert len(hits) == 1
        hit = hits[0]
        assert set(hit.keys()) == {"text", "metadata", "_distance"}
        assert hit["text"] == "revenue by region"
        assert isinstance(hit["_distance"], float)


def test_retriever_forwards_where_to_vectorize():
    # Retriever embeds the query then forwards vdb_kwargs["where"] to the store.
    cf = _FakeCloudflare()
    fixed_vector = _embedding(1024, 7)

    def fake_embed(texts, *args, **kwargs):
        return [fixed_vector for _ in texts]

    with mock.patch("auto_ontology.utils.retriever.embed_texts", fake_embed):
        with _patch_client(cf):
            vdb = _vdb(cf)
            vdb.create_index()
            vdb.write_to_index(
                [
                    _record(
                        1024,
                        database_name="prod",
                        document_type="Term",
                        content="revenue by region",
                        label="Term",
                        seed=1,
                    )
                ]
            )
            params = EmbedParams(
                embed_invoke_url="http://unused", model_name="m", api_key="k"
            )
            rev = Retriever(vdb, params)
            hits = rev.query(
                "revenue by region",
                top_k=1,
                vdb_kwargs={"where": {"database_name": "prod"}},
            )
            assert len(hits) == 1
            assert hits[0]["text"] == "revenue by region"
            sent = cf.vectorize.indexes._by_name["semantic_layer"].queries[-1]["filter"]
            assert sent == {"database_name": {"$eq": "prod"}}


# ---------------------------------------------------------------------------
# Task 13 -- Vectorize retrieval matches a brute-force cosine oracle
# ---------------------------------------------------------------------------


def _brute_force_top1(docs: list[list[float]], query: list[float]) -> int:
    best_i, best_s = 0, None
    for i, d in enumerate(docs):
        s = _cos_sim(query, d)
        if s is None:
            continue
        if best_s is None or s > best_s:
            best_s, best_i = s, i
    return best_i


def test_recall_matches_brute_force_oracle():
    # Synthetic corpus where each query is a noisy copy of one doc; the true
    # nearest neighbor is known. VectorizeVDB (fake client) must recover the
    # same top-1 as an independent brute-force cosine oracle -> recall
    # preserved through the Vectorize path.
    dim = 256
    n_docs = 12
    rng = random.Random(1234)
    docs = [[rng.gauss(0, 1) for _ in range(dim)] for _ in range(n_docs)]

    cf = _FakeCloudflare()
    with _patch_client(cf):
        vdb = _vdb(cf, dimension=dim)
        vdb.create_index()
        recs = [
            _record(
                dim,
                database_name="prod",
                document_type="Term",
                content=f"doc {i}",
                label="Term",
                seed=1000 + i,
            )
            for i in range(n_docs)
        ]
        for i, rec in enumerate(recs):
            rec["metadata"]["embedding"] = docs[i]  # known corpus vectors
        vdb.write_to_index(recs)

        for i in range(n_docs):
            query = [d + rng.gauss(0, 0.15) for d in docs[i]]
            vz_hits = vdb.retrieval([query], top_k=1)[0]
            assert vz_hits[0]["text"] == f"doc {i}"
            assert _brute_force_top1(docs, query) == i


def test_retrieval_resolves_existing_index_without_prior_write():
    # A fresh, read-only VDB (e.g. built by get_data_vdb for a Retriever)
    # must query an index that already exists in Cloudflare, with no
    # create_index/write_to_index call in this process.
    cf = _FakeCloudflare()
    cf.vectorize.indexes.create(
        account_id="acct-test", name="semantic_layer", config={}
    )
    cf.vectorize.indexes._by_name["semantic_layer"].upsert(
        b'{"id": "vz-x", "values": [0.0],'
        b' "metadata": {"content": "hi", "database_name": "prod"}}'
    )
    with _patch_client(cf):
        vdb = _vdb(cf)  # never calls create_index / write_to_index
        hits = vdb.retrieval([[0.0]], top_k=1)[0]
        assert hits[0]["text"] == "hi"
        assert hits[0]["metadata"]["database_name"] == "prod"

    # Missing index -> empty results, no crash, nothing created.
    cf2 = _FakeCloudflare()
    with _patch_client(cf2):
        vdb2 = _vdb(cf2)
        assert vdb2.retrieval([[0.0]], top_k=1) == [[]]
        assert cf2.vectorize.indexes.created == []


def _run():
    tests = [
        test_write_retrieval_roundtrip,
        test_catalog_id_is_stable_across_reembeds,
        test_delete_by_database_removes_only_that_database,
        test_delete_by_database_multi_round_over_top_k_cap,
        test_delete_by_database_surfaces_query_failure,
        test_delete_ids_batches_at_api_limit,
        test_metadata_filter_format_is_dict,
        test_where_is_forwarded_as_vectorize_filter,
        test_list_where_becomes_vectorize_in,
        test_hit_shape_matches_pgvector_contract,
        test_retriever_forwards_where_to_vectorize,
        test_recall_matches_brute_force_oracle,
        test_retrieval_resolves_existing_index_without_prior_write,
    ]
    for t in tests:
        t()
        print(f"ok  {t.__name__}")
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    _run()
