import type Database from "better-sqlite3";
import { createRequire } from "node:module";
import { resolve } from "node:path";
import { Worker } from "node:worker_threads";
import { SQLITE_BUSY_TIMEOUT_MS, type DbConnection } from "./connection.js";
import {
  prepareThreadSearchQuery,
  searchThreadsWithPendingInteractionState,
  type SearchThreadsWithPendingInteractionStateArgs,
  type ThreadSearchMatchRow,
  type ThreadSearchResults,
  type ThreadSearchStats,
} from "./data/threads.js";

export const THREAD_SEARCH_WORKER_RESTART_DELAY_MS = 10_000;
const THREAD_SEARCH_WORKER_STOP_TIMEOUT_MS = 5_000;

const threadSearchWorkerSource = String.raw`
"use strict";
const { parentPort, workerData } = require("node:worker_threads");
const Database = require(workerData.driverPath);

function errorMessage(error) {
  return error instanceof Error ? error.message : String(error);
}

let database = null;
try {
  database = new Database(workerData.path, {
    readonly: true,
    fileMustExist: true,
  });
  database.pragma("busy_timeout = " + workerData.busyTimeoutMs);
} catch (error) {
  parentPort.postMessage({
    type: "init_failed",
    message: errorMessage(error),
  });
  parentPort.close();
}

if (database !== null) {
  parentPort.on("message", (message) => {
    switch (message.type) {
      case "query": {
        try {
          const rows = database.prepare(message.sql).all(...message.params);
          parentPort.postMessage({ type: "result", id: message.id, rows });
        } catch (error) {
          parentPort.postMessage({
            type: "error",
            id: message.id,
            message: errorMessage(error),
          });
        }
        return;
      }
      case "stop": {
        try {
          database.close();
        } catch {}
        parentPort.close();
        return;
      }
    }
  });
  parentPort.postMessage({ type: "ready" });
}
`;

export type ThreadSearchExecutionPath = "main" | "worker";

export interface ThreadSearchWorkerLogger {
  warn(fields: object, message: string): void;
}

export type ThreadSearchQueryOutcome<TRow> =
  | { kind: "rows"; rows: TRow[] }
  | { kind: "cancelled" }
  | { kind: "unavailable" };

export interface ThreadSearchWorkerQueryArgs {
  database: Database.Database;
  params: readonly unknown[];
  signal?: AbortSignal;
  sql: string;
}

export interface ThreadSearchWorker {
  query<TRow>(
    args: ThreadSearchWorkerQueryArgs,
  ): Promise<ThreadSearchQueryOutcome<TRow>>;
  stop(): Promise<void>;
}

export interface CreateThreadSearchWorkerArgs {
  busyTimeoutMs?: number;
  logger: ThreadSearchWorkerLogger;
  restartDelayMs?: number;
  /** Override inline worker source for tests. */
  workerSource?: string;
}

export interface SearchThreadsOffMainThreadArgs extends Pick<
  SearchThreadsWithPendingInteractionStateArgs,
  "learnedThreadIds" | "limitPerGroup" | "query"
> {
  signal?: AbortSignal;
  worker?: ThreadSearchWorker | null;
}

export interface SearchThreadsOffMainThreadResult {
  cancelled: boolean;
  execution: ThreadSearchExecutionPath;
  results: ThreadSearchResults;
  stats: ThreadSearchStats;
}

type ThreadSearchWorkerMessage =
  | { type: "ready" }
  | { type: "init_failed"; message: string }
  | { type: "result"; id: number; rows: unknown[] }
  | { type: "error"; id: number; message: string };

interface PendingQuery {
  cleanupAbort: () => void;
  dispatched: boolean;
  id: number;
  params: readonly unknown[];
  settle: (outcome: ThreadSearchQueryOutcome<unknown>) => void;
  settled: boolean;
  sql: string;
  superseded: boolean;
}

function hasNumber<TKey extends string>(
  value: object,
  key: TKey,
): value is Record<TKey, number> {
  return key in value && typeof Reflect.get(value, key) === "number";
}

function parseWorkerMessage(value: unknown): ThreadSearchWorkerMessage | null {
  if (typeof value !== "object" || value === null || !("type" in value)) {
    return null;
  }
  switch (value.type) {
    case "ready":
      return { type: "ready" };
    case "init_failed":
      return "message" in value && typeof value.message === "string"
        ? { type: "init_failed", message: value.message }
        : null;
    case "result":
      return hasNumber(value, "id") &&
        "rows" in value &&
        Array.isArray(value.rows)
        ? { type: "result", id: value.id, rows: value.rows }
        : null;
    case "error":
      return hasNumber(value, "id") &&
        "message" in value &&
        typeof value.message === "string"
        ? { type: "error", id: value.id, message: value.message }
        : null;
    default:
      return null;
  }
}

function resolveDatabaseFilePath(database: Database.Database): string | null {
  if (
    !database.open ||
    database.memory ||
    database.name === "" ||
    database.name === ":memory:"
  ) {
    return null;
  }
  return resolve(database.name);
}

function emptyThreadSearchResults(): ThreadSearchResults {
  return {
    active: { total: 0, results: [] },
    archived: { total: 0, results: [] },
  };
}

const driverPath = createRequire(import.meta.url).resolve("better-sqlite3");

export function createThreadSearchWorker(
  args: CreateThreadSearchWorkerArgs,
): ThreadSearchWorker {
  const { logger } = args;
  const busyTimeoutMs = Math.max(
    0,
    Math.trunc(args.busyTimeoutMs ?? SQLITE_BUSY_TIMEOUT_MS),
  );
  const restartDelayMs = Math.max(
    0,
    Math.trunc(args.restartDelayMs ?? THREAD_SEARCH_WORKER_RESTART_DELAY_MS),
  );
  const workerSource = args.workerSource ?? threadSearchWorkerSource;

  let worker: Worker | null = null;
  let workerPath: string | null = null;
  let workerReady = false;
  let disabled = false;
  let restartTimer: NodeJS.Timeout | null = null;
  let stopping: Promise<void> | null = null;
  let nextRequestId = 1;
  let inFlight: PendingQuery | null = null;
  let queued: PendingQuery | null = null;

  const dispatch = (entry: PendingQuery): void => {
    if (worker === null || !workerReady || entry.superseded) return;
    entry.dispatched = true;
    worker.postMessage({
      type: "query",
      id: entry.id,
      sql: entry.sql,
      params: entry.params,
    });
  };

  const promoteQueued = (): void => {
    if (inFlight !== null || queued === null) return;
    const next = queued;
    queued = null;
    if (next.superseded) return;
    inFlight = next;
    if (workerReady && worker !== null) {
      dispatch(next);
    }
  };

  const cancelEntry = (entry: PendingQuery): void => {
    entry.superseded = true;
    entry.settle({ kind: "cancelled" });
    if (queued === entry) {
      queued = null;
      return;
    }
    if (inFlight === entry && !entry.dispatched) {
      inFlight = null;
      promoteQueued();
    }
  };

  const settleAllPending = (
    outcome: { kind: "cancelled" } | { kind: "unavailable" },
  ): void => {
    const active = inFlight;
    const waiting = queued;
    inFlight = null;
    queued = null;
    if (active !== null && !active.settled) {
      active.settle(outcome);
    }
    if (waiting !== null && !waiting.settled) {
      waiting.settle(outcome);
    }
  };

  const createPendingQuery = (queryArgs: {
    params: readonly unknown[];
    resolve: (outcome: ThreadSearchQueryOutcome<unknown>) => void;
    signal?: AbortSignal;
    sql: string;
  }): PendingQuery => {
    const entry: PendingQuery = {
      cleanupAbort: () => {},
      dispatched: false,
      id: nextRequestId++,
      params: queryArgs.params,
      settled: false,
      sql: queryArgs.sql,
      superseded: false,
      settle(outcome) {
        if (entry.settled) return;
        entry.settled = true;
        entry.cleanupAbort();
        queryArgs.resolve(outcome);
      },
    };
    if (queryArgs.signal !== undefined) {
      const onAbort = () => {
        cancelEntry(entry);
      };
      queryArgs.signal.addEventListener("abort", onAbort, { once: true });
      entry.cleanupAbort = () => {
        queryArgs.signal?.removeEventListener("abort", onAbort);
      };
    }
    return entry;
  };

  const handleMessage = (
    current: Worker,
    message: ThreadSearchWorkerMessage,
  ): void => {
    if (worker !== current) return;
    switch (message.type) {
      case "ready": {
        workerReady = true;
        if (inFlight !== null && !inFlight.dispatched && !inFlight.superseded) {
          dispatch(inFlight);
        }
        return;
      }
      case "init_failed":
        return;
      case "result": {
        if (inFlight === null || inFlight.id !== message.id) return;
        const completed = inFlight;
        inFlight = null;
        if (!completed.superseded) {
          completed.settle({ kind: "rows", rows: message.rows });
        }
        promoteQueued();
        return;
      }
      case "error": {
        if (inFlight === null || inFlight.id !== message.id) return;
        const failed = inFlight;
        inFlight = null;
        if (!failed.superseded) {
          // The SQLite error text can quote search terms, so it is not
          // logged here; the main-thread fallback reports the same error.
          logger.warn(
            {},
            "Thread search worker query failed; falling back to main-thread search",
          );
          failed.settle({ kind: "unavailable" });
        }
        promoteQueued();
        return;
      }
    }
  };

  const spawn = (dbPath: string): Worker | null => {
    let current: Worker;
    try {
      current = new Worker(workerSource, {
        eval: true,
        workerData: {
          busyTimeoutMs,
          driverPath,
          path: dbPath,
        },
      });
    } catch (error) {
      disabled = true;
      logger.warn(
        { err: error },
        "Thread search worker failed to start; falling back to main-thread search",
      );
      return null;
    }
    current.unref();
    worker = current;
    workerReady = false;
    let ready = false;
    let failure: unknown = null;

    current.on("message", (value: unknown) => {
      const message = parseWorkerMessage(value);
      if (message === null) {
        failure = new Error("Invalid thread search worker message");
        void current.terminate();
        return;
      }
      if (message.type === "ready") {
        ready = true;
      } else if (message.type === "init_failed") {
        failure = new Error(message.message);
      }
      handleMessage(current, message);
    });
    current.on("error", (error) => {
      failure = error;
    });
    current.on("exit", (code) => {
      if (worker !== current) return;
      worker = null;
      workerReady = false;
      settleAllPending({ kind: "unavailable" });
      if (stopping !== null) return;
      logger.warn(
        {
          code,
          err: failure,
          restartInMs: ready ? restartDelayMs : null,
        },
        "Thread search worker exited; falling back to main-thread search until it restarts",
      );
      if (!ready) {
        disabled = true;
        return;
      }
      restartTimer = setTimeout(() => {
        restartTimer = null;
        if (stopping !== null || disabled || workerPath === null) return;
        spawn(workerPath);
      }, restartDelayMs);
      restartTimer.unref();
    });
    return current;
  };

  return {
    query<TRow>(
      queryArgs: ThreadSearchWorkerQueryArgs,
    ): Promise<ThreadSearchQueryOutcome<TRow>> {
      if (stopping !== null || disabled) {
        return Promise.resolve({ kind: "unavailable" });
      }
      const dbPath = resolveDatabaseFilePath(queryArgs.database);
      if (dbPath === null) {
        return Promise.resolve({ kind: "unavailable" });
      }
      if (workerPath !== null && workerPath !== dbPath) {
        return Promise.resolve({ kind: "unavailable" });
      }
      if (worker === null && restartTimer !== null) {
        return Promise.resolve({ kind: "unavailable" });
      }
      if (queryArgs.signal?.aborted) {
        return Promise.resolve({ kind: "cancelled" });
      }
      if (worker === null) {
        workerPath = dbPath;
        const spawned = spawn(dbPath);
        if (spawned === null) {
          return Promise.resolve({ kind: "unavailable" });
        }
      }

      return new Promise<ThreadSearchQueryOutcome<TRow>>((resolvePromise) => {
        const entry = createPendingQuery({
          params: queryArgs.params,
          resolve: (outcome) =>
            resolvePromise(outcome as ThreadSearchQueryOutcome<TRow>),
          signal: queryArgs.signal,
          sql: queryArgs.sql,
        });

        if (queued !== null) {
          const staleQueued = queued;
          queued = null;
          staleQueued.superseded = true;
          staleQueued.settle({ kind: "cancelled" });
        }

        if (inFlight === null) {
          inFlight = entry;
          if (workerReady) {
            dispatch(entry);
          }
          return;
        }

        if (!inFlight.superseded) {
          inFlight.superseded = true;
          inFlight.settle({ kind: "cancelled" });
        }

        if (!inFlight.dispatched) {
          inFlight = entry;
          if (workerReady) {
            dispatch(entry);
          }
          return;
        }

        queued = entry;
      });
    },
    stop() {
      stopping ??= (async () => {
        if (restartTimer !== null) {
          clearTimeout(restartTimer);
          restartTimer = null;
        }
        settleAllPending({ kind: "cancelled" });
        const current = worker;
        if (current === null) return;
        const exited = new Promise<void>((settle) =>
          current.once("exit", () => settle()),
        );
        current.postMessage({ type: "stop" });
        const timeout = setTimeout(
          () => void current.terminate(),
          THREAD_SEARCH_WORKER_STOP_TIMEOUT_MS,
        );
        await exited;
        clearTimeout(timeout);
      })();
      return stopping;
    },
  };
}

export async function searchThreadsOffMainThread(
  db: DbConnection,
  args: SearchThreadsOffMainThreadArgs,
): Promise<SearchThreadsOffMainThreadResult> {
  const prepared = prepareThreadSearchQuery({
    ...(args.learnedThreadIds === undefined
      ? {}
      : { learnedThreadIds: args.learnedThreadIds }),
    limitPerGroup: args.limitPerGroup,
    query: args.query,
  });
  if (prepared === null) {
    return {
      cancelled: false,
      execution: "main",
      results: emptyThreadSearchResults(),
      stats: {
        allTokenSegmentCount: null,
        longestTokenLength: 0,
        shortestTokenLength: 0,
        tokenCount: 0,
      },
    };
  }

  const baseStats: ThreadSearchStats = {
    allTokenSegmentCount: null,
    longestTokenLength: prepared.longestTokenLength,
    shortestTokenLength: prepared.shortestTokenLength,
    tokenCount: prepared.tokenCount,
  };

  if (args.signal?.aborted) {
    return {
      cancelled: true,
      execution: "main",
      results: emptyThreadSearchResults(),
      stats: baseStats,
    };
  }

  if (args.worker !== undefined && args.worker !== null) {
    const outcome = await args.worker.query<ThreadSearchMatchRow>({
      database: db.$client,
      params: prepared.params,
      ...(args.signal === undefined ? {} : { signal: args.signal }),
      sql: prepared.sql,
    });
    if (args.signal?.aborted) {
      return {
        cancelled: true,
        execution: "worker",
        results: emptyThreadSearchResults(),
        stats: baseStats,
      };
    }
    // A "cancelled" outcome without an aborted signal means a newer search
    // superseded this one while its caller is still waiting. Like
    // "unavailable", it falls through to the main-thread search below, so a
    // caller that is still listening never receives a false empty result.
    if (outcome.kind === "rows") {
      let stats: ThreadSearchStats = baseStats;
      const results = searchThreadsWithPendingInteractionState(db, {
        ...(args.learnedThreadIds === undefined
          ? {}
          : { learnedThreadIds: args.learnedThreadIds }),
        limitPerGroup: args.limitPerGroup,
        onStats: (captured) => {
          stats = captured;
        },
        prefetchedRows: outcome.rows,
        query: args.query,
      });
      return {
        cancelled: false,
        execution: "worker",
        results,
        stats,
      };
    }
  }

  if (args.signal?.aborted) {
    return {
      cancelled: true,
      execution: "main",
      results: emptyThreadSearchResults(),
      stats: baseStats,
    };
  }

  let stats: ThreadSearchStats = baseStats;
  const results = searchThreadsWithPendingInteractionState(db, {
    ...(args.learnedThreadIds === undefined
      ? {}
      : { learnedThreadIds: args.learnedThreadIds }),
    limitPerGroup: args.limitPerGroup,
    onStats: (captured) => {
      stats = captured;
    },
    query: args.query,
  });
  return {
    cancelled: false,
    execution: "main",
    results,
    stats,
  };
}
