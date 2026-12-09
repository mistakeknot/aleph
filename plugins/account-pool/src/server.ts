import {
  retryAvailabilityContract,
  retryAvailabilityMethod,
  type RetryAvailability,
} from "./retry-contract.js";
import { modelFamily } from "./quota.js";
import { modelFamilySchema } from "./contracts.js";
import { readAntigravityQuota } from "./antigravity-quota.js";
import { registerUsageSource } from "./usage-source.js";
import {
  createUpstreamTransport,
  transportErrorCode,
} from "./upstream-transport.js";
import path from "node:path";
import { z } from "zod";
import type { BbPluginApi } from "@get-bb/plugin-sdk";
import { registerPoolCli } from "./cli.js";
import { poolExecHostContract } from "./exec-contract.js";
import {
  accountPoolConfigSchema,
  accountPoolConfigSetInputSchema,
  poolAvailabilitySchema,
  type AccountPoolConfigController,
  type PoolProvider,
  type PoolStatus,
} from "./contracts.js";
import {
  AVAILABILITY_PATH,
  PARENT_TOKEN_ENV,
  PARENT_URL_ENV,
  ParentAvailability,
  readParentPool,
  type ParentPool,
} from "./parent-pool.js";
import { createHub } from "./hub.js";
import { PoolOperations } from "./operations.js";
import { QuotaSampler } from "./quota-history.js";
import { accountPoolRpcContract, createRpcHandlers } from "./rpc.js";
import { ClaudeOAuthLogin } from "./oauth-login.js";
import { CodexDeviceLogin } from "./codex-device-login.js";
import {
  ACCOUNT_POOL_ACCOUNTS_CHANGED,
  ACCOUNT_POOL_CONFIG_CHANGED,
} from "./realtime.js";
import {
  AccountStore,
  HubTokenStore,
  PoolAffinityStore,
  QUOTA_MIGRATIONS,
  QuotaSampleStore,
  QuotaStore,
  RoutingStore,
} from "./store.js";

export interface AccountPoolPluginOptions {
  fetch?: typeof fetch;
  now?: () => number;
  env?: NodeJS.ProcessEnv;
  availabilityTtlMs?: number;
  refreshUrl?: string;
  codexRefreshUrl?: string;
  codexUsageUrl?: string;
  usageUrl?: string;
  drainTimeoutMs?: number;
  maxAffinityBindings?: number;
  disposeTimeoutMs?: number;
  oauthAuthorizeUrl?: string;
  oauthTokenUrl?: string;
  oauthProfileUrl?: string;
  codexAuthBaseUrl?: string;
}

const DISPOSE_INSPECTION_TIMEOUT_MS = 2_000;
const DISPOSE_INSPECTION_TIMEOUT = Symbol("dispose-inspection-timeout");
const HUB_BASE_PATH = "/api/v1/plugins/account-pool/http";
const availabilityThreadIdsSchema = z
  .array(
    z
      .string()
      .min(1)
      .max(200)
      .regex(/^[A-Za-z0-9_-]+$/u),
  )
  .max(1);
const CLAUDE_MODELS_ROUTE = "/claude/v1/models";

const PROVIDER_ROUTING_ENV: Record<PoolProvider, readonly string[]> = {
  claude: [
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST",
    "BB_CLAUDE_MODELS_URL",
  ],
  codex: ["CODEX_OPENAI_BASE_URL", "CODEX_POOL_AUTH_TOKEN"],
};

interface PoolEnvEntry {
  name: string;
  value: string | { serverPath: string };
  reason: string;
}

export function helloResponse(): Response {
  return new Response(null, { status: 200 });
}

export function createAccountPoolPlugin(
  options: AccountPoolPluginOptions = {},
) {
  const execInputDir =
    (options.env ?? process.env).BB_ACCOUNT_POOL_EXEC_INPUT_DIR || null;
  return async function accountPoolPlugin(bb: BbPluginApi): Promise<void> {
    const storedConfig = z
      .record(z.string(), z.unknown())
      .parse((await bb.storage.kv.get("config")) ?? {});
    const hasRemovedSettings =
      "cacheMissDebug" in storedConfig ||
      "cacheMissMinTokens" in storedConfig ||
      "execInputDir" in storedConfig;
    delete storedConfig.cacheMissDebug;
    delete storedConfig.cacheMissMinTokens;
    delete storedConfig.execInputDir;
    let currentSettings = accountPoolConfigSchema.parse(storedConfig);
    if (hasRemovedSettings) {
      await bb.storage.kv.set("config", currentSettings);
    }
    const config: AccountPoolConfigController = {
      get: () => currentSettings,
      set: async (input) => {
        const update = accountPoolConfigSetInputSchema.parse(input);
        const next = accountPoolConfigSchema.parse({
          ...currentSettings,
          ...update,
        });
        await bb.storage.kv.set("config", next);
        currentSettings = next;
        bb.realtime.publish(ACCOUNT_POOL_CONFIG_CHANGED, {});
        return next;
      },
    };
    const secretDir = path.join(
      bb.server.experimental_dataDir,
      "plugins",
      bb.pluginId,
      "secrets",
      "accounts",
    );
    const accounts = new AccountStore(bb.storage.kv, secretDir);
    await accounts.initialize();
    const now = options.now ?? Date.now;
    const hubTokens = new HubTokenStore(secretDir, now);
    await hubTokens.initialize();
    const enrolledHosts = await bb.sdk.hosts.list();
    await hubTokens.prune(enrolledHosts.map((host) => host.id));
    const routing = new RoutingStore(bb.storage.kv, now);
    const parentPool = readParentPool(options.env ?? process.env);
    const proxyingParent = (): ParentPool | null =>
      parentPool !== null && currentSettings.parentMode === "proxy"
        ? parentPool
        : null;
    const db = bb.storage.database();
    bb.storage.migrate(db, QUOTA_MIGRATIONS);
    const samples = new QuotaSampleStore(db);
    const quotas = new QuotaStore(
      db,
      new QuotaSampler(samples, now, (error) =>
        bb.log.warn(
          `Account Pooler quota history write failed: ${error instanceof Error ? error.message : String(error)}`,
        ),
      ),
    );
    const affinity = new PoolAffinityStore(db);
    const transport =
      options.fetch === undefined ? createUpstreamTransport() : null;
    const upstreamFetch = options.fetch ?? transport?.fetch;
    const hub = createHub({
      accounts,
      quotas,
      affinity,
      hubTokens,
      getSettings: () => currentSettings,
      fetch: upstreamFetch,
      now,
      refreshUrl: options.refreshUrl,
      codexRefreshUrl: options.codexRefreshUrl,
      codexUsageUrl: options.codexUsageUrl,
      usageUrl: options.usageUrl,
      profileUrl: options.oauthProfileUrl,
      drainTimeoutMs: options.drainTimeoutMs,
      maxAffinityBindings: options.maxAffinityBindings,
      getParentRoute: proxyingParent,
      onUpstreamError: (provider, error) =>
        bb.log.warn(
          `Account Pooler ${provider} transport failed: ${transportErrorCode(error)}.`,
        ),
      onAccountsChanged: () =>
        bb.realtime.publish(ACCOUNT_POOL_ACCOUNTS_CHANGED, {}),
      onOAuthRefresh: (provider, accountId, outcome, detail) => {
        const message = `Account Pooler ${provider} account ${accountId} OAuth refresh ${outcome}: ${detail}`;
        if (outcome === "succeeded") bb.log.info(message);
        else bb.log.warn(message);
      },
    });
    if (transport !== null) {
      bb.onDispose(async () => {
        await hub.stop();
        await transport.destroy();
      });
    }
    const availability =
      parentPool === null
        ? null
        : new ParentAvailability({
            parent: parentPool,
            fetch: upstreamFetch ?? fetch,
            now,
            ...(options.availabilityTtlMs === undefined
              ? {}
              : { ttlMs: options.availabilityTtlMs }),
            onError: (error) =>
              bb.log.warn(
                `Account Pooler could not read parent availability: ${error instanceof Error ? error.message : String(error)}.`,
              ),
          });
    const parentStatus = async (): Promise<PoolStatus["parent"]> =>
      parentPool === null || availability === null
        ? null
        : {
            baseUrl: parentPool.baseUrl,
            mode: currentSettings.parentMode,
            availability: await availability.get(),
          };
    const operations = new PoolOperations(
      accounts,
      quotas,
      hub,
      hubTokens,
      routing,
      () => bb.sdk.hosts.list(),
      async (hostId) =>
        (await bb.sdk.system.providerStates({ hostId })).providers,
      now,
      () => bb.realtime.publish(ACCOUNT_POOL_ACCOUNTS_CHANGED, {}),
      (accountId) => hub.refreshUsage(accountId, true),
      parentStatus,
      affinity,
      samples,
      () => readAntigravityQuota(bb.sdk, now),
    );
    const login = new ClaudeOAuthLogin({
      fetch: upstreamFetch,
      now,
      authorizeUrl: options.oauthAuthorizeUrl,
      tokenUrl: options.oauthTokenUrl,
      profileUrl: options.oauthProfileUrl,
      validateTarget: (target) =>
        operations.validateLoginTarget("claude", target),
      saveLogin: (authenticated, target) =>
        operations.addOAuth(authenticated, target),
    });
    const codexLogin = new CodexDeviceLogin({
      fetch: upstreamFetch,
      now,
      authBaseUrl: options.codexAuthBaseUrl,
      validateTarget: (target) =>
        operations.validateLoginTarget("codex", target),
      saveLogin: (authenticated, target) =>
        operations.addCodexOAuth(authenticated, target),
    });
    if ((await accounts.list()).every((account) => !account.enabled)) {
      bb.status.needsConfiguration(
        "Add and enable a Claude or Codex account with `bb pool account add`.",
      );
    }
    const routedProviderSchema = z.enum(["claude", "codex"]);
    const failedRequestSchema = z.object({
      requestId: z.string(),
      execution: z.object({ model: z.string() }),
    });
    const retryAvailability = async (input: {
      threadId: string;
      requestId: string;
    }): Promise<RetryAvailability> => {
      const provider = routedProviderSchema.safeParse(
        await bb.storage.kv.get(`retry-route:${input.threadId}`),
      );
      if (!provider.success) return { kind: "not-routed" };
      const events = await bb.sdk.threads.events.list({
        threadId: input.threadId,
        types: ["client/turn/requested"],
        order: "desc",
        limit: "1",
      });
      const request = failedRequestSchema.safeParse(events[0]?.data);
      if (!request.success || request.data.requestId !== input.requestId)
        return { kind: "unavailable", reason: "source-unavailable" };
      return hub.retryAvailability(
        provider.data,
        modelFamily(request.data.execution.model),
      );
    };
    bb.rpc.register(
      retryAvailabilityContract,
      { [retryAvailabilityMethod]: retryAvailability },
      {
        experimental_discoverable: true,
        experimental_description:
          "Account Pooler retry availability for routed failed turns.",
      },
    );
    registerUsageSource(bb, hub);
    bb.rpc.register(
      accountPoolRpcContract,
      createRpcHandlers(operations, login, codexLogin, config),
    );
    const canServe = async (provider: PoolProvider): Promise<boolean> => {
      if (!(await operations.isRoutingEnabled(provider))) return false;
      if (proxyingParent() !== null && availability !== null) {
        return (await availability.get())[provider];
      }
      return operations.hasUsableEnabledAccount(provider);
    };
    const canServeThread = async (
      provider: PoolProvider,
      threadId: string | null,
    ): Promise<boolean> =>
      (threadId === null || !(await routing.isBypassed(threadId))) &&
      (await canServe(provider));
    const poolExecHost = bb.hosts.experimental_client({
      contract: poolExecHostContract,
    });
    registerPoolCli(
      bb,
      operations,
      login,
      codexLogin,
      config,
      async (request, context) => {
        if (!(await canServe(request.provider))) {
          return {
            started: false,
            providerPinned: false,
            exitCode: 1,
            stdout: "",
            stderr: `Account Pooler cannot currently serve ${request.provider}.\n`,
          };
        }
        const { primaryHostId } = await bb.sdk.system.config();
        if (primaryHostId === null) {
          return {
            started: false,
            providerPinned: false,
            exitCode: 1,
            stdout: "",
            stderr:
              "Account Pooler cannot run commands because this bb server has no primary enrolled host.\n",
          };
        }
        const primaryHost = (await bb.sdk.hosts.list()).find(
          (host) => host.id === primaryHostId,
        );
        if (primaryHost?.status !== "connected") {
          return {
            started: false,
            providerPinned: false,
            exitCode: 1,
            stdout: "",
            stderr:
              "Account Pooler could not reach its command runner on the primary enrolled host.\n",
          };
        }
        const token = await hubTokens.forHost(primaryHostId);
        let workspacePath: string;
        try {
          if (!context.threadId || !context.cwd)
            throw new Error("missing thread or cwd");
          const thread = await bb.sdk.threads.get({
            threadId: context.threadId,
          });
          if (
            thread.id !== context.threadId ||
            thread.deletedAt !== null ||
            thread.environmentId === null
          )
            throw new Error("invalid thread");
          const environment = await bb.sdk.environments.get({
            environmentId: thread.environmentId,
          });
          if (!environment.path)
            throw new Error("missing environment workspace");
          workspacePath = environment.path;
          if (
            environment.id !== thread.environmentId ||
            environment.projectId !== thread.projectId ||
            environment.status === "destroyed" ||
            environment.hostId !== primaryHostId
          )
            throw new Error("caller is not on primary host");
          if (
            !Number.isInteger(request.timeoutSeconds) ||
            request.timeoutSeconds < 1 ||
            request.timeoutSeconds > 3600
          )
            throw new Error("timeout must be 1–3600 seconds");
        } catch {
          return {
            started: false,
            providerPinned: false,
            exitCode: 1,
            stdout: "",
            stderr:
              "Pool exec requires a live thread on the primary host and its caller cwd, with a timeout of 1–3600 seconds.\n",
          };
        }
        const baseUrl = `${bb.server.loopbackBaseUrl}${HUB_BASE_PATH}${request.provider === "codex" ? "/v1" : ""}`;
        try {
          return await poolExecHost.call(
            "run",
            {
              ...request,
              cwd: context.cwd ?? null,
              workspacePath,
              stdinDir: execInputDir,
              token,
              baseUrl,
            },
            {
              hostId: primaryHostId,
              ...(context.signal === undefined
                ? {}
                : { signal: context.signal }),
              timeoutMs: (request.timeoutSeconds + 30) * 1000,
            },
          );
        } catch {
          return {
            started: true,
            providerPinned: false,
            exitCode: 1,
            stdout: "",
            stderr:
              "Account Pooler lost contact with its command runner; the command may have started.\n",
          };
        }
      },
    );
    const markerEntries = (token: string): PoolEnvEntry[] => [
      {
        name: PARENT_URL_ENV,
        value: { serverPath: HUB_BASE_PATH },
        reason: "Account Pooler hub for nested bb servers on this machine",
      },
      {
        name: PARENT_TOKEN_ENV,
        value: token,
        reason: "Account Pooler hub token for this machine",
      },
    ];
    const blankMarkerEntries: PoolEnvEntry[] = [
      PARENT_URL_ENV,
      PARENT_TOKEN_ENV,
    ].map((name) => ({
      name,
      value: "",
      reason: "Nested bb server launches are not opted in for this thread",
    }));
    const neutralized = (provider: PoolProvider): PoolEnvEntry[] =>
      PROVIDER_ROUTING_ENV[provider].map((name) => ({
        name,
        value: "",
        reason:
          "Account Pooler is isolated from the parent bb server's pool on this instance",
      }));
    const contributeFor =
      (
        provider: PoolProvider,
        serving: (token: string) => Promise<PoolEnvEntry[]>,
      ) =>
      async (context: { threadId: string | null; hostId: string }) => {
        const { threadId } = context;
        if (await canServeThread(provider, threadId)) {
          const token = await hubTokens.forHost(context.hostId);
          if (threadId !== null) {
            await bb.storage.kv.set(`retry-route:${threadId}`, provider);
            if (provider === "claude") {
              await routing.recordRouted(threadId, context.hostId);
            }
          }
          return [
            ...(await serving(token)),
            ...(threadId !== null &&
            currentSettings.nestedLaunchThreadIds.includes(threadId)
              ? markerEntries(token)
              : blankMarkerEntries),
          ];
        }
        if (threadId !== null) {
          await bb.storage.kv.delete(`retry-route:${threadId}`);
        }
        return parentPool === null
          ? blankMarkerEntries
          : [...neutralized(provider), ...blankMarkerEntries];
      };
    const subscriptionCacheEntries = async (): Promise<PoolEnvEntry[]> =>
      proxyingParent() === null &&
      (await operations.routesOnlyApiKeys("claude"))
        ? []
        : [
            {
              name: "ENABLE_PROMPT_CACHING_1H",
              value: "1",
              reason:
                "Claude Code uses a 5-minute prompt cache behind a custom base URL; subscription accounts get the 1-hour cache Claude Code uses for a direct subscription login",
            },
          ];
    const proxiedHealth = async (provider: PoolProvider) =>
      (await canServe(provider))
        ? {
            label: "Proxied",
            statusMessage:
              proxyingParent() === null
                ? "Credentials are provided by the Account Pooler hub."
                : "Credentials are proxied to the parent bb server's Account Pooler.",
          }
        : null;
    bb.providers.experimental_contributeEnv(
      "claude-code",
      contributeFor("claude", async (token) => [
        {
          name: "ANTHROPIC_BASE_URL",
          value: { serverPath: HUB_BASE_PATH },
          reason: "Routed through the Account Pooler hub",
        },
        {
          name: "ANTHROPIC_AUTH_TOKEN",
          value: token,
          reason: "Account Pooler hub token for this machine",
        },
        {
          name: "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST",
          value: "1",
          reason:
            "Claude Code otherwise refreshes this machine's own Claude login while routed, which can spend its single-use refresh token and sign it out",
        },
        {
          name: "ENABLE_TOOL_SEARCH",
          value: "true",
          reason:
            "Claude Code turns tool search off behind a custom base URL; the hub forwards tool_reference blocks",
        },
        {
          name: "_CLAUDE_CODE_ASSUME_FIRST_PARTY_BASE_URL",
          value: "1",
          reason:
            "Claude Code limits Opus to a 200k context window behind a custom base URL; the hub forwards to Anthropic's API",
        },
        {
          name: "BB_CLAUDE_MODELS_URL",
          value: { serverPath: `${HUB_BASE_PATH}${CLAUDE_MODELS_ROUTE}` },
          reason:
            "Claude Code lists only its cached models behind a custom base URL; bb lists the pooled accounts' models from the hub",
        },
        ...(await subscriptionCacheEntries()),
      ]),
    );
    bb.providers.experimental_contributeEnvHealth("claude-code", () =>
      proxiedHealth("claude"),
    );
    bb.providers.experimental_contributeEnv(
      "codex",
      contributeFor("codex", async (token) => [
        {
          name: "CODEX_OPENAI_BASE_URL",
          value: { serverPath: `${HUB_BASE_PATH}/v1` },
          reason: "Routed through the Account Pooler hub",
        },
        {
          name: "CODEX_POOL_AUTH_TOKEN",
          value: token,
          reason: "Account Pooler hub token for this machine",
        },
      ]),
    );
    bb.providers.experimental_contributeEnvHealth("codex", () =>
      proxiedHealth("codex"),
    );
    bb.onDispose(async () => {
      codexLogin.dispose();
      let timer: ReturnType<typeof setTimeout> | null = null;
      try {
        const inspection = inspectDisableState(bb, operations);
        const timeout = new Promise<typeof DISPOSE_INSPECTION_TIMEOUT>(
          (resolve) => {
            timer = setTimeout(
              () => resolve(DISPOSE_INSPECTION_TIMEOUT),
              options.disposeTimeoutMs ?? DISPOSE_INSPECTION_TIMEOUT_MS,
            );
            timer.unref();
          },
        );
        const result = await Promise.race([inspection, timeout]);
        if (result === DISPOSE_INSPECTION_TIMEOUT) {
          bb.log.debug("Account Pooler disable inspection timed out.");
          return;
        }
        if (result !== null) bb.log.warn(result);
      } catch (error) {
        bb.log.debug(
          `Account Pooler disable inspection skipped: ${error instanceof Error ? error.message : String(error)}`,
        );
      } finally {
        if (timer !== null) clearTimeout(timer);
      }
    });
    for (const operation of ["begin", "finalize"] as const) {
      bb.http.route(
        "POST",
        `/receipts/${operation}`,
        (context) => hub.receipt(context.req.raw, operation),
        { auth: "none" },
      );
    }
    for (const route of ["/v1/messages", "/v1/messages/count_tokens"]) {
      bb.http.route(
        "POST",
        route,
        (context) => hub.handle(context.req.raw, "claude", route),
        { auth: "none" },
      );
    }
    for (const route of [
      "/v1/responses",
      "/v1/images/generations",
      "/v1/images/edits",
      "/v1/alpha/search",
    ]) {
      bb.http.route(
        "POST",
        route,
        (context) => hub.handle(context.req.raw, "codex", route),
        { auth: "none" },
      );
    }
    bb.http.route(
      "GET",
      CLAUDE_MODELS_ROUTE,
      (context) => hub.handle(context.req.raw, "claude", CLAUDE_MODELS_ROUTE),
      { auth: "none" },
    );
    bb.http.route(
      "GET",
      "/v1/models",
      (context) => hub.handle(context.req.raw, "codex", "/v1/models"),
      { auth: "none" },
    );
    bb.http.route(
      "GET",
      AVAILABILITY_PATH,
      async (context) => {
        const headers = { "Cache-Control": "no-store" };
        const hostId = await hub.authenticate(context.req.raw);
        if (hostId === null) {
          return new Response(null, { status: 401, headers });
        }
        const parsed = availabilityThreadIdsSchema.safeParse(
          new URL(context.req.url).searchParams.getAll("threadId"),
        );
        if (!parsed.success)
          return new Response(null, { status: 400, headers });
        const threadId = parsed.data[0];
        if (threadId !== undefined) {
          try {
            const thread = await bb.sdk.threads.get({ threadId });
            if (
              thread.id !== threadId ||
              thread.deletedAt !== null ||
              thread.environmentId === null
            ) {
              return new Response(null, { status: 403, headers });
            }
            const environment = await bb.sdk.environments.get({
              environmentId: thread.environmentId,
            });
            if (
              environment.id !== thread.environmentId ||
              environment.projectId !== thread.projectId ||
              environment.status === "destroyed" ||
              environment.hostId !== hostId
            ) {
              return new Response(null, { status: 403, headers });
            }
            const host = await bb.sdk.hosts.get({ hostId });
            if (host.id !== hostId || host.lifecycle.phase === "destroyed") {
              return new Response(null, { status: 403, headers });
            }
          } catch {
            return new Response(null, { status: 503, headers });
          }
          return Response.json(
            {
              threadId,
              availability: poolAvailabilitySchema.parse({
                claude: await canServeThread("claude", threadId),
                codex: await canServeThread("codex", threadId),
              }),
            },
            { headers },
          );
        }
        return Response.json(
          poolAvailabilitySchema.parse({
            claude: await canServe("claude"),
            codex: await canServe("codex"),
          }),
          { headers },
        );
      },
      { auth: "none" },
    );
    bb.http.route(
      "GET",
      "/retry-availability",
      async (context) => {
        if ((await hub.authenticate(context.req.raw)) === null)
          return new Response(null, { status: 401 });
        const query = z
          .object({ provider: routedProviderSchema, family: modelFamilySchema })
          .safeParse(
            Object.fromEntries(new URL(context.req.raw.url).searchParams),
          );
        if (!query.success) return new Response(null, { status: 400 });
        return Response.json(
          await hub.retryAvailability(query.data.provider, query.data.family),
        );
      },
      { auth: "none" },
    );
    bb.http.route("HEAD", "/api/hello", () => helloResponse(), {
      auth: "none",
    });
    bb.background.service("hub", {
      start: (signal) => hub.start(signal),
    });
  };
}

async function inspectDisableState(
  bb: BbPluginApi,
  operations: PoolOperations,
): Promise<string | null> {
  const installed = await bb.sdk.plugins.list();
  const disabled =
    installed.plugins.find((plugin) => plugin.id === bb.pluginId)?.enabled ===
    false;
  if (!disabled) return null;
  const warnings = await operations.routedThreadsWithoutLocalLogin();
  if (warnings.length === 0) return null;
  return `Account Pooler disabled with ${warnings.length} recently routed thread${warnings.length === 1 ? "" : "s"} on machines without a local Claude login. Run bb pool status before disabling to inspect them.`;
}

export default createAccountPoolPlugin();
