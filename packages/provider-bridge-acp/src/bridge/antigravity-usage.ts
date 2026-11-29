import { execPortableFile } from "@bb/process-utils";
import type {
  ProviderUsageResult,
  ProviderUsageWindow,
} from "@bb/provider-bridge-protocol";
import { homedir } from "node:os";
import { basename, isAbsolute } from "node:path";
import { z } from "zod";

const usageOutputSchema = z.object({
  command: z.object({
    data: z.object({
      groups: z.array(z.object({ buckets: z.array(z.unknown()) })),
    }),
  }),
});
const bucketSchema = z.object({
  id: z
    .string()
    .trim()
    .min(1)
    .max(128)
    .regex(/^[\w .:/+-]+$/u),
  name: z
    .string()
    .trim()
    .min(1)
    .max(128)
    .regex(/^[\p{L}\p{N}\p{P}\p{Zs}+]+$/u),
  window: z
    .string()
    .trim()
    .min(1)
    .max(64)
    .regex(/^[\w .:/+-]+$/u),
  remaining_fraction: z.number().min(0).max(1),
  reset_time: z.iso.datetime({ offset: true }).nullish().catch(null),
});

function unavailable(
  message = "Antigravity subscription usage could not be read.",
): ProviderUsageResult {
  return {
    supported: true,
    usage: {
      status: "error",
      message,
      accountEmail: null,
      planLabel: null,
    },
  };
}

export async function readAntigravityUsage(
  launchCommand: string | null,
): Promise<ProviderUsageResult> {
  const command =
    launchCommand !== null &&
    isAbsolute(launchCommand) &&
    /^agy(?:\.exe)?$/u.test(basename(launchCommand))
      ? launchCommand
      : "agy";
  const {
    PATH,
    PATHEXT,
    HOME,
    USERPROFILE,
    APPDATA,
    LOCALAPPDATA,
    SystemRoot,
    XDG_CONFIG_HOME,
    XDG_DATA_HOME,
    XDG_CACHE_HOME,
    XDG_RUNTIME_DIR,
    TMPDIR,
    TEMP,
    TMP,
    LANG,
  } = process.env;
  const options = {
    cwd: homedir(),
    env: {
      PATH,
      PATHEXT,
      HOME,
      USERPROFILE,
      APPDATA,
      LOCALAPPDATA,
      SystemRoot,
      XDG_CONFIG_HOME,
      XDG_DATA_HOME,
      XDG_CACHE_HOME,
      XDG_RUNTIME_DIR,
      TMPDIR,
      TEMP,
      TMP,
      LANG,
      HTTP_PROXY: "",
      HTTPS_PROXY: "",
      NO_PROXY: "",
      http_proxy: "",
      https_proxy: "",
      no_proxy: "",
    },
    timeout: 15_000,
    maxBuffer: 1_048_576,
  };
  try {
    const version = await execPortableFile(command, ["--version"], {
      ...options,
      timeout: 3_000,
    });
    if (!/(?<![\w.-])v?1\.5\.20(?![\w.+-])/u.test(version.stdout.trim())) {
      return unavailable("Antigravity subscription usage requires agy 1.5.20.");
    }
    const { stdout } = await execPortableFile(
      command,
      ["--print", "/usage", "--output-format", "json"],
      options,
    );
    const output = usageOutputSchema.parse(JSON.parse(stdout));
    const buckets = new Map<string, ProviderUsageWindow | null>();
    for (const group of output.command.data.groups) {
      for (const raw of group.buckets) {
        const bucket = bucketSchema.safeParse(raw);
        if (!bucket.success) continue;
        const { id, name, window, remaining_fraction, reset_time } =
          bucket.data;
        const antigravityBucketId = JSON.stringify([id, window]);
        buckets.set(
          antigravityBucketId,
          buckets.has(antigravityBucketId)
            ? null
            : {
                antigravityBucketId,
                label: name,
                usedPercent: 100 - remaining_fraction * 100,
                resetsAt:
                  reset_time == null
                    ? null
                    : new Date(reset_time).toISOString(),
              },
        );
      }
    }
    const windows = [...buckets.values()].filter((window) => window !== null);
    if (windows.length === 0) return unavailable();
    return {
      supported: true,
      usage: {
        status: "ok",
        accountEmail: null,
        planLabel: null,
        windows,
      },
    };
  } catch (error) {
    if (error instanceof Error && "code" in error && error.code === "ENOENT") {
      return { supported: true, usage: { status: "not_installed" } };
    }
    return unavailable();
  }
}
