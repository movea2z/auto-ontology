// SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES.
// All rights reserved.
// SPDX-License-Identifier: Apache-2.0

// Health probe for the `onto` Postgres via Hyperdrive. Verifies the whole
// Hyperdrive→Access-tunnel→origin path in one query.

import { Client } from "pg";

const QUERY = `
  SELECT
    current_database()                                        AS db,
    current_user                                              AS usr,
    split_part(version(), ' ', 2)                             AS pg_version,
    (SELECT version_num FROM alembic_version)                 AS alembic_head,
    (SELECT count(*) FROM information_schema.tables
      WHERE table_schema = 'public' AND table_type = 'BASE TABLE') AS tables,
    (SELECT count(*) FROM pg_extension WHERE extname = 'vector')   AS pgvector
`;

export default {
  async fetch(_request: Request, env: { HYPERDRIVE: { connectionString: string } }): Promise<Response> {
    const client = new Client({ connectionString: env.HYPERDRIVE.connectionString });
    try {
      await client.connect();
      const result = await client.query(QUERY);
      return Response.json(result.rows[0]);
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      return Response.json({ error: message }, { status: 502 });
    } finally {
      await client.end().catch(() => undefined);
    }
  },
} satisfies ExportedHandler;