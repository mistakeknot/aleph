// @vitest-environment jsdom

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { makeThreadListEntry } from "@bb/test-helpers/domain-fixtures";
import { createStore, Provider } from "jotai";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import { createPortal } from "react-dom";
import { MemoryRouter } from "react-router-dom";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ThreadActionsProvider } from "@/components/thread/ThreadActionsProvider";
import { RouteNavigationProvider } from "@/components/ui/app-route-anchor";
import { sidebarNavigationQueryKey } from "@/hooks/queries/query-keys";
import { splitLayoutAtom } from "@/lib/split-layout/atoms";
import {
  resetPluginSlotStoreForTest,
  setPluginSlotRegistrations,
} from "@/lib/plugin-slots";
import { pluginSdkAppImplementation } from "@/lib/plugin-sdk-app-impl";
import {
  useBbContext,
  useBbNavigate,
  useRpc,
  useSettings,
} from "@/lib/plugin-sdk-hooks";
import { resetAllCrashedPluginSlotsForTest } from "./PluginSlotMount";
import { PluginAppOverlays } from "./PluginAppOverlays";
import { makePluginRegistrationSet as registrationSet } from "@/test/fixtures/plugins";
import { LocationProbe } from "@/test/location-probe";
import {
  makeProjectWithThreadsResponse,
  makeSidebarBootstrapResponse,
} from "@/test/fixtures/projects";
import { createSinglePaneLayout } from "@/views/thread-detail/splitThreadNavigation";

vi.mock("@/components/dialogs/ThreadDeleteDialog", () => ({
  ThreadDeleteDialog: () => null,
}));

vi.mock("@/hooks/mutations/thread-state-mutations", () => {
  const mutation = () => ({
    isPending: false,
    mutate: vi.fn(),
    mutateAsync: vi.fn(),
  });
  return {
    useArchiveThreadAndChildren: mutation,
    useDeleteThread: mutation,
    useMarkThreadRead: mutation,
    useMarkThreadUnread: mutation,
    usePinThread: mutation,
    useUnarchiveThread: mutation,
    useUnpinThread: mutation,
    useUpdateThread: mutation,
  };
});

vi.mock("@/hooks/queries/host-queries", () => ({
  useHosts: () => ({ data: [] }),
}));

vi.mock("@/hooks/queries/system-queries", () => ({
  useSystemConfig: () => ({ data: undefined }),
}));

const useSidebarThreadActions =
  pluginSdkAppImplementation.experimental_useSidebarThreadActions;

function PortaledProbe() {
  const context = useBbContext();
  const navigate = useBbNavigate();
  const rpc = useRpc();
  const settings = useSettings();
  const sidebarThreadActions = useSidebarThreadActions();
  const [rpcResult, setRpcResult] = useState("idle");

  return (
    <div>
      <div data-testid="overlay-context">
        {context.projectId}/{context.threadId}
      </div>
      <div data-testid="overlay-settings">
        {settings.isLoading ? "loading" : settings.values?.mode}
      </div>
      <div data-testid="overlay-rpc">{rpcResult}</div>
      <div data-testid="overlay-sidebar-actions">
        {typeof sidebarThreadActions.openNewThread}
      </div>
      <button
        type="button"
        onClick={() => {
          void rpc.call("ping").then((result) => setRpcResult(String(result)));
        }}
      >
        Call RPC
      </button>
      <button type="button" onClick={() => navigate.toCompose()}>
        Go home
      </button>
    </div>
  );
}

function PortaledOverlay() {
  return createPortal(<PortaledProbe />, document.body);
}

afterEach(() => {
  cleanup();
  resetPluginSlotStoreForTest();
  resetAllCrashedPluginSlotsForTest();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("PluginAppOverlays", () => {
  it.each(
    (["sidebar", "navigate"] as const).flatMap((surface) => [
      { surface, options: { split: true, splitFraction: 1 / 3 }, right: 1 / 3 },
      { surface, options: { split: true }, right: 0.5 },
      { surface, options: { splitFraction: 1 / 3 }, right: null },
    ]),
  )(
    "opens a thread through $surface with $options",
    ({ surface, options, right }) => {
      function OpenThread() {
        const actions = useSidebarThreadActions();
        const { toThread, experimental_supportsThreadSplitFraction } =
          useBbNavigate();
        const open = surface === "sidebar" ? actions.open : toThread;
        return (
          <button
            type="button"
            disabled={
              surface === "navigate" &&
              !experimental_supportsThreadSplitFraction
            }
            onClick={() => open("thr_2", options)}
          >
            Open thread
          </button>
        );
      }
      setPluginSlotRegistrations(
        "office",
        registrationSet({
          appOverlays: [{ id: "widget", component: OpenThread }],
        }),
      );
      const queryClient = new QueryClient();
      queryClient.setQueryData(
        sidebarNavigationQueryKey(),
        makeSidebarBootstrapResponse({
          projects: [
            makeProjectWithThreadsResponse({
              id: "proj_1",
              threads: [
                makeThreadListEntry({ id: "thr_2", projectId: "proj_1" }),
              ],
            }),
          ],
        }),
      );
      const store = createStore();
      const initial = createSinglePaneLayout({
        projectId: "proj_1",
        threadId: "thr_1",
      });
      store.set(splitLayoutAtom, initial);

      render(
        <Provider store={store}>
          <QueryClientProvider client={queryClient}>
            <MemoryRouter initialEntries={["/projects/proj_1/threads/thr_1"]}>
              <RouteNavigationProvider>
                <ThreadActionsProvider>
                  <PluginAppOverlays />
                  <LocationProbe />
                </ThreadActionsProvider>
              </RouteNavigationProvider>
            </MemoryRouter>
          </QueryClientProvider>
        </Provider>,
      );

      fireEvent.click(screen.getByRole("button", { name: "Open thread" }));
      expect(screen.getByTestId("location").textContent).toBe(
        "/projects/proj_1/threads/thr_2",
      );
      const root = store.get(splitLayoutAtom)?.root;
      if (right === null) {
        expect(root).toEqual(initial.root);
      } else {
        expect(root).toMatchObject({
          type: "split",
          sizes: [1 - right, right],
          children: [initial.root, { content: { threadId: "thr_2" } }],
        });
      }
    },
  );

  it("does not render an existing overlay when another one registers", () => {
    const firstRender = vi.fn();
    function First() {
      firstRender();
      return <div>first overlay</div>;
    }
    function Second() {
      return <div>second overlay</div>;
    }
    setPluginSlotRegistrations(
      "first",
      registrationSet({
        appOverlays: [{ id: "first", component: First }],
      }),
    );
    render(
      <MemoryRouter>
        <PluginAppOverlays />
      </MemoryRouter>,
    );

    expect(firstRender).toHaveBeenCalledTimes(1);
    act(() => {
      setPluginSlotRegistrations(
        "second",
        registrationSet({
          appOverlays: [{ id: "second", component: Second }],
        }),
      );
    });

    expect(screen.getByText("second overlay")).toBeDefined();
    expect(firstRender).toHaveBeenCalledTimes(1);
  });

  it("keeps sidebar thread actions available through a portal and route change", async () => {
    const fetchMock = vi.fn(async (input: string | URL | Request) => {
      const url = String(input);
      if (url.endsWith("/settings")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({ ok: true, values: { mode: "floating" } }),
        };
      }
      return {
        ok: true,
        status: 200,
        json: async () => ({ ok: true, result: "pong" }),
      };
    });
    vi.stubGlobal("fetch", fetchMock);
    setPluginSlotRegistrations(
      "office",
      registrationSet({
        appOverlays: [{ id: "widget", component: PortaledOverlay }],
      }),
    );
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/projects/proj_1/threads/thr_1"]}>
          <RouteNavigationProvider>
            <ThreadActionsProvider>
              <PluginAppOverlays />
              <LocationProbe />
            </ThreadActionsProvider>
          </RouteNavigationProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(screen.getByTestId("overlay-context").textContent).toBe(
      "proj_1/thr_1",
    );
    expect(await screen.findByText("floating")).toBeDefined();
    expect(screen.getByTestId("overlay-sidebar-actions").textContent).toBe(
      "function",
    );
    fireEvent.click(screen.getByRole("button", { name: "Call RPC" }));
    expect(await screen.findByText("pong")).toBeDefined();
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/plugins/office/rpc/ping",
      expect.objectContaining({ method: "POST" }),
    );

    fireEvent.click(screen.getByRole("button", { name: "Go home" }));
    expect(screen.getByTestId("location").textContent).toBe("/");
    expect(screen.getByTestId("overlay-rpc").textContent).toBe("pong");
    expect(screen.getByTestId("overlay-sidebar-actions").textContent).toBe(
      "function",
    );
  });

  it("hides a crashing overlay without unmounting additive siblings", () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    vi.spyOn(console, "warn").mockImplementation(() => {});
    function Crashes(): never {
      throw new Error("overlay crashed");
    }
    function Fine() {
      return <div>fine overlay</div>;
    }
    setPluginSlotRegistrations(
      "broken",
      registrationSet({
        appOverlays: [{ id: "broken", component: Crashes }],
      }),
    );
    setPluginSlotRegistrations(
      "fine",
      registrationSet({
        appOverlays: [{ id: "fine", component: Fine }],
      }),
    );

    render(
      <MemoryRouter>
        <PluginAppOverlays />
      </MemoryRouter>,
    );

    expect(screen.getByText("fine overlay")).toBeDefined();
    expect(screen.queryByText("plugin broken crashed")).toBeNull();
  });
});
