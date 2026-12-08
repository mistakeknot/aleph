import type { BbPluginApi } from "@get-bb/plugin-sdk";
import { z } from "zod";
import {
  ANTIGRAVITY_STALE_AFTER_MS,
  type AntigravityQuota,
} from "./contracts.js";

const PROVIDER_ID = "acp-agy";

const bucketSchema = z.object({
  antigravityBucketId: z.string().min(1),
  label: z.string().min(1),
  usedPercent: z.number().min(0).max(100),
  resetsAt: z.iso.datetime().nullable().catch(null),
  observedAt: z.number().int().nonnegative().nullish().catch(null),
  burnRatePercentPerHour: z.number().nonnegative().nullish().catch(null),
});

export async function readAntigravityQuota(
  sdk: BbPluginApi["sdk"],
  now: () => number,
): Promise<AntigravityQuota | undefined> {
  let providers: Awaited<ReturnType<typeof sdk.providers.list>>;
  try {
    providers = await sdk.providers.list({ capability: "usage" });
  } catch {
    return undefined;
  }
  const profile = providers.find(
    (provider) =>
      provider.id === PROVIDER_ID && provider.pluginId === "provider-acp",
  );
  if (profile === undefined) return undefined;

  let usage:
    | Awaited<ReturnType<typeof sdk.system.usageLimits>>[string]
    | undefined;
  try {
    usage = (await sdk.system.usageLimits({ providerId: profile.id }))[
      profile.id
    ];
  } catch {
    return { profileLabel: profile.displayName, buckets: [] };
  }
  const buckets: AntigravityQuota["buckets"] = [];
  const asOf = now();
  for (const raw of usage?.status === "ok" ? usage.windows : []) {
    const bucket = bucketSchema.safeParse(raw);
    if (!bucket.success) continue;
    const {
      antigravityBucketId,
      label,
      usedPercent,
      resetsAt,
      observedAt,
      burnRatePercentPerHour,
    } = bucket.data;
    const sampleAgeMs =
      observedAt == null || observedAt > asOf ? null : asOf - observedAt;
    const stale =
      sampleAgeMs === null ||
      sampleAgeMs > ANTIGRAVITY_STALE_AFTER_MS ||
      (resetsAt !== null && Date.parse(resetsAt) <= asOf);
    buckets.push({
      id: antigravityBucketId,
      label,
      remainingPercent: 100 - usedPercent,
      resetsAt,
      observedAt: observedAt ?? null,
      sampleAgeMs,
      stale,
      burnRatePercentPerHour:
        stale || resetsAt === null ? null : (burnRatePercentPerHour ?? null),
    });
  }
  return { profileLabel: profile.displayName, buckets };
}
