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
/**
 * Distinct searches that may wait behind the running one. Identical searches
 * share one slot; a search that finds every slot taken is answered "busy".
 */
export const THREAD_SEARCH_WORKER_MAX_QUEUED = 4;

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

/**
 * - "rows": the worker answered.
 * - "cancelled": the caller's own signal aborted.
 * - "busy": every queue slot is taken; the caller should retry later.
 * - "shutdown": the worker is stopping; the caller should retry later.
 * - "unavailable": the worker cannot serve this database or has failed, so the
 *   caller may run the search on the main thread.
 */
export type ThreadSearchQueryOutcome<TRow> =
  | { kind: "rows"; rows: TRow[] }
  | { kind: "busy" }
  | { kind: "cancelled" }
  | { kind: "shutdown" }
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
  /** Defaults to THREAD_SEARCH_WORKER_MAX_QUEUED. */
  maxQueued?: number;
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
  /** Set when the worker turned the search away; the caller should retry. */
  rejected: "busy" | "shutdown" | null;
  execution: ThreadSearchExecutionPath;
  results: ThreadSearchResults;
  stats: ThreadSearchStats;
}

type ThreadSearchWorkerMessage =
  | { type: "ready" }
  | { type: "init_failed"; message: string }
  | { type: "result"; id: number; rows: unknown[] }
  | { type: "error"; id: number; message: string };

interface QueryWaiter {
  cleanupAbort: () => void;
  resolve: (outcome: ThreadSearchQueryOutcome<unknown>) => void;
}

interface PendingQuery {
  dispatched: boolean;
  id: number;
  key: string;
  params: readonly unknown[];
  sql: string;
  waiters: Set<QueryWaiter>;
}

const SAFE_ERROR_CODE = /^[A-Z][A-Z0-9_]{0,63}$/;

/**
 * Error text from SQLite or the worker can quote search terms, so logs carry
 * only an error code that matches a fixed upper-case pattern.
 */
export function safeThreadSearchErrorCode(error: unknown): string | null {
  if (typeof error !== "object" || error === null || !("code" in error)) {
    return null;
  }
  const code = Reflect.get(error, "code");
  return typeof code === "string" && SAFE_ERROR_CODE.test(code) ? code : null;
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
  const maxQueued = Math.max(
    0,
    Math.trunc(args.maxQueued ?? THREAD_SEARCH_WORKER_MAX_QUEUED),
  );
  let nextRequestId = 1;
  // One query runs on the worker at a time; distinct searches wait in FIFO
  // order behind it, up to maxQueued of them.
  let inFlight: PendingQuery | null = null;
  const waiting: PendingQuery[] = [];

  const dispatch = (entry: PendingQuery): void => {
    if (worker === null || !workerReady || entry.dispatched) return;
    entry.dispatched = true;
    worker.postMessage({
      type: "query",
      id: entry.id,
      sql: entry.sql,
      params: entry.params,
    });
  };

  const promoteWaiting = (): void => {
    if (inFlight !== null) return;
    const next = waiting.shift();
    if (next === undefined) return;
    inFlight = next;
    dispatch(next);
  };

  const settleEntry = (
    entry: PendingQuery,
    outcome: ThreadSearchQueryOutcome<unknown>,
  ): void => {
    const waiters = [...entry.waiters];
    entry.waiters.clear();
    for (const waiter of waiters) {
      waiter.cleanupAbort();
      waiter.resolve(outcome);
    }
  };

  const settleAllPending = (
    outcome: { kind: "shutdown" } | { kind: "unavailable" },
  ): void => {
    const entries = [
      ...(inFlight === null ? [] : [inFlight]),
      ...waiting.splice(0),
    ];
    inFlight = null;
    for (const entry of entries) {
      settleEntry(entry, outcome);
    }
  };

  const removeWaiter = (entry: PendingQuery, waiter: QueryWaiter): void => {
    if (!entry.waiters.delete(waiter)) return;
    waiter.cleanupAbort();
    waiter.resolve({ kind: "cancelled" });
    if (entry.waiters.size > 0 || entry.dispatched) return;
    // Nobody is waiting for a query the worker has not started, so drop it.
    // A started query cannot be interrupted; its result is discarded.
    const index = waiting.indexOf(entry);
    if (index !== -1) {
      waiting.splice(index, 1);
      return;
    }
    if (inFlight === entry) {
      inFlight = null;
      promoteWaiting();
    }
  };

  const addWaiter = (
    entry: PendingQuery,
    resolve: (outcome: ThreadSearchQueryOutcome<unknown>) => void,
    signal: AbortSignal | undefined,
  ): void => {
    const waiter: QueryWaiter = { cleanupAbort: () => {}, resolve };
    entry.waiters.add(waiter);
    if (signal === undefined) return;
    const onAbort = () => {
      removeWaiter(entry, waiter);
    };
    signal.addEventListener("abort", onAbort, { once: true });
    waiter.cleanupAbort = () => {
      signal.removeEventListener("abort", onAbort);
    };
  };

  const findEntry = (key: string): PendingQuery | undefined => {
    if (inFlight !== null && inFlight.key === key) return inFlight;
    return waiting.find((entry) => entry.key === key);
  };

  const handleMessage = (
    current: Worker,
    message: ThreadSearchWorkerMessage,
  ): void => {
    if (worker !== current) return;
    switch (message.type) {
      case "ready": {
        workerReady = true;
        if (inFlight !== null) {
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
        settleEntry(completed, { kind: "rows", rows: message.rows });
        promoteWaiting();
        return;
      }
      case "error": {
        if (inFlight === null || inFlight.id !== message.id) return;
        const failed = inFlight;
        inFlight = null;
        if (failed.waiters.size > 0) {
          // The SQLite error text can quote search terms, so it is not
          // logged; the main-thread fallback reports the same failure.
          logger.warn(
            {},
            "Thread search worker query failed; falling back to main-thread search",
          );
        }
        settleEntry(failed, { kind: "unavailable" });
        promoteWaiting();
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
        { errorCode: safeThreadSearchErrorCode(error) },
        "Thread search worker failed to start; falling back to main-thread search",
      );
      return null;
    }
    current.unref();
    worker = current;
    workerReady = false;
    let ready = false;
    let failureCode: string | null = null;

    current.on("message", (value: unknown) => {
      const message = parseWorkerMessage(value);
      if (message === null) {
        failureCode = "INVALID_WORKER_MESSAGE";
        void current.terminate();
        return;
      }
      if (message.type === "ready") {
        ready = true;
      } else if (message.type === "init_failed") {
        failureCode = "WORKER_INIT_FAILED";
      }
      handleMessage(current, message);
    });
    current.on("error", (error) => {
      failureCode = safeThreadSearchErrorCode(error) ?? "WORKER_ERROR";
    });
    current.on("exit", (code) => {
      if (worker !== current) return;
      worker = null;
      workerReady = false;
      if (stopping !== null) {
        settleAllPending({ kind: "shutdown" });
        return;
      }
      settleAllPending({ kind: "unavailable" });
      logger.warn(
        {
          code,
          errorCode: failureCode,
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
      if (stopping !== null) {
        return Promise.resolve({ kind: "shutdown" });
      }
      if (disabled) {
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

      const key = `${queryArgs.sql}\u0000${JSON.stringify(queryArgs.params)}`;
      let entry = findEntry(key);
      if (entry === undefined) {
        if (inFlight !== null && waiting.length >= maxQueued) {
          return Promise.resolve({ kind: "busy" });
        }
        if (worker === null) {
          workerPath = dbPath;
          if (spawn(dbPath) === null) {
            return Promise.resolve({ kind: "unavailable" });
          }
        }
        entry = {
          dispatched: false,
          id: nextRequestId++,
          key,
          params: queryArgs.params,
          sql: queryArgs.sql,
          waiters: new Set(),
        };
        if (inFlight === null) {
          inFlight = entry;
        } else {
          waiting.push(entry);
        }
      }

      const target = entry;
      return new Promise<ThreadSearchQueryOutcome<TRow>>((resolvePromise) => {
        addWaiter(
          target,
          (outcome) =>
            resolvePromise(outcome as ThreadSearchQueryOutcome<TRow>),
          queryArgs.signal,
        );
        if (inFlight === target) {
          dispatch(target);
        }
      });
    },
    stop() {
      stopping ??= (async () => {
        if (restartTimer !== null) {
          clearTimeout(restartTimer);
          restartTimer = null;
        }
        // Callers still waiting get "shutdown" right away, so an HTTP drain
        // never waits on a search the worker has not finished.
        settleAllPending({ kind: "shutdown" });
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
      rejected: null,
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
  const notAnswered = (
    execution: ThreadSearchExecutionPath,
    rejected: "busy" | "shutdown" | null,
  ): SearchThreadsOffMainThreadResult => ({
    cancelled: rejected === null,
    execution,
    rejected,
    results: emptyThreadSearchResults(),
    stats: baseStats,
  });

  if (args.signal?.aborted) {
    return notAnswered("main", null);
  }

  if (args.worker !== undefined && args.worker !== null) {
    const outcome = await args.worker.query<ThreadSearchMatchRow>({
      database: db.$client,
      params: prepared.params,
      ...(args.signal === undefined ? {} : { signal: args.signal }),
      sql: prepared.sql,
    });
    if (args.signal?.aborted || outcome.kind === "cancelled") {
      return notAnswered("worker", null);
    }
    // A busy or stopping worker turns the search away instead of running it
    // on the main thread: the main-thread fallback is only for a worker that
    // has failed or cannot open this database.
    if (outcome.kind === "busy" || outcome.kind === "shutdown") {
      return notAnswered("worker", outcome.kind);
    }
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
        rejected: null,
        results,
        stats,
      };
    }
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
    rejected: null,
    results,
    stats,
  };
}
