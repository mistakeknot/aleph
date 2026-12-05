const HOUR_MS = 60 * 60_000;
const WINDOW_DURATION_MS = {
  "five-hour": 5 * HOUR_MS,
  daily: 24 * HOUR_MS,
  weekly: 7 * 24 * HOUR_MS,
} as const;
const MIN_ELAPSED_FOR_BURN_MS = 10 * 60_000;
const MAX_OBSERVATION_AGE_MS = HOUR_MS;

export interface UsageBurn {
  percentPerHour: number;
  runsOutInMs: number | null;
}

interface ForecastWindow {
  kind?: "five-hour" | "daily" | "weekly" | "custom";
  usedPercent: number;
  resetsAt: string | null;
  observedAt?: number;
  limitReached?: boolean;
}

function hasReset(window: ForecastWindow, now: number): boolean {
  return window.resetsAt !== null && Date.parse(window.resetsAt) <= now;
}

function usageLimitReached(window: ForecastWindow, now: number): boolean {
  return (
    !hasReset(window, now) &&
    (window.limitReached === true || window.usedPercent >= 100)
  );
}

export function usageBurnRate(
  window: ForecastWindow,
  now: number,
): UsageBurn | null {
  const { kind, observedAt, resetsAt, usedPercent } = window;
  if (kind === undefined || kind === "custom" || resetsAt === null) return null;
  if (usageLimitReached(window, now) || hasReset(window, now)) return null;
  if (observedAt === undefined || now - observedAt > MAX_OBSERVATION_AGE_MS)
    return null;
  const resetAt = Date.parse(resetsAt);
  const elapsedMs = WINDOW_DURATION_MS[kind] - (resetAt - observedAt);
  if (!Number.isFinite(elapsedMs) || elapsedMs < MIN_ELAPSED_FOR_BURN_MS)
    return null;
  if (usedPercent > 0 && usedPercent < 2) return null;
  const percentPerHour = usedPercent / (elapsedMs / HOUR_MS);
  if (percentPerHour <= 0) return { percentPerHour, runsOutInMs: null };
  const runOutAt =
    observedAt + ((100 - usedPercent) / percentPerHour) * HOUR_MS;
  return {
    percentPerHour,
    runsOutInMs: runOutAt < resetAt ? runOutAt - now : null,
  };
}

export function describeUnavailableUsageBurn(
  window: ForecastWindow,
  now: number,
): string | null {
  if (hasReset(window, now)) return "Awaiting a reading after reset";
  if (usageLimitReached(window, now)) return "Last reading reached the limit";
  if (
    window.kind === undefined ||
    window.kind === "custom" ||
    window.resetsAt === null
  )
    return null;
  if (
    window.observedAt !== undefined &&
    now - window.observedAt > MAX_OBSERVATION_AGE_MS
  )
    return "Reading is too old to estimate";
  return "Insufficient quota data to estimate";
}

export function usageProjectedPercent(
  window: ForecastWindow,
  burn: UsageBurn,
  now: number,
): number | null {
  if (window.resetsAt === null) return null;
  const remainingMs = Date.parse(window.resetsAt) - (window.observedAt ?? now);
  if (!Number.isFinite(remainingMs) || remainingMs <= 0) return null;
  return Math.min(
    100,
    window.usedPercent + burn.percentPerHour * (remainingMs / HOUR_MS),
  );
}

interface ExhaustionSortable {
  refreshFailure?: string;
  usage: {
    status: string;
    windows?: readonly ForecastWindow[];
  } | null;
}

function exhaustionKey(
  account: ExhaustionSortable,
  now: number,
): { runsOutInMs: number; remainingPercent: number } {
  let runsOutInMs = Number.POSITIVE_INFINITY;
  let remainingPercent = 100;
  const windows =
    account.refreshFailure === undefined && account.usage?.status === "ok"
      ? (account.usage.windows ?? [])
      : [];
  for (const window of windows) {
    const burn = usageBurnRate(window, now);
    if (hasReset(window, now)) continue;
    if (usageLimitReached(window, now)) runsOutInMs = 0;
    else if (burn?.runsOutInMs != null)
      runsOutInMs = Math.min(runsOutInMs, Math.max(0, burn.runsOutInMs));
    remainingPercent = Math.min(remainingPercent, 100 - window.usedPercent);
  }
  return { runsOutInMs, remainingPercent };
}

export function sortAccountsByExhaustion<T extends ExhaustionSortable>(
  accounts: readonly T[],
  now: number,
): T[] {
  return accounts
    .map((account) => ({ account, key: exhaustionKey(account, now) }))
    .sort((a, b) =>
      a.key.runsOutInMs !== b.key.runsOutInMs
        ? a.key.runsOutInMs < b.key.runsOutInMs
          ? -1
          : 1
        : a.key.remainingPercent - b.key.remainingPercent,
    )
    .map(({ account }) => account);
}
