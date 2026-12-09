import type { ProviderUsage } from "@bb/host-daemon-contract";

type UsageWindow = Extract<ProviderUsage, { status: "ok" }>["windows"][number];

export function createAntigravityBurnTracker() {
  let previous:
    | { observedAt: number; windows: Map<string, UsageWindow> }
    | undefined;

  return (
    usage: Extract<ProviderUsage, { status: "ok" }>,
    observedAt: number,
  ): ProviderUsage => {
    const buckets = new Map<string, UsageWindow>();
    const windows = usage.windows.map((window) => {
      const id = window.antigravityBucketId;
      if (id === undefined) return window;
      buckets.set(id, window);
      const before = previous?.windows.get(id);
      const elapsedMs = observedAt - (previous?.observedAt ?? observedAt);
      const comparable =
        before !== undefined &&
        elapsedMs > 0 &&
        before.resetsAt === window.resetsAt &&
        window.resetsAt !== null &&
        Date.parse(window.resetsAt) > observedAt &&
        window.usedPercent >= before.usedPercent;
      return {
        ...window,
        observedAt,
        burnRatePercentPerHour: comparable
          ? ((window.usedPercent - before.usedPercent) * 3_600_000) / elapsedMs
          : null,
      };
    });
    previous = { observedAt, windows: buckets };
    return { ...usage, windows };
  };
}
