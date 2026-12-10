import { createHash, randomUUID } from "node:crypto";
import { constants } from "node:fs";
import * as fs from "node:fs/promises";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

export const MANIFEST_PATH = fileURLToPath(
  new URL("./artifacts.json", import.meta.url),
);
const MAX_REDIRECTS = 5;
const FETCH_TIMEOUT_MS = 300_000;
const CREDENTIAL_NAME =
  /TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|API_?KEY|AUTH|COOKIE|SESSION|PRIVATE/i;

export class ProvisionError extends Error {
  constructor(message) {
    super(message);
    this.name = "ProvisionError";
  }
}

export async function readManifest(file = MANIFEST_PATH) {
  const manifest = JSON.parse(await fs.readFile(file, "utf8"));
  if (manifest.schema !== 1) {
    throw new ProvisionError(`unsupported manifest schema ${manifest.schema}`);
  }
  for (const artifact of manifest.artifacts) {
    resolveCachePath("/cache", artifact.cachePath);
    if (!/^[0-9a-f]{64}$/u.test(artifact.sha256)) {
      throw new ProvisionError(`${artifact.id} has no valid sha256 pin`);
    }
    checkUrl(artifact.url, manifest.allowedHosts);
  }
  return manifest;
}

export function credentialVariables(env) {
  return Object.keys(env).filter((name) => CREDENTIAL_NAME.test(name));
}

export function checkUrl(url, allowedHosts) {
  let parsed;
  try {
    parsed = new URL(url);
  } catch {
    throw new ProvisionError(`not a URL: ${url}`);
  }
  if (parsed.protocol !== "https:") {
    throw new ProvisionError(`refusing non-https URL ${parsed.origin}`);
  }
  if (parsed.username !== "" || parsed.password !== "" || parsed.port !== "") {
    throw new ProvisionError(
      `refusing URL with userinfo or port ${parsed.host}`,
    );
  }
  if (!allowedHosts.includes(parsed.hostname)) {
    throw new ProvisionError(`refusing host ${parsed.hostname}`);
  }
  return parsed;
}

export function resolveCachePath(cacheDir, relative) {
  if (
    typeof relative !== "string" ||
    relative === "" ||
    path.isAbsolute(relative) ||
    relative
      .split(/[\\/]/u)
      .some((part) => part === ".." || part === "." || part === "")
  ) {
    throw new ProvisionError(`bad cachePath ${JSON.stringify(relative)}`);
  }
  return path.join(cacheDir, relative);
}

export function sha256Hex(bytes) {
  return createHash("sha256").update(bytes).digest("hex");
}

export async function fetchPinned(url, allowedHosts, fetchImpl = fetch) {
  const hosts = [];
  let current = url;
  for (let hop = 0; hop <= MAX_REDIRECTS; hop += 1) {
    const parsed = checkUrl(current, allowedHosts);
    hosts.push(parsed.hostname);
    const response = await fetchImpl(parsed.toString(), {
      redirect: "manual",
      signal: AbortSignal.timeout(FETCH_TIMEOUT_MS),
    });
    if ([301, 302, 303, 307, 308].includes(response.status)) {
      const location = response.headers.get("location");
      if (!location) {
        throw new ProvisionError(
          `redirect without location from ${parsed.hostname}`,
        );
      }
      current = new URL(location, parsed).toString();
      continue;
    }
    if (response.status !== 200) {
      throw new ProvisionError(
        `${parsed.hostname} answered HTTP ${response.status}`,
      );
    }
    return { bytes: new Uint8Array(await response.arrayBuffer()), hosts };
  }
  throw new ProvisionError(`more than ${MAX_REDIRECTS} redirects for ${url}`);
}

const directoryFlags =
  constants.O_RDONLY | constants.O_DIRECTORY | constants.O_NOFOLLOW;

async function openParent(cacheDir, relative, create) {
  resolveCachePath(cacheDir, relative);
  if (
    !path.isAbsolute(cacheDir) ||
    path.resolve(cacheDir) !== cacheDir ||
    cacheDir === "/"
  ) {
    throw new ProvisionError("expected a canonical absolute cache directory");
  }
  let parent = await fs.open("/", directoryFlags);
  try {
    for (const component of cacheDir.slice(1).split("/")) {
      const child = await fs.open(
        `/proc/self/fd/${parent.fd}/${component}`,
        directoryFlags,
      );
      await parent.close();
      parent = child;
    }
    for (const component of relative.split("/").slice(0, -1)) {
      const entry = `/proc/self/fd/${parent.fd}/${component}`;
      if (create) {
        try {
          await fs.mkdir(entry, { mode: 0o700 });
        } catch (error) {
          if (error.code !== "EEXIST") throw error;
        }
      }
      const child = await fs.open(entry, directoryFlags);
      await parent.close();
      parent = child;
    }
    return parent;
  } catch (error) {
    await parent.close();
    throw error;
  }
}

async function cachedSha256(file) {
  let archive;
  try {
    archive = await fs.open(
      file,
      constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK,
    );
    if (!(await archive.stat()).isFile())
      throw new ProvisionError("expected a regular archive");
    return sha256Hex(await archive.readFile());
  } catch (error) {
    if (error.code === "ENOENT") return null;
    throw error;
  } finally {
    await archive?.close();
  }
}

export async function provisionArtifact(artifact, options) {
  const { cacheDir, verifyOnly = false } = options;
  let parent;
  try {
    parent = await openParent(cacheDir, artifact.cachePath, !verifyOnly);
    const file = `/proc/self/fd/${parent.fd}/${path.basename(artifact.cachePath)}`;
    return await provisionFile(file, artifact, options);
  } catch (error) {
    if (verifyOnly && error.code === "ENOENT")
      throw new ProvisionError(`${artifact.id} is missing from the cache`);
    throw error;
  } finally {
    await parent?.close();
  }
}

async function provisionFile(
  file,
  artifact,
  { allowedHosts, verifyOnly = false, fetchImpl = fetch },
) {
  const existing = await cachedSha256(file);
  if (existing === artifact.sha256) {
    return { id: artifact.id, sha256: existing, source: "cache", hosts: [] };
  }
  if (verifyOnly) {
    throw new ProvisionError(
      existing === null
        ? `${artifact.id} is missing from the cache`
        : `${artifact.id} in the cache does not match its pin (got ${existing})`,
    );
  }
  const { bytes, hosts } = await fetchPinned(
    artifact.url,
    allowedHosts,
    fetchImpl,
  );
  const actual = sha256Hex(bytes);
  if (actual !== artifact.sha256) {
    throw new ProvisionError(
      `${artifact.id} does not match its pinned sha256 (got ${actual})`,
    );
  }
  const staging = `${file}.${randomUUID()}.partial`;
  const handle = await fs.open(staging, "wx", 0o600);
  try {
    await handle.writeFile(bytes);
    await fs.rename(staging, file);
  } finally {
    await handle.close();
    await fs.rm(staging, { force: true });
  }
  return { id: artifact.id, sha256: actual, source: "network", hosts };
}

export async function provision({
  cacheDir,
  verifyOnly = false,
  manifestPath = MANIFEST_PATH,
  env = process.env,
  fetchImpl = fetch,
}) {
  const leaked = verifyOnly ? [] : credentialVariables(env);
  if (leaked.length > 0) {
    throw new ProvisionError(
      `refusing to run with credential-like variables set: ${leaked.join(", ")}`,
    );
  }
  const manifest = await readManifest(manifestPath);
  const results = [];
  for (const artifact of manifest.artifacts) {
    results.push(
      await provisionArtifact(artifact, {
        cacheDir,
        allowedHosts: manifest.allowedHosts,
        verifyOnly,
        fetchImpl,
      }),
    );
  }
  return results;
}

function parseArgs(argv) {
  const args = { cacheDir: null, verifyOnly: false };
  for (let i = 0; i < argv.length; i += 1) {
    if (argv[i] === "--cache") args.cacheDir = argv[++i];
    else if (argv[i] === "--verify") args.verifyOnly = true;
    else throw new ProvisionError(`unknown argument ${argv[i]}`);
  }
  if (!args.cacheDir || !path.isAbsolute(args.cacheDir)) {
    throw new ProvisionError("--cache needs an absolute directory");
  }
  return args;
}

async function main() {
  const { cacheDir, verifyOnly } = parseArgs(process.argv.slice(2));
  const results = await provision({ cacheDir, verifyOnly });
  for (const result of results) {
    const via =
      result.hosts.length > 0 ? ` via ${result.hosts.join(" -> ")}` : "";
    console.log(`${result.id} ${result.sha256} ${result.source}${via}`);
  }
}

if (import.meta.url === pathToFileURL(process.argv[1] ?? "").href) {
  main().catch((error) => {
    console.error(`provision failed: ${error.message}`);
    process.exit(1);
  });
}
