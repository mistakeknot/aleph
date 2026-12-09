import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  createConnection,
  createProject,
  createThread,
  createThreadSearchWorker,
  migrate,
  noopNotifier,
  upsertHost,
  upsertThreadSearchSegments,
  type DbConnection,
  type ThreadSearchWorker,
} from "@bb/db";
import { createMigratedConnection } from "@bb/db/testing";
import {
  publicApiRoutes,
  type ThreadSearchResponse,
} from "@bb/server-contract";
import { describe, expect, it, vi } from "vitest";
import {
  executeThreadSearch,
  SLOW_THREAD_SEARCH_LOG_THRESHOLD_MS,
  type SlowThreadSearchLogFields,
  threadSearchFailure,
} from "../../../src/services/threads/thread-search.js";
import type { ServerLogger } from "../../../src/types.js";
import { testLogger, withTestHarness } from "../../helpers/test-app.js";

function failingDatabase(): DbConnection {
  return new Proxy({} as DbConnection, {
    get() {
      throw Object.assign(new Error("disk I/O error reading secretneedle"), {
        code: "SQLITE_IOERR",
      });
    },
  });
}

interface CapturedInfoLog {
  fields: SlowThreadSearchLogFields;
  message: string;
}

function createCapturingLogger(): {
  infoLogs: CapturedInfoLog[];
  logger: ServerLogger;
} {
  const infoLogs: CapturedInfoLog[] = [];
  const logger = {
    debug(): void {},
    error(): void {},
    info(fields: unknown, message?: string): void {
      infoLogs.push({
        fields: fields as SlowThreadSearchLogFields,
        message: message ?? "",
      });
    },
    warn(): void {},
  } as unknown as ServerLogger;
  return { infoLogs, logger };
}

function seedProject(db: DbConnection): string {
  const host = upsertHost(db, noopNotifier, { name: "search-telemetry-host" });
  const { project } = createProject(db, noopNotifier, {
    name: "search-telemetry-project",
    source: { type: "local_path", hostId: host.id, path: "/tmp/search-srv" },
  });
  return project.id;
}

function createSteppedClock(stepMs: number): () => number {
  let calls = 0;
  return () => {
    const value = calls === 0 ? 1_000 : 1_000 + stepMs;
    calls += 1;
    return value;
  };
}

describe("executeThreadSearch telemetry and execution", () => {
  it("logs content-free telemetry when a main-thread search meets the 250 ms threshold", async () => {
    const db = createMigratedConnection();
    const { infoLogs, logger } = createCapturingLogger();
    try {
      const projectId = seedProject(db);
      const thread = createThread(db, noopNotifier, {
        projectId,
        providerId: "codex",
        title: "Sensitive title header",
      });
      const secretSnippet = "private snippet payload with xq and secretneedle";
      upsertThreadSearchSegments(db, {
        segments: [
          {
            threadId: thread.id,
            sourceKind: "user_message",
            sourceKey: "event:1",
            sourceSeq: 1,
            text: secretSnippet,
          },
        ],
      });

      const query = "xq secretneedle";
      const search = await executeThreadSearch(
        { db, logger },
        {
          limitPerGroup: 20,
          now: createSteppedClock(312.46),
          query,
        },
      );

      expect(search.cancelled).toBe(false);
      expect(search.execution).toBe("main");
      expect(search.results.active.results).toHaveLength(1);
      expect(infoLogs).toHaveLength(1);

      const entry = infoLogs[0];
      expect(entry?.message).toBe("Slow thread search");
      expect(entry?.fields).toEqual({
        allTokenSegmentCount: 1,
        durationMs: 312.5,
        execution: "main",
        longestTokenLength: 12,
        resultCount: 1,
        shortestTokenLength: 2,
        thresholdMs: SLOW_THREAD_SEARCH_LOG_THRESHOLD_MS,
        tokenCount: 2,
        totalMatchCount: 1,
      });

      const serialized = JSON.stringify(entry);
      expect(serialized).not.toContain(query);
      expect(serialized).not.toContain("xq");
      expect(serialized).not.toContain("secretneedle");
      expect(serialized).not.toContain("Sensitive title header");
      expect(serialized).not.toContain(secretSnippet);
      expect(serialized).not.toContain(thread.id);
    } finally {
      db.$client.close();
    }
  });

  it("counts response building in the measured search duration", async () => {
    const db = createMigratedConnection();
    const { infoLogs, logger } = createCapturingLogger();
    try {
      const projectId = seedProject(db);
      createThread(db, noopNotifier, {
        projectId,
        providerId: "codex",
        title: "Timed response needle",
      });
      const steps: string[] = [];
      const search = await executeThreadSearch(
        { db, logger },
        {
          buildResponse: (results) => {
            steps.push("build");
            return results.active.total;
          },
          limitPerGroup: 20,
          now: () => {
            steps.push("clock");
            return steps.length === 1 ? 0 : 400;
          },
          query: "timed response",
        },
      );

      expect(steps).toEqual(["clock", "build", "clock"]);
      expect(search.response).toBe(1);
      expect(infoLogs[0]?.fields).toMatchObject({ durationMs: 400 });
    } finally {
      db.$client.close();
    }
  });

  it("does not log searches faster than 250 ms", async () => {
    const db = createMigratedConnection();
    const { infoLogs, logger } = createCapturingLogger();
    try {
      const projectId = seedProject(db);
      createThread(db, noopNotifier, {
        projectId,
        providerId: "codex",
        title: "Fast search needle",
      });

      await executeThreadSearch(
        { db, logger },
        {
          limitPerGroup: 20,
          now: createSteppedClock(SLOW_THREAD_SEARCH_LOG_THRESHOLD_MS - 0.1),
          query: "fast search",
        },
      );

      expect(infoLogs).toEqual([]);
    } finally {
      db.$client.close();
    }
  });

  it("logs worker execution without query content for file-backed databases", async () => {
    const dir = mkdtempSync(join(tmpdir(), "bb-server-thread-search-"));
    const db = createConnection(join(dir, "bb.db"));
    const { infoLogs, logger } = createCapturingLogger();
    const worker = createThreadSearchWorker({ logger });
    try {
      migrate(db);
      const projectId = seedProject(db);
      const thread = createThread(db, noopNotifier, {
        projectId,
        providerId: "codex",
        title: "Zxonly confidentialtopic",
      });

      const query = "zx confidentialtopic";
      const search = await executeThreadSearch(
        { db, logger, threadSearchWorker: worker },
        {
          limitPerGroup: 20,
          now: createSteppedClock(300),
          query,
        },
      );

      expect(search.cancelled).toBe(false);
      expect(search.execution).toBe("worker");
      expect(infoLogs).toHaveLength(1);
      expect(infoLogs[0]?.fields).toMatchObject({
        allTokenSegmentCount: 1,
        durationMs: 300,
        execution: "worker",
        longestTokenLength: 17,
        resultCount: 1,
        shortestTokenLength: 2,
        tokenCount: 2,
        totalMatchCount: 1,
      });
      const serialized = JSON.stringify(infoLogs[0]);
      expect(serialized).not.toContain(query);
      expect(serialized).not.toContain("zx");
      expect(serialized).not.toContain("confidentialtopic");
      expect(serialized).not.toContain("Zxonly");
      expect(serialized).not.toContain(thread.id);
    } finally {
      await worker.stop();
      if (db.$client.open) db.$client.close();
      rmSync(dir, { force: true, recursive: true });
    }
  });

  it("serves thread search asynchronously and turns busy or stopping searches away with a retryable 503", async () => {
    await withTestHarness(async (harness) => {
      const projectId = seedProject(harness.db);
      const thread = createThread(harness.db, noopNotifier, {
        projectId,
        providerId: "codex",
        title: "Async route search needle",
      });
      const searchPath = `/api/v1${publicApiRoutes.threads.search.path}`;
      const searchUrl = `${searchPath}?query=${encodeURIComponent("async route")}`;

      const okResponse = await harness.app.request(searchUrl);
      expect(okResponse.status).toBe(200);
      const okBody = (await okResponse.json()) as ThreadSearchResponse;
      expect(okBody.active.total).toBe(1);
      expect(okBody.active.results.map((entry) => entry.thread.id)).toEqual([
        thread.id,
      ]);

      const originalWorker = harness.deps.threadSearchWorker;
      try {
        for (const [kind, code] of [
          ["busy", "thread_search_busy"],
          ["shutdown", "server_shutting_down"],
        ] as const) {
          harness.deps.threadSearchWorker = {
            query: () => Promise.resolve({ kind }),
            stop: () => Promise.resolve(),
          } satisfies ThreadSearchWorker;
          const response = await harness.app.request(searchUrl);
          expect(response.status).toBe(503);
          expect(await response.json()).toMatchObject({
            code,
            retryable: true,
          });
        }

        harness.deps.threadSearchWorker = {
          query: () => Promise.resolve({ kind: "unavailable" }),
          stop: () => Promise.resolve(),
        } satisfies ThreadSearchWorker;
        const fallbackResponse = await harness.app.request(searchUrl);
        expect(fallbackResponse.status).toBe(200);
        expect(await fallbackResponse.json()).toEqual(okBody);
      } finally {
        harness.deps.threadSearchWorker = originalWorker;
      }
    });
  });

  it("answers a failed worker query with the fixed 500 and no main-thread rerun", async () => {
    await withTestHarness(async (harness) => {
      const searchPath = `/api/v1${publicApiRoutes.threads.search.path}`;
      const searchUrl = `${searchPath}?query=${encodeURIComponent("failed query")}`;
      const originalWorker = harness.deps.threadSearchWorker;
      let queries = 0;
      try {
        harness.deps.threadSearchWorker = {
          query: () => {
            queries += 1;
            return Promise.resolve({
              kind: "failed",
              errorCode: "SQLITE_CORRUPT",
            });
          },
          stop: () => Promise.resolve(),
        } satisfies ThreadSearchWorker;
        const response = await harness.app.request(searchUrl);
        expect(response.status).toBe(500);
        expect(await response.json()).toMatchObject({
          code: "thread_search_failed",
        });
        expect(queries).toBe(1);
      } finally {
        harness.deps.threadSearchWorker = originalWorker;
      }
    });
  });

  it("logs only an error code when the learned lookup or the response builder fails", async () => {
    await withTestHarness(async (harness) => {
      const projectId = seedProject(harness.db);
      createThread(harness.db, noopNotifier, {
        projectId,
        providerId: "codex",
        title: "Builder failure needle",
      });
      const searchPath = `/api/v1${publicApiRoutes.threads.search.path}`;
      const searchUrl = `${searchPath}?query=${encodeURIComponent("builder failure")}`;
      const warnLogs: { fields: unknown; message: string }[] = [];
      const capturing = {
        debug(): void {},
        error(fields: unknown, message?: string): void {
          warnLogs.push({ fields, message: message ?? "" });
        },
        info(): void {},
        warn(fields: unknown, message?: string): void {
          warnLogs.push({ fields, message: message ?? "" });
        },
      } as unknown as ServerLogger;
      const sharedError = vi.spyOn(testLogger, "error");
      const sharedWarn = vi.spyOn(testLogger, "warn");
      const originalDb = harness.deps.db;
      const originalLogger = harness.deps.logger;
      const originalWorker = harness.deps.threadSearchWorker;
      try {
        harness.deps.logger = capturing;

        harness.deps.db = failingDatabase();
        const lookupResponse = await harness.app.request(searchUrl);
        harness.deps.db = originalDb;
        expect(lookupResponse.status).toBe(500);
        const lookupBody = await lookupResponse.text();
        expect(JSON.parse(lookupBody)).toMatchObject({
          code: "thread_search_failed",
        });

        harness.deps.threadSearchWorker = {
          query: <Row>(args: {
            database: {
              prepare(sql: string): { all(...params: unknown[]): unknown[] };
            };
            params: readonly unknown[];
            sql: string;
          }) => {
            const rows = args.database
              .prepare(args.sql)
              .all(...args.params) as Row[];
            harness.deps.db = failingDatabase();
            return Promise.resolve({ kind: "rows" as const, rows });
          },
          stop: () => Promise.resolve(),
        } as ThreadSearchWorker;
        const builderResponse = await harness.app.request(searchUrl);
        harness.deps.db = originalDb;
        expect(builderResponse.status).toBe(500);
        const builderBody = await builderResponse.text();
        expect(JSON.parse(builderBody)).toMatchObject({
          code: "thread_search_failed",
        });

        expect(warnLogs).toEqual([
          {
            fields: { errorCode: "SQLITE_IOERR" },
            message: "Thread search failed",
          },
          {
            fields: { errorCode: "SQLITE_IOERR" },
            message: "Thread search failed",
          },
        ]);
        const everything = JSON.stringify([
          warnLogs,
          sharedError.mock.calls,
          sharedWarn.mock.calls,
          lookupBody,
          builderBody,
        ]);
        expect(everything).not.toContain("secretneedle");
      } finally {
        harness.deps.db = originalDb;
        harness.deps.logger = originalLogger;
        harness.deps.threadSearchWorker = originalWorker;
        sharedError.mockRestore();
        sharedWarn.mockRestore();
      }
    });
  });

  it("maps transient SQLite contention to a retryable 503", () => {
    const warnLogs: unknown[] = [];
    const logger = {
      warn(fields: unknown): void {
        warnLogs.push(fields);
      },
    } as unknown as ServerLogger;
    const busy = threadSearchFailure(
      { logger },
      Object.assign(new Error("database is locked"), { code: "SQLITE_BUSY" }),
    );
    expect(busy).toMatchObject({
      body: { code: "thread_search_busy", retryable: true },
      status: 503,
    });
    expect(warnLogs).toEqual([{ errorCode: "SQLITE_BUSY" }]);
  });

  it("logs only a fixed-pattern error code when a search fails", async () => {
    const db = createMigratedConnection();
    const warnLogs: { fields: unknown; message: string }[] = [];
    const logger = {
      debug(): void {},
      error(): void {},
      info(): void {},
      warn(fields: unknown, message?: string): void {
        warnLogs.push({ fields, message: message ?? "" });
      },
    } as unknown as ServerLogger;
    try {
      const failingWorker: ThreadSearchWorker = {
        query: () =>
          Promise.reject(
            Object.assign(new Error("fts5: syntax error near secretneedle"), {
              code: "SQLITE_ERROR",
            }),
          ),
        stop: () => Promise.resolve(),
      };
      await expect(
        executeThreadSearch(
          { db, logger, threadSearchWorker: failingWorker },
          { limitPerGroup: 20, query: "secretneedle" },
        ),
      ).rejects.toMatchObject({
        body: { code: "thread_search_failed", message: "Thread search failed" },
        status: 500,
      });
      expect(warnLogs).toEqual([
        {
          fields: { errorCode: "SQLITE_ERROR" },
          message: "Thread search failed",
        },
      ]);
      expect(JSON.stringify(warnLogs)).not.toContain("secretneedle");
    } finally {
      db.$client.close();
    }
  });
});
