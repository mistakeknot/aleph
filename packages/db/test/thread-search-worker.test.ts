import { spawn } from "node:child_process";
import { once } from "node:events";
import {
  existsSync,
  mkdtempSync,
  rmSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { describe, expect, it, vi } from "vitest";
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
  ThreadSearchQueryError,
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
    if (label.startsWith("fail:")) {
      parentPort.postMessage({
        type: "error",
        id: message.id,
        code: label.slice(5),
        message: "no such column: secretneedle",
      });
      return;
    }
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

const handshakeWorkerSource = String.raw`
  "use strict";
  const { existsSync, writeFileSync } = require("node:fs");
  const { join } = require("node:path");
  const { parentPort } = require("node:worker_threads");
  const waitBuffer = new Int32Array(new SharedArrayBuffer(4));
  let count = 0;
  parentPort.on("message", (message) => {
    if (message.type === "stop") {
      parentPort.close();
      return;
    }
    if (message.type !== "query") return;
    const [label, dir] = message.params;
    if (label === "hold") {
      writeFileSync(join(dir, "started"), "");
      while (!existsSync(join(dir, "release"))) {
        Atomics.wait(waitBuffer, 0, 0, 5);
      }
    }
    count += 1;
    parentPort.postMessage({
      type: "result",
      id: message.id,
      rows: [{ label, count }],
    });
  });
  parentPort.postMessage({ type: "ready" });
`;

const nativeBlockWorkerSource = String.raw`
  "use strict";
  const { execFileSync } = require("node:child_process");
  const { parentPort, workerData } = require("node:worker_threads");
  parentPort.on("message", (message) => {
    if (message.type !== "query") return;
    execFileSync(process.execPath, [
      "-e",
      "require('node:fs').writeFileSync(process.argv[1], 'started'); setTimeout(() => {}, 3000)",
      workerData.path + ".started",
    ]);
    parentPort.postMessage({ type: "result", id: message.id, rows: [] });
  });
  parentPort.postMessage({ type: "ready" });
`;

const failingSearchWorkerSource = String.raw`
  "use strict";
  const { parentPort } = require("node:worker_threads");
  parentPort.on("message", (message) => {
    if (message.type === "stop") {
      parentPort.close();
      return;
    }
    if (message.type !== "query") return;
    parentPort.postMessage({
      type: "error",
      id: message.id,
      code: "SQLITE_CORRUPT",
      message: "database disk image is malformed near secretneedle",
    });
  });
  parentPort.postMessage({ type: "ready" });
`;

async function waitForFile(path: string): Promise<void> {
  const deadline = Date.now() + 5_000;
  while (!existsSync(path)) {
    if (Date.now() > deadline) throw new Error("worker never started");
    await delay(5);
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

  it("answers busy after a worker crash without running search on the main thread and restarts after the configured delay", async () => {
    await withFileDatabase(async ({ db, projectId }) => {
      createThread(db, noopNotifier, {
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

        const prepare = vi.spyOn(db.$client, "prepare");
        const crashSearches = await Promise.all([
          searchThreadsOffMainThread(db, {
            query: "crashme",
            limitPerGroup: 20,
            worker,
          }),
          searchThreadsOffMainThread(db, {
            query: "crashme",
            limitPerGroup: 20,
            worker,
          }),
          searchThreadsOffMainThread(db, {
            query: "recovery",
            limitPerGroup: 20,
            worker,
          }),
        ]);
        for (const onCrash of crashSearches) {
          expect(onCrash).toMatchObject({
            cancelled: false,
            execution: "worker",
            rejected: "busy",
            results: {
              active: { total: 0, results: [] },
              archived: { total: 0, results: [] },
            },
          });
        }
        expect(logger.warnings).toHaveLength(1);
        expect(logger.warnings[0]?.fields).toMatchObject({
          restartInMs: 60,
        });

        const duringCooldown = await searchThreadsOffMainThread(db, {
          query: "healthy",
          limitPerGroup: 20,
          worker,
        });
        expect(duringCooldown).toMatchObject({
          execution: "worker",
          rejected: "busy",
        });
        expect(prepare).not.toHaveBeenCalled();
        prepare.mockRestore();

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

        await expectRows(scripted(worker, db, "next", 0), "next", 3);
      } finally {
        await worker.stop();
      }
    });
  });

  it("keeps a shared search running for the caller that stays when another caller aborts", async () => {
    await withFileDatabase(async ({ db }) => {
      const dir = mkdtempSync(join(tmpdir(), "bb-thread-search-handshake-"));
      const worker = createThreadSearchWorker({
        logger: new CapturingLogger(),
        workerSource: handshakeWorkerSource,
      });
      const ask = (
        label: string,
        signal?: AbortSignal,
      ): Promise<ThreadSearchQueryOutcome<ScriptedRow>> =>
        worker.query<ScriptedRow>({
          database: db.$client,
          params: [label, dir],
          ...(signal === undefined ? {} : { signal }),
          sql: "handshake",
        });
      try {
        await expectRows(ask("warmup"), "warmup", 1);
        const controller = new AbortController();
        const leaving = ask("hold", controller.signal);
        const staying = ask("hold");
        const next = ask("next");
        const nextAgain = ask("next");
        await waitForFile(join(dir, "started"));

        controller.abort();
        await expect(leaving).resolves.toEqual({ kind: "cancelled" });
        writeFileSync(join(dir, "release"), "");

        await expectRows(staying, "hold", 2);
        await expectRows(next, "next", 3);
        await expectRows(nextAgain, "next", 3);
        await expectRows(ask("after"), "after", 4);
      } finally {
        await worker.stop();
        rmSync(dir, { force: true, recursive: true });
      }
    });
  });

  it("answers a failed query with its error code only and contention with busy", async () => {
    await withFileDatabase(async ({ db }) => {
      const logger = new CapturingLogger();
      const worker = createThreadSearchWorker({
        logger,
        workerSource: scriptedWorkerSource,
      });
      try {
        await expectRows(scripted(worker, db, "warmup", 0), "warmup", 1);
        await expect(
          scripted(worker, db, "fail:SQLITE_ERROR", 0),
        ).resolves.toEqual({ kind: "failed", errorCode: "SQLITE_ERROR" });
        await expect(
          scripted(worker, db, "fail:not a code secretneedle", 0),
        ).resolves.toEqual({ kind: "failed", errorCode: null });
        await expect(
          scripted(worker, db, "fail:SQLITE_BUSY", 0),
        ).resolves.toEqual({ kind: "busy" });
        await expect(
          scripted(worker, db, "fail:SQLITE_LOCKED_SHAREDCACHE", 0),
        ).resolves.toEqual({ kind: "busy" });
        await expectRows(scripted(worker, db, "after", 0), "after", 2);
        expect(JSON.stringify(logger.warnings)).not.toContain("secretneedle");
      } finally {
        await worker.stop();
      }
    });
  });

  it("raises a failed worker query instead of rerunning it on the main thread", async () => {
    await withFileDatabase(async ({ db, projectId }) => {
      createThread(db, noopNotifier, {
        projectId,
        providerId: "codex",
        title: "Failing needle thread",
      });
      const logger = new CapturingLogger();
      const worker = createThreadSearchWorker({
        logger,
        workerSource: failingSearchWorkerSource,
      });
      try {
        const search = searchThreadsOffMainThread(db, {
          query: "failing needle",
          limitPerGroup: 20,
          worker,
        });
        await expect(search).rejects.toBeInstanceOf(ThreadSearchQueryError);
        await expect(search).rejects.toMatchObject({
          code: "SQLITE_CORRUPT",
          message: "Thread search query failed",
        });
        expect(JSON.stringify(logger.warnings)).not.toContain("secretneedle");
      } finally {
        await worker.stop();
      }
    });
  });

  it("stops within the deadline when the worker is stuck in a native call", async () => {
    await withFileDatabase(async ({ db, path }) => {
      const worker = createThreadSearchWorker({
        logger: new CapturingLogger(),
        stopTimeoutMs: 100,
        workerSource: nativeBlockWorkerSource,
      });
      const stuck = worker.query({
        database: db.$client,
        params: [],
        sql: "stuck",
      });
      await waitForFile(`${path}.started`);

      const startedAt = Date.now();
      await worker.stop();
      expect(Date.now() - startedAt).toBeLessThan(1_000);
      await expect(stuck).resolves.toEqual({ kind: "shutdown" });
    });
  });

  it("lets the process exit on its own after stopping a worker stuck in a native call", async () => {
    await withFileDatabase(async ({ path }) => {
      const connectionUrl = new URL("../src/connection.ts", import.meta.url)
        .href;
      const workerUrl = new URL(
        "../src/thread-search-worker.ts",
        import.meta.url,
      ).href;
      const script = join(dirname(path), "stop-and-exit.mjs");
      writeFileSync(
        script,
        `import { existsSync } from "node:fs";
          import { setTimeout as delay } from "node:timers/promises";
          import { createConnection } from ${JSON.stringify(connectionUrl)};
          import { createThreadSearchWorker } from ${JSON.stringify(workerUrl)};
          const path = ${JSON.stringify(path)};
          const db = createConnection(path);
          const worker = createThreadSearchWorker({
            logger: { warn() {} },
            stopTimeoutMs: 100,
            workerSource: ${JSON.stringify(nativeBlockWorkerSource)},
          });
          void worker.query({ database: db.$client, params: [], sql: "stuck" });
          while (!existsSync(path + ".started")) await delay(5);
          await worker.stop();
          db.$client.close();
          const stoppedAt = Date.now();
          process.on("exit", () => {
            process.stdout.write(String(Date.now() - stoppedAt));
          });`,
      );
      const child = spawn(process.execPath, ["--import", "tsx", script], {
        stdio: ["ignore", "pipe", "pipe"],
      });
      let output = "";
      child.stdout.on("data", (chunk) => {
        output += String(chunk);
      });
      const [exitCode] = await once(child, "close");
      expect(exitCode).toBe(0);
      expect(Number(output)).toBeLessThan(1_000);
    });
  }, 15_000);

  it("answers running and waiting searches with busy when the worker exits", async () => {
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

        await expect(crashing).resolves.toEqual({ kind: "busy" });
        await expect(waiting).resolves.toEqual({ kind: "busy" });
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

  it("keeps answering busy and backs off when a replacement worker fails before it is ready", async () => {
    await withFileDatabase(async ({ db, path }) => {
      const failFlag = `${path}.fail-init`;
      const logger = new CapturingLogger();
      const worker = createThreadSearchWorker({
        logger,
        restartDelayMs: 50,
        workerSource:
          String.raw`
          if (require("node:fs").existsSync(
            require("node:worker_threads").workerData.path + ".fail-init",
          )) {
            process.exit(3);
          }
        ` + scriptedWorkerSource,
      });
      const prepare = vi.spyOn(db.$client, "prepare");
      try {
        await expectRows(scripted(worker, db, "warmup", 0), "warmup", 1);
        writeFileSync(failFlag, "");
        await expect(scripted(worker, db, "crash", 0)).resolves.toEqual({
          kind: "busy",
        });
        const deadline = Date.now() + 5_000;
        while (logger.warnings.length < 3 && Date.now() < deadline) {
          await expect(scripted(worker, db, "backoff", 0)).resolves.toEqual({
            kind: "busy",
          });
          await delay(20);
        }
        expect(
          logger.warnings
            .slice(0, 3)
            .map((warning) => Reflect.get(warning.fields, "restartInMs")),
        ).toEqual([50, 100, 200]);

        rmSync(failFlag);
        let outcome: ThreadSearchQueryOutcome<ScriptedRow> = { kind: "busy" };
        const recoverBy = Date.now() + 5_000;
        while (outcome.kind === "busy" && Date.now() < recoverBy) {
          await delay(25);
          outcome = await scripted(worker, db, "recovered", 0);
        }
        expect(outcome).toEqual({
          kind: "rows",
          rows: [{ label: "recovered", count: 1 }],
        });
        expect(
          logger.warnings.some((warning) =>
            warning.message.includes("main-thread search"),
          ),
        ).toBe(false);
        expect(prepare).not.toHaveBeenCalled();
      } finally {
        prepare.mockRestore();
        await worker.stop();
      }
    });
  });

  it("caps waiting callers including coalesced ones and frees a slot when one aborts", async () => {
    await withFileDatabase(async ({ db }) => {
      const worker = createThreadSearchWorker({
        logger: new CapturingLogger(),
        maxPendingCallers: 3,
        workerSource: scriptedWorkerSource,
      });
      try {
        await expectRows(scripted(worker, db, "warmup", 0), "warmup", 1);
        const controller = new AbortController();
        const first = scripted(worker, db, "shared", 300);
        const second = scripted(worker, db, "shared", 300);
        const aborted = scripted(worker, db, "shared", 300, controller.signal);

        await expect(scripted(worker, db, "shared", 300)).resolves.toEqual({
          kind: "busy",
        });
        await expect(scripted(worker, db, "other", 0)).resolves.toEqual({
          kind: "busy",
        });

        controller.abort();
        await expect(aborted).resolves.toEqual({ kind: "cancelled" });
        const replacement = scripted(worker, db, "shared", 300);

        await expectRows(first, "shared", 2);
        await expectRows(second, "shared", 2);
        await expectRows(replacement, "shared", 2);
        await expectRows(scripted(worker, db, "after", 0), "after", 3);
      } finally {
        await worker.stop();
      }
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
        kind: "busy",
      });
      await expect(scripted(worker, db, "backoff", 0)).resolves.toEqual({
        kind: "busy",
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

  it("drops worker rows for threads archived, deleted or hidden after the worker read them", async () => {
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
      const hidden = createThread(db, noopNotifier, {
        projectId,
        providerId: "codex",
        title: "Snapshot needle hidden",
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
      db.$client
        .prepare("UPDATE threads SET visibility = 'hidden' WHERE id = ?")
        .run(hidden.id);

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

  it("drops worker rows whose message text was edited or removed after the worker read them", async () => {
    await withFileDatabase(async ({ db, projectId }) => {
      const seed = (title: string, texts: readonly string[]) => {
        const thread = createThread(db, noopNotifier, {
          projectId,
          providerId: "codex",
          title,
        });
        upsertThreadSearchSegments(db, {
          segments: texts.map((text, index) => ({
            threadId: thread.id,
            sourceKind: "user_message",
            sourceKey: `event:${index + 1}`,
            sourceSeq: index + 1,
            text,
          })),
        });
        return thread;
      };
      const edited = seed("First", ["Ledger needle before the edit"]);
      const removed = seed("Second", ["Ledger needle that gets removed"]);
      const partial = seed("Third", [
        "Ledger needle that stays",
        "Ledger needle removed later",
      ]);
      const untouched = seed("Fourth", ["Ledger needle untouched"]);
      const prepared = prepareThreadSearchQuery({
        limitPerGroup: 20,
        query: "ledger needle",
      });
      if (prepared === null) throw new Error("expected a prepared search");
      const rows = db.$client
        .prepare(prepared.sql)
        .all(...prepared.params) as ThreadSearchMatchRow[];
      expect(rows[0]?.total).toBe(4);

      upsertThreadSearchSegments(db, {
        segments: [
          {
            threadId: edited.id,
            sourceKind: "user_message",
            sourceKey: "event:1",
            sourceSeq: 1,
            text: "Ledger needle after the edit",
          },
          {
            threadId: removed.id,
            sourceKind: "user_message",
            sourceKey: "event:1",
            sourceSeq: 1,
            text: "",
          },
          {
            threadId: partial.id,
            sourceKind: "user_message",
            sourceKey: "event:2",
            sourceSeq: 2,
            text: "",
          },
        ],
      });

      const results = searchThreadsWithPendingInteractionState(db, {
        limitPerGroup: 20,
        prefetchedRows: rows,
        query: "ledger needle",
      });
      const matchTexts = new Map(
        results.active.results.map((entry) => [
          entry.thread.id,
          entry.matches.map((match) => match.text),
        ]),
      );
      expect(matchTexts).toEqual(
        new Map([
          [partial.id, ["Ledger needle that stays"]],
          [untouched.id, ["Ledger needle untouched"]],
        ]),
      );
      expect(results.active.total).toBe(2);
      const shown = JSON.stringify(results);
      expect(shown).not.toContain("before the edit");
      expect(shown).not.toContain("gets removed");
      expect(shown).not.toContain("removed later");
    });
  });

  it("keeps worker rows whose text holds an embedded NUL character", async () => {
    await withFileDatabase(async ({ db, projectId }) => {
      const thread = createThread(db, noopNotifier, {
        projectId,
        providerId: "codex",
        title: "Nul thread",
      });
      upsertThreadSearchSegments(db, {
        segments: [
          {
            threadId: thread.id,
            sourceKind: "user_message",
            sourceKey: "event:1",
            sourceSeq: 1,
            text: "Ledger needle\u0000 after the nul",
          },
        ],
      });
      const prepared = prepareThreadSearchQuery({
        limitPerGroup: 20,
        query: "ledger needle",
      });
      if (prepared === null) throw new Error("expected a prepared search");
      const rows = db.$client
        .prepare(prepared.sql)
        .all(...prepared.params) as ThreadSearchMatchRow[];

      const fromWorkerRows = searchThreadsWithPendingInteractionState(db, {
        limitPerGroup: 20,
        prefetchedRows: rows,
        query: "ledger needle",
      });
      const onMainThread = searchThreadsWithPendingInteractionState(db, {
        limitPerGroup: 20,
        query: "ledger needle",
      });
      expect(
        fromWorkerRows.active.results.map((entry) => entry.thread.id),
      ).toEqual([thread.id]);
      expect(fromWorkerRows).toEqual(onMainThread);
    });
  });

  it("drops a worker thread when the only match for one search term is removed or edited after the worker read it", async () => {
    await withFileDatabase(async ({ db, projectId }) => {
      const seed = (title: string, texts: readonly string[]) => {
        const thread = createThread(db, noopNotifier, {
          projectId,
          providerId: "codex",
          title,
        });
        upsertThreadSearchSegments(db, {
          segments: texts.map((text, index) => ({
            threadId: thread.id,
            sourceKind: "user_message",
            sourceKey: `event:${index + 1}`,
            sourceSeq: index + 1,
            text,
          })),
          updatedAt: 1_000,
        });
        return thread;
      };
      const removed = seed("First", ["ledger alpha", "needle beta"]);
      const editedSameMillisecond = seed("Second", [
        "ledger alpha",
        "needle beta",
      ]);
      const untouched = seed("Third", ["ledger alpha", "needle beta"]);
      const prepared = prepareThreadSearchQuery({
        limitPerGroup: 20,
        query: "ledger needle",
      });
      if (prepared === null) throw new Error("expected a prepared search");
      const rows = db.$client
        .prepare(prepared.sql)
        .all(...prepared.params) as ThreadSearchMatchRow[];
      expect(rows[0]?.total).toBe(3);

      upsertThreadSearchSegments(db, {
        segments: [
          {
            threadId: removed.id,
            sourceKind: "user_message",
            sourceKey: "event:2",
            sourceSeq: 2,
            text: "",
          },
          {
            threadId: editedSameMillisecond.id,
            sourceKind: "user_message",
            sourceKey: "event:2",
            sourceSeq: 2,
            text: "ledger beta",
          },
        ],
        updatedAt: 1_000,
      });

      const results = searchThreadsWithPendingInteractionState(db, {
        limitPerGroup: 20,
        prefetchedRows: rows,
        query: "ledger needle",
      });
      expect(results.active.results.map((entry) => entry.thread.id)).toEqual([
        untouched.id,
      ]);
      expect(results.active.total).toBe(1);
      expect(
        searchThreadsWithPendingInteractionState(db, {
          limitPerGroup: 20,
          query: "ledger needle",
        }).active.results.map((entry) => entry.thread.id),
      ).toEqual([untouched.id]);
    });
  });

  it("drops a worker thread when its only match is deleted and a same-millisecond insert reuses the rowid", async () => {
    await withFileDatabase(async ({ db, projectId }) => {
      const seed = (title: string, texts: readonly string[]) => {
        const thread = createThread(db, noopNotifier, {
          projectId,
          providerId: "codex",
          title,
        });
        upsertThreadSearchSegments(db, {
          segments: texts.map((text, index) => ({
            threadId: thread.id,
            sourceKind: "user_message",
            sourceKey: `event:${index + 1}`,
            sourceSeq: index + 1,
            text,
          })),
          updatedAt: 1_000,
        });
        return thread;
      };
      const untouched = seed("First", ["ledger alpha", "needle beta"]);
      const reused = seed("Second", ["ledger alpha", "needle beta"]);
      const prepared = prepareThreadSearchQuery({
        limitPerGroup: 20,
        query: "ledger needle",
      });
      if (prepared === null) throw new Error("expected a prepared search");
      const rows = db.$client
        .prepare(prepared.sql)
        .all(...prepared.params) as ThreadSearchMatchRow[];
      expect(rows[0]?.total).toBe(2);
      const needleRowid = (
        db.$client
          .prepare(
            "SELECT rowid AS value FROM thread_search_segments WHERE thread_id = ? AND text = 'needle beta'",
          )
          .get(reused.id) as { value: number }
      ).value;

      db.$client
        .prepare("DELETE FROM thread_search_segments WHERE rowid = ?")
        .run(needleRowid);
      upsertThreadSearchSegments(db, {
        segments: [
          {
            threadId: reused.id,
            sourceKind: "user_message",
            sourceKey: "event:3",
            sourceSeq: 3,
            text: "ledger beta",
          },
        ],
        updatedAt: 1_000,
      });
      expect(
        db.$client
          .prepare(
            "SELECT rowid AS value FROM thread_search_segments WHERE thread_id = ? AND text = 'ledger beta'",
          )
          .get(reused.id),
      ).toEqual({ value: needleRowid });

      const results = searchThreadsWithPendingInteractionState(db, {
        limitPerGroup: 20,
        prefetchedRows: rows,
        query: "ledger needle",
      });
      expect(results.active.results.map((entry) => entry.thread.id)).toEqual([
        untouched.id,
      ]);
      expect(results.active.total).toBe(1);
    });
  });

  it("drops a stale message match but keeps the thread when the same text returns at a new seq in a reused rowid", async () => {
    await withFileDatabase(async ({ db, projectId }) => {
      const thread = createThread(db, noopNotifier, {
        projectId,
        providerId: "codex",
        title: "Needle notes",
      });
      upsertThreadSearchSegments(db, {
        segments: [
          {
            threadId: thread.id,
            sourceKind: "user_message",
            sourceKey: "event:1",
            sourceSeq: 1,
            text: "needle beta",
          },
        ],
        updatedAt: 1_000,
      });
      const prepared = prepareThreadSearchQuery({
        limitPerGroup: 20,
        query: "needle",
      });
      if (prepared === null) throw new Error("expected a prepared search");
      const rows = db.$client
        .prepare(prepared.sql)
        .all(...prepared.params) as ThreadSearchMatchRow[];
      expect(rows.map((row) => row.sourceSeq)).toContain(1);
      const messageRowid = (
        db.$client
          .prepare(
            "SELECT rowid AS value FROM thread_search_segments WHERE thread_id = ? AND source_key = 'event:1'",
          )
          .get(thread.id) as { value: number }
      ).value;

      db.$client
        .prepare("DELETE FROM thread_search_segments WHERE rowid = ?")
        .run(messageRowid);
      upsertThreadSearchSegments(db, {
        segments: [
          {
            threadId: thread.id,
            sourceKind: "user_message",
            sourceKey: "event:2",
            sourceSeq: 2,
            text: "needle beta",
          },
        ],
        updatedAt: 1_000,
      });
      expect(
        db.$client
          .prepare(
            "SELECT rowid AS value FROM thread_search_segments WHERE thread_id = ? AND source_key = 'event:2'",
          )
          .get(thread.id),
      ).toEqual({ value: messageRowid });

      const results = searchThreadsWithPendingInteractionState(db, {
        limitPerGroup: 20,
        prefetchedRows: rows,
        query: "needle",
      });
      expect(results.active.results.map((entry) => entry.thread.id)).toEqual([
        thread.id,
      ]);
      expect(
        results.active.results[0]?.matches.map((match) => match.sourceSeq),
      ).not.toContain(1);
      expect(
        results.active.results[0]?.matches.map((match) => match.sourceKind),
      ).toEqual(["title"]);
    });
  });

  it("gives every inserted or updated search segment a new revision", async () => {
    await withFileDatabase(async ({ db, projectId }) => {
      const thread = createThread(db, noopNotifier, {
        projectId,
        providerId: "codex",
        title: "Revisions",
      });
      const revisionOf = (sourceKey: string) =>
        (
          db.$client
            .prepare(
              "SELECT revision AS value FROM thread_search_segments WHERE thread_id = ? AND source_key = ?",
            )
            .get(thread.id, sourceKey) as { value: number }
        ).value;
      const write = (sourceKey: string, text: string) =>
        upsertThreadSearchSegments(db, {
          segments: [
            {
              threadId: thread.id,
              sourceKind: "user_message",
              sourceKey,
              sourceSeq: 1,
              text,
            },
          ],
          updatedAt: 1_000,
        });

      write("event:1", "first text");
      const inserted = revisionOf("event:1");
      expect(inserted).toBeGreaterThan(0);
      write("event:1", "second text");
      const updated = revisionOf("event:1");
      expect(updated).toBeGreaterThan(inserted);
      write("event:2", "other text");
      expect(revisionOf("event:2")).toBeGreaterThan(updated);
      const counter = db.$client
        .prepare("SELECT value FROM thread_search_revision_counter")
        .all() as Array<{ value: number }>;
      expect(counter).toEqual([{ value: revisionOf("event:2") }]);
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
