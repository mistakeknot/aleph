import { createAsyncTtlMemo, type AsyncTtlMemo } from "@bb/async-cache";
import type {
  ProviderUsage,
  ProviderUsageResponse,
  HostDaemonOnlineRpcResult,
} from "@bb/host-daemon-contract";
import type { SystemUsageLimitsQuery } from "@bb/server-contract";
import type { AppDeps } from "../../types.js";
import { COMMAND_TIMEOUT_MS } from "../../constants.js";
import { callHostRetryableOnlineRpc } from "../hosts/online-rpc.js";
import {
  assertUsableHostId,
  requirePrimaryHostId,
} from "../hosts/primary-host.js";
import { listSystemProviderInfos } from "./execution-options.js";
import { resolveBridgeLaunchForProviderId } from "./provider-bridge-launch.js";
import { createAntigravityBurnTracker } from "./antigravity-burn.js";
import { mapProviderMaintenanceRequests } from "./provider-maintenance-concurrency.js";

type UsageResult = HostDaemonOnlineRpcResult<"provider.usage">;
type BurnTracker = ReturnType<typeof createAntigravityBurnTracker>;
const usageCaches = new WeakMap<
  object,
  {
    memo: AsyncTtlMemo<string, UsageResult>;
    trackers: Map<string, BurnTracker>;
  }
>();

function providerUsageCache(deps: AppDeps) {
  let cache = usageCaches.get(deps.db);
  if (!cache) {
    const memo = createAsyncTtlMemo<string, UsageResult>({
      maxEntries: 1_024,
      ttlMs: (result) =>
        result.supported && result.usage.status === "error" ? 0 : 10_000,
    });
    const trackers = new Map<string, BurnTracker>();
    cache = { memo, trackers };
    usageCaches.set(deps.db, cache);
    deps.hub.onChangedMessage((message) => {
      if (
        message.entity === "host" &&
        message.changes.some(
          (change) =>
            change === "host-connected" || change === "host-disconnected",
        )
      ) {
        const belongsToHost = (key: string) => key.startsWith(`${message.id} `);
        memo.invalidateWhere(belongsToHost);
        for (const key of trackers.keys()) {
          if (belongsToHost(key)) trackers.delete(key);
        }
      }
    });
  }
  return cache;
}

export async function getProviderUsageLimits(
  deps: AppDeps,
  query: SystemUsageLimitsQuery,
): Promise<ProviderUsageResponse> {
  const hostId = query.hostId ?? requirePrimaryHostId(deps);
  assertUsableHostId(deps, { hostId });
  const providers = await listSystemProviderInfos(deps, {
    hostId,
    capability: "usage",
    onlyProviderId: query.providerId,
  });
  const entries = await mapProviderMaintenanceRequests(
    providers,
    async (provider): Promise<[string, ProviderUsage] | null> => {
      if (!provider.maintenance.usage) return null;
      const bridgeLaunch = resolveBridgeLaunchForProviderId(deps, provider.id);
      if (bridgeLaunch === null) return null;
      try {
        const { memo, trackers } = providerUsageCache(deps);
        const key = `${hostId} ${provider.id} ${deps.providerRegistry.getRegistrationRevision()} ${JSON.stringify(bridgeLaunch)}`;
        const result = await memo.run(
          key,
          async () => {
            const track = trackers.get(key) ?? createAntigravityBurnTracker();
            if (provider.pluginId === "provider-acp" && !trackers.has(key)) {
              if (trackers.size >= 1_024) {
                const oldest = trackers.keys().next();
                if (!oldest.done) trackers.delete(oldest.value);
              }
              trackers.set(key, track);
            }
            try {
              const current = await callHostRetryableOnlineRpc(deps, {
                hostId,
                timeoutMs: COMMAND_TIMEOUT_MS,
                command: {
                  type: "provider.usage",
                  providerId: provider.id,
                  bridgeLaunch,
                },
              });
              if (
                trackers.get(key) === track &&
                current.supported &&
                current.usage.status === "ok" &&
                current.usage.windows.some(
                  (window) => window.antigravityBucketId !== undefined,
                )
              ) {
                return {
                  supported: true,
                  usage: track(current.usage, Date.now()),
                };
              }
              if (trackers.get(key) === track) trackers.delete(key);
              return current;
            } catch (error) {
              if (trackers.get(key) === track) trackers.delete(key);
              throw error;
            }
          },
          { refresh: query.refresh === "true" },
        );
        return result.supported ? [provider.id, result.usage] : null;
      } catch {
        return [
          provider.id,
          {
            status: "error",
            message: "Provider usage could not be loaded.",
            planLabel: null,
            accountEmail: null,
          },
        ];
      }
    },
  );
  return Object.fromEntries(
    entries.filter((entry): entry is [string, ProviderUsage] => entry !== null),
  );
}
