# Progress — Cloudflare Rewrite

## 2026-12-05

### Done
- Phase 0 task 4: **dimension strategy resolved and verified offline** — 1,024-dim Matryoshka truncation (`_EMBED_DIMENSIONS = 1024`, `EmbedParams.dimensions`, Vectorize index default 1024). Live endpoint probe still blocked on a valid `EMBED_API_KEY` (placeholder → HTTP 403); re-embed happens at first ingest (Phase 5).
- Fixed pgvector consistency bug from `c4d9670c`: `PostgresVDB.vector_size` was hardcoded 2048 → now defaults to `_EMBED_DIMENSIONS` via lazy import (top-level would cycle), plus a new consistency test pinning drift.
- Dropped the `halfvec` workaround: plain `vector(1024)` + `USING hnsw (embedding vector_cosine_ops)`. halfvec only existed for pgvector's 2,000-dim HNSW cap at 2048 dims; at 1024 it is dead weight and a lossy baseline would let the Vectorize switch pass on baseline degradation. Measured 175ms vs 0.36ms @51,200 rows for the old ALTER path.
- Test dims tied to production (`_EMBED_DIMENSIONS`) in `test_records.py`, `test_vector_index.py` (rewritten: plain-vector fixture + `enable_seqscan = off` + Index-Scan assertion); `test_embedding.py` body assertion updated.
- Hermetic fix for `test_connection_string_prefers_aurora` (env install/restore) — adjacent pre-existing bug, same file.
- Verification: targeted run `auto_ontology/vdb/tests` + embedding tests → **82 passed, 0 skipped** (zero skips = Postgres-backed tests really ran; empirical proof of `vector(1024)` + plain HNSW + Index Scan on local pg17). Full backend gate: 20 failed / 2465 passed / 145 skipped — **all 20 failures pre-existing**, proven by stash-and-rerun on clean HEAD (18× kumo `ModuleNotFoundError: kumo_relational_client`, 1× semantic_fk `PoolTimeout`, 1× licensing SPDX headers on untouched files). Ruff check + format clean on all touched files.
- Plan docs updated: `CLOUDFLARE-REWRITE-PLAN.md` (phase status, task 4/11–13, Phase 7 provisioning), `task_plan.md`, `findings.md`.
- New Postgres `onto` provisioned + migrated: PG 18.6 (host-installed; this machine is the tunnel origin), Alembic head `99d4d343dd0b` (7 revisions), 35 tables + 1 view, `pg_trgm`. `.env` `POSTGRES_*` initially pointed at `127.0.0.1:5433/onto` (direct; backup `/tmp/env.bak-*`), later repointed to `15433` (tunnel — see next bullet).
- **Cloudflare tunnel route verified** (user request): Access service token `onto-local` + `non_identity` policy on the `onto-db` app; `cloudflared access tcp --hostname onto-db.movea2z.com --url 127.0.0.1:15433` (bg service `onto-db-tunnel`; creds via `TUNNEL_SERVICE_TOKEN_*` env vars, staged `/tmp/onto_access.env` mode 600, kept out of `ps`). Verified through the tunnel: psql **and** the app path (SQLAlchemy `get_engine()` → PG 18.6 / `onto` / alembic head). Negative test: no token → `websocket: bad handshake` (Access enforced). **`.env` repointed `5433` → `15433`** (user-approved; backup `/tmp/env.bak-repoint-*`) — local dev/alembic/tests now depend on the `onto-db-tunnel` bg process staying up.
- Hyperdrive untouched (additive approach): config `onto` (`b28912b5…`) unmodified; `onto-hyperdrive` token last_seen 07:08:58Z. Probe worker `onto-db-probe` had been deleted (404 / error 1042); **recreated from scratch under `workers/probe/`** (original source unrecoverable — not in repo or session history) and redeployed via wrangler with the cf-CLI OAuth token: version `2ead7f96-cb02-4efc-b6bb-7fd1403ac814`, live JSON `{"db":"onto","usr":"onto","pg_version":"18.6","alembic_head":"99d4d343dd0b","tables":"35","pgvector":"0"}`. Redeploy: `cd workers/probe && CLOUDFLARE_API_TOKEN="$(/home/sgoje/.omp/bin/cf-token.sh)" npx wrangler deploy`.
- `semantic_fk` PoolTimeout root-caused (pre-existing, environmental, out of scope): `.env` `CONNECTION_STRINGS` demo DSN → docker pg17 `FATAL: password authentication failed for user "user"` → 30s pool retry → `PoolTimeout`; the `wideworldimporters` DB does not exist in docker pg17.
- Cleared stale `POSTGRES_*` shell exports (`postgres`/`change-me`) polluting the persistent bash session and test runs.
- **Task-4 work committed** (user-approved): `96626a2016` feat(vdb): 1024-dim Matryoshka embeddings (10 files, excludes `omp-linux-x64`); `9161975b09` feat(workers): onto-db-probe Worker (4 files, `node_modules` gitignored).
- **Phase 7 go-live — gateway deployed**: `auto-ontology-agent-gateway` version `3ca8fcac-abcf-475a-b004-5bbb0bf94996` (container image built + pushed from repo-root Dockerfile; DO `AgentDo` created). Blocker fixed: removed `target_instance_percentage = 25` from `workers/wrangler.toml` (wrangler 4.168 rejects instance targeting for DO-managed Containers). `CLOUDFLARE_AGENT_SECRET` set via stdin pipe (value in `/tmp/onto_agent_secret`, 0600). Tier-1 smoke **4/4 PASS** (`/health` 200; no-auth / bad-secret / no-identity → 401). Tier-2 e2e skipped — container→DB path is a known gap (see Blocked).
- **Vectorize provisioned**: `data_objects_layer` + `semantic_layer` (1,024-dim, cosine) via `workers/provision-vectorize.sh`.
- **KV provisioned + wired**: namespace `auto-ontology-vinext-cache` (`1686796e198d4907a2f811ff087f018c`); `frontend/cloudflare.config.ts` now requires `CLOUDFLARE_KV_CACHE_ID` env (mirrors `CLOUDFLARE_HYPERDRIVE_ID`) and binds `VINEXT_KV_CACHE` with the id — vinext generates the binding without an id and wrangler deploy fails without one.
- **Frontend deployed**: `CREATE SCHEMA frontend` + `prisma db push` against `onto` (tunnel). Bootstrap admin seeded directly (throwaway script mirroring `auth/seed-admin.ts`; email `sandeep.goje@gmail.com`, password `/tmp/onto_admin_password` 0600) — the Worker has no `AUTO_ONTOLOGY_ADMIN_*` bindings, so `instrumentation.ts` seeding is a no-op in production. First `vinext-cloudflare deploy` failed: brand-new Worker + required secrets → `cf deploy` refuses (wrapper has no `--secrets-file` passthrough). Workaround: `cf deploy --prebuilt --secrets-file` with dotenv file `/tmp/onto_frontend_secrets` (0600: `AUTH_SECRET`, `APP_URL`, `AGENT_GATEWAY_URL`, `CLOUDFLARE_AGENT_SECRET`). Deployed `https://auto-ontology.sandeep-goje.workers.dev` version `ff09ccd5-8d21-465b-8ffb-667921c4a0bb`; bindings KV + Hyperdrive + 4 secrets.
- **Deployed verification**: `/` 200, `/login` 200, `/api/auth/get-session` 200; **email sign-in 200 with `role: "admin"`** — proves Worker → Hyperdrive → Access tunnel → `onto` end-to-end (closes the "deployed connectivity unverified" gap for `onto`; Aurora N/A).

### Blocked
- Task 4 live probe: needs a valid `EMBED_API_KEY` (current placeholder → 403).
- Phase 2 tasks 11–13: Vectorize indexes now live; still blocked on a valid `EMBED_API_KEY` (placeholder → 403) and ingested data (re-embed happens at first ingest).
- **Frontend Tier-2 agent e2e (container → `onto`)**: container receives raw env only; Hyperdrive is Workers-only and `onto-db.movea2z.com` is Access HTTP-front (443 only) — no raw PG TCP from the container. e2e expected FAIL until a cloudflared sidecar or equivalent lands (out of current scope).
- Phase 3/4 deployed validation: OPEN.
- pgvector on `onto`: PG18 has no `vector` extension; `postgresql-18-pgvector` (0.8.1-2) is in apt but needs sudo. User action: `sudo apt install postgresql-18-pgvector` + `CREATE EXTENSION vector`. Until then the vdb path (`init_vectorstore_table`, `test_vector_index.py`) cannot run against `onto`.

### Next steps
1. User: install pgvector on `onto` (`sudo apt install postgresql-18-pgvector` + `CREATE EXTENSION vector`) → run `test_vector_index.py` against it.
2. Obtain valid `EMBED_API_KEY` → live-probe `dimensions=1024`, close task 4; re-embed at first ingest (Phase 5).
3. Phase 2 tasks 11–13 unblocked on the Vectorize side; Phase 3/4 deployed validation: gateway Tier-1 ✓, frontend sign-in ✓, agent e2e OPEN (container→DB gap).
4. Keep `onto-db-tunnel` alive across reboots (systemd unit recommended; `/tmp` creds don't survive).
5. Copy `/tmp/onto_admin_password`, `/tmp/onto_agent_secret`, `/tmp/onto_auth_secret` into a password manager before `/tmp` is cleared.

## 2026-11-24

### Done
- Phase 0: tasks 1–3 done; task 4 BLOCKED (Vectorize 1,536 max vs 2,048 embed).
- Phase 1: prototype done (vdb/infra committed); task 6 satisfied by existing schema.
- Phase 2: task 8 DONE; task 9 interface DONE; tasks 11–13 remaining (blocked on task 4).
- Phase 3: prototype done (gateway + DO committed); deployed validation OPEN.
- Phase 4: task 14 DONE (tsc + vite build verified); task 15 restored (deployed verification OPEN); task 16 OPEN; task 17 prototype.
- Phase 5: not started.
- Phase 6: not started.
- Phase 7: not started.

### In progress
- Phase 4: deployed verification (task 15/16/17) — OPEN.

### Blocked
- Phase 0 task 4: Vectorize dimension fit — cutover blocked.
- Phase 2 tasks 11–13: blocked on task 4.
- Phase 3/4 deployed validation: OPEN.

### Next steps
1. Phase 4: deployed verification (task 15/16/17) — run Workers preview + smoke test.
2. Phase 0 task 4: select compatible embedding strategy; validate; re-embed.
3. Phase 2 tasks 11–13: implement embedding strategy; integration-validate switch; recall comparison.
4. Phase 7: provision Hyperdrive, Vectorize, R2, D1/KV; inject secrets; deploy; smoke test; rollout.
