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
  deleteThread,
  pinThread,
  prepareThreadSearchQuery,
  searchThreadsWithPendingInteractionState,
  type ThreadSearchMatchRow,
  upsertThreadSearchSegments,
} from "../src/data/threads.js";
import { migrate } from "../src/migrate.js";
import { noopNotifier } from "../src/notifier.js";
import { createMigratedConnection } from "../src/testing.js";
import {
  createThreadSearchWorker,
  safeThreadSearchErrorCode,
  searchThreadsOffMainThread,
  type ThreadSearchQueryOutcome,
  type ThreadSearchWorker,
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

/**
 * A worker that answers each query with its label and a running query count.
 * params: [label, delayMs]. Label "hang" never answers; "crash" exits.
 */
const scriptedWorkerSource = String.raw`
  "use strict";
  const { parentPort } = require("node:worker_threads");
  const waitBuffer = new Int32Array(new SharedArrayBuffer(4));
  let count = 0;
  parentPort.on("message", (message) => {
    if (message.type === "stop") {
      parentPort.close();
      return;
    }
    if (message.type !== "query") return;
    const [label, delayMs] = message.params;
    if (delayMs > 0) Atomics.wait(waitBuffer, 0, 0, delayMs);
    if (label === "crash") process.exit(1);
    if (label === "hang") return;
    count += 1;
    parentPort.postMessage({
      type: "result",
      id: message.id,
      rows: [{ label, count }],
    });
  });
  parentPort.postMessage({ type: "ready" });
`;

interface ScriptedRow {
  count: number;
  label: string;
}

function scripted(
  worker: ThreadSearchWorker,
  db: DbConnection,
  label: string,
  delayMs: number,
  signal?: AbortSignal,
): Promise<ThreadSearchQueryOutcome<ScriptedRow>> {
  return worker.query<ScriptedRow>({
    database: db.$client,
    params: [label, delayMs],
    ...(signal === undefined ? {} : { signal }),
    sql: "scripted",
  });
}

async function expectRows(
  outcome: Promise<ThreadSearchQueryOutcome<ScriptedRow>>,
  label: string,
  count: number,
): Promise<void> {
  await expect(outcome).resolves.toEqual({
    kind: "rows",
    rows: [{ label, count }],
  });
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

  it("serves waiting searches in order and shares one query between identical searches", async () => {
    await withFileDatabase(async ({ db }) => {
      const worker = createThreadSearchWorker({
        logger: new CapturingLogger(),
        workerSource: scriptedWorkerSource,
      });
      try {
        await expectRows(scripted(worker, db, "warmup", 0), "warmup", 1);
        const first = scripted(worker, db, "first", 100);
        await delay(20);
        const second = scripted(worker, db, "second", 0);
        const secondAgain = scripted(worker, db, "second", 0);
        const third = scripted(worker, db, "third", 0);

        await expectRows(first, "first", 2);
        await expectRows(second, "second", 3);
        await expectRows(secondAgain, "second", 3);
        await expectRows(third, "third", 4);
      } finally {
        await worker.stop();
      }
    });
  });

  it("answers busy when every waiting slot is taken", async () => {
    await withFileDatabase(async ({ db }) => {
      const worker = createThreadSearchWorker({
        logger: new CapturingLogger(),
        maxQueued: 1,
        workerSource: scriptedWorkerSource,
      });
      try {
        await expectRows(scripted(worker, db, "warmup", 0), "warmup", 1);
        const running = scripted(worker, db, "running", 100);
        await delay(20);
        const waiting = scripted(worker, db, "waiting", 0);
        await expect(scripted(worker, db, "overflow", 0)).resolves.toEqual({
          kind: "busy",
        });
        // An identical search joins the waiting one instead of taking a slot.
        const waitingAgain = scripted(worker, db, "waiting", 0);

        await expectRows(running, "running", 2);
        await expectRows(waiting, "waiting", 3);
        await expectRows(waitingAgain, "waiting", 3);
      } finally {
        await worker.stop();
      }
    });
  });

  it("drops a waiting search whose caller aborts before it starts", async () => {
    await withFileDatabase(async ({ db }) => {
      const worker = createThreadSearchWorker({
        logger: new CapturingLogger(),
        workerSource: scriptedWorkerSource,
      });
      try {
        await expectRows(scripted(worker, db, "warmup", 0), "warmup", 1);
        const running = scripted(worker, db, "running", 100);
        await delay(20);
        const controller = new AbortController();
        const abandoned = scripted(
          worker,
          db,
          "abandoned",
          0,
          controller.signal,
        );
        const kept = scripted(worker, db, "kept", 0);
        controller.abort();

        await expect(abandoned).resolves.toEqual({ kind: "cancelled" });
        await expectRows(running, "running", 2);
        // The abandoned search never reached the worker.
        await expectRows(kept, "kept", 3);
      } finally {
        await worker.stop();
      }
    });
  });

  it("answers a running search's caller at once when it aborts and discards the late result", async () => {
    await withFileDatabase(async ({ db }) => {
      const worker = createThreadSearchWorker({
        logger: new CapturingLogger(),
        workerSource: scriptedWorkerSource,
      });
      try {
        await expectRows(scripted(worker, db, "warmup", 0), "warmup", 1);
        const controller = new AbortController();
        const startedAt = Date.now();
        const running = scripted(worker, db, "running", 150, controller.signal);
        await delay(20);
        controller.abort();
        await expect(running).resolves.toEqual({ kind: "cancelled" });
        expect(Date.now() - startedAt).toBeLessThan(150);

        // The running query cannot be interrupted, so it still counts.
        await expectRows(scripted(worker, db, "next", 0), "next", 3);
      } finally {
        await worker.stop();
      }
    });
  });

  it("answers running and waiting searches with unavailable when the worker exits", async () => {
    await withFileDatabase(async ({ db }) => {
      const logger = new CapturingLogger();
      const worker = createThreadSearchWorker({
        logger,
        restartDelayMs: 60_000,
        workerSource: scriptedWorkerSource,
      });
      try {
        await expectRows(scripted(worker, db, "warmup", 0), "warmup", 1);
        const crashing = scripted(worker, db, "crash", 50);
        await delay(10);
        const waiting = scripted(worker, db, "waiting", 0);

        await expect(crashing).resolves.toEqual({ kind: "unavailable" });
        await expect(waiting).resolves.toEqual({ kind: "unavailable" });
        expect(logger.warnings).toHaveLength(1);
        expect(logger.warnings[0]?.fields).toEqual({
          code: 1,
          errorCode: null,
          restartInMs: 60_000,
        });
      } finally {
        await worker.stop();
      }
    });
  });

  it("answers running and waiting searches with shutdown when stopped", async () => {
    await withFileDatabase(async ({ db }) => {
      const worker = createThreadSearchWorker({
        logger: new CapturingLogger(),
        workerSource: scriptedWorkerSource,
      });
      await expectRows(scripted(worker, db, "warmup", 0), "warmup", 1);
      const hanging = scripted(worker, db, "hang", 0);
      const waiting = scripted(worker, db, "waiting", 0);
      await delay(10);

      const stopped = worker.stop();
      await expect(hanging).resolves.toEqual({ kind: "shutdown" });
      await expect(waiting).resolves.toEqual({ kind: "shutdown" });
      await stopped;
      await expect(scripted(worker, db, "after", 0)).resolves.toEqual({
        kind: "shutdown",
      });
    });
  });

  it("stops promptly during restart backoff and does not restart", async () => {
    await withFileDatabase(async ({ db }) => {
      const worker = createThreadSearchWorker({
        logger: new CapturingLogger(),
        restartDelayMs: 50,
        workerSource: scriptedWorkerSource,
      });
      await expectRows(scripted(worker, db, "warmup", 0), "warmup", 1);
      await expect(scripted(worker, db, "crash", 0)).resolves.toEqual({
        kind: "unavailable",
      });
      await expect(scripted(worker, db, "backoff", 0)).resolves.toEqual({
        kind: "unavailable",
      });

      const startedAt = Date.now();
      await worker.stop();
      expect(Date.now() - startedAt).toBeLessThan(1_000);
      await delay(100);
      await expect(scripted(worker, db, "after", 0)).resolves.toEqual({
        kind: "shutdown",
      });
    });
  });

  it("turns a search away instead of running it on the main thread when the worker is busy", async () => {
    await withFileDatabase(async ({ db, projectId }) => {
      createThread(db, noopNotifier, {
        projectId,
        providerId: "codex",
        title: "Busy needle thread",
      });
      const worker = createThreadSearchWorker({
        logger: new CapturingLogger(),
        maxQueued: 0,
        workerSource: scriptedWorkerSource,
      });
      try {
        await expectRows(scripted(worker, db, "warmup", 0), "warmup", 1);
        const running = scripted(worker, db, "running", 100);
        await delay(20);

        const result = await searchThreadsOffMainThread(db, {
          query: "busy needle",
          limitPerGroup: 20,
          worker,
        });
        expect(result).toMatchObject({
          cancelled: false,
          execution: "worker",
          rejected: "busy",
          results: {
            active: { total: 0, results: [] },
            archived: { total: 0, results: [] },
          },
        });
        await expectRows(running, "running", 2);
      } finally {
        await worker.stop();
      }
    });
  });

  it("drops worker rows for threads archived or deleted after the worker read them", async () => {
    await withFileDatabase(async ({ db, projectId }) => {
      const kept = createThread(db, noopNotifier, {
        projectId,
        providerId: "codex",
        title: "Snapshot needle kept",
      });
      const archived = createThread(db, noopNotifier, {
        projectId,
        providerId: "codex",
        title: "Snapshot needle archived",
      });
      const deleted = createThread(db, noopNotifier, {
        projectId,
        providerId: "codex",
        title: "Snapshot needle deleted",
      });
      const prepared = prepareThreadSearchQuery({
        limitPerGroup: 20,
        query: "snapshot needle",
      });
      if (prepared === null) throw new Error("expected a prepared search");
      const rows = db.$client
        .prepare(prepared.sql)
        .all(...prepared.params) as ThreadSearchMatchRow[];

      archiveThread(db, noopNotifier, archived.id);
      deleteThread(db, noopNotifier, deleted.id);

      const results = searchThreadsWithPendingInteractionState(db, {
        limitPerGroup: 20,
        prefetchedRows: rows,
        query: "snapshot needle",
      });
      expect(results.active.results.map((entry) => entry.thread.id)).toEqual([
        kept.id,
      ]);
      expect(results.active.total).toBe(1);
      expect(results.archived).toEqual({ total: 0, results: [] });
    });
  });

  it("cancels a search when its AbortSignal has already aborted", async () => {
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
        expect(result.rejected).toBeNull();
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

describe("safeThreadSearchErrorCode", () => {
  it("keeps only upper-case error codes", () => {
    expect(
      safeThreadSearchErrorCode(
        Object.assign(new Error("no such column: secret"), {
          code: "SQLITE_ERROR",
        }),
      ),
    ).toBe("SQLITE_ERROR");
    expect(
      safeThreadSearchErrorCode(
        Object.assign(new Error("x"), { code: "fts5: syntax near secret" }),
      ),
    ).toBeNull();
    expect(safeThreadSearchErrorCode(new Error("plain"))).toBeNull();
    expect(safeThreadSearchErrorCode("text")).toBeNull();
  });
});
