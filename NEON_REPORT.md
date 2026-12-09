# NEON Report — Thread Search Off Main Thread (bead `mk-cst68.4`)

## What changed and why

Thread search (`GET /api/v1/threads/search`) previously ran the FTS5 query in `listThreadSearchMatchRows` synchronously on the server's main thread, causing multi-second event-loop stalls during cold SQLite page reads on large databases.

1. **Content-free slow-search telemetry (`apps/server/src/services/threads/thread-search.ts`, `packages/db/src/data/threads.ts`):**
   - Added `(SELECT COUNT(*) FROM all_token_segments) AS allTokenSegmentCount` to the thread-search match query (cheaply reading the already-materialized CTE via a non-correlated scalar subquery) and an optional `onStats` callback on `searchThreadsWithPendingInteractionState`.
   - Added `executeThreadSearch` which logs one structured `logger.info(fields, "Slow thread search")` record when a completed search takes `>= 250 ms`.
   - Logged fields are strictly content-free: `durationMs`, `thresholdMs`, `tokenCount`, `shortestTokenLength`, `longestTokenLength`, `allTokenSegmentCount`, `resultCount`, `totalMatchCount`, and `execution` (`"worker"` or `"main"`). No query text, tokens, snippets, or thread IDs are logged.
   - Added unit tests in `apps/server/test/services/threads/thread-search.test.ts` verifying threshold behaviour, both `"main"` and `"worker"` execution tags, and that the serialized log entry contains none of the query text, tokens, snippets, or thread IDs.

2. **Short-prefix query-cost case (`packages/db/scripts/query-costs/threads-cases.ts`):**
   - Added a `"short prefix"` variant of `searchThreadsWithPendingInteractionState` querying `"te"` against the seeded fixture using the default 250 ms CPU ceiling.
   - **Seed limitation:** The seeded `threads-cases-seed.ts` fixture was not inflated beyond existing cases. Its default harness run loads an in-memory ~10,000-thread fixture with a narrow repeating synthetic vocabulary (~60 words, so `"te"*` only matches `test`/`tests` with zero disk I/O), which is too small and lacks the term fan-out and cold page-read I/O needed to reproduce the 9–12.7 s production stalls (78–83% off-CPU page reads on a ~16 GB DB). Running `pnpm --filter @bb/db check:query-costs -- --db <copy.sqlite>` against a production-sized database copy will exercise `"te"` directly against real FTS5 data.

3. **Off-main-thread FTS search worker (`packages/db/src/thread-search-worker.ts`, `packages/db/src/data/threads.ts`, `packages/db/src/index.ts`, `apps/server/src/routes/threads/base.ts`, `apps/server/src/types.ts`, `apps/server/src/start-server.ts`, `apps/server/test/helpers/test-app.ts`):**
   - Extracted `buildThreadSearchMatchRowsSql` and pure `prepareThreadSearchQuery` in `packages/db/src/data/threads.ts` using `SQLiteSyncDialect.sqlToQuery` so the main thread builds the exact SQL string and bound parameters while `listThreadSearchMatchRows` retains its function name (preserving the existing `query-plan-allowlist.ts` entry and avoiding any new exported query functions in `packages/db/src/data/`).
   - Implemented `createThreadSearchWorker` and `searchThreadsOffMainThread` following `packages/db/src/wal-checkpointer.ts`: inline `node:worker_threads` script requiring the resolved `better-sqlite3` driver path, opening a dedicated read-only connection (`readonly: true, fileMustExist: true`) with `busy_timeout = 5000`.
   - Lifecycle: lazy start on first file-backed search; automatic delayed restart (`10_000 ms`) after an unexpected post-ready crash (no spin-restart if startup fails before ready); clean `stop()` called alongside `walCheckpointer.stop()` in `apps/server/src/start-server.ts` and `apps/server/test/helpers/test-app.ts`.
   - Concurrency & cancellation: one worker, at most one query in flight in the worker, and at most one waiting next query. Newer searches immediately supersede older in-flight or queued searches, and superseded/aborted requests return HTTP 200 with the empty `ThreadSearchResponse` shape (`{ active: { total: 0, results: [] }, archived: { total: 0, results: [] } }`).
   - Fallback: in-memory databases, startup failures, worker crashes/cooldowns, and worker query errors fall back cleanly to the existing synchronous main-thread path.
   - Confirmed `typedRoutes<PublicApiSchema>`'s `get(...)` already accepts async handlers (used across `apps/server/src/routes/system.ts`, `files.ts`, and `threads/data.ts`), and converted `routes.search` in `apps/server/src/routes/threads/base.ts` to async.
   - Kept search ranking, matching, snippets, highlights, token handling, and minimum query length unchanged; hydration (`hydrateThreadSearchGroup`) remains on the main thread.
   - Added worker lifecycle, fallback, crash/restart, superseding, and `AbortSignal` tests in `packages/db/test/thread-search-worker.test.ts` and async route tests in `apps/server/test/services/threads/thread-search.test.ts`.

## Test commands and status

Shell execution and installed workspace dependencies (`node_modules` and sibling workspace packages such as `@bb/config` and `@bb/server-contract`) were not available in this checkout, so **no tests, typechecks, or query-cost scripts were run**. The owning thread should run the following commands in the full repository:

- `pnpm --filter @bb/db test test/data/thread-search.test.ts test/thread-search-worker.test.ts`
- `pnpm --filter @bb/server test test/services/threads/thread-search.test.ts` (plus existing threads route tests)
- `pnpm --filter @bb/db check:query-costs`
- `pnpm --filter @bb/db typecheck`
- `pnpm --filter @bb/server typecheck`
- `pnpm --filter @bb/db check:query-plan-report` (via full query-plan report workflow, verifying `listThreadSearchMatchRows` allowlist entry and no new untested query functions)

## What could not be done

- Running `vitest`, `typecheck` (`tsrs --noEmit`), `lint:type-aware`, and `check:query-costs` (no shell access / partial checkout without `node_modules`).
- Measuring actual CPU/wall-clock timing of the `"te"` short-prefix case on a production-sized database copy.

## Open questions

1. **Superseded response convention:** Superseded requests currently return `200` with `{ active: { total: 0, results: [] }, archived: { total: 0, results: [] } }` (the existing `408 request_cancelled` convention in `online-rpc.ts` is only for client-aborted RPCs, whereas server-superseded searches may arrive before the client aborts). Confirm this matches client expectations in `@bb/app`.
2. **`allTokenSegmentCount` on zero-result searches:** Because `allTokenSegmentCount` is projected from `(SELECT COUNT(*) FROM all_token_segments)` on returned rows, it is `null` when a search matches segments only on hidden/deleted threads (0 returned rows). If slow zero-result searches ever show up in telemetry, a separate `SELECT COUNT(*) FROM thread_search_segments_fts WHERE ...` could be considered only when needed, though it would double FTS work.
3. **Worker `cache_size` / `mmap_size` tuning:** The read-only worker connection currently uses SQLite defaults plus `busy_timeout = 5000` to avoid duplicating the main connection's 256 MiB cache. Once live telemetry from `"Slow thread search"` is collected, check whether giving the search worker a modest cache or `mmap_size` improves repeated typeahead latency.
