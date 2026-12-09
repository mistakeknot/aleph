import { describe, expect, it, vi } from "vitest";
import { openThreadInSplit } from "./openThreadInSplit";
import {
  countPanes,
  findPaneByThread,
  splitPane,
  type SplitLayout,
} from "./index";

function layout(threadId = "thread-1"): SplitLayout {
  return {
    root: {
      type: "pane",
      paneId: "pane-1",
      content: { kind: "thread", projectId: "project-1", threadId },
    },
    focusedPaneId: "pane-1",
  };
}

function eightPanes(): SplitLayout {
  return {
    root: {
      type: "split",
      dir: "row",
      sizes: Array.from({ length: 8 }, () => 0.125),
      children: Array.from({ length: 8 }, (_, index) => ({
        type: "pane" as const,
        paneId: `pane-${index + 1}`,
        content: {
          kind: "thread" as const,
          projectId: "project-1",
          threadId: `thread-${index + 1}`,
        },
      })),
    },
    focusedPaneId: "pane-1",
  };
}

describe("openThreadInSplit", () => {
  it.each([
    [undefined, 0.5],
    [1 / 3, 1 / 3],
    [-1, 0.15],
    [2, 0.85],
    [Number.NaN, 0.5],
  ])(
    "opens the new right pane with fraction %s at width share %s",
    (splitFraction, expected) => {
      const before = layout();
      let current = before;
      openThreadInSplit({
        store: {
          get: () => current,
          set: (_atom, value) => {
            current = value;
          },
        },
        navigate: vi.fn(),
        projectId: "project-1",
        threadId: "thread-2",
        isCompact: false,
        splitFraction,
      });

      expect(current.root).toMatchObject({
        type: "split",
        dir: "row",
        children: [before.root, { paneId: current.focusedPaneId }],
        sizes: [1 - expected, expected],
      });
      expect(current.focusedPaneId).not.toBe(before.focusedPaneId);
    },
  );

  it("preserves search deep-link state when creating a split", () => {
    let current = layout();
    const navigate = vi.fn();
    openThreadInSplit({
      store: {
        get: () => current,
        set: (_atom, value) => {
          current = value;
        },
      },
      navigate,
      projectId: "project-1",
      threadId: "thread-2",
      isCompact: false,
      state: { searchMessageSeq: 42, searchThreadId: "thread-2" },
    });

    expect(current.root.type).toBe("split");
    expect(navigate).toHaveBeenCalledWith(
      "/projects/project-1/threads/thread-2",
      {
        state: { searchMessageSeq: 42, searchThreadId: "thread-2" },
      },
    );
  });

  it("keeps existing sibling panes when sizing a third right pane", () => {
    const before = splitPane(layout(), "pane-1", "right", {
      kind: "thread",
      projectId: "project-1",
      threadId: "thread-2",
    });
    let current = before;
    openThreadInSplit({
      store: {
        get: () => current,
        set: (_atom, value) => {
          current = value;
        },
      },
      navigate: vi.fn(),
      projectId: "project-1",
      threadId: "thread-3",
      isCompact: false,
      splitFraction: 0.4,
    });

    expect(current.root).toMatchObject({
      type: "split",
      sizes: [0.3, 0.3, 0.4],
      children: [
        { paneId: "pane-1" },
        { paneId: before.focusedPaneId },
        { paneId: current.focusedPaneId, content: { threadId: "thread-3" } },
      ],
    });
  });

  it("keeps replace semantics and state when the result is already open", () => {
    const current = layout("thread-2");
    const navigate = vi.fn();
    openThreadInSplit({
      store: { get: () => current, set: vi.fn() },
      navigate,
      projectId: "project-1",
      threadId: "thread-2",
      isCompact: false,
      state: { searchMessageSeq: 7, searchThreadId: "thread-2" },
      splitFraction: 1 / 3,
    });

    expect(navigate).toHaveBeenCalledWith(
      "/projects/project-1/threads/thread-2",
      {
        replace: true,
        state: { searchMessageSeq: 7, searchThreadId: "thread-2" },
      },
    );
  });

  it("coerces to a replace of the focused pane at the eight-pane cap", () => {
    let current = eightPanes();
    const navigate = vi.fn();
    openThreadInSplit({
      store: {
        get: () => current,
        set: (_atom, value) => {
          current = value;
        },
      },
      navigate,
      projectId: "project-1",
      threadId: "thread-9",
      isCompact: false,
      splitFraction: 1 / 3,
    });

    expect(countPanes(current.root)).toBe(8);
    expect(
      findPaneByThread(current.root, "project-1", "thread-9")?.paneId,
    ).toBe("pane-1");
    expect(findPaneByThread(current.root, "project-1", "thread-1")).toBeNull();
    expect(navigate).toHaveBeenCalledWith(
      "/projects/project-1/threads/thread-9",
      undefined,
    );
  });

  it("plain-navigates without touching the layout on compact viewports", () => {
    const set = vi.fn();
    const navigate = vi.fn();
    openThreadInSplit({
      store: { get: () => layout(), set },
      navigate,
      projectId: "project-1",
      threadId: "thread-9",
      isCompact: true,
      splitFraction: 1 / 3,
    });

    expect(set).not.toHaveBeenCalled();
    expect(navigate).toHaveBeenCalledWith(
      "/projects/project-1/threads/thread-9",
      undefined,
    );
  });
});
