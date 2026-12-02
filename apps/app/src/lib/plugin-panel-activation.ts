import { atom, useAtomValue, useStore } from "jotai";
import { atomFamily } from "jotai-family";
import { useCallback } from "react";
import { useNavigate } from "react-router-dom";
import { getPluginPanelRoutePath } from "@/lib/route-paths";

const activationIdForRoute = atomFamily((_rootPath: string) =>
  atom<number | undefined>(undefined),
);

export function usePluginPanelActivationId(
  pluginId: string,
  panelPath: string,
) {
  return useAtomValue(
    activationIdForRoute(
      getPluginPanelRoutePath({ pluginId, path: panelPath }),
    ),
  );
}

export function useActivatePluginPanel() {
  const store = useStore();
  const navigate = useNavigate();
  return useCallback(
    (rootPath: string) => {
      store.set(
        activationIdForRoute(rootPath),
        (previous) => (previous ?? 0) + 1,
      );
      void navigate(rootPath);
    },
    [store, navigate],
  );
}
