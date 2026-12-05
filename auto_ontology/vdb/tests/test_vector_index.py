# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES.
# All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The collection's HNSW index must actually be reachable from the store's query.

Nothing fails when it isn't: the same rows come back, in the same order, just
slowly. Measured on 51,200 rows the difference was 175ms versus 0.36ms, and the
only place it shows up is a latency graph. So the assertion is on the *plan*.

The column is plain ``vector`` and the index a plain HNSW index, because the
embedder's 1024 dimensions (``EmbedParams.dimensions``) fit under pgvector's
2000-dimension HNSW cap for ``vector``. The former ``halfvec`` workaround is
gone -- see ``PostgresVDB._create_vector_index`` for the history of why it
existed and why it no longer applies.

``enable_seqscan = off`` makes the check independent of table size -- at the few
rows a fixture holds Postgres would prefer a sequential scan either way, and the
test would prove nothing.
"""

from __future__ import annotations

import uuid

import psycopg
import pytest

from auto_ontology.infra.postgres import get_postgres_connection_string
from auto_ontology.utils.embedding import _EMBED_DIMENSIONS as _DIMENSIONS


@pytest.fixture
def collection():
    """A collection shaped like the one ``init_vectorstore_table`` creates."""
    name = f"probe_{uuid.uuid4().hex[:8]}"
    try:
        conn = psycopg.connect(get_postgres_connection_string(), connect_timeout=3)
    except Exception as exc:  # noqa: BLE001 -- no database, nothing to assert
        pytest.skip(f"postgres not reachable: {exc}")

    with conn:
        with conn.cursor() as cur:
            cur.execute("CREATE EXTENSION IF NOT EXISTS vector")
            cur.execute("CREATE SCHEMA IF NOT EXISTS vdb")
            cur.execute(
                f"CREATE TABLE vdb.{name} ("
                "  langchain_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),"
                "  content text,"
                f" embedding vector({_DIMENSIONS}),"
                "  database_name varchar(100),"
                "  label varchar(100),"
                "  langchain_metadata jsonb)"
            )
        conn.commit()
    try:
        yield name
    finally:
        with psycopg.connect(get_postgres_connection_string()) as cleanup:
            with cleanup.cursor() as cur:
                cur.execute(f"DROP TABLE IF EXISTS vdb.{name}")
            cleanup.commit()


def _index_the_collection(name: str) -> None:
    """What ``PostgresVDB._create_vector_index`` does, against *name*."""
    with psycopg.connect(get_postgres_connection_string()) as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"CREATE INDEX IF NOT EXISTS ix_hnsw_{name}_embedding "
                f"ON vdb.{name} USING hnsw (embedding vector_cosine_ops)"
            )
        conn.commit()


def _plan(name: str) -> str:
    """The plan for the query ``PGVectorStore`` writes: a vector-typed parameter."""
    vector = "[" + ",".join("0.1" for _ in range(_DIMENSIONS)) + "]"
    with psycopg.connect(get_postgres_connection_string()) as conn:
        with conn.cursor() as cur:
            cur.execute("SET enable_seqscan = off")
            cur.execute(
                f"EXPLAIN SELECT langchain_id FROM vdb.{name} "
                f"ORDER BY embedding <=> '{vector}'::vector({_DIMENSIONS}) LIMIT 5"
            )
            return "\n".join(row[0] for row in cur.fetchall())


def test_search_uses_the_index(collection) -> None:
    """The store's own query shape has to reach it, not just some query."""
    assert "Index Scan" not in _plan(collection), "indexed before being indexed"
    _index_the_collection(collection)
    plan = _plan(collection)
    assert "Index Scan" in plan, f"the search fell back to a scan:\n{plan}"
    assert f"ix_hnsw_{collection}_embedding" in plan
