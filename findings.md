# Findings — Cloudflare Rewrite

## Phase 0 — Decisions & procurement
- Aurora available; Container + DO recommended; sleepAfter override + Hyperdrive max_age strategy set.
- **Strategy selected (2026-12-05):** 1,024-dim Matryoshka truncation (`EmbedParams.dimensions`, `c4d9670c`) fits Vectorize's 1,536 cap and pgvector's 2,000-dim plain-`vector` HNSW cap. pgvector store aligned: plain `vector(1024)` + HNSW `vector_cosine_ops` (`halfvec` workaround removed); `PostgresVDB.vector_size` now defaults to `_EMBED_DIMENSIONS` (was hardcoded 2048 — 1024-dim inserts would have failed) with a consistency test pinning drift. Cosine supported by both backends. Live endpoint probe of `dimensions=1024` pending a valid `EMBED_API_KEY` (placeholder → HTTP 403).

## Phase 1 — Storage layer
- `vdb/base.py`, `vdb/vectorize.py`, `vdb/postgres.py`, `vdb/__init__.py`, `infra/aurora.py`, `infra/postgres.py`, `vdb/tests/test_backend_abstraction.py` — committed.
- `get_vdb()` switches PostgresVDB ↔ VectorizeVDB via `AUTO_ONTOLOGY_VDB_BACKEND` (default postgres).
- Containment satisfied by existing parent-FK + ON DELETE CASCADE schema; no porting needed.

## Phase 2 — Catalog graph migration
- Task 8 DONE: `auto_ontology/dal/schema.py` is SQLAlchemy Core, `catalog_` prefix, text uuid ids, parent-FK containment.
- Task 9 interface DONE: `Retriever` and `dal/reset.py` build stores via `get_data_vdb()`/`get_semantic_vdb()`; `SemanticEmbedder` bound to `get_semantic_vdb()`; `compile_semantic_layer` calls `embedder.vdb.create_index()`.
- Tasks 11–13 remaining; strategy resolved (1,024-dim), pending live Vectorize provisioning (Phase 7).

## Phase 3 — Agent runtime
- `workers/src/agent-gateway.ts`: authenticates frontend-server requests via `CLOUDFLARE_AGENT_SECRET`, routes by trusted user ID to `AgentDo`.
- `workers/src/agent-do.ts`: per-user DO starts Python Container, streams responses without buffering.
- `workers/src/auth.ts`: identity + gateway-auth contract; `INTERNAL_USER_HEADER`, `GATEWAY_SECRET_HEADER`.
- `workers/wrangler.toml`: `auto-ontology-agent-gateway`, `AgentDo` class, `durable_object` scheduling policy, `../Dockerfile`, `CONTAINER_INSTANCE_TYPE=standard-1`, `AGENT_PORT=3001`, `CONTAINER_ENABLE_INTERNET=true`.
- Deployed validation OPEN.

## Phase 4 — Frontend (vinext)
- `frontend/vite.config.ts`: vinext RSC+SSR build, Cloudflare plugin, KV cache adapter, images optimizer, SVGR, alias `@/lib/prisma` → `./lib/prisma-worker.ts`.
- `frontend/cloudflare.config.ts`: Worker `auto-ontology`, entrypoint `vinext/server/fetch-handler`, `compatibilityDate: 2026-11-11`, `nodejs_compat`, assets + `VINEXT_KV_CACHE`/`IMAGES`/`AUTH_SECRET`/`APP_URL`/`HYPERDRIVE`/`AGENT_GATEWAY_URL`/`CLOUDFLARE_AGENT_SECRET` bindings.
- `frontend/lib/prisma-worker.ts`: `getPrisma()` creates PrismaClient via `PrismaPg` adapter with `schema: 'frontend'`, using `HYPERDRIVE.connectionString` from `cloudflare:workers` env.
- `frontend/lib/prisma.ts`: local Prisma client (Postgres, `frontend` schema).
- `frontend/lib/containerProxy.ts`: `forwardToContainer()` resolves `AGENT_GATEWAY_URL` (required on Workers; local default `127.0.0.1:3001`); `SSE_RESPONSE_HEADERS` centralized.
- `frontend/auth/better-auth-core.ts`: shared Better Auth config (Prisma adapter, admin/sso/apiKey/mcp plugins).
- `frontend/auth/auth.ts`: `getAuth()` → `createAuth(getPrisma())`.
- `frontend/app/api/chat/completions/route.ts`: forwards to gateway via `forwardToContainer`; SSE headers centralized.
- `frontend/app/api/health/route.ts`: liveness probe (Postgres check).
- 13 routes touch `prisma.` directly: acronyms, analytics, conversations, custom-prompts, configurations/*, health, sso-providers.
- Verified: `tsc --noEmit` and `vite build` (`build:vinext`) exit 0.
- Deployed verification 2026-12-05: Worker live (`ff09ccd5`), `/` + `/login` + `/api/auth/get-session` 200, email sign-in 200 `role:"admin"` via Hyperdrive → tunnel → `onto`. Data routes + agent streaming e2e still OPEN.

## Phase 5 — Ingestion
- Not started. `IntervalScheduler` daemons → Cron → Worker → Queue → Container bridge.

## Phase 6 — Verify & cut over
- Not started.

## Phase 7 — Deployment (go-live, 2026-12-05)
- **Gateway**: `auto-ontology-agent-gateway` v`3ca8fcac` deployed; container image built/pushed; DO `AgentDo`; `CLOUDFLARE_AGENT_SECRET` set; Tier-1 smoke 4/4. Blocker fixed: `target_instance_percentage` removed from `workers/wrangler.toml` (wrangler 4.168 rejects it for DO-managed Containers).
- **Vectorize**: `data_objects_layer` + `semantic_layer` (1,024-dim, cosine) live. **KV**: `auto-ontology-vinext-cache` (`1686796e…`) wired via required `CLOUDFLARE_KV_CACHE_ID` env in `frontend/cloudflare.config.ts` (vinext generates the binding without an id → deploy fails without it).
- **Frontend**: `https://auto-ontology.sandeep-goje.workers.dev` v`ff09ccd5` deployed; `CREATE SCHEMA frontend` + `prisma db push` on `onto`; bootstrap admin seeded directly (Worker lacks `AUTO_ONTOLOGY_ADMIN_*` bindings → `instrumentation.ts` seeding is a no-op in prod). `/`, `/login`, `/api/auth/get-session` 200; email sign-in 200 `role:"admin"` → Hyperdrive → tunnel → `onto` proven.
- **Gotcha (new-Worker bootstrap)**: `vinext-cloudflare deploy` runs `cf deploy --prebuilt` with no `--secrets-file` passthrough; `cf deploy` refuses a brand-new Worker whose required secrets are unset (chicken-and-egg). Workaround: build once via the wrapper, then `cf deploy --prebuilt --secrets-file <dotenv>` directly (secrets persist on the script; later `pnpm deploy:vinext` runs fine).
- **Open**: Tier-2 agent e2e — container gets raw env only, Hyperdrive is Workers-only, `onto-db.movea2z.com` is Access HTTP-front (443 only) → no raw PG TCP from container; expected FAIL until cloudflared sidecar or equivalent.

## Infra — onto Postgres + Access tunnel + Hyperdrive (2026-12-05)
- New Postgres: self-hosted **PostgreSQL 18.6** (Ubuntu), DB `onto`, on `beast-01-web` — this machine **is** the tunnel origin. Alembic applied to head `99d4d343dd0b` (7 revisions `c778a7d94c20 → 99d4d343dd0b`); 35 base tables + 1 view in `public` (`information_schema.tables` counts the view → 36); `pg_trgm` present; **no pgvector** (PG18 needs `postgresql-18-pgvector`, apt candidate 0.8.1-2, sudo required).
- `.env` re-pointed twice: first `POSTGRES_*` → `127.0.0.1:5433/onto/onto` (direct), then user-approved repoint to `127.0.0.1:15433` (tunnel; backup `/tmp/env.bak-repoint-*`). Tradeoff: local dev/alembic/tests depend on the `onto-db-tunnel` bg process. Tunnel listener at `127.0.0.1:15433`.
- Tunnel recipe (verified): `TUNNEL_SERVICE_TOKEN_ID=<client_id> TUNNEL_SERVICE_TOKEN_SECRET=<secret> cloudflared access tcp --hostname onto-db.movea2z.com --url 127.0.0.1:15433`. Direct psql to the hostname does not work (Access HTTP front, 443 only; `curl /` → 403). No token → `websocket: bad handshake`. Creds staged `/tmp/onto_access.env` (0600); env vars, not CLI flags, keep the secret out of `ps`.
- Access tokens (account `27ee4e2b…`): `onto-hyperdrive` (`6f65d5c8-…`, secret write-only, policy `2cfcc68d-…` pins its id) + `onto-local` (`a7eb5e48-1421-4612-b216-1fc50db88799`, created 2026-12-05, expires 2027-12-05, policy `6d558ccb-…`, `non_identity`). API facts: service-token **create returns `client_secret` exactly once**; `rotate` sub-endpoint returns it (immediate invalidation); PUT supports `client_secret_version` + `previous_client_secret_expires_at` (grace-period rotation). Endpoint paths: `/accounts/{id}/hyperdrive/configs` (not `/configurations`), `/accounts/{id}/access/service_tokens` (not `/access/tokens`), policies at `/accounts/{id}/access/apps/{id}/policies`.
- Hyperdrive: config `onto` (`b28912b58c8a4178ab04292935e32aa0`) — origin `onto-db.movea2z.com/onto`, user `onto`, `access_client_id` = onto-hyperdrive token, limit 60, caching disabled. Untouched by the tunnel work (additive token+policy).
- Probe worker `onto-db-probe` (`onto-db-probe.sandeep-goje.workers.dev`): was deleted (404 / error 1042, absent from script list); **recreated 2026-12-05 from scratch** — original source not in repo or any recorded session. New project at `workers/probe/` (wrangler.toml: Hyperdrive binding `HYPERDRIVE` = `b28912b5…`, `nodejs_compat`; `src/index.ts`: `pg` `Client` on `env.HYPERDRIVE.connectionString`, single query returning db/usr/pg_version/alembic_head/tables/pgvector, 502 JSON on error). Deployed via `CLOUDFLARE_API_TOKEN="$(/home/sgoje/.omp/bin/cf-token.sh)" npx wrangler deploy` (cf-CLI OAuth token as bearer; avoids interactive login). Version `2ead7f96-cb02-4efc-b6bb-7fd1403ac814`; verified response `{"db":"onto","usr":"onto","pg_version":"18.6","alembic_head":"99d4d343dd0b","tables":"35","pgvector":"0"}` — confirms Hyperdrive→Access→tunnel→PG18 path live end-to-end and pgvector still absent.
- `semantic_fk` PoolTimeout (pre-existing full-suite failure) root cause: `.env` `CONNECTION_STRINGS` demo DSN `postgresql://user:***@localhost:5432/wideworldimporters` → docker pg17 `FATAL: password authentication failed for user "user"` → 30s pool retry → `PoolTimeout`. Docker pg17 has databases `postgres, auto_ontology, sutomu_staging` only — that connector can never work locally. Environmental, not a code defect.
