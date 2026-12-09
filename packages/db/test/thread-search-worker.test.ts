import { mkdtempSync, rmSync, unlinkSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { describe, expect, it } from "vitest";
import { createConnection, type DbConnection } from "../src/connection.js";
import { upsertHost } from "../src/data/hosts.js";
import { createProject } from "../src/data/projects.js";
import {
  archiveThread,
  createThread,
  pinThread,
  searchThreadsWithPendingInteractionState,
  upsertThreadSearchSegments,
} from "../src/data/threads.js";
import { migrate } from "../src/migrate.js";
import { noopNotifier } from "../src/notifier.js";
import { createMigratedConnection } from "../src/testing.js";
import {
  createThreadSearchWorker,
  searchThreadsOffMainThread,
  type ThreadSearchWorkerLogger,
} from "../src/thread-search-worker.js";

interface LoggedWarning {
  fields: object;
  message: string;
}

class CapturingLogger implements ThreadSearchWorkerLogger {
  readonly warnings: LoggedWarning[] = [];

  warn(fields: object, message: string): void {
    this.warnings.push({ fields, message });
  }
}

async function withFileDatabase(
  run: (args: {
    db: DbConnection;
    path: string;
    projectId: string;
  }) => Promise<void>,
): Promise<void> {
  const dir = mkdtempSync(join(tmpdir(), "bb-thread-search-worker-"));
  const path = join(dir, "bb.db");
  const db = createConnection(path);
  try {
    migrate(db);
    const host = upsertHost(db, noopNotifier, { name: "search-worker-host" });
    const { project } = createProject(db, noopNotifier, {
      name: "search-worker-project",
      source: { type: "local_path", hostId: host.id, path: "/tmp/search" },
    });
    await run({ db, path, projectId: project.id });
  } finally {
    if (db.$client.open) db.$client.close();
    rmSync(dir, { force: true, recursive: true });
  }
}

function setupInMemoryDatabase(): { db: DbConnection; projectId: string } {
  const db = createMigratedConnection();
  const host = upsertHost(db, noopNotifier, { name: "search-memory-host" });
  const { project } = createProject(db, noopNotifier, {
    name: "search-memory-project",
    source: { type: "local_path", hostId: host.id, path: "/tmp/search-mem" },
  });
  return { db, projectId: project.id };
}

describe("createThreadSearchWorker", () => {
  it("runs search queries off the main thread with identical results to the sync path", async () => {
    await withFileDatabase(async ({ db, projectId }) => {
      const titled = createThread(db, noopNotifier, {
        projectId,
        providerId: "codex",
        title: "Telemetry worker planning",
      });
      const pinnedBody = createThread(db, noopNotifier, {
        projectId,
        providerId: "codex",
        title: "Weekly notes",
      });
      pinThread(db, noopNotifier, { threadId: pinnedBody.id });
      upsertThreadSearchSegments(db, {
        segments: [
          {
            threadId: pinnedBody.id,
            sourceKind: "user_message",
            sourceKey: "event:1",
            sourceSeq: 1,
            text: "Check telemetry worker latency on prefix queries",
          },
        ],
      });
      const archived = createThread(db, noopNotifier, {
        projectId,
        providerId: "codex",
        title: "Archived telemetry notes",
      });
      archiveThread(db, noopNotifier, archived.id);

      const logger = new CapturingLogger();
      const worker = createThreadSearchWorker({ logger });
      try {
        for (const query of ["te", "telemetry worker", "telemet"]) {
          const expected = searchThreadsWithPendingInteractionState(db, {
            query,
            limitPerGroup: 20,
          });
          const actual = await searchThreadsOffMainThread(db, {
            query,
            limitPerGroup: 20,
            worker,
          });

          expect(actual.cancelled).toBe(false);
          expect(actual.execution).toBe("worker");
          expect(actual.results).toEqual(expected);
          expect(actual.stats.allTokenSegmentCount).toBeGreaterThan(0);
        }
        expect(
          (
            await searchThreadsOffMainThread(db, {
              query: "te",
              limitPerGroup: 20,
              worker,
            })
          ).results.active.results.map((result) => result.thread.id),
        ).toEqual([titled.id, pinnedBody.id]);
        expect(logger.warnings).toEqual([]);
      } finally {
        await worker.stop();
      }
    });
  });

  it("starts lazily and stops cleanly when never used", async () => {
    const logger = new CapturingLogger();
    const worker = createThreadSearchWorker({
      logger,
      workerSource: String.raw`throw new Error("should not spawn lazily");`,
    });

    await worker.stop();

    expect(logger.warnings).toEqual([]);
  });

  it("falls back to the main thread for in-memory databases", async () => {
    const { db, projectId } = setupInMemoryDatabase();
    const logger = new CapturingLogger();
    const worker = createThreadSearchWorker({ logger });
    try {
      const thread = createThread(db, noopNotifier, {
        projectId,
        providerId: "codex",
        title: "Memory fallback needle",
      });

      const result = await searchThreadsOffMainThread(db, {
        query: "fallback needle",
        limitPerGroup: 20,
        worker,
      });

      expect(result.cancelled).toBe(false);
      expect(result.execution).toBe("main");
      expect(
        result.results.active.results.map((entry) => entry.thread.id),
      ).toEqual([thread.id]);
      expect(result.stats).toEqual({
        allTokenSegmentCount: 1,
        longestTokenLength: 8,
        shortestTokenLength: 6,
        tokenCount: 2,
      });
      expect(logger.warnings).toEqual([]);
    } finally {
      await worker.stop();
      db.$client.close();
    }
  });

  it("falls back to the main thread when the worker fails before becoming ready", async () => {
    await withFileDatabase(async ({ db, projectId }) => {
      const thread = createThread(db, noopNotifier, {
        projectId,
        providerId: "codex",
        title: "Startup failure fallback needle",
      });
      const logger = new CapturingLogger();
      const worker = createThreadSearchWorker({
        logger,
        workerSource: String.raw`
          "use strict";
          const { parentPort } = require("node:worker_threads");
          parentPort.postMessage({ type: "init_failed", message: "simulated startup failure" });
          parentPort.close();
        `,
      });
      try {
        const first = await searchThreadsOffMainThread(db, {
          query: "startup failure",
          limitPerGroup: 20,
          worker,
        });
        expect(first.cancelled).toBe(false);
        expect(first.execution).toBe("main");
        expect(
          first.results.active.results.map((entry) => entry.thread.id),
        ).toEqual([thread.id]);
        expect(logger.warnings).toHaveLength(1);
        expect(logger.warnings[0]?.fields).toMatchObject({
          restartInMs: null,
        });

        const second = await searchThreadsOffMainThread(db, {
          query: "startup failure",
          limitPerGroup: 20,
          worker,
        });
        expect(second.execution).toBe("main");
        expect(logger.warnings).toHaveLength(1);
      } finally {
        await worker.stop();
      }
    });
  });

  it.skipIf(process.platform === "win32")(
    "falls back to the main thread when the worker cannot open the database file",
    async () => {
      await withFileDatabase(async ({ db, path, projectId }) => {
        const thread = createThread(db, noopNotifier, {
          projectId,
          providerId: "codex",
          title: "Unlinked file fallback needle",
        });
        unlinkSync(path);
        const logger = new CapturingLogger();
        const worker = createThreadSearchWorker({ logger });
        try {
          const result = await searchThreadsOffMainThread(db, {
            query: "unlinked file",
            limitPerGroup: 20,
            worker,
          });
          expect(result.cancelled).toBe(false);
          expect(result.execution).toBe("main");
          expect(
            result.results.active.results.map((entry) => entry.thread.id),
          ).toEqual([thread.id]);
          expect(logger.warnings).toHaveLength(1);
        } finally {
          await worker.stop();
        }
      });
    },
  );

  it("falls back after a worker crash and restarts after the configured delay", async () => {
    await withFileDatabase(async ({ db, projectId }) => {
      const crashThread = createThread(db, noopNotifier, {
        projectId,
        providerId: "codex",
        title: "Crashme recovery thread",
      });
      const healthyThread = createThread(db, noopNotifier, {
        projectId,
        providerId: "codex",
        title: "Healthy recovery thread",
      });
      const logger = new CapturingLogger();
      const worker = createThreadSearchWorker({
        logger,
        restartDelayMs: 60,
        workerSource: String.raw`
          "use strict";
          const { parentPort, workerData } = require("node:worker_threads");
          const Database = require(workerData.driverPath);
          const database = new Database(workerData.path, {
            readonly: true,
            fileMustExist: true,
          });
          database.pragma("busy_timeout = " + workerData.busyTimeoutMs);
          parentPort.on("message", (message) => {
            if (message.type === "stop") {
              try { database.close(); } catch {}
              parentPort.close();
              return;
            }
            if (message.type === "query") {
              if (message.params.some((param) => typeof param === "string" && param.includes("crashme"))) {
                process.exit(1);
              }
              const rows = database.prepare(message.sql).all(...message.params);
              parentPort.postMessage({ type: "result", id: message.id, rows });
            }
          });
          parentPort.postMessage({ type: "ready" });
        `,
      });
      try {
        const beforeCrash = await searchThreadsOffMainThread(db, {
          query: "healthy",
          limitPerGroup: 20,
          worker,
        });
        expect(beforeCrash.execution).toBe("worker");
        expect(
          beforeCrash.results.active.results.map((entry) => entry.thread.id),
        ).toEqual([healthyThread.id]);

        const onCrash = await searchThreadsOffMainThread(db, {
          query: "crashme",
          limitPerGroup: 20,
          worker,
        });
        expect(onCrash.cancelled).toBe(false);
        expect(onCrash.execution).toBe("main");
        expect(
          onCrash.results.active.results.map((entry) => entry.thread.id),
        ).toEqual([crashThread.id]);
        expect(logger.warnings).toHaveLength(1);
        expect(logger.warnings[0]?.fields).toMatchObject({
          restartInMs: 60,
        });

        const duringCooldown = await searchThreadsOffMainThread(db, {
          query: "healthy",
          limitPerGroup: 20,
          worker,
        });
        expect(duringCooldown.execution).toBe("main");

        await expect
          .poll(async () => {
            const afterRestart = await searchThreadsOffMainThread(db, {
              query: "healthy",
              limitPerGroup: 20,
              worker,
            });
            return afterRestart.execution;
          })
          .toBe("worker");
      } finally {
        await worker.stop();
      }
    });
  });

  it("keeps at most one query in flight and cancels stale searches in favour of the newest", async () => {
    await withFileDatabase(async ({ db, projectId }) => {
      createThread(db, noopNotifier, {
        projectId,
        providerId: "codex",
        title: "Warmup thread",
      });
      const alpha = createThread(db, noopNotifier, {
        projectId,
        providerId: "codex",
        title: "Alpha slow thread",
      });
      const bravo = createThread(db, noopNotifier, {
        projectId,
        providerId: "codex",
        title: "Bravo skipped thread",
      });
      const charlie = createThread(db, noopNotifier, {
        projectId,
        providerId: "codex",
        title: "Charlie newest thread",
      });

      const logger = new CapturingLogger();
      const worker = createThreadSearchWorker({
        logger,
        workerSource: String.raw`
          "use strict";
          const { parentPort, workerData } = require("node:worker_threads");
          const Database = require(workerData.driverPath);
          const database = new Database(workerData.path, {
            readonly: true,
            fileMustExist: true,
          });
          database.pragma("busy_timeout = " + workerData.busyTimeoutMs);
          const waitBuffer = new Int32Array(new SharedArrayBuffer(4));
          parentPort.on("message", (message) => {
            if (message.type === "stop") {
              try { database.close(); } catch {}
              parentPort.close();
              return;
            }
            if (message.type === "query") {
              if (message.params.some((param) => typeof param === "string" && param.includes("alpha"))) {
                Atomics.wait(waitBuffer, 0, 0, 150);
              }
              const rows = database.prepare(message.sql).all(...message.params);
              parentPort.postMessage({ type: "result", id: message.id, rows });
            }
          });
          parentPort.postMessage({ type: "ready" });
        `,
      });
      try {
        // Ensure the worker is ready before firing concurrent searches.
        const warmup = await searchThreadsOffMainThread(db, {
          query: "warmup",
          limitPerGroup: 20,
          worker,
        });
        expect(warmup.execution).toBe("worker");

        const firstPromise = searchThreadsOffMainThread(db, {
          query: "alpha",
          limitPerGroup: 20,
          worker,
        });
        await delay(20);
        const secondPromise = searchThreadsOffMainThread(db, {
          query: "bravo",
          limitPerGroup: 20,
          worker,
        });
        const thirdPromise = searchThreadsOffMainThread(db, {
          query: "charlie",
          limitPerGroup: 20,
          worker,
        });

        const [first, second, third] = await Promise.all([
          firstPromise,
          secondPromise,
          thirdPromise,
        ]);

        // Superseded callers that did not abort fall back to the main
        // thread, so they still receive their real results.
        expect(first.cancelled).toBe(false);
        expect(first.execution).toBe("main");
        expect(
          first.results.active.results.map((entry) => entry.thread.id),
        ).toEqual([alpha.id]);
        expect(second.cancelled).toBe(false);
        expect(second.execution).toBe("main");
        expect(
          second.results.active.results.map((entry) => entry.thread.id),
        ).toEqual([bravo.id]);
        expect(third.cancelled).toBe(false);
        expect(third.execution).toBe("worker");
        expect(
          third.results.active.results.map((entry) => entry.thread.id),
        ).toEqual([charlie.id]);
      } finally {
        await worker.stop();
      }
    });
  });

  it("cancels a search when its AbortSignal aborts", async () => {
    await withFileDatabase(async ({ db, projectId }) => {
      createThread(db, noopNotifier, {
        projectId,
        providerId: "codex",
        title: "Abortable thread",
      });
      const logger = new CapturingLogger();
      const worker = createThreadSearchWorker({ logger });
      try {
        const controller = new AbortController();
        controller.abort();

        const result = await searchThreadsOffMainThread(db, {
          query: "abortable",
          limitPerGroup: 20,
          signal: controller.signal,
          worker,
        });

        expect(result.cancelled).toBe(true);
        expect(result.results).toEqual({
          active: { total: 0, results: [] },
          archived: { total: 0, results: [] },
        });
      } finally {
        await worker.stop();
      }
    });
  });
});
