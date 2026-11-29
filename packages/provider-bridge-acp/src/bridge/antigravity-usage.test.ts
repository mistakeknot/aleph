import { execPortableFile } from "@bb/process-utils";
import { afterEach, expect, it, vi } from "vitest";
import { getAcpProviderUsage } from "./provider-maintenance.js";

vi.mock("@bb/process-utils", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@bb/process-utils")>()),
  execPortableFile: vi.fn(),
}));

afterEach(() => vi.resetAllMocks());

const readUsage = () =>
  getAcpProviderUsage({
    maintenance: undefined,
    command: "agy-wrapper",
    dialectId: "antigravity",
    env: { GOOGLE_API_KEY: "synthetic-key" },
  });

it("reads bounded native CLI output and returns only shaped subscription quota", async () => {
  vi.mocked(execPortableFile).mockResolvedValue({
    stdout: JSON.stringify({
      account: "synthetic@example.test",
      command: {
        data: {
          groups: [
            {
              buckets: [
                {
                  id: "models",
                  name: "Model quota",
                  description: "discarded",
                  window: "5h",
                  remaining_fraction: 0.75,
                  reset_time: "2030-01-01T00:00:00Z",
                },
                {
                  id: "broken",
                  name: "Invalid",
                  window: "5h",
                  remaining_fraction: -1,
                },
              ],
            },
          ],
        },
      },
    }),
    stderr: "discarded stderr",
  });
  expect(await readUsage()).toEqual({
    supported: true,
    usage: {
      status: "ok",
      accountEmail: null,
      planLabel: null,
      windows: [
        {
          antigravityBucketId: '["models","5h"]',
          label: "Model quota",
          usedPercent: 25,
          resetsAt: "2030-01-01T00:00:00.000Z",
        },
      ],
    },
  });
  expect(execPortableFile).toHaveBeenCalledWith(
    "agy",
    ["--print", "/usage", "--output-format", "json"],
    expect.objectContaining({ timeout: 15_000, maxBuffer: 1_048_576 }),
  );
  expect(
    vi.mocked(execPortableFile).mock.calls[0]?.[2]?.env,
  ).not.toHaveProperty("GOOGLE_API_KEY");
});

it("returns a generic error when agy returns unusable output", async () => {
  vi.mocked(execPortableFile).mockResolvedValue({
    stdout: "synthetic confidential error",
    stderr: "",
  });
  expect(await readUsage()).toMatchObject({
    supported: true,
    usage: {
      status: "error",
      message: "Antigravity subscription usage could not be read.",
    },
  });
});
