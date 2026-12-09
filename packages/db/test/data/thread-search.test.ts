import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { sql } from "drizzle-orm";
import { describe, expect, it, vi } from "vitest";
import {
  encodeClientTurnRequestIdNumber,
  threadScope,
  turnScope,
  type PromptInput,
  type ThreadSearchSourceKind,
} from "@bb/domain";
import { createConnection } from "../../src/connection.js";
import { noopNotifier } from "../../src/notifier.js";
import {
  appendStoredThreadEvent,
  insertEvents,
} from "../../src/data/events.js";
import { upsertHost } from "../../src/data/hosts.js";
import { createProject } from "../../src/data/projects.js";
import {
  archiveThread,
  createThread,
  deleteThread,
  pinThread,
  searchThreadsWithPendingInteractionState,
  updateThread,
  upsertThreadSearchSegmentBatch,
  upsertThreadSearchSegments,
} from "../../src/data/threads.js";
import { createMigratedConnection } from "../../src/testing.js";

const LARGE_SEGMENT_CHARS = 8_000_000;
const LARGE_SEGMENT_NORMALIZE_CALL_LIMIT = 50_000;
const HIGHLIGHT_SCAN_MAX_CHARS = 262_144;
const SEARCH_SEGMENT_READ_MAX_CHARS = HIGHLIGHT_SCAN_MAX_CHARS + 8192;

interface CappedSegmentWrite {
  threadId: string;
  sourceKind: ThreadSearchSourceKind;
  sourceKey: string;
  text: string;
  updatedAt: number;
}

interface SetupResult {
  db: ReturnType<typeof createConnection>;
  project: ReturnType<typeof createProject>["project"];
}

function setup(): SetupResult {
  const db = createMigratedConnection();
  const host = upsertHost(db, noopNotifier, {
    name: "test-host",
  });
  const { project } = createProject(db, noopNotifier, {
    name: "test-project",
    source: { type: "local_path", hostId: host.id, path: "/tmp/test" },
  });
  return { db, project };
}

function closeConnection(db: ReturnType<typeof createConnection>): void {
  db.$client.close();
}

function insertLegacyOversizedSearchSegment(
  db: ReturnType<typeof createConnection>,
  args: { threadId: string; sourceKey: string; text: string },
): void {
  db.run(sql`INSERT INTO thread_search_segments
    (id, thread_id, source_kind, source_key, source_seq, text, created_at, updated_at)
    VALUES (
      ${`${args.threadId}:user_message:${args.sourceKey}`},
      ${args.threadId},
      'user_message',
      ${args.sourceKey},
      1,
      ${args.text},
      1,
      1
    )`);
}

function runThreadSearchMigrationFiles(
  db: ReturnType<typeof createConnection>,
): void {
  for (const migrationFile of [
    "0039_thread_search.sql",
    "0040_thread_search_rowid_fts.sql",
    "0101_thread_search_prefix_fts.sql",
  ]) {
    const migrationSql = readFileSync(
      resolve(__dirname, "../../drizzle", migrationFile),
      "utf-8",
    );
    for (const statement of migrationSql
      .split("--> statement-breakpoint")
      .map((entry) => entry.trim())
      .filter((entry) => entry.length > 0)) {
      db.$client.exec(statement);
    }
  }
  const revisionSql = readFileSync(
    resolve(__dirname, "../../drizzle-aleph/A0017_thread_search_revision.sql"),
    "utf-8",
  );
  for (const statement of revisionSql
    .split("--> statement-breakpoint")
    .map((entry) => entry.trim())
    .filter((entry) => entry.length > 0)) {
    db.$client.exec(statement);
  }
}

function dropThreadSearchSchema(db: ReturnType<typeof createConnection>): void {
  db.$client.exec(`
    DROP TRIGGER IF EXISTS thread_search_segments_after_text_update;
    DROP TRIGGER IF EXISTS thread_search_segments_after_delete;
    DROP TRIGGER IF EXISTS thread_search_segments_after_insert;
    DROP TABLE IF EXISTS thread_search_segments_fts;
    DROP TABLE IF EXISTS thread_search_segments;
    DROP TABLE IF EXISTS thread_search_revision_counter;
  `);
}

function textInput(text: string, visibility?: "agent-only"): PromptInput {
  return {
    type: "text",
    text,
    mentions: [],
    ...(visibility ? { visibility } : {}),
  };
}

function turnRequestData(input: PromptInput[]) {
  return {
    direction: "outbound" as const,
    requestId: encodeClientTurnRequestIdNumber({ value: 1 }),
    source: "tell" as const,
    initiator: "user" as const,
    senderThreadId: null,
    input,
    target: { kind: "new-turn" as const },
    request: {
      method: "turn/start" as const,
      params: {},
    },
    execution: {
      model: "gpt-5",
      serviceTier: "default" as const,
      reasoningLevel: "medium" as const,
      permissionMode: "full" as const,
      source: "client/turn/requested" as const,
    },
  };
}

describe("thread search data", () => {
  it("backfills existing title and conversation segments from the migration", () => {
    const { db, project } = setup();
    try {
      const thread = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "titlebackfill",
        titleFallback: "fallbackbackfill",
      });
      dropThreadSearchSchema(db);
      insertEvents(db, noopNotifier, [
        {
          threadId: thread.id,
          sequence: 1,
          type: "client/turn/requested",
          scope: threadScope(),
          itemId: null,
          itemKind: null,
          parentToolCallId: null,
          data: JSON.stringify(
            turnRequestData([
              textInput("visiblebackfill"),
              textInput("secretbackfill", "agent-only"),
            ]),
          ),
        },
        {
          threadId: thread.id,
          sequence: 2,
          type: "item/completed",
          scope: turnScope("turn-1"),
          itemId: "msg-1",
          itemKind: "agentMessage",
          parentToolCallId: null,
          data: JSON.stringify({
            item: {
              id: "msg-1",
              type: "agentMessage",
              text: "assistantbackfill",
            },
          }),
        },
        {
          threadId: thread.id,
          sequence: 3,
          type: "system/manager/user_message",
          scope: threadScope(),
          itemId: null,
          itemKind: null,
          parentToolCallId: null,
          data: JSON.stringify({ text: "legacybackfill" }),
        },
      ]);

      runThreadSearchMigrationFiles(db);

      for (const query of [
        "titlebackfill",
        "fallbackbackfill",
        "visiblebackfill",
        "assistantbackfill",
        "legacybackfill",
      ]) {
        const results = searchThreadsWithPendingInteractionState(db, {
          query,
          limitPerGroup: 20,
        });
        expect(results.active.results.map((result) => result.thread.id)).toEqual(
          [thread.id],
        );
      }

      const secretResults = searchThreadsWithPendingInteractionState(db, {
        query: "secretbackfill",
        limitPerGroup: 20,
      });
      expect(secretResults.active.total).toBe(0);
      expect(secretResults.archived.total).toBe(0);

      updateThread(db, noopNotifier, thread.id, {
        title: "titleupdatebackfill",
      });
      const titleUpdateResults = searchThreadsWithPendingInteractionState(db, {
        query: "titleupdatebackfill",
        limitPerGroup: 20,
      });
      expect(
        titleUpdateResults.active.results.map((result) => result.thread.id),
      ).toEqual([thread.id]);
    } finally {
      closeConnection(db);
    }
  });

  it("indexes live writes, groups archived matches, and excludes deleted threads", () => {
    const { db, project } = setup();
    try {
      const activeThread = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "Active thread",
      });
      appendStoredThreadEvent(db, noopNotifier, {
        threadId: activeThread.id,
        type: "client/turn/requested",
        scope: threadScope(),
        data: turnRequestData([textInput("livewriterneedle")]),
      });
      appendStoredThreadEvent(db, noopNotifier, {
        threadId: activeThread.id,
        type: "item/completed",
        scope: turnScope("turn-1"),
        providerThreadId: "provider-thread-1",
        data: {
          providerThreadId: "provider-thread-1",
          item: {
            id: "msg-1",
            type: "agentMessage",
            text: "assistantwriterneedle",
          },
        },
      });
      appendStoredThreadEvent(db, noopNotifier, {
        threadId: activeThread.id,
        type: "client/turn/requested",
        scope: threadScope(),
        data: turnRequestData([textInput("secretwriterneedle", "agent-only")]),
      });

      const archivedThread = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "archivewriterneedle",
      });
      archiveThread(db, noopNotifier, archivedThread.id);

      const deletedThread = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "deletedwriterneedle",
      });
      deleteThread(db, noopNotifier, deletedThread.id);

      createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "hiddenwriterneedle",
        visibility: "hidden",
      });
      const hiddenArchivedThread = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "hiddenarchivedwriterneedle",
        visibility: "hidden",
      });
      archiveThread(db, noopNotifier, hiddenArchivedThread.id);

      const activeResults = searchThreadsWithPendingInteractionState(db, {
        query: "livewriterneedle",
        limitPerGroup: 20,
      });
      expect(activeResults.active.results.map((result) => result.thread.id)).toEqual(
        [activeThread.id],
      );
      expect(activeResults.archived.total).toBe(0);

      const assistantResults = searchThreadsWithPendingInteractionState(db, {
        query: "assistantwriterneedle",
        limitPerGroup: 20,
      });
      expect(assistantResults.active.results[0]?.matches[0]).toMatchObject({
        sourceKind: "assistant_message",
        text: "assistantwriterneedle",
        sourceSeq: expect.any(Number),
      });

      const archivedResults = searchThreadsWithPendingInteractionState(db, {
        query: "archivewriterneedle",
        limitPerGroup: 20,
      });
      expect(archivedResults.active.total).toBe(0);
      expect(
        archivedResults.archived.results.map((result) => result.thread.id),
      ).toEqual([archivedThread.id]);

      const hiddenResults = searchThreadsWithPendingInteractionState(db, {
        query: "hiddenwriterneedle",
        limitPerGroup: 20,
      });
      expect(hiddenResults.active.total).toBe(0);
      expect(hiddenResults.archived.total).toBe(0);

      const hiddenArchivedResults = searchThreadsWithPendingInteractionState(
        db,
        {
          query: "hiddenarchivedwriterneedle",
          limitPerGroup: 20,
        },
      );
      expect(hiddenArchivedResults.active.total).toBe(0);
      expect(hiddenArchivedResults.archived.total).toBe(0);

      for (const query of ["secretwriterneedle", "deletedwriterneedle"]) {
        const results = searchThreadsWithPendingInteractionState(db, {
          query,
          limitPerGroup: 20,
        });
        expect(results.active.total).toBe(0);
        expect(results.archived.total).toBe(0);
      }
    } finally {
      closeConnection(db);
    }
  });

  it("keeps one message match per thread for broad matches across limited threads", () => {
    const { db, project } = setup();
    try {
      const threadIndexesById = new Map<string, number>();
      for (let threadIndex = 0; threadIndex < 5; threadIndex += 1) {
        const thread = createThread(db, noopNotifier, {
          projectId: project.id,
          providerId: "codex",
          title: `Broad match thread ${threadIndex}`,
        });
        threadIndexesById.set(thread.id, threadIndex);
        upsertThreadSearchSegments(db, {
          segments: Array.from({ length: 100 }, (_, segmentIndex) => ({
            threadId: thread.id,
            sourceKind: "user_message",
            sourceKey: `event:${segmentIndex}`,
            sourceSeq: segmentIndex,
            text: `broadmatchneedle thread ${threadIndex} segment ${segmentIndex}`,
          })),
        });
      }

      const results = searchThreadsWithPendingInteractionState(db, {
        query: "broadmatchneedle",
        limitPerGroup: 3,
      });

      expect(results.active.total).toBe(5);
      expect(results.active.results).toHaveLength(3);
      for (const result of results.active.results) {
        const threadIndex = threadIndexesById.get(result.thread.id);
        expect(threadIndex).toBeDefined();
        expect(result.matches.map((match) => match.text)).toEqual([
          `broadmatchneedle thread ${threadIndex} segment 0`,
        ]);
      }
    } finally {
      closeConnection(db);
    }
  });

  it("ranks title matches first, then the rest by most recent activity", () => {
    const { db, project } = setup();
    try {
      const titled = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "Moss plugins",
      });
      const older = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "Weekly planning",
      });
      const newer = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "Release notes",
      });
      upsertThreadSearchSegments(db, {
        segments: [older, newer].map((thread) => ({
          threadId: thread.id,
          sourceKind: "assistant_message",
          sourceKey: "event:1",
          sourceSeq: 1,
          text: "moss plugins moss plugins moss plugins",
        })),
      });
      const setUpdatedAt = db.$client.prepare(
        "UPDATE threads SET updated_at = ? WHERE id = ?",
      );
      setUpdatedAt.run(1, titled.id);
      setUpdatedAt.run(2, older.id);
      setUpdatedAt.run(3, newer.id);

      const results = searchThreadsWithPendingInteractionState(db, {
        query: "moss plugins",
        limitPerGroup: 20,
      });

      expect(results.active.results.map((result) => result.thread.id)).toEqual([
        titled.id,
        newer.id,
        older.id,
      ]);
    } finally {
      closeConnection(db);
    }
  });

  it("does not rank a titled thread's fallback text as a title match", () => {
    const { db, project } = setup();
    try {
      const titledWithFallback = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "Weekly planning",
        titleFallback: "fallbackneedle in the first prompt",
      });
      const newerMessage = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "Release notes",
      });
      upsertThreadSearchSegments(db, {
        segments: [
          {
            threadId: newerMessage.id,
            sourceKind: "user_message",
            sourceKey: "event:1",
            sourceSeq: 1,
            text: "a fallbackneedle message",
          },
        ],
      });
      const setUpdatedAt = db.$client.prepare(
        "UPDATE threads SET updated_at = ? WHERE id = ?",
      );
      setUpdatedAt.run(1, titledWithFallback.id);
      setUpdatedAt.run(2, newerMessage.id);

      const results = searchThreadsWithPendingInteractionState(db, {
        query: "fallbackneedle",
        limitPerGroup: 20,
      });

      expect(results.active.results.map((result) => result.thread.id)).toEqual([
        newerMessage.id,
        titledWithFallback.id,
      ]);
    } finally {
      closeConnection(db);
    }
  });

  it("ranks a title as a title match only when it has every word", () => {
    const { db, project } = setup();
    try {
      const fullTitle = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "Moss plugins",
      });
      const partialTitle = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "Moss editor",
      });
      upsertThreadSearchSegments(db, {
        segments: [
          {
            threadId: partialTitle.id,
            sourceKind: "user_message",
            sourceKey: "event:1",
            sourceSeq: 1,
            text: "add plugins support",
          },
        ],
      });
      const setUpdatedAt = db.$client.prepare(
        "UPDATE threads SET updated_at = ? WHERE id = ?",
      );
      setUpdatedAt.run(1, fullTitle.id);
      setUpdatedAt.run(2, partialTitle.id);

      const results = searchThreadsWithPendingInteractionState(db, {
        query: "moss plugins",
        limitPerGroup: 20,
      });

      expect(results.active.results.map((result) => result.thread.id)).toEqual([
        fullTitle.id,
        partialTitle.id,
      ]);
    } finally {
      closeConnection(db);
    }
  });

  it("splits an underscored query into words like other punctuation", () => {
    const { db, project } = setup();
    try {
      const titled = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "Search the thread list",
      });
      const newerMessage = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "Weekly planning",
      });
      upsertThreadSearchSegments(db, {
        segments: [
          {
            threadId: newerMessage.id,
            sourceKind: "user_message",
            sourceKey: "event:1",
            sourceSeq: 1,
            text: "rename thread_search before shipping",
          },
        ],
      });
      const setUpdatedAt = db.$client.prepare(
        "UPDATE threads SET updated_at = ? WHERE id = ?",
      );
      setUpdatedAt.run(1, titled.id);
      setUpdatedAt.run(2, newerMessage.id);

      const results = searchThreadsWithPendingInteractionState(db, {
        query: "thread_search",
        limitPerGroup: 20,
      });

      expect(results.active.results.map((result) => result.thread.id)).toEqual([
        titled.id,
        newerMessage.id,
      ]);
      expect(
        results.active.results[1]?.matches[0]?.highlightRanges,
      ).toEqual([
        { start: 7, end: 13 },
        { start: 14, end: 20 },
      ]);
    } finally {
      closeConnection(db);
    }
  });

  it("shows the message that has every word over an earlier partial match", () => {
    const { db, project } = setup();
    try {
      const thread = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "Weekly planning",
      });
      upsertThreadSearchSegments(db, {
        segments: [
          {
            threadId: thread.id,
            sourceKind: "user_message",
            sourceKey: "event:1",
            sourceSeq: 1,
            text: "moss notes",
          },
          {
            threadId: thread.id,
            sourceKind: "assistant_message",
            sourceKey: "event:2",
            sourceSeq: 2,
            text: "moss plugins",
          },
        ],
      });

      const results = searchThreadsWithPendingInteractionState(db, {
        query: "moss plugins",
        limitPerGroup: 20,
      });

      expect(
        results.active.results[0]?.matches.map((match) => ({
          text: match.text,
          sourceSeq: match.sourceSeq,
        })),
      ).toEqual([{ text: "moss plugins", sourceSeq: 2 }]);
    } finally {
      closeConnection(db);
    }
  });

  it("returns title matches alongside the single best message match", () => {
    const { db, project } = setup();
    try {
      const thread = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "pairedneedle title",
        titleFallback: "pairedneedle fallback",
      });
      upsertThreadSearchSegments(db, {
        segments: [
          {
            threadId: thread.id,
            sourceKind: "user_message",
            sourceKey: "event:1",
            sourceSeq: 1,
            text: "first pairedneedle message",
          },
          {
            threadId: thread.id,
            sourceKind: "assistant_message",
            sourceKey: "event:2",
            sourceSeq: 2,
            text: "second pairedneedle reply",
          },
        ],
      });

      const results = searchThreadsWithPendingInteractionState(db, {
        query: "pairedneedle",
        limitPerGroup: 20,
      });

      expect(results.active.total).toBe(1);
      const matches = results.active.results[0]?.matches ?? [];
      expect(
        matches
          .filter((match) => match.sourceSeq === null)
          .map((match) => match.sourceKind)
          .sort(),
      ).toEqual(["title", "title_fallback"]);
      expect(matches.filter((match) => match.sourceSeq !== null)).toHaveLength(1);
    } finally {
      closeConnection(db);
    }
  });

  it("ranks a pinned thread above an equally-matching unpinned one, newest first within each tier", () => {
    const { db, project } = setup();
    try {
      const unpinned = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "pintierneedle unpinned",
      });
      const pinnedOlder = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "pintierneedle pinned older",
      });
      const pinnedNewer = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "pintierneedle pinned newer",
      });
      // Pin order here just needs to happen after creation, in this
      // sequence; ordering below keys off `updated_at`, which each pin bumps
      // to its call time. A fake clock keeps the two values distinct even
      // when both calls land in the same real millisecond.
      vi.useFakeTimers();
      try {
        vi.setSystemTime(Date.now() + 1_000);
        pinThread(db, noopNotifier, { threadId: pinnedOlder.id });
        vi.setSystemTime(Date.now() + 1_000);
        pinThread(db, noopNotifier, { threadId: pinnedNewer.id });
      } finally {
        vi.useRealTimers();
      }

      const results = searchThreadsWithPendingInteractionState(db, {
        query: "pintierneedle",
        limitPerGroup: 20,
      });

      // Both pinned threads come first, ordered newest-updated first between
      // themselves; the unpinned thread trails despite matching equally well.
      expect(results.active.results.map((result) => result.thread.id)).toEqual([
        pinnedNewer.id,
        pinnedOlder.id,
        unpinned.id,
      ]);
    } finally {
      closeConnection(db);
    }
  });

  it("ranks a title match above a better-bm25-ranked content match, quick-switcher style", () => {
    const { db, project } = setup();
    try {
      // The content match is a short, single-token segment, which bm25
      // ranks better than the longer title below it — without an explicit
      // title-match tier, this thread would incorrectly outrank the thread
      // whose title actually contains the query.
      const contentMatch = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "unrelated thread title",
      });
      upsertThreadSearchSegments(db, {
        segments: [
          {
            threadId: contentMatch.id,
            sourceKind: "user_message",
            sourceKey: "event:1",
            sourceSeq: 1,
            text: "titletierneedle",
          },
        ],
      });
      const titleMatch = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "the titletierneedle channel thread, created for the team",
      });

      const results = searchThreadsWithPendingInteractionState(db, {
        query: "titletierneedle",
        limitPerGroup: 20,
      });

      expect(results.active.results.map((result) => result.thread.id)).toEqual([
        titleMatch.id,
        contentMatch.id,
      ]);
    } finally {
      closeConnection(db);
    }
  });

  it("ranks an unpinned title match above a pinned thread that only mentions the query in a message", () => {
    const { db, project } = setup();
    try {
      const pinnedBodyOnly = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "standup notes",
      });
      upsertThreadSearchSegments(db, {
        segments: [
          {
            threadId: pinnedBodyOnly.id,
            sourceKind: "user_message",
            sourceKey: "event:1",
            sourceSeq: 1,
            text: "tokpinneedle",
          },
        ],
      });
      pinThread(db, noopNotifier, { threadId: pinnedBodyOnly.id });
      const unpinnedTitle = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "tokpinneedle budget",
      });

      const results = searchThreadsWithPendingInteractionState(db, {
        query: "tokpinneedle",
        limitPerGroup: 20,
      });

      expect(results.active.results.map((result) => result.thread.id)).toEqual([
        unpinnedTitle.id,
        pinnedBodyOnly.id,
      ]);
    } finally {
      closeConnection(db);
    }
  });

  it("ranks apostrophe titles as name matches and treats a titled thread's hidden fallback as body text", () => {
    const { db, project } = setup();
    try {
      const vizier = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "Masaq' | vizier",
        titleFallback: "Can we have this thread be the vizier thread",
      });
      const planning = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "Masaq' planning notes for the long running vizier thread",
      });
      const fallbackOnly = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "Clavain | coordinator",
        titleFallback: "masaq",
      });
      pinThread(db, noopNotifier, { threadId: fallbackOnly.id });
      const bodyOnly = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "After Them | coordinator",
      });
      db.$client
        .prepare("UPDATE threads SET updated_at = ? WHERE id = ?")
        .run(2_000_000, vizier.id);
      db.$client
        .prepare("UPDATE threads SET updated_at = ? WHERE id = ?")
        .run(1_000_000, planning.id);
      upsertThreadSearchSegments(db, {
        segments: [
          {
            threadId: bodyOnly.id,
            sourceKind: "user_message",
            sourceKey: "event:1",
            sourceSeq: 1,
            text: "masaq",
          },
        ],
      });

      for (const query of ["masaq", "Masaq'", "masaq vizier"]) {
        const ids = searchThreadsWithPendingInteractionState(db, {
          query,
          limitPerGroup: 20,
        }).active.results.map((result) => result.thread.id);
        expect(ids.slice(0, 2)).toEqual([vizier.id, planning.id]);
      }
      const results = searchThreadsWithPendingInteractionState(db, {
        query: "masaq",
        limitPerGroup: 20,
      });
      expect(results.active.results.map((result) => result.thread.id)).toEqual([
        vizier.id,
        planning.id,
        fallbackOnly.id,
        bodyOnly.id,
      ]);
      expect(results.active.results[0]?.matches).toContainEqual(
        expect.objectContaining({
          sourceKind: "title",
          text: "Masaq' | vizier",
          highlightRanges: [{ start: 0, end: 5 }],
        }),
      );
    } finally {
      closeConnection(db);
    }
  });

  it("lists title-matching threads first with the title as their first match, ahead of body-only threads that are pinned or match the body strongly", () => {
    const { db, project } = setup();
    try {
      const bodyThreads = ["Zeta review", "Alpha review", "Beta review"].map(
        (title, index) => {
          const thread = createThread(db, noopNotifier, {
            projectId: project.id,
            providerId: "codex",
            title,
            titleFallback: "masaq masaq masaq masaq",
          });
          upsertThreadSearchSegments(db, {
            segments: [
              {
                threadId: thread.id,
                sourceKind: "assistant_message",
                sourceKey: `event:${index}`,
                sourceSeq: index,
                text: "masaq masaq masaq masaq",
              },
            ],
          });
          return thread;
        },
      );
      pinThread(db, noopNotifier, { threadId: bodyThreads[0]!.id });
      const vizier = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "Masaq' | vizier",
      });
      upsertThreadSearchSegments(db, {
        segments: [
          {
            threadId: vizier.id,
            sourceKind: "assistant_message",
            sourceKey: "event:9",
            sourceSeq: 9,
            text: "a long reply that mentions the masaq coordinator once among many other words",
          },
        ],
      });

      const { results } = searchThreadsWithPendingInteractionState(db, {
        query: "masaq",
        limitPerGroup: 20,
      }).active;

      expect(results[0]?.thread.id).toBe(vizier.id);
      expect(results[0]?.matches[0]).toMatchObject({
        sourceKind: "title",
        text: "Masaq' | vizier",
      });
      expect(results.slice(1).map((result) => result.thread.id).sort()).toEqual(
        bodyThreads.map((thread) => thread.id).sort(),
      );
      for (const result of results.slice(1)) {
        expect(result.matches.map((match) => match.sourceKind)).not.toContain(
          "title",
        );
      }
    } finally {
      closeConnection(db);
    }
  });

  it("leads each group with the strongest learned thread that matches the query", () => {
    const { db, project } = setup();
    try {
      const titleMatch = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "learnedneedle channel",
      });
      const learnedContentMatch = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "weekly sync",
      });
      upsertThreadSearchSegments(db, {
        segments: [
          {
            threadId: learnedContentMatch.id,
            sourceKind: "user_message",
            sourceKey: "event:1",
            sourceSeq: 1,
            text: "learnedneedle",
          },
        ],
      });
      const weakerLearned = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "retro",
      });
      upsertThreadSearchSegments(db, {
        segments: [
          {
            threadId: weakerLearned.id,
            sourceKind: "user_message",
            sourceKey: "event:1",
            sourceSeq: 1,
            text: "learnedneedle",
          },
        ],
      });
      const nonMatching = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "unrelated",
      });

      const results = searchThreadsWithPendingInteractionState(db, {
        query: "learnedneedle",
        limitPerGroup: 20,
        // The strongest learned pick doesn't match this query, so the boost
        // falls through to the next one that does. Only that one leads; the
        // weaker learned pick keeps its ordinary rank below the title match.
        learnedThreadIds: [
          nonMatching.id,
          learnedContentMatch.id,
          weakerLearned.id,
        ],
      });

      expect(results.active.results.map((result) => result.thread.id)).toEqual([
        learnedContentMatch.id,
        titleMatch.id,
        weakerLearned.id,
      ]);
    } finally {
      closeConnection(db);
    }
  });

  it("limits and counts each group from one partitioned scan", () => {
    const { db, project } = setup();
    try {
      const activeIds: string[] = [];
      const archivedIds: string[] = [];
      for (let index = 0; index < 4; index += 1) {
        const activeThread = createThread(db, noopNotifier, {
          projectId: project.id,
          providerId: "codex",
          title: `partitionneedle active ${index}`,
        });
        activeIds.push(activeThread.id);
        const archivedThread = createThread(db, noopNotifier, {
          projectId: project.id,
          providerId: "codex",
          title: `partitionneedle archived ${index}`,
        });
        archiveThread(db, noopNotifier, archivedThread.id);
        archivedIds.push(archivedThread.id);
      }

      const results = searchThreadsWithPendingInteractionState(db, {
        query: "partitionneedle",
        limitPerGroup: 2,
      });

      expect(results.active.total).toBe(4);
      expect(results.archived.total).toBe(4);
      expect(results.active.results).toHaveLength(2);
      expect(results.archived.results).toHaveLength(2);
      for (const result of results.active.results) {
        expect(activeIds).toContain(result.thread.id);
        expect(result.thread.archivedAt).toBeNull();
      }
      for (const result of results.archived.results) {
        expect(archivedIds).toContain(result.thread.id);
        expect(result.thread.archivedAt).not.toBeNull();
      }
    } finally {
      closeConnection(db);
    }
  });

  it("bounds message snippets around the first highlight with rebased ranges", () => {
    const { db, project } = setup();
    try {
      const thread = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "Long message thread",
      });
      const filler = Array.from(
        { length: 80 },
        (_, index) => `word${index}`,
      ).join(" ");
      const text = `${filler} snippetneedle here ${filler} snippetneedle again ${filler}`;
      upsertThreadSearchSegments(db, {
        segments: [
          {
            threadId: thread.id,
            sourceKind: "assistant_message",
            sourceKey: "event:1",
            sourceSeq: 1,
            text,
          },
        ],
      });

      const results = searchThreadsWithPendingInteractionState(db, {
        query: "SnippetNeedle",
        limitPerGroup: 20,
      });

      const match = results.active.results[0]?.matches.find(
        (candidate) => candidate.sourceKind === "assistant_message",
      );
      expect(match).toBeDefined();
      if (match === undefined) {
        return;
      }
      expect(match.text.length).toBeLessThanOrEqual(162);
      expect(match.text.startsWith("…")).toBe(true);
      expect(match.text.endsWith("…")).toBe(true);
      expect(match.text).toContain("snippetneedle here");
      expect(match.highlightRanges.length).toBeGreaterThan(0);
      for (const range of match.highlightRanges) {
        expect(match.text.slice(range.start, range.end)).toBe("snippetneedle");
      }
      expect(match.text.slice(1)).toMatch(/^word\d+ /u);
    } finally {
      closeConnection(db);
    }
  });

  it("returns short messages whole and cuts unmatched long text from the start", () => {
    const { db, project } = setup();
    try {
      const thread = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "Snippet edge thread",
      });
      const longTail = "x".repeat(400);
      upsertThreadSearchSegments(db, {
        segments: [
          {
            threadId: thread.id,
            sourceKind: "user_message",
            sourceKey: "event:1",
            sourceSeq: 1,
            text: "wholeneedle stays intact",
          },
          {
            threadId: thread.id,
            sourceKind: "user_message",
            sourceKey: "event:2",
            sourceSeq: 2,
            text: `leadneedle then ${longTail}`,
          },
        ],
      });

      const wholeResults = searchThreadsWithPendingInteractionState(db, {
        query: "wholeneedle",
        limitPerGroup: 20,
      });
      expect(wholeResults.active.results[0]?.matches[0]).toMatchObject({
        text: "wholeneedle stays intact",
        highlightRanges: [{ start: 0, end: 11 }],
      });

      const leadResults = searchThreadsWithPendingInteractionState(db, {
        query: "leadneedle",
        limitPerGroup: 20,
      });
      const leadMatch = leadResults.active.results[0]?.matches[0];
      expect(leadMatch?.text.startsWith("leadneedle then ")).toBe(true);
      expect(leadMatch?.text.endsWith("…")).toBe(true);
      expect(leadMatch?.text.length).toBeLessThanOrEqual(161);
      expect(leadMatch?.highlightRanges).toEqual([{ start: 0, end: 10 }]);
    } finally {
      closeConnection(db);
    }
  });

  it("never splits a surrogate pair when cutting a snippet", () => {
    const { db, project } = setup();
    try {
      const thread = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "Emoji thread",
      });
      const emoji = "\u{1F600}".repeat(100);
      upsertThreadSearchSegments(db, {
        segments: [
          {
            threadId: thread.id,
            sourceKind: "assistant_message",
            sourceKey: "event:1",
            sourceSeq: 1,
            text: `${emoji}surrogateneedle${emoji}`,
          },
        ],
      });

      const results = searchThreadsWithPendingInteractionState(db, {
        query: "surrogateneedle",
        limitPerGroup: 20,
      });

      const match = results.active.results[0]?.matches[0];
      expect(match).toBeDefined();
      if (match === undefined) {
        return;
      }
      expect(match.text).not.toMatch(/[\uD800-\uDFFF]/u);
      expect(match.text.startsWith("…")).toBe(true);
      expect(match.text.endsWith("…")).toBe(true);
      expect(match.highlightRanges).toHaveLength(1);
      const range = match.highlightRanges[0];
      expect(
        range === undefined ? null : match.text.slice(range.start, range.end),
      ).toBe("surrogateneedle");
    } finally {
      closeConnection(db);
    }
  });

  it("bounds highlight work on very large segments", () => {
    const { db, project } = setup();
    try {
      const thread = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "Huge pasted log thread",
      });
      const filler = "lorem ipsum dolor sit amet ";
      const head = filler.repeat(40);
      const text = `${head}hugeneedle ${filler.repeat(
        Math.ceil(LARGE_SEGMENT_CHARS / filler.length),
      )}`;
      insertLegacyOversizedSearchSegment(db, {
        threadId: thread.id,
        sourceKey: "event:1",
        text,
      });

      const normalizeSpy = vi.spyOn(String.prototype, "normalize");
      let normalizeCalls = 0;
      let results: ReturnType<typeof searchThreadsWithPendingInteractionState>;
      try {
        results = searchThreadsWithPendingInteractionState(db, {
          query: "hugeneedle",
          limitPerGroup: 20,
        });
        normalizeCalls = normalizeSpy.mock.calls.length;
      } finally {
        normalizeSpy.mockRestore();
      }

      const match = results.active.results[0]?.matches.find(
        (candidate) => candidate.sourceKind === "user_message",
      );
      expect(match).toBeDefined();
      if (match === undefined) {
        return;
      }
      expect(match.text.length).toBeLessThanOrEqual(162);
      expect(match.highlightRanges).toHaveLength(1);
      const range = match.highlightRanges[0];
      expect(
        range === undefined ? null : match.text.slice(range.start, range.end),
      ).toBe("hugeneedle");
      expect(normalizeCalls).toBeLessThan(LARGE_SEGMENT_NORMALIZE_CALL_LIMIT);
    } finally {
      closeConnection(db);
    }
  });

  it("caps the indexed text of very large segments at insert", () => {
    const { db, project } = setup();
    try {
      const filler = "lorem ipsum dolor sit amet ";
      const text = `capheadneedle ${filler.repeat(
        Math.ceil(LARGE_SEGMENT_CHARS / filler.length),
      )} captailneedle`;
      const writers = [
        (threadId: string) =>
          upsertThreadSearchSegments(db, {
            segments: [
              {
                threadId,
                sourceKind: "user_message",
                sourceKey: "event:1",
                sourceSeq: 1,
                text,
              },
            ],
          }),
        (threadId: string) =>
          upsertThreadSearchSegmentBatch(db, {
            updatedAt: 1,
            segments: [
              {
                threadId,
                sourceKind: "user_message",
                sourceKey: "event:1",
                sourceSeq: 1,
                text,
              },
            ],
          }),
      ];
      for (const [index, write] of writers.entries()) {
        const thread = createThread(db, noopNotifier, {
          projectId: project.id,
          providerId: "codex",
          title: `Capped segment thread ${index}`,
        });
        write(thread.id);
      }

      const stored = db.all<{ length: number }>(
        sql`SELECT length(text) AS length FROM thread_search_segments
          WHERE source_kind = 'user_message'`,
      );
      expect(stored.map((row) => row.length)).toEqual([
        SEARCH_SEGMENT_READ_MAX_CHARS,
        SEARCH_SEGMENT_READ_MAX_CHARS,
      ]);
      const headResults = searchThreadsWithPendingInteractionState(db, {
        query: "capheadneedle",
        limitPerGroup: 20,
      });
      expect(headResults.active.results).toHaveLength(writers.length);
      const tailResults = searchThreadsWithPendingInteractionState(db, {
        query: "captailneedle",
        limitPerGroup: 20,
      });
      expect(tailResults.active.results).toHaveLength(0);
    } finally {
      closeConnection(db);
    }
  });

  it("never splits a surrogate pair when capping indexed text", () => {
    const { db, project } = setup();
    try {
      const thread = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "Capped surrogate thread",
      });
      upsertThreadSearchSegments(db, {
        segments: [
          {
            threadId: thread.id,
            sourceKind: "user_message",
            sourceKey: "event:1",
            sourceSeq: 1,
            text: `${"a".repeat(SEARCH_SEGMENT_READ_MAX_CHARS - 1)}\u{1F600} tail`,
          },
        ],
      });

      const stored = db.all<{ text: string }>(
        sql`SELECT text FROM thread_search_segments
          WHERE source_kind = 'user_message'`,
      );
      expect(stored[0]?.text).toBe(
        "a".repeat(SEARCH_SEGMENT_READ_MAX_CHARS - 1),
      );
    } finally {
      closeConnection(db);
    }
  });

  const cappedSegmentWriters = [
    {
      name: "per-segment upsert",
      write: (
        db: ReturnType<typeof createConnection>,
        segment: CappedSegmentWrite,
      ) =>
        upsertThreadSearchSegments(db, {
          updatedAt: segment.updatedAt,
          segments: [{ ...segment, sourceSeq: 1 }],
        }),
    },
    {
      name: "batch upsert",
      write: (
        db: ReturnType<typeof createConnection>,
        segment: CappedSegmentWrite,
      ) =>
        upsertThreadSearchSegmentBatch(db, {
          updatedAt: segment.updatedAt,
          segments: [{ ...segment, sourceSeq: 1 }],
        }),
    },
  ];

  it.each(
    cappedSegmentWriters.flatMap((writer) =>
      (["title", "title_fallback"] as const).map((sourceKind) => ({
        ...writer,
        sourceKind,
      })),
    ),
  )(
    "keeps an oversized $sourceKind segment whole through the $name",
    ({ write, sourceKind }) => {
      const { db, project } = setup();
      try {
        const thread = createThread(db, noopNotifier, {
          projectId: project.id,
          providerId: "codex",
          title: "Uncapped title thread",
        });
        const text = `titleheadneedle ${"t".repeat(
          SEARCH_SEGMENT_READ_MAX_CHARS,
        )} titletailneedle`;
        write(db, {
          threadId: thread.id,
          sourceKind,
          sourceKey: sourceKind,
          text,
          updatedAt: 1,
        });

        const stored = db.all<{ text: string }>(
          sql`SELECT text FROM thread_search_segments
            WHERE thread_id = ${thread.id} AND source_kind = ${sourceKind}`,
        );
        expect(stored).toHaveLength(1);
        expect(stored[0]?.text).toBe(text);
      } finally {
        closeConnection(db);
      }
    },
  );

  it.each(cappedSegmentWriters)(
    "updates a capped segment through the $name when its text changes only past the cap",
    ({ write }) => {
      const { db, project } = setup();
      try {
        const thread = createThread(db, noopNotifier, {
          projectId: project.id,
          providerId: "codex",
          title: "Capped re-upsert thread",
        });
        const head = "reupsertneedle ";
        const prefix = `${head}${"b".repeat(
          SEARCH_SEGMENT_READ_MAX_CHARS - head.length,
        )}`;
        const segment = {
          threadId: thread.id,
          sourceKind: "user_message" as const,
          sourceKey: "event:1",
        };
        write(db, { ...segment, text: `${prefix} firsttail`, updatedAt: 1 });
        write(db, { ...segment, text: `${prefix} secondtail`, updatedAt: 2 });

        const stored = db.all<{
          text: string;
          createdAt: number;
          updatedAt: number;
        }>(
          sql`SELECT text, created_at AS createdAt, updated_at AS updatedAt
            FROM thread_search_segments
            WHERE thread_id = ${thread.id} AND source_kind = 'user_message'`,
        );
        expect(stored).toHaveLength(1);
        expect(stored[0]?.text).toBe(prefix);
        expect(stored[0]?.createdAt).toBe(1);
        expect(stored[0]?.updatedAt).toBe(2);
        const results = searchThreadsWithPendingInteractionState(db, {
          query: "reupsertneedle",
          limitPerGroup: 20,
        });
        expect(results.active.results.map((result) => result.thread.id)).toEqual(
          [thread.id],
        );
      } finally {
        closeConnection(db);
      }
    },
  );

  it("reads a bounded prefix of very large segments from the database", () => {
    const { db, project } = setup();
    try {
      const thread = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "Huge segment read thread",
      });
      const filler = "lorem ipsum dolor sit amet ";
      const text = `readneedle ${filler.repeat(
        Math.ceil(LARGE_SEGMENT_CHARS / filler.length),
      )}`;
      insertLegacyOversizedSearchSegment(db, {
        threadId: thread.id,
        sourceKey: "event:1",
        text,
      });

      const allSpy = vi.spyOn(db, "all");
      let longestRowText = 0;
      let results: ReturnType<typeof searchThreadsWithPendingInteractionState>;
      try {
        results = searchThreadsWithPendingInteractionState(db, {
          query: "readneedle",
          limitPerGroup: 20,
        });
        for (const call of allSpy.mock.results) {
          const rows: unknown = call.value;
          if (!Array.isArray(rows)) {
            continue;
          }
          for (const row of rows) {
            const rowText: unknown =
              typeof row === "object" && row !== null && "text" in row
                ? row.text
                : undefined;
            if (typeof rowText === "string") {
              longestRowText = Math.max(longestRowText, rowText.length);
            }
          }
        }
      } finally {
        allSpy.mockRestore();
      }

      expect(longestRowText).toBeGreaterThan(HIGHLIGHT_SCAN_MAX_CHARS);
      expect(longestRowText).toBeLessThanOrEqual(SEARCH_SEGMENT_READ_MAX_CHARS);
      const match = results.active.results[0]?.matches.find(
        (candidate) => candidate.sourceKind === "user_message",
      );
      expect(match?.text.startsWith("readneedle")).toBe(true);
      expect(match?.text.endsWith("…")).toBe(true);
      expect(match?.highlightRanges).toEqual([{ start: 0, end: 10 }]);
    } finally {
      closeConnection(db);
    }
  });

  it("keeps the full text of segments with an embedded NUL before the read bound", () => {
    const { db, project } = setup();
    try {
      const cases = [
        { name: "short", text: "prefix\u0000 nulneedle tail" },
        {
          name: "long",
          text: `prefix\u0000 nulneedle ${"z".repeat(SEARCH_SEGMENT_READ_MAX_CHARS)}`,
        },
      ];
      for (const [index, testCase] of cases.entries()) {
        const thread = createThread(db, noopNotifier, {
          projectId: project.id,
          providerId: "codex",
          title: `Embedded NUL thread ${testCase.name}`,
        });
        insertLegacyOversizedSearchSegment(db, {
          threadId: thread.id,
          sourceKey: `event:${index + 1}`,
          text: testCase.text,
        });
      }

      const results = searchThreadsWithPendingInteractionState(db, {
        query: "nulneedle",
        limitPerGroup: 20,
      });

      expect(results.active.results).toHaveLength(cases.length);
      for (const result of results.active.results) {
        const match = result.matches.find(
          (candidate) => candidate.sourceKind === "user_message",
        );
        const range = match?.highlightRanges[0];
        expect(
          range === undefined ? "" : match?.text.slice(range.start, range.end),
        ).toBe("nulneedle");
      }
    } finally {
      closeConnection(db);
    }
  });

  it("keeps the full text of a title longer than the read bound", () => {
    const { db, project } = setup();
    try {
      const title = `${"t".repeat(SEARCH_SEGMENT_READ_MAX_CHARS)} titleneedle`;
      createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title,
      });

      const results = searchThreadsWithPendingInteractionState(db, {
        query: "titleneedle",
        limitPerGroup: 20,
      });

      const match = results.active.results[0]?.matches.find(
        (candidate) => candidate.sourceKind === "title",
      );
      expect(match?.text).toBe(title);
      expect(match?.highlightRanges).toEqual([
        { start: title.length - 11, end: title.length },
      ]);
    } finally {
      closeConnection(db);
    }
  });

  it("highlights a match far into a long segment and across scan windows", () => {
    const { db, project } = setup();
    try {
      const offsets = [4085, 4090, 4093, 4096, 4100, 100_000];
      for (const offset of offsets) {
        const thread = createThread(db, noopNotifier, {
          projectId: project.id,
          providerId: "codex",
          title: `Deep match thread ${offset}`,
        });
        upsertThreadSearchSegments(db, {
          segments: [
            {
              threadId: thread.id,
              sourceKind: "assistant_message",
              sourceKey: "event:1",
              sourceSeq: 1,
              text: `${"x".repeat(offset)} deepneedle ${"y".repeat(5000)}`,
            },
          ],
        });
      }

      const results = searchThreadsWithPendingInteractionState(db, {
        query: "deepneedle",
        limitPerGroup: 20,
      });

      const matches = results.active.results.flatMap((result) =>
        result.matches.filter(
          (candidate) => candidate.sourceKind === "assistant_message",
        ),
      );
      expect(matches).toHaveLength(offsets.length);
      for (const match of matches) {
        expect(match.text.startsWith("…")).toBe(true);
        expect(match.highlightRanges).toHaveLength(1);
        const range = match.highlightRanges[0];
        expect(
          range === undefined ? null : match.text.slice(range.start, range.end),
        ).toBe("deepneedle");
      }
    } finally {
      closeConnection(db);
    }
  });

  it("shows a match past the highlight scan limit from the start of the text", () => {
    const { db, project } = setup();
    try {
      const thread = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "Far match thread",
      });
      insertLegacyOversizedSearchSegment(db, {
        threadId: thread.id,
        sourceKey: "event:1",
        text: `${"word ".repeat(400_000)}farneedle tail`,
      });

      const normalizeSpy = vi.spyOn(String.prototype, "normalize");
      let normalizeCalls = 0;
      let results: ReturnType<typeof searchThreadsWithPendingInteractionState>;
      try {
        results = searchThreadsWithPendingInteractionState(db, {
          query: "farneedle",
          limitPerGroup: 20,
        });
        normalizeCalls = normalizeSpy.mock.calls.length;
      } finally {
        normalizeSpy.mockRestore();
      }

      const match = results.active.results[0]?.matches.find(
        (candidate) => candidate.sourceKind === "user_message",
      );
      expect(match).toBeDefined();
      expect(match?.text.startsWith("word word ")).toBe(true);
      expect(match?.text.endsWith("…")).toBe(true);
      expect(match?.highlightRanges).toEqual([]);
      expect(normalizeCalls).toBeLessThan(HIGHLIGHT_SCAN_MAX_CHARS * 2);
    } finally {
      closeConnection(db);
    }
  });

  it("highlights matches whose combining marks cross scan window boundaries", () => {
    const { db, project } = setup();
    try {
      const cases = [
        { matchStart: 4010, marks: 100 },
        { matchStart: 2000, marks: 2100 },
        { matchStart: 4095, marks: 2100 },
      ];
      for (const [index, testCase] of cases.entries()) {
        const thread = createThread(db, noopNotifier, {
          projectId: project.id,
          providerId: "codex",
          title: `Combining marks thread ${index}`,
        });
        upsertThreadSearchSegments(db, {
          segments: [
            {
              threadId: thread.id,
              sourceKind: "assistant_message",
              sourceKey: "event:1",
              sourceSeq: 1,
              text: `${"x".repeat(testCase.matchStart - 1)} a${"\u0301".repeat(testCase.marks)}b ${"y".repeat(5000)}`,
            },
          ],
        });
      }

      const results = searchThreadsWithPendingInteractionState(db, {
        query: "ab",
        limitPerGroup: 20,
      });

      const matchesByTitle = new Map(
        results.active.results.map((result) => [
          result.thread.title,
          result.matches.find(
            (candidate) => candidate.sourceKind === "assistant_message",
          ),
        ]),
      );
      for (const [index, testCase] of cases.entries()) {
        const match = matchesByTitle.get(`Combining marks thread ${index}`);
        expect(match).toBeDefined();
        expect(match?.highlightRanges).toHaveLength(1);
        const range = match?.highlightRanges[0];
        const highlighted =
          range === undefined
            ? ""
            : (match?.text.slice(range.start, range.end) ?? "");
        const word = `a${"\u0301".repeat(testCase.marks)}b`;
        expect(highlighted.startsWith("a\u0301")).toBe(true);
        expect(word.startsWith(highlighted)).toBe(true);
      }
    } finally {
      closeConnection(db);
    }
  });

  it("highlights a matched token longer than the snippet rescan span", () => {
    const { db, project } = setup();
    try {
      const thread = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "Long token thread",
      });
      const longToken = "a".repeat(2300);
      upsertThreadSearchSegments(db, {
        segments: [
          {
            threadId: thread.id,
            sourceKind: "assistant_message",
            sourceKey: "event:1",
            sourceSeq: 1,
            text: `${"x".repeat(999)} ${longToken} ${"y".repeat(5000)}`,
          },
        ],
      });

      const results = searchThreadsWithPendingInteractionState(db, {
        query: longToken,
        limitPerGroup: 20,
      });

      const match = results.active.results[0]?.matches.find(
        (candidate) => candidate.sourceKind === "assistant_message",
      );
      expect(match).toBeDefined();
      expect(match?.text.startsWith("…")).toBe(true);
      expect(match?.highlightRanges.length).toBeGreaterThan(0);
    } finally {
      closeConnection(db);
    }
  });

  it("stops highlighting at the scan limit", () => {
    const { db, project } = setup();
    try {
      const cases = [
        { needleStart: HIGHLIGHT_SCAN_MAX_CHARS - 9, highlighted: true },
        { needleStart: HIGHLIGHT_SCAN_MAX_CHARS - 4, highlighted: false },
      ];
      for (const [index, testCase] of cases.entries()) {
        const thread = createThread(db, noopNotifier, {
          projectId: project.id,
          providerId: "codex",
          title: `Scan limit thread ${index}`,
        });
        upsertThreadSearchSegments(db, {
          segments: [
            {
              threadId: thread.id,
              sourceKind: "assistant_message",
              sourceKey: "event:1",
              sourceSeq: 1,
              text: `${"x".repeat(testCase.needleStart - 1)} capneedle ${"y".repeat(100)}`,
            },
          ],
        });
      }

      const results = searchThreadsWithPendingInteractionState(db, {
        query: "capneedle",
        limitPerGroup: 20,
      });

      const matchesByTitle = new Map(
        results.active.results.map((result) => [
          result.thread.title,
          result.matches.find(
            (candidate) => candidate.sourceKind === "assistant_message",
          ),
        ]),
      );
      for (const [index, testCase] of cases.entries()) {
        const match = matchesByTitle.get(`Scan limit thread ${index}`);
        expect(match).toBeDefined();
        expect((match?.highlightRanges.length ?? 0) > 0).toBe(
          testCase.highlighted,
        );
      }
    } finally {
      closeConnection(db);
    }
  });

  it("creates the FTS index with a prefix index for typeahead queries", () => {
    const { db } = setup();
    try {
      const row = db.$client
        .prepare<[], { sql: string }>(
          "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'thread_search_segments_fts'",
        )
        .get();
      expect(row?.sql).toContain("prefix = '2 3'");
    } finally {
      closeConnection(db);
    }
  });

  it("finds multi-token queries split across thread segments", () => {
    const { db, project } = setup();
    try {
      const thread = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "alpha split title",
      });
      appendStoredThreadEvent(db, noopNotifier, {
        threadId: thread.id,
        type: "client/turn/requested",
        scope: threadScope(),
        data: turnRequestData([textInput("beta split message")]),
      });

      const results = searchThreadsWithPendingInteractionState(db, {
        query: "alpha beta",
        limitPerGroup: 20,
      });

      expect(results.active.results.map((result) => result.thread.id)).toEqual([
        thread.id,
      ]);
      expect(results.active.results[0]?.matches.map((match) => match.text)).toEqual([
        "alpha split title",
        "beta split message",
      ]);
    } finally {
      closeConnection(db);
    }
  });

  it("highlights unicode61 accent-folded matches", () => {
    const { db, project } = setup();
    try {
      const thread = createThread(db, noopNotifier, {
        projectId: project.id,
        providerId: "codex",
        title: "café planning",
      });

      const results = searchThreadsWithPendingInteractionState(db, {
        query: "cafe",
        limitPerGroup: 20,
      });

      expect(results.active.results.map((result) => result.thread.id)).toEqual([
        thread.id,
      ]);
      expect(results.active.results[0]?.matches[0]).toMatchObject({
        text: "café planning",
        highlightRanges: [{ start: 0, end: 4 }],
        sourceSeq: null,
      });
    } finally {
      closeConnection(db);
    }
  });
});
