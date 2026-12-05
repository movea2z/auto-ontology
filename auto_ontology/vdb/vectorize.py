# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES.
# All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Cloudflare Vectorize backend for the data and semantic layers.

Implements the same :class:`~auto_ontology.vdb.base.VDBBackend` contract as
:class:`auto_ontology.vdb.postgres.PostgresVDB`, so the pgvector -> Vectorize
migration is a config switch (``AUTO_ONTOLOGY_VDB_BACKEND=vectorize``) rather
than a rewrite. Every caller keeps using ``get_data_vdb()`` /
``get_semantic_vdb()`` / :class:`auto_ontology.utils.retriever.Retriever`.

Differences from pgvector that callers must know:

* **No HNSW to maintain.** Vectorize stores float32 vectors and runs its own
  indexed search. The pgvector path now stores the same float32 vectors at the
  same 1024 dimensions too (its ``halfvec`` workaround died with the model's
  2048-dim output), so the difference is operational, not precision.
* **``score`` is similarity, not distance.** Vectorize returns a similarity
  score (higher = closer) for cosine. We expose ``_distance = 1 - score`` so the
  ``{"text", "metadata", "_distance"}`` shape and "lower is closer" semantics
  match pgvector. **Validate recall against the pgvector baseline** after cutover.
* **No conditional bulk delete.** Vectorize deletes by id only, so
  :meth:`delete_by_database` enumerates matching ids with a filtered query in
  rounds (Vectorize caps query ``top_k`` at 100) and deletes them in batches.
  :meth:`delete_all` counts
  via ``list_vectors`` then recreates the index (delete + create) —
  authoritative for emptiness.
* **Ids must be supplied.** pgvector assigned row ids; Vectorize keys on the id
  we give it. We use ``metadata["id"]`` when present, else a deterministic hash
  of ``(database_name, document_type, text)`` so deletes stay stable.

The Cloudflare account is resolved from ``CLOUDFLARE_ACCOUNT_ID`` or, failing
that, the first account visible to the API token.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from typing import Any, Optional

from auto_ontology.vdb.base import VDBBackend, _extract, _flatten

logger = logging.getLogger(__name__)

_DATABASE_METADATA_COLUMN = "database_name"
_LABEL_METADATA_COLUMN = "label"
# delete_by_database's id enumeration is a filtered query, and Vectorize
# rejects query top_k above 100 (API error 40011), so each enumeration round
# sees at most _COUNT_CAP ids; larger match sets need several delete rounds.
_COUNT_CAP = 100
# Vectorize rejects delete payloads with more than 100 ids (API error
# 40007), so deletion batches are capped at 100.
_DELETE_BATCH = 100
# Deletes propagate lazily (observed ~60-90 s), so a capped round waits this
# long before re-querying; otherwise not-yet-propagated deletes would keep
# occupying the capped result window and hide the remaining rows.
_DELETE_PROPAGATION_SLEEP = 90.0
# Bound on enumeration rounds: at most _DELETE_MAX_ROUNDS * _COUNT_CAP ids
# deleted per delete_by_database call.
_DELETE_MAX_ROUNDS = 20


class VectorizeVDB(VDBBackend):
    """Vector store backed by Cloudflare Vectorize."""

    def __init__(
        self,
        *,
        reset: bool = False,
        collection_name: str = "data_objects_layer",
        index_name: Optional[str] = None,
        dimension: int = 1024,
        metric: str = "cosine",
        account_id: Optional[str] = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.collection_name = collection_name
        self.index_name = index_name or collection_name
        self.dimension = dimension
        self.metric = metric
        self._account_id = account_id
        self._resolved = False  # index existence resolved on first touch

        database_name = kwargs.get("database_name")
        if database_name and reset:
            ids = self.delete_by_database(database_name)
            logger.info(
                "VectorizeVDB.delete_by_database: deleted %d rows for database %s",
                len(ids),
                database_name,
            )

    # ------------------------------------------------------------------
    # Client / account / index lifecycle
    # ------------------------------------------------------------------

    def _client(self):
        try:
            from cloudflare import Cloudflare
        except ImportError as e:  # pragma: no cover - depends on runtime
            raise RuntimeError(
                "The 'cloudflare' SDK is required for the vectorize backend "
                "(uv add --optional vectorize cloudflare, then run with "
                "--extra vectorize). Set AUTO_ONTOLOGY_VDB_BACKEND=postgres "
                "to use the pgvector backend instead."
            ) from e
        token = os.environ.get("CLOUDFLARE_API_TOKEN") or os.environ.get("CF_API_TOKEN")
        if not token:
            raise RuntimeError(
                "CLOUDFLARE_API_TOKEN (or CF_API_TOKEN) is required for VectorizeVDB."
            )
        return Cloudflare(api_token=token)

    def _resolve_account_id(self, cf) -> str:
        """Account id from ctor arg, env, or the first account the token sees."""
        if self._account_id:
            return self._account_id
        env_account = os.environ.get("CLOUDFLARE_ACCOUNT_ID")
        if env_account:
            self._account_id = env_account
            return env_account
        for account in cf.accounts.list():
            self._account_id = account.id
            return account.id
        raise RuntimeError(
            "No Cloudflare account is visible to this API token; set "
            "CLOUDFLARE_ACCOUNT_ID explicitly."
        )

    def _resolve_or_create(self, cf, account_id: str) -> None:
        """Create the index under ``index_name`` if it does not exist yet."""
        indexes = cf.vectorize.indexes
        try:
            found = indexes.get(self.index_name, account_id=account_id)
        except Exception:
            found = None  # 404 (or transport hiccup): treat as missing
        if found is not None:
            return
        logger.info(
            "VectorizeVDB: index %r not found; creating (dim=%d, metric=%s)",
            self.index_name,
            self.dimension,
            self.metric,
        )
        indexes.create(
            account_id=account_id,
            name=self.index_name,
            config={"dimensions": self.dimension, "metric": self.metric},
        )

    def _ensure_metadata_indexes(self, cf, account_id: str) -> None:
        """Filtering on a non-namespace metadata property requires a Vectorize
        metadata index for that property, created before the vectors are
        inserted; vectors upserted earlier are not covered and must be
        re-upserted after the index exists."""
        try:
            cf.vectorize.indexes.metadata_index.create(
                self.index_name,
                account_id=account_id,
                index_type="string",
                property_name=_DATABASE_METADATA_COLUMN,
            )
        except Exception:
            logger.debug(
                "VectorizeVDB: metadata index on %s not created (may already exist)",
                _DATABASE_METADATA_COLUMN,
                exc_info=True,
            )

    def _ensure_index(self) -> None:
        if self._resolved:
            return
        cf = self._client()
        account_id = self._resolve_account_id(cf)
        self._resolve_or_create(cf, account_id)
        self._ensure_metadata_indexes(cf, account_id)
        self._resolved = True

    def _resolve_existing(self) -> bool:
        """Read-path resolution: True iff the index already exists.

        Unlike :meth:`_ensure_index` this never creates anything — a read
        query must not mutate Cloudflare state. The result is cached; a
        failed lookup leaves ``_resolved`` False and the next call retries.
        """
        if self._resolved:
            return True
        try:
            cf = self._client()
            account_id = self._resolve_account_id(cf)
            found = cf.vectorize.indexes.get(self.index_name, account_id=account_id)
            self._resolved = found is not None
        except Exception:
            self._resolved = False
        return self._resolved

    def create_index(self, **kwargs: Any) -> str:
        self._ensure_index()
        return self.collection_name

    # ------------------------------------------------------------------
    # Read / write
    # ------------------------------------------------------------------

    def write_to_index(
        self, records: list, batch_size: int = 500, **kwargs: Any
    ) -> int:
        vectors = []
        skipped = 0
        for record in _flatten(records):
            extracted = _extract(record)
            if extracted is None:
                skipped += 1
                continue
            text, doc_metadata, embedding = extracted
            # Guarantee the text is retrievable as hit["text"]. In the real
            # flow records.py already sets metadata["content"], so setdefault
            # leaves it untouched; this only covers synthetic text-less rows.
            doc_metadata.setdefault("content", text)
            vectors.append(
                {
                    "id": doc_metadata.get("id") or _id_for(doc_metadata),
                    "values": [float(x) for x in embedding],
                    "metadata": doc_metadata,
                }
            )

        if not vectors:
            logger.info(
                "VectorizeVDB.write_to_index: no rows to insert (skipped %d)", skipped
            )
            return 0

        self._ensure_index()
        cf = self._client()
        account_id = self._resolve_account_id(cf)
        indexes = cf.vectorize.indexes
        inserted = 0
        for start in range(0, len(vectors), batch_size):
            chunk = vectors[start : start + batch_size]
            # The Vectorize REST upsert endpoint takes ndjson, not a JSON array,
            # and only parses it when Content-Type is application/x-ndjson
            # (otherwise: 400/40023). The SDK JSON-encodes str bodies, so pass
            # bytes — forwarded as raw content — plus the explicit header.
            ndjson = "\n".join(json.dumps(v) for v in chunk).encode("utf-8")
            indexes.upsert(
                self.index_name,
                account_id=account_id,
                body=ndjson,
                extra_headers={"Content-Type": "application/x-ndjson"},
            )
            inserted += len(chunk)

        logger.info(
            "VectorizeVDB.write_to_index: inserted %d rows into %s (skipped %d)",
            inserted,
            self.collection_name,
            skipped,
        )
        return inserted

    def delete_by_database(self, database_name: str) -> list[str]:
        """Delete every vector belonging to one logical database.

        Enumeration is a filtered vector query and Vectorize caps ``top_k``
        at 100 (API error 40011), so matches are deleted in rounds: each
        round queries up to ``_COUNT_CAP`` ids and deletes them. A round
        returning fewer than the cap means the full match set was covered.
        A capped round sleeps ``_DELETE_PROPAGATION_SLEEP`` before
        re-querying so not-yet-propagated deletes do not hide the remaining
        rows. Returns the ids successfully submitted for deletion.
        """
        self._ensure_index()
        cond = {_DATABASE_METADATA_COLUMN: {"$eq": database_name}}
        deleted: list[str] = []
        seen: set[str] = set()
        stale_retries = 0
        capped = False
        for _round in range(_DELETE_MAX_ROUNDS):
            raw = self._query_ids(cond)
            ids = [i for i in raw if i not in seen]
            if not ids:
                if raw and capped and stale_retries < 2:
                    # Stale read: deleted rows may still occupy the capped
                    # window; wait for propagation and retry the query.
                    stale_retries += 1
                    time.sleep(_DELETE_PROPAGATION_SLEEP)
                    continue
                break
            stale_retries = 0
            seen.update(ids)
            deleted.extend(self._delete_ids(ids, database_name))
            capped = len(raw) >= _COUNT_CAP
            if not capped:
                break  # full match set covered this round
            logger.warning(
                "VectorizeVDB.delete_by_database: %s matched >= %d vectors "
                "(top_k cap); deleting in further rounds",
                database_name,
                _COUNT_CAP,
            )
            time.sleep(_DELETE_PROPAGATION_SLEEP)
        logger.info(
            "VectorizeVDB.delete_by_database: deleted ~%d rows for database %s",
            len(deleted),
            database_name,
        )
        return deleted

    def _delete_ids(self, ids: list[str], database_name: str) -> list[str]:
        """Submit ids for deletion in bounded batches; return submitted ones."""
        cf = self._client()
        account_id = self._resolve_account_id(cf)
        ok: list[str] = []
        for start in range(0, len(ids), _DELETE_BATCH):
            batch = ids[start : start + _DELETE_BATCH]
            try:
                cf.vectorize.indexes.delete_by_ids(
                    self.index_name, account_id=account_id, ids=batch
                )
                ok.extend(batch)
            except Exception:
                logger.warning(
                    "VectorizeVDB.delete_by_database: delete_by_ids failed for %s",
                    database_name,
                    exc_info=True,
                )
        return ok

    def delete_all(self) -> int:
        # Best-effort count via list_vectors, then recreate.
        cf = self._client()
        account_id = self._resolve_account_id(cf)
        count = 0
        try:
            res = cf.vectorize.indexes.list_vectors(
                self.index_name, account_id=account_id
            )
            count = int(getattr(res, "total_count", 0) or 0)
        except Exception:
            logger.debug("VectorizeVDB.delete_all: list_vectors failed", exc_info=True)
        try:
            cf.vectorize.indexes.delete(self.index_name, account_id=account_id)
        except Exception:
            logger.warning(
                "VectorizeVDB.delete_all: index deletion failed; recreating by name",
                exc_info=True,
            )
            self._resolve_or_create(cf, account_id)
        self._resolved = False
        logger.info(
            "VectorizeVDB.delete_all: recreated %s (~%d rows)",
            self.collection_name,
            count,
        )
        return count

    def delete_by_id(self, node_id: str) -> int:
        self._ensure_index()
        cf = self._client()
        account_id = self._resolve_account_id(cf)
        try:
            cf.vectorize.indexes.delete_by_ids(
                self.index_name, account_id=account_id, ids=[node_id]
            )
            return 1
        except Exception as e:
            status = getattr(e, "status", None)
            if status == 404:
                return 0
            logger.warning(
                "VectorizeVDB.delete_by_id: delete %s failed", node_id, exc_info=True
            )
            return 0

    def retrieval(
        self, queries: list, top_k: int = 10, **kwargs: Any
    ) -> list[list[dict]]:
        if not self._resolve_existing():
            # Index does not exist yet (read path before any write) -> empty,
            # like pgvector.
            return [[] for _ in queries]

        where = _to_filter(kwargs.get("where"))
        cf = self._client()
        account_id = self._resolve_account_id(cf)
        indexes = cf.vectorize.indexes
        results: list[list[dict]] = []
        for query in queries:
            query_kwargs: dict[str, Any] = {
                "vector": query,
                "top_k": top_k,
                "return_metadata": "all",
            }
            if where:
                query_kwargs["filter"] = where
            try:
                res = indexes.query(
                    self.index_name, account_id=account_id, **query_kwargs
                )
                matches = getattr(res, "matches", None) or []
                results.append(
                    [
                        {
                            "text": (getattr(m, "metadata", None) or {}).get(
                                "content", ""
                            ),
                            "metadata": getattr(m, "metadata", None) or {},
                            # Vectorize score is similarity; invert to distance so
                            # "lower is closer" matches pgvector cosine_ops.
                            "_distance": 1.0 - float(getattr(m, "score", None) or 0.0),
                        }
                        for m in matches
                    ]
                )
            except Exception as e:
                logger.error("VectorizeVDB.retrieval: %s", e)
                return [[] for _ in queries]
        return results

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _query_ids(
        self, conditions: Optional[dict], top_k: int = _COUNT_CAP
    ) -> list[str]:
        """Id list for a filter (Vectorize has no listing API); raises on failure."""
        try:
            cf = self._client()
            account_id = self._resolve_account_id(cf)
            query_kwargs: dict[str, Any] = {
                # Vectorize pre-filters on metadata, so the probe vector only
                # needs to be non-zero (cosine is undefined at the origin);
                # the filter decides membership, not the ranking.
                "vector": [0.01] * self.dimension,
                "top_k": top_k,
            }
            if conditions:
                query_kwargs["filter"] = conditions
            res = cf.vectorize.indexes.query(
                self.index_name, account_id=account_id, **query_kwargs
            )
            return [
                m.id
                for m in (getattr(res, "matches", None) or [])
                if getattr(m, "id", None)
            ]
        except Exception:
            # Loud on purpose: a silent [] here once masked a real API error
            # (top_k above the 100 cap) as "nothing matched".
            logger.warning(
                "VectorizeVDB._query_ids: filtered id enumeration failed",
                exc_info=True,
            )
            raise

    def close(self) -> None:
        # The Cloudflare SDK is stateless per call; nothing to dispose.
        self._resolved = False


def _id_for(metadata: dict) -> str:
    """Deterministic id from stable fields so deletes stay stable across runs."""
    key = "|".join(
        str(metadata.get(k, ""))
        for k in (_DATABASE_METADATA_COLUMN, "document_type", "content")
    )
    return "vz-" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:32]


def _to_filter(where: Optional[dict]) -> Optional[dict]:
    """Flat ``{column: value | [values]}`` -> Vectorize filter syntax.

    Vectorize requires ``$``-prefixed operators (``$eq``, ``$in``); bare
    ``eq`` is rejected with 400/40030 "Empty metadata filter supplied".
    Filtering a property only works once a metadata index exists for it
    (see :meth:`VectorizeVDB._ensure_metadata_indexes`).
    """
    if not where:
        return None
    out = {}
    for col, val in where.items():
        out[col] = {"$in": val} if isinstance(val, list) else {"$eq": val}
    return out
