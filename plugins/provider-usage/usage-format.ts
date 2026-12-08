import type { UsageBurn } from "./usage-forecast.js";

export function usageBarColorClass(usedPercent: number): string {
  if (usedPercent >= 95) return "bg-destructive";
  if (usedPercent >= 80) return "bg-warning";
  return "bg-primary";
}

export function formatUsageReset(resetsAt: string | null): string | null {
  if (resetsAt === null) return null;
  const reset = new Date(resetsAt);
  if (Number.isNaN(reset.getTime())) return null;
  const diffMs = reset.getTime() - Date.now();
  if (diffMs <= 0) return "Resetting now";
  const minutes = Math.round(diffMs / 60_000);
  if (minutes < 60) return `Resets in ${minutes} min`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) {
    const remainingMinutes = minutes % 60;
    return remainingMinutes === 0
      ? `Resets in ${hours} hr`
      : `Resets in ${hours} hr ${remainingMinutes} min`;
  }
  const withinWeek = diffMs < 7 * 24 * 60 * 60_000;
  const formatted = reset.toLocaleString(undefined, {
    weekday: withinWeek ? "short" : undefined,
    month: withinWeek ? undefined : "short",
    day: withinWeek ? undefined : "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
  return `Resets ${formatted}`;
}

export function formatUsdCents(
  cents: number,
  alwaysShowCents: boolean,
): string {
  return new Intl.NumberFormat(undefined, {
    style: "currency",
    currency: "USD",
    minimumFractionDigits: alwaysShowCents || cents % 100 !== 0 ? 2 : 0,
    maximumFractionDigits: 2,
  }).format(cents / 100);
}

export function formatUsageDuration(ms: number): string {
  const minutes = Math.ceil(ms / 60_000);
  if (minutes < 60) return `${minutes}m`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24)
    return minutes % 60 === 0 ? `${hours}h` : `${hours}h ${minutes % 60}m`;
  const days = Math.floor(hours / 24);
  return hours % 24 === 0 ? `${days}d` : `${days}d ${hours % 24}h`;
}

export function describeMeasuredUsageBurn(rate: number | null): string {
  return rate === null
    ? "Burn rate unavailable"
    : `${formatUsageBurnRate(rate)} percentage points/hour`;
}

export function formatUsageBurnRate(percentPerHour: number): string {
  if (percentPerHour <= 0) return "0";
  if (percentPerHour < 0.05) return "<0.1";
  if (percentPerHour < 10) return String(Number(percentPerHour.toFixed(1)));
  return String(Math.round(percentPerHour));
}

export function describeUsageBurn(burn: UsageBurn): string {
  if (burn.percentPerHour <= 0) return "No usage reported in the last reading";
  const rate = formatUsageBurnRate(burn.percentPerHour);
  const outlook =
    burn.runsOutInMs === null
      ? "projected to last until reset"
      : burn.runsOutInMs <= 0
        ? "projected limit time has passed"
        : `projected to run out in ${formatUsageDuration(burn.runsOutInMs)}`;
  return `Cycle average ${rate}%/hr from one reading · ${outlook}`;
}
