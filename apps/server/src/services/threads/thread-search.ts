import { performance } from "node:perf_hooks";
import {
  listLearnedThreadMatches,
  normalizeThreadSearchLearnedQuery,
  safeThreadSearchErrorCode,
  searchThreadsOffMainThread,
  type SearchThreadsOffMainThreadResult,
  type ThreadSearchExecutionPath,
} from "@bb/db";
import { ApiError } from "../../errors.js";
import type { AppDeps } from "../../types.js";

export const SLOW_THREAD_SEARCH_LOG_THRESHOLD_MS = 250;

export interface SlowThreadSearchLogFields {
  allTokenSegmentCount: number | null;
  durationMs: number;
  execution: ThreadSearchExecutionPath;
  longestTokenLength: number;
  resultCount: number;
  shortestTokenLength: number;
  thresholdMs: number;
  tokenCount: number;
  totalMatchCount: number;
}

export interface ExecuteThreadSearchArgs {
  limitPerGroup: number;
  now?: () => number;
  query: string;
  signal?: AbortSignal;
  slowThresholdMs?: number;
}

export type ThreadSearchDeps = Pick<
  AppDeps,
  "db" | "logger" | "threadSearchWorker"
>;

function roundDurationMs(durationMs: number): number {
  return Math.round(durationMs * 10) / 10;
}

export async function executeThreadSearch(
  deps: ThreadSearchDeps,
  args: ExecuteThreadSearchArgs,
): Promise<SearchThreadsOffMainThreadResult> {
  const clock = args.now ?? (() => performance.now());
  const thresholdMs =
    args.slowThresholdMs ?? SLOW_THREAD_SEARCH_LOG_THRESHOLD_MS;
  const startedAt = clock();

  const learnedThreadIds = listLearnedThreadMatches(deps.db, {
    queryPrefix: normalizeThreadSearchLearnedQuery(args.query),
    now: Date.now(),
  }).map((match) => match.threadId);

  let search: SearchThreadsOffMainThreadResult;
  try {
    search = await searchThreadsOffMainThread(deps.db, {
      learnedThreadIds,
      limitPerGroup: args.limitPerGroup,
      query: args.query,
      ...(args.signal === undefined ? {} : { signal: args.signal }),
      ...(deps.threadSearchWorker === undefined
        ? {}
        : { worker: deps.threadSearchWorker }),
    });
  } catch (error) {
    // SQLite error text can quote the search terms, so neither this log nor
    // the error response carries it; only a fixed-pattern error code does.
    deps.logger.warn(
      { errorCode: safeThreadSearchErrorCode(error) },
      "Thread search failed",
    );
    throw new ApiError(500, "thread_search_failed", "Thread search failed");
  }

  if (search.rejected !== null) {
    throw new ApiError(
      503,
      search.rejected === "busy"
        ? "thread_search_busy"
        : "server_shutting_down",
      search.rejected === "busy"
        ? "Thread search is busy; retry shortly"
        : "Server is shutting down; retry shortly",
      { retryable: true },
    );
  }

  const durationMs = clock() - startedAt;
  if (!search.cancelled && durationMs >= thresholdMs) {
    const fields: SlowThreadSearchLogFields = {
      allTokenSegmentCount: search.stats.allTokenSegmentCount,
      durationMs: roundDurationMs(durationMs),
      execution: search.execution,
      longestTokenLength: search.stats.longestTokenLength,
      resultCount:
        search.results.active.results.length +
        search.results.archived.results.length,
      shortestTokenLength: search.stats.shortestTokenLength,
      thresholdMs,
      tokenCount: search.stats.tokenCount,
      totalMatchCount:
        search.results.active.total + search.results.archived.total,
    };
    deps.logger.info(fields, "Slow thread search");
  }

  return search;
}
