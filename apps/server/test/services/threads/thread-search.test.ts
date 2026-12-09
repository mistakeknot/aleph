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
import { publicApiRoutes, type ThreadSearchResponse } from "@bb/server-contract";
import { describe, expect, it } from "vitest";
import {
  executeThreadSearch,
  SLOW_THREAD_SEARCH_LOG_THRESHOLD_MS,
  type SlowThreadSearchLogFields,
} from "../../../src/services/threads/thread-search.js";
import type { ServerLogger } from "../../../src/types.js";
import { withTestHarness } from "../../helpers/test-app.js";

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

  it("serves thread search asynchronously and returns empty results when superseded", async () => {
    await withTestHarness(async (harness) => {
      const projectId = seedProject(harness.db);
      const thread = createThread(harness.db, noopNotifier, {
        projectId,
        providerId: "codex",
        title: "Async route search needle",
      });
      const searchPath = `/api/v1${publicApiRoutes.threads.search.path}`;

      const okResponse = await harness.app.request(
        `${searchPath}?query=${encodeURIComponent("async route")}`,
      );
      expect(okResponse.status).toBe(200);
      const okBody = (await okResponse.json()) as ThreadSearchResponse;
      expect(okBody.active.total).toBe(1);
      expect(okBody.active.results.map((entry) => entry.thread.id)).toEqual([
        thread.id,
      ]);

      const cancellingWorker: ThreadSearchWorker = {
        query: () => Promise.resolve({ kind: "cancelled" }),
        stop: () => Promise.resolve(),
      };
      const originalWorker = harness.deps.threadSearchWorker;
      harness.deps.threadSearchWorker = cancellingWorker;
      try {
        const cancelledResponse = await harness.app.request(
          `${searchPath}?query=${encodeURIComponent("async route")}`,
        );
        expect(cancelledResponse.status).toBe(200);
        const cancelledBody =
          (await cancelledResponse.json()) as ThreadSearchResponse;
        expect(cancelledBody).toEqual({
          active: { total: 0, results: [] },
          archived: { total: 0, results: [] },
        });
      } finally {
        harness.deps.threadSearchWorker = originalWorker;
      }
    });
  });
});
