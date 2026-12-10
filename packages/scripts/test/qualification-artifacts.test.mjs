import { createHash } from "node:crypto";
import { existsSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it } from "vitest";
import {
  ProvisionError,
  credentialVariables,
  fetchPinned,
  provision,
  readManifest,
  resolveCachePath,
} from "../../../scripts/qualification/provision.mjs";

const ROOT = fileURLToPath(new URL("../../../", import.meta.url));
const read = (relative) => readFileSync(path.join(ROOT, relative), "utf8");
const manifest = JSON.parse(read("scripts/qualification/artifacts.json"));
const byId = Object.fromEntries(manifest.artifacts.map((a) => [a.id, a]));

function frpPins() {
  const version = read("packages/tunnel-contract/src/next.ts").match(
    /export const FRP_VERSION = "([^"]+)"/u,
  )?.[1];
  const source = read("packages/frp-client/src/binary.ts");
  const base = source.match(/FRP_RELEASE_BASE_URL =\s*"([^"]+)"/u)?.[1];
  const pins = {};
  for (const [, name, sha] of source.matchAll(
    /\[`(frp_\$\{FRP_VERSION\}_[a-z0-9_]+\.(?:tar\.gz|zip))`\]:\s*"([0-9a-f]{64})"/gu,
  )) {
    pins[name.replace("${FRP_VERSION}", version)] = sha;
  }
  return { version, base, pins };
}

describe("qualification manifest stays in step with the repository", () => {
  it("pins the frp version and archives that frp-client pins", () => {
    const { version, base, pins } = frpPins();
    expect(version).toBeTruthy();
    expect(manifest.frp.version).toBe(version);
    for (const target of ["linux_amd64.tar.gz", "windows_amd64.zip"]) {
      const fileName = `frp_${version}_${target}`;
      const id = `frp-${target.split(".")[0].replace("_", "-")}`;
      const artifact = byId[id];
      expect(artifact, id).toBeDefined();
      expect(artifact.sha256).toBe(pins[fileName]);
      expect(artifact.url).toBe(`${base}/v${version}/${fileName}`);
      expect(artifact.cachePath).toBe(`bb-frp/${version}/${fileName}`);
    }
  });

  it("pins the Electron version the desktop app and lockfile use", () => {
    const desktop = JSON.parse(read("apps/desktop/package.json"));
    const pinned =
      desktop.devDependencies?.electron ?? desktop.dependencies?.electron;
    expect(manifest.electron.version).toBe(pinned);
    const lock = read("pnpm-lock.yaml");
    const entry = lock.match(
      new RegExp(
        `\\n  electron@${pinned.replaceAll(".", "\\.")}:\\n    resolution: \\{integrity: (\\S+)\\}`,
        "u",
      ),
    );
    expect(entry?.[1]).toBe(manifest.electron.npmIntegrity);
  });

  it("pins the Electron archive the installer validates, at its cache path", () => {
    const { version } = manifest.electron;
    const fileName = `electron-v${version}-linux-x64.zip`;
    const artifact = byId["electron-linux-x64"];
    const url = `https://github.com/electron/electron/releases/download/v${version}/${fileName}`;
    expect(artifact.url).toBe(url);
    const require = createRequire(path.join(ROOT, "apps/desktop/package.json"));
    const checksums = JSON.parse(
      readFileSync(require.resolve("electron/checksums.json"), "utf8"),
    );
    expect(artifact.sha256).toBe(checksums[fileName]);
    const dir = createHash("sha256")
      .update(url.slice(0, url.lastIndexOf("/")))
      .digest("hex");
    expect(artifact.cachePath).toBe(`electron/${dir}/${fileName}`);
  });

  it("names exactly three hosts and only fetches from them", async () => {
    expect(manifest.allowedHosts).toHaveLength(3);
    await expect(readManifest()).resolves.toBeTruthy();
  });
});

function response(status, { location, body = "" } = {}) {
  const headers = location ? { location } : {};
  return new Response(status === 200 ? body : null, { status, headers });
}

describe("provisioning fails closed", () => {
  const hosts = manifest.allowedHosts;
  let dir;
  afterEach(() => {
    if (dir) rmSync(dir, { recursive: true, force: true });
    dir = undefined;
  });

  it("follows redirects only to allowed hosts", async () => {
    const calls = [];
    const fetchImpl = async (url) => {
      calls.push(url);
      return calls.length === 1
        ? response(302, {
            location: "https://release-assets.githubusercontent.com/x",
          })
        : response(200, { body: "ok" });
    };
    const result = await fetchPinned("https://github.com/a", hosts, fetchImpl);
    expect(result.hosts).toEqual([
      "github.com",
      "release-assets.githubusercontent.com",
    ]);
    expect(new TextDecoder().decode(result.bytes)).toBe("ok");
  });

  it.each([
    ["another host", "https://objects.githubusercontent.com/x"],
    ["plain http", "http://github.com/x"],
    ["an explicit port", "https://github.com:8443/x"],
    ["userinfo", "https://user@github.com/x"],
  ])("refuses a redirect to %s", async (_label, location) => {
    const fetchImpl = async () => response(302, { location });
    await expect(
      fetchPinned("https://github.com/a", hosts, fetchImpl),
    ).rejects.toBeInstanceOf(ProvisionError);
  });

  it("refuses a redirect loop", async () => {
    const fetchImpl = async () =>
      response(302, { location: "https://github.com/loop" });
    await expect(
      fetchPinned("https://github.com/a", hosts, fetchImpl),
    ).rejects.toThrow(/redirects/u);
  });

  it("writes nothing when a download misses its pin", async () => {
    dir = mkdtempSync(path.join(tmpdir(), "qual-"));
    const fetchImpl = async () => response(200, { body: "not the archive" });
    await expect(
      provision({ cacheDir: dir, env: {}, fetchImpl }),
    ).rejects.toThrow(/does not match its pinned sha256/u);
    expect(existsSync(path.join(dir, byId["frp-linux-amd64"].cachePath))).toBe(
      false,
    );
  });

  it("verifies without touching the network", async () => {
    dir = mkdtempSync(path.join(tmpdir(), "qual-"));
    const fetchImpl = async () => {
      throw new Error("network used");
    };
    await expect(
      provision({ cacheDir: dir, env: {}, verifyOnly: true, fetchImpl }),
    ).rejects.toThrow(/missing from the cache/u);
  });

  it("refuses to run with credentials in the environment", async () => {
    expect(credentialVariables({ PATH: "/bin", GITHUB_TOKEN: "x" })).toEqual([
      "GITHUB_TOKEN",
    ]);
    await expect(
      provision({ cacheDir: "/nonexistent", env: { NPM_TOKEN: "x" } }),
    ).rejects.toThrow(/credential-like/u);
  });

  it("keeps cache paths inside the cache directory", () => {
    for (const bad of ["../x", "/etc/x", "a//b", "a/../../b", ""]) {
      expect(() => resolveCachePath("/cache", bad)).toThrow(ProvisionError);
    }
  });
});
