# Task Plan — Cloudflare Rewrite

Status as of 2026-12-05.

## Phase 0 — Decisions & procurement
- [ ] 1. Procure managed PostgreSQL (Aurora) — done (available); **superseded 2026-12-05**: self-hosted PG 18.6 `onto` behind Cloudflare Access tunnel + Hyperdrive config `onto`
- [ ] 2. Lock agent-runtime decision: Container + DO — done (recommended)
- [ ] 3. Container lifecycle policy: override `sleepAfter` for HITL; Hyperdrive `max_age` strategy — done (prototype)
- [x] 4. Vectorize dimension fit — **DONE 2026-12-05**: 1,024-dim Matryoshka truncation (`EmbedParams.dimensions`, `c4d9670c`); pgvector store aligned (plain `vector(1024)` + HNSW `vector_cosine_ops`, `halfvec` workaround removed, consistency test added). Live probe DONE: opencode Go embeddings (`qwen3-embedding-8b`) return 1,024-dim unit-norm vectors; 171 pagila rows embedded + ingested into live Vectorize `data_objects_layer`.

## Phase 1 — Storage layer
- [x] 6. Model containment natively (ltree / WITH RECURSIVE) — satisfied by existing parent-FK + ON DELETE CASCADE schema; no porting needed
- Provisioning moved to Phase 7.

## Phase 2 — Catalog graph migration
- [ ] 8. SQLAlchemy Core schema + Alembic on Postgres — DONE
- [x] 9. vdb provider interface + re-embed — interface DONE; re-embed run live 2026-12-05 (171 pagila rows → Vectorize `data_objects_layer`; deterministic text-derived IDs; embedding API drifts ~0.3% cos between runs, so stored vectors — not fresh embeds — are recall ground truth)
- [x] 11. Implement compatible embedding strategy; run `compile_semantic_layer` + data-layer ingest; verify catalog IDs and deletion against live Vectorize API — strategy resolved (1,024-dim); live data ingest DONE 2026-12-05 (171/171 rows; IDs, metadata indexes, filters verified); **deletion round-trip DONE 2026-12-05** — two Vectorize API limits fixed: query `top_k` max **100** (error 40011; `_COUNT_CAP` was 1000, every listing query raised and was silently swallowed → `delete_by_database` returned `[]`) and `delete_by_ids` max **100 ids** (error 40007; `_DELETE_BATCH` was 500); multi-round delete loop added; live proof: 2 probe rows written, `delete_by_database` returned both ids, probe count 2→0 and `total_count` 173→171; **semantic compile DONE 2026-12-05** — `run_semantic_compilation("pagila")` EXIT=0 in 832s: 26/26 tables, 26 terms + 121 column attributes, 17 semantic FK edges, 0 SqlAttributes, 0 bridge tables; Vectorize `semantic_layer` verified 147/147 pagila vectors by full `get_by_ids` scan (matches store). 2 of 26 FK-suggest calls hit the intermittent guided_json 400 (`category_rollup`, `nicer_but_slower_film_list` — both views); degraded to empty suggestions, catalog FK edges unaffected; accepted as known degradation.
- [x] 12. Integration-validate switch: Retriever against Vectorize with live DB; confirm `metadata_filter_format = "dict"` → Vectorize `where`-filter contract — DONE 2026-12-05: live `Retriever` reports backend `VectorizeVDB` / dict format; unfiltered, scalar (`$eq`), list (`$in`), and negative (`nonexistent-db`) filters all behave correctly against the live pagila corpus
- [x] 13. Recall comparison: Vectorize float32 vs pgvector baseline — DONE 2026-12-05, **re-run after the `nvidia/nemotron-3.5-embed-8b` (1024-dim) switch**: both backends re-ingested with the identical 171-row pagila corpus (pg read via psycopg from `vdb.data_objects_layer`; vz via `list_vectors`→`get_by_ids`); 23 queries = 3 real-text (embedded once, `input_type="query"`) + 20 noisy (stored vector + 0.1×unit-Gaussian, seed 42); per-backend NumPy brute-force cosine oracle over each backend's OWN stored vectors; **recall@1/@3/@5/@10 = 1.0000 on BOTH backends; top-1 agreement 23/23**. (Old `qwen3-embedding-8b` run scored @3 = 0.9855 on vz — one rank swap; nemotron is strictly better.)

## Phase 3 — Agent runtime (Container + DO)
- [ ] 10. Package FastAPI + LangGraph into Docker image — prototype done
- [ ] 11. Gateway prototype: per-user DO starts Python Container, streams responses — prototype done; deployed 2026-12-05 (v`3ca8fcac`), Tier-1 smoke 4/4 PASS; Tier-2 e2e OPEN (container→DB gap)
- [ ] 12. Frontend Worker authenticates users, supplies gateway secret + trusted user ID; gateway verifies secret, forwards SSO subject tokens — prototype done; secret provisioning DONE 2026-12-05 (gateway + frontend Workers)
- [ ] 13. Wire LLM/embedding calls to Workers AI or keep OpenAI/Kumo via egress — prototype done; deployed validation OPEN

## Phase 4 — Frontend (App Router → Cloudflare via vinext)
- [ ] 14. vinext build toolchain — DONE, verified (tsc + vite build)
- [x] 15. Frontend data routes restored (acronyms, analytics, conversations, custom-prompts, configurations/*) — restored; **deployed verification DONE 2026-12-05**: unauthenticated `/` → 307 `/login`, all 5 data routes → 401; authenticated (curl Better Auth sign-in `/api/auth/sign-in/email`, session cookie) all 5 routes → 200 with valid payloads
- [ ] 16. Authentication and storage — Better Auth + Prisma via HYPERDRIVE binding; disable Hyperdrive query caching; per-invocation Prisma clients; separate Cloudflare Prisma client. First-admin bootstrap DONE 2026-12-05 (seeded directly against `onto`; Worker has no admin env bindings). Deployed connectivity VERIFIED 2026-12-05: sign-in 200 via Hyperdrive → tunnel → `onto` (Aurora N/A). D1 migration deferred
- [ ] 17. Agent streaming (SSE) — prototype: chat Route Handlers forward via `frontend/lib/containerProxy.ts`; runtime streaming/cancellation/e2e auth OPEN

## Phase 5 — Ingestion (event-driven, no daemons)
- [ ] 16. Replace `IntervalScheduler` daemons with Cron → Worker → Queue → Container bridge — not started
- [ ] 17. Native connectors (pyhive, snowflake, databricks, trino) in ingestion container image; ETL: fetch → R2, embed (Workers AI or in-container), vectors → Vectorize, metadata → Postgres — not started

## Phase 6 — Verify & cut over
- [ ] 18. Test agent streaming + HITL across 10-min inactivity boundary; confirm state survives container restart — not started
- [ ] 19. Catalog read-after-write freshness tests under Hyperdrive TTLs; retrieval-recall vs pgvector baseline (1,024-dim float32 on both sides) — recall baseline DONE 2026-12-05 (Phase 2 task 13); freshness tests not started

## Phase 7 — Deployment (go-live)
- [x] 1. Provision Hyperdrive (task 5) — DONE 2026-12-05: config `onto` (`b28912b5…`, origin `onto-db.movea2z.com` via Access tunnel, caching disabled); bound as `HYPERDRIVE` on frontend Worker; sign-in verified end-to-end via Hyperdrive → tunnel → `onto`
- [x] 2. Provision two Vectorize indexes (1,024-dim, cosine) — DONE 2026-12-05: `data_objects_layer`, `semantic_layer` via `workers/provision-vectorize.sh`
- [x] 3. Provision D1/KV — KV namespace `auto-ontology-vinext-cache` (`1686796e…`) created + wired via `CLOUDFLARE_KV_CACHE_ID` in `cloudflare.config.ts`; R2 skipped (no code refs until Phase 5)
- [x] 4. Inject Cloudflare Secrets — gateway `CLOUDFLARE_AGENT_SECRET` done; frontend `AUTH_SECRET`/`APP_URL`/`AGENT_GATEWAY_URL`/`CLOUDFLARE_AGENT_SECRET` via `cf deploy --secrets-file` (new-Worker bootstrap); `CONTAINER_ENV_SECRETS` + `CONTAINER_ENABLE_INTERNET` already in `workers/wrangler.toml`
- [~] 5. Deploy Worker gateway + smoke — gateway deployed (v`3ca8fcac`), Tier-1 smoke 4/4 PASS; Tier-2 e2e OPEN (container→DB gap); frontend deployed (v`ff09ccd5`), routes + sign-in verified
- [x] 6. Re-embed into Vectorize; recall comparison vs pgvector baseline — DONE 2026-12-05: 171 rows embedded + ingested (1,024-dim cosine); recall gate passed (Phase 2 task 13 numbers)
- [ ] 7. Rollout with rollback (task 20) — not started
