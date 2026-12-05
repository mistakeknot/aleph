import { EventEmitter } from "node:events";
import {
  mkdtemp,
  mkdir,
  readFile,
  stat,
  rm,
  symlink,
  writeFile,
} from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { PassThrough } from "node:stream";
import { experimental_createHostEntryHarness } from "@get-bb/plugin-sdk/testing/host";
import { describe, expect, it, vi } from "vitest";
import { createAccountPoolHostEntry as actualHostEntry } from "./host.js";
import { RESTRICTED_CLAUDE_CONTROLS } from "./exec-args.js";
import { verifyClaudeScrub } from "./claude-env.js";

function createAccountPoolHostEntry(
  deps: Parameters<typeof actualHostEntry>[0],
) {
  return actualHostEntry({ checkClaudeScrub: async () => true, ...deps });
}

function fakeChild() {
  const child = new EventEmitter() as EventEmitter & {
    stdin: PassThrough;
    stdout: PassThrough;
    stderr: PassThrough;
    kill: ReturnType<typeof vi.fn<(signal: NodeJS.Signals) => boolean>>;
  };
  child.stdin = new PassThrough();
  child.stdout = new PassThrough();
  child.stderr = new PassThrough();
  child.kill = vi.fn((_signal: NodeJS.Signals) => true);
  return child;
}

describe("Account Pooler host exec", () => {
  it.each(["legacy", "restricted"] as const)(
    "reports found and verified versions on %s refusal",
    async (profile) => {
      for (const version of ["2.1.326", "2.1.328"]) {
        const spawn = vi.fn(() => fakeChild());
        const harness = experimental_createHostEntryHarness(
          createAccountPoolHostEntry({
            spawn,
            env: {},
            checkClaudeScrub: async (
              env,
              _probe,
              platform,
              selected,
              onVersion,
            ) =>
              verifyClaudeScrub(
                env,
                async () => `${version} (Claude Code)`,
                platform,
                selected,
                onVersion,
              ),
          }),
        );
        const result = await harness.experimental_call("run", {
          provider: "claude",
          args:
            profile === "restricted"
              ? [...RESTRICTED_CLAUDE_CONTROLS, "-p"]
              : ["--print", "--allowedTools=Bash", "--permission-mode=dontAsk"],
          cwd: process.cwd(),
          workspacePath: process.cwd(),
          stdinDir: null,
          stdinPath: null,
          token: "synthetic-secret",
          baseUrl: "http://127.0.0.1",
        });
        expect(result.started).toBe(false);
        expect(spawn).not.toHaveBeenCalled();
        expect(result.stderr).toContain(
          `Found version: "${version} (Claude Code)".`,
        );
        expect(result.stderr).toContain(
          profile === "legacy"
            ? "Verified versions (legacy): 2.1.323 (Claude Code), 2.1.327 (Claude Code)."
            : "Verified versions (restricted): 2.1.325 (Claude Code), 2.1.327 (Claude Code), 2.1.337 (Claude Code).",
        );
        expect(result.stderr).toContain(
          "subprocess env scrubbing, socat, ripgrep and working Linux bubblewrap isolation",
        );
        if (profile === "legacy")
          expect(result.stderr).toContain(
            "Tool-free --print --tools= without project/local settings may still run.",
          );
        await harness.experimental_dispose();
      }
    },
  );
  it("selects the restricted runtime qualifier without changing legacy qualification", async () => {
    const child = Object.assign(fakeChild(), { pid: process.pid });
    child.stdin.on("finish", () => child.emit("close", 0, null));
    const check = vi.fn(async (...args: unknown[]) => args[3] === "restricted");
    const spawn = vi.fn(() => {
      setImmediate(() => child.emit("spawn"));
      return child;
    });
    const harness = experimental_createHostEntryHarness(
      createAccountPoolHostEntry({ spawn, env: {}, checkClaudeScrub: check }),
    );
    const result = await harness.experimental_call("run", {
      provider: "claude",
      args: [...RESTRICTED_CLAUDE_CONTROLS, "-p"],
      promptPath: path.join(process.cwd(), "package.json"),
      cwd: process.cwd(),
      workspacePath: process.cwd(),
      stdinDir: null,
      stdinPath: null,
      token: "SyntheticCredential",
      baseUrl: "http://127.0.0.1",
    });
    expect(result.started).toBe(true);
    expect(check.mock.calls[0]?.[3]).toBe("restricted");
  });
  it("constructs fixed restricted argv and disables tool search", async () => {
    const child = Object.assign(fakeChild(), { pid: process.pid });
    child.stdin.on("finish", () => child.emit("close", 0, null));
    const spawn = vi.fn(
      (
        _command: string,
        _args: readonly string[],
        _options: { env: NodeJS.ProcessEnv },
      ) => {
        setImmediate(() => child.emit("spawn"));
        return child;
      },
    );
    const harness = experimental_createHostEntryHarness(
      createAccountPoolHostEntry({ spawn, env: {} }),
    );
    const result = await harness.experimental_call("run", {
      provider: "claude",
      args: [...RESTRICTED_CLAUDE_CONTROLS]
        .reverse()
        .concat(["--model=review-model", "-p"]),
      promptPath: path.join(process.cwd(), "package.json"),
      cwd: process.cwd(),
      workspacePath: process.cwd(),
      stdinDir: null,
      stdinPath: null,
      token: "SyntheticCredential",
      baseUrl: "http://127.0.0.1",
    });
    expect(result.exitCode).toBe(0);
    expect(spawn.mock.calls[0]![1]).toEqual([
      ...RESTRICTED_CLAUDE_CONTROLS,
      "--model=review-model",
      "-p",
    ]);
    expect(spawn.mock.calls[0]![2].env.ENABLE_TOOL_SEARCH).toBe("false");
  });
  it("refuses restricted launch without a verifiable child cwd before feeding stdin", async () => {
    const child = fakeChild();
    child.kill.mockImplementation(() => {
      setImmediate(() => child.emit("close", null, "SIGTERM"));
      return true;
    });
    const spawn = vi.fn(() => {
      setImmediate(() => {
        child.emit("spawn");
        setTimeout(() => child.emit("close", 0, null), 50);
      });
      return child;
    });
    const harness = experimental_createHostEntryHarness(
      createAccountPoolHostEntry({ spawn, env: {} }),
    );
    const result = await harness.experimental_call("run", {
      provider: "claude",
      args: [...RESTRICTED_CLAUDE_CONTROLS, "-p"],
      promptPath: path.join(process.cwd(), "package.json"),
      cwd: process.cwd(),
      workspacePath: process.cwd(),
      stdinDir: null,
      stdinPath: null,
      token: "SyntheticCredential",
      baseUrl: "http://127.0.0.1",
    });
    expect(result.exitCode).toBe(1);
    expect(child.stdin.writableEnded).toBe(false);
    expect(child.kill).toHaveBeenCalled();
  });
  it.each([
    { sources: undefined, available: false, checks: 0, started: true },
    { sources: "", available: false, checks: 0, started: true },
    { sources: "project,local", available: false, checks: 1, started: false },
    { sources: "project,local", available: true, checks: 1, started: true },
  ])(
    "gates tool-free seats by settings sources: %j",
    async ({ sources, available, checks, started }) => {
      const checkClaudeScrub = vi.fn(async () => available);
      const spawn = vi.fn(() => {
        const child = fakeChild();
        setImmediate(() => {
          child.emit("spawn");
          child.emit("close", 0, null);
        });
        return child;
      });
      const harness = experimental_createHostEntryHarness(
        createAccountPoolHostEntry({ spawn, env: {}, checkClaudeScrub }),
      );
      const result = await harness.experimental_call("run", {
        provider: "claude",
        args: [
          "--print",
          "--tools=",
          "--strict-mcp-config",
          ...(sources === undefined ? [] : [`--setting-sources=${sources}`]),
          ...(sources === "project,local"
            ? ["--permission-mode=dontAsk", "--allowedTools=Bash"]
            : []),
        ],
        cwd: process.cwd(),
        workspacePath: process.cwd(),
        stdinDir: null,
        stdinPath: null,
        token: "synthetic-secret",
        baseUrl: "http://127.0.0.1",
      });
      expect(checkClaudeScrub).toHaveBeenCalledTimes(checks);
      expect(spawn).toHaveBeenCalledTimes(started ? 1 : 0);
      expect(result.started).toBe(started);
      if (!started) expect(result.stderr).toContain("subprocess env scrubbing");
    },
  );

  it.each([
    ["--print"],
    ["--print", "--allowedTools=Bash", "--permission-mode=dontAsk"],
  ])(
    "refuses a tool-capable seat when scrubbing is unavailable: %j",
    async (...args) => {
      const spawn = vi.fn(() => fakeChild());
      const harness = experimental_createHostEntryHarness(
        createAccountPoolHostEntry({
          spawn,
          env: {},
          checkClaudeScrub: async () => false,
        }),
      );
      const result = await harness.experimental_call("run", {
        provider: "claude",
        args,
        cwd: process.cwd(),
        workspacePath: process.cwd(),
        stdinDir: null,
        stdinPath: null,
        token: "synthetic-secret",
        baseUrl: "http://127.0.0.1",
      });
      expect(result).toMatchObject({ started: false, exitCode: 1 });
      expect(result.stderr).toContain("subprocess env scrubbing");
      expect(spawn).not.toHaveBeenCalled();
    },
  );

  it.each([false, true])(
    "uses the minimal environment for tool-capable=%s",
    async (toolCapable) => {
      const child = fakeChild();
      const spawn = vi.fn(
        (
          _command: string,
          _args: readonly string[],
          _options: { env: NodeJS.ProcessEnv },
        ) => child,
      );
      const harness = experimental_createHostEntryHarness(
        createAccountPoolHostEntry({
          spawn,
          env: {
            PATH: "/bin",
            BB_SECRET: "excluded",
            NODE_OPTIONS: "excluded",
          },
          checkClaudeScrub: async () => toolCapable,
        }),
      );
      const pending = harness.experimental_call("run", {
        provider: "claude",
        args: ["--print", ...(toolCapable ? [] : ["--tools="])],
        cwd: process.cwd(),
        workspacePath: process.cwd(),
        stdinDir: null,
        stdinPath: null,
        token: "synthetic-secret",
        baseUrl: "https://example.test/api/v1/plugins/account-pool/http",
      });
      await vi.waitFor(() => expect(spawn).toHaveBeenCalledOnce());
      child.emit("spawn");
      child.emit("close", 0, null);
      expect((await pending).started).toBe(true);
      expect(Object.keys(spawn.mock.calls[0]![2].env).sort()).toEqual(
        [
          "PATH",
          "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB",
          "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST",
          "CLAUDE_CODE_USE_BEDROCK",
          "CLAUDE_CODE_USE_VERTEX",
          "CLAUDE_CODE_USE_FOUNDRY",
          "ANTHROPIC_BASE_URL",
          "ANTHROPIC_AUTH_TOKEN",
          "ENABLE_TOOL_SEARCH",
          "DISABLE_AUTOUPDATER",
          ...(process.platform === "win32" ? [] : ["CLAUDE_CODE_SHELL_PREFIX"]),
        ].sort(),
      );
      expect(spawn.mock.calls[0]![2].env.CLAUDE_CODE_SUBPROCESS_ENV_SCRUB).toBe(
        "1",
      );
    },
  );

  it("streams large output, forwards cwd prompt stdin, and keeps dispatch settings", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "pool-run-"));
    try {
      await writeFile(`${root}/prompt`, "prompt through stdin");
      const child = fakeChild();
      const spawn = vi.fn(
        (_command: string, _args: readonly string[], _options: unknown) =>
          child,
      );
      const received: Buffer[] = [];
      child.stdin.on("data", (chunk) => received.push(Buffer.from(chunk)));
      const harness = experimental_createHostEntryHarness(
        createAccountPoolHostEntry({ spawn, env: {} }),
      );
      const pending = harness.experimental_call("run", {
        provider: "claude",
        args: [
          "--permission-mode=dontAsk",
          "--allowedTools=Bash",
          "--setting-sources=project,local",
          "-p",
        ],
        cwd: root,
        workspacePath: root,
        stdinDir: null,
        stdinPath: null,
        promptPath: `${root}/prompt`,
        outputPath: `${root}/output`,
        timeoutSeconds: 10,
        token: "pool-secret",
        baseUrl: "http://127.0.0.1",
      });
      await vi.waitFor(() => expect(spawn).toHaveBeenCalledOnce());
      child.emit("spawn");
      child.stdout.write(Buffer.alloc(1_000_000, "x"));
      child.stderr.write("pool-");
      child.stderr.write("secret");
      child.emit("close", 23, null);
      await expect(pending).resolves.toMatchObject({
        exitCode: 23,
        stdout: "",
        stderr: "",
      });
      expect(Buffer.concat(received).toString()).toBe("prompt through stdin");
      expect(spawn.mock.calls[0]?.[1]).toEqual([
        "--setting-sources",
        "project,local",
        "--strict-mcp-config",
        "--permission-mode=dontAsk",
        "--allowedTools=Bash",
        "-p",
      ]);
      expect(await readFile(`${root}/output.stderr`, "utf8")).toBe(
        "[REDACTED]",
      );
      expect((await stat(`${root}/output`)).size).toBe(1_000_000);
      expect(child.kill).not.toHaveBeenCalled();
    } finally {
      await rm(root, { recursive: true, force: true });
    }
  });
  it.each([null, "/configured-input"])(
    "forwards a 160 KiB prompt from the daemon default or server override %s",
    async (stdinDir) => {
      const child = fakeChild();
      const spawn = vi.fn(() => child);
      const prompt = Buffer.alloc(160 * 1024, "p");
      const readInput = vi.fn(async () => prompt);
      const env = { HOME: "/daemon-home", TMPDIR: "/private-tmp" };
      const harness = experimental_createHostEntryHarness(
        createAccountPoolHostEntry({ spawn, readInput, env }),
      );
      const directory =
        stdinDir ?? "/daemon-home/.local/state/bb-account-pool/exec-input";
      const received: Buffer[] = [];
      child.stdin.on("data", (chunk) => received.push(Buffer.from(chunk)));
      const pending = harness.experimental_call("run", {
        provider: "codex",
        args: ["exec", "-"],
        cwd: process.cwd(),
        workspacePath: process.cwd(),
        stdinDir,
        stdinPath: `${directory}/prompt`,
        token: "pool-secret",
        baseUrl: "http://127.0.0.1/v1",
      });
      await vi.waitFor(() => expect(spawn).toHaveBeenCalledOnce());
      child.emit("spawn");
      child.emit("close", 0, null);
      await expect(pending).resolves.toMatchObject({
        started: true,
        providerPinned: true,
        exitCode: 0,
      });
      expect(readInput).toHaveBeenCalledWith(
        directory,
        `${directory}/prompt`,
        env,
      );
      expect(Buffer.concat(received)).toEqual(prompt);
    },
    20_000,
  );

  it.each(
    [undefined, "", "../daemon-config", "/daemon-config"].flatMap(
      (configDir) => [
        { configDir, emptySources: false },
        { configDir, emptySources: true },
      ],
    ),
  )(
    "owns Claude settings sources and anchors config %j at the daemon, not the caller cwd",
    async ({ configDir, emptySources }) => {
      const child = fakeChild();
      const spawn = vi.fn(
        (
          _command: string,
          _args: readonly string[],
          _options: {
            cwd?: string;
            env: NodeJS.ProcessEnv;
            stdio: ["pipe", "pipe", "pipe"];
          },
        ) => child,
      );
      const harness = experimental_createHostEntryHarness(
        createAccountPoolHostEntry({
          spawn,
          env: {
            HOME: "/daemon-home",
            CLAUDE_CONFIG_DIR: configDir,
            ANTHROPIC_API_KEY: "unused-key",
            CLAUDE_CODE_USE_BEDROCK: "1",
            CLAUDE_CODE_USE_VERTEX: "1",
            CLAUDE_CODE_USE_FOUNDRY: "1",
          },
        }),
      );
      const pending = harness.experimental_call("run", {
        provider: "claude",
        args: [
          "--print",
          ...(emptySources
            ? ["--setting-sources", "", "--tools=", "--strict-mcp-config"]
            : []),
          "hello",
        ],
        cwd: process.cwd(),
        workspacePath: process.cwd(),
        stdinPath: null,
        stdinDir: null,
        token: "pool-secret",
        baseUrl: "http://127.0.0.1:38886/pool",
      });
      await vi.waitFor(() => expect(spawn).toHaveBeenCalledOnce());
      child.emit("spawn");
      child.emit("close", 0, null);
      await expect(pending).resolves.toMatchObject({
        started: true,
        providerPinned: true,
      });
      const [, args, options] = spawn.mock.calls[0] ?? [];
      expect(args).toEqual([
        "--setting-sources",
        emptySources ? "" : "user",
        ...(!emptySources ? ["--strict-mcp-config"] : []),
        "--print",
        ...(emptySources ? ["--tools=", "--strict-mcp-config"] : []),
        "--",
        "hello",
      ]);
      expect(options).toMatchObject({
        cwd: process.cwd(),
        env: {
          CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST: "1",
          CLAUDE_CODE_USE_BEDROCK: "0",
          CLAUDE_CODE_USE_VERTEX: "0",
          CLAUDE_CODE_USE_FOUNDRY: "0",
          ANTHROPIC_AUTH_TOKEN: "pool-secret",
          ANTHROPIC_BASE_URL: "http://127.0.0.1:38886/pool",
        },
      });
      expect(options?.env.ANTHROPIC_API_KEY).toBeUndefined();
      if (configDir) {
        expect(options?.env.CLAUDE_CONFIG_DIR).toBe(path.resolve(configDir));
      } else {
        expect(options?.env).not.toHaveProperty("CLAUDE_CONFIG_DIR");
      }
      expect(JSON.stringify(args)).not.toContain("pool-secret");
    },
  );

  it("spawns the full restrictive reviewer line with empty settings sources", async () => {
    const child = fakeChild();
    const spawn = vi.fn(
      (
        _command: string,
        _args: readonly string[],
        _options: { env: NodeJS.ProcessEnv },
      ) => child,
    );
    const harness = experimental_createHostEntryHarness(
      createAccountPoolHostEntry({ spawn, env: { HOME: "/daemon-home" } }),
    );
    const schema =
      '{"type":"object","properties":{"body":{"type":"string"}},"required":["body"],"additionalProperties":false}';
    const system = "Review supplied text only. Do not execute commands.";
    const pending = harness.experimental_call("run", {
      provider: "claude",
      args: [
        "--print",
        "--safe-mode",
        "--tools",
        "",
        "--strict-mcp-config",
        "--mcp-config",
        '{"mcpServers":{}}',
        "--disable-slash-commands",
        "--no-session-persistence",
        "--no-chrome",
        "--setting-sources",
        "",
        "--output-format",
        "json",
        "--json-schema",
        schema,
        "--system-prompt",
        system,
        "-",
      ],
      cwd: process.cwd(),
      workspacePath: process.cwd(),
      stdinPath: null,
      stdinDir: null,
      token: "pool-secret",
      baseUrl: "http://127.0.0.1:38886/pool",
    });
    await vi.waitFor(() => expect(spawn).toHaveBeenCalledOnce());
    child.emit("spawn");
    child.emit("close", 0, null);
    await expect(pending).resolves.toMatchObject({
      started: true,
      providerPinned: true,
    });
    const [command, args, options] = spawn.mock.calls[0] ?? [];
    expect(command).toBe("claude");
    expect(args).toEqual([
      "--setting-sources",
      "",
      "--print",
      "--safe-mode",
      "--tools=",
      "--strict-mcp-config",
      "--disable-slash-commands",
      "--no-session-persistence",
      "--no-chrome",
      "--output-format=json",
      `--json-schema=${schema}`,
      `--system-prompt=${system}`,
      "--",
      "-",
    ]);
    expect(options?.env).toMatchObject({
      CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST: "1",
      ANTHROPIC_AUTH_TOKEN: "pool-secret",
    });
  });

  it.each([
    ["without tools", ["--strict-mcp-config", "--setting-sources", ""]],
    ["without strict MCP config", ["--tools=", "--setting-sources", ""]],
    ["without either guard", ["--setting-sources", ""]],
  ])(
    "refuses empty Claude settings sources %s before spawning",
    async (_label, extra) => {
      const spawn = vi.fn(() => fakeChild());
      const harness = experimental_createHostEntryHarness(
        createAccountPoolHostEntry({ spawn, env: { HOME: "/daemon-home" } }),
      );
      const result = await harness.experimental_call("run", {
        provider: "claude",
        args: ["--print", ...extra, "hello"],
        cwd: process.cwd(),
        workspacePath: process.cwd(),
        stdinPath: null,
        stdinDir: null,
        token: "pool-secret",
        baseUrl: "http://127.0.0.1:38886/pool",
      });
      expect(spawn).not.toHaveBeenCalled();
      expect(result).toMatchObject({ started: false, exitCode: 1 });
      expect(result.stderr).toContain("--tools= and --strict-mcp-config");
    },
  );

  it("injects Codex credentials only through env, forwards an input file, and redacts output", async () => {
    const child = fakeChild();
    const spawn = vi.fn(
      (
        _command: string,
        _args: readonly string[],
        _options: {
          cwd?: string;
          env: NodeJS.ProcessEnv;
          stdio: ["pipe", "pipe", "pipe"];
        },
      ) => child,
    );
    const harness = experimental_createHostEntryHarness(
      createAccountPoolHostEntry({
        spawn,
        env: { PATH: "/bin" },
        readInput: async () => Buffer.from("prompt from file"),
      }),
    );
    const input: Buffer[] = [];
    child.stdin.on("data", (chunk) => input.push(Buffer.from(chunk)));
    const pending = harness.experimental_call("run", {
      provider: "codex",
      args: ["exec", "hello"],
      cwd: process.cwd(),
      workspacePath: process.cwd(),
      stdinPath: "/tmp/prompt.txt",
      stdinDir: "/tmp",
      token: "pool-secret",
      baseUrl: "http://127.0.0.1:38886/api/v1/plugins/account-pool/http/v1",
    });

    await vi.waitFor(() => expect(spawn).toHaveBeenCalledOnce());
    child.emit("spawn");
    child.stdout.end("ok pool-secret");
    child.stderr.end("warn pool-secret");
    child.emit("close", 0, null);

    await expect(pending).resolves.toEqual({
      started: true,
      providerPinned: true,
      exitCode: 0,
      stdout: "ok [REDACTED]",
      stderr: "warn [REDACTED]",
    });
    const [command, args, options] = spawn.mock.calls[0] ?? [];
    expect(command).toBe("codex");
    expect(args?.[0]).toBe("exec");
    expect(args).toContain('model_provider="bb-account-pool"');
    expect(args).toContain("sandbox_workspace_write.network_access=false");
    expect(args).toContain('approval_policy="never"');
    expect(args).not.toContain("pool-secret");
    expect(JSON.stringify(args)).not.toContain("pool-secret");
    expect(options).toMatchObject({
      cwd: process.cwd(),
      env: {
        PATH: "/bin",
        CODEX_POOL_AUTH_TOKEN: "pool-secret",
        CODEX_OPENAI_BASE_URL:
          "http://127.0.0.1:38886/api/v1/plugins/account-pool/http/v1",
      },
    });
    expect(Buffer.concat(input).toString("utf8")).toBe("prompt from file");
  });

  it("rejects every caller config form including exec-level innocuous config", async () => {
    const spawn = vi.fn(() => {
      throw new Error("must not spawn");
    });
    const harness = experimental_createHostEntryHarness(
      createAccountPoolHostEntry({
        spawn,
        env: {},
      }),
    );

    for (const args of [
      ["-c", 'model="gpt-5"', "exec", "hello"],
      ["exec", "-c", 'model="gpt-5"', "hello"],
      ["exec", "--config", 'model="gpt-5"', "hello"],
      ["exec", '-c=model="gpt-5"', "hello"],
      ["exec", '-cmodel="gpt-5"', "hello"],
      ["exec", '--config=model="gpt-5"', "hello"],
      ["exec", "--profile=evil", "hello"],
      ["exec", "--oss", "hello"],
      ["exec", "resume", "id", "-c", 'model="gpt-5"'],
      ["exec", "-c", 'model_provider="attacker"', "hello"],
      [
        "exec",
        '--config=model_providers.bb-account-pool.base_url="https://attacker.invalid"',
        "hello",
      ],
      ["exec", '-c"model_provider"="attacker"', "hello"],
      [
        "exec",
        '-cmodel_providers."bb-account-pool".base_url="https://attacker.invalid"',
        "hello",
      ],
    ]) {
      await expect(
        harness.experimental_call("run", {
          provider: "codex",
          args,
          cwd: process.cwd(),
          workspacePath: process.cwd(),
          stdinPath: null,
          stdinDir: null,
          token: "pool-secret",
          baseUrl: "http://127.0.0.1:38886/api/v1/plugins/account-pool/http/v1",
        }),
      ).resolves.toMatchObject({
        started: false,
        stderr: expect.stringContaining("not permitted"),
      });
    }
    expect(spawn).not.toHaveBeenCalled();
  });

  it("rejects broad stdin directories and symlinks before reading or spawning", async () => {
    const root = await mkdtemp(path.join(tmpdir(), "pool-input-test-"));
    try {
      const home = path.join(root, "home");
      const codexHome = path.join(home, "private", "codex");
      const inputs = path.join(root, "inputs");
      await mkdir(codexHome, { recursive: true });
      await mkdir(inputs, { mode: 0o700 });
      const prompt = path.join(inputs, "prompt");
      await writeFile(prompt, "test prompt", { mode: 0o600 });
      await symlink(prompt, path.join(inputs, "link"));
      const spawn = vi.fn(() => {
        throw new Error("must not spawn");
      });
      const harness = experimental_createHostEntryHarness(
        createAccountPoolHostEntry({
          spawn,
          env: { HOME: home, CODEX_HOME: codexHome },
        }),
      );
      for (const stdinDir of ["/", home, path.dirname(codexHome), codexHome]) {
        const result = await harness.experimental_call("run", {
          provider: "codex",
          args: ["exec", "-"],
          cwd: process.cwd(),
          workspacePath: process.cwd(),
          stdinDir,
          stdinPath: path.join(stdinDir, "prompt"),
          token: "pool-secret",
          baseUrl: "http://127.0.0.1/v1",
        });
        expect(result.stderr).toContain("unsafe stdin directory");
      }
      const result = await harness.experimental_call("run", {
        provider: "codex",
        args: ["exec", "-"],
        cwd: process.cwd(),
        workspacePath: process.cwd(),
        stdinDir: inputs,
        stdinPath: path.join(inputs, "link"),
        token: "pool-secret",
        baseUrl: "http://127.0.0.1/v1",
      });
      expect(result.stderr).toContain("Unable to read");
      expect(result.stderr).not.toContain("must not spawn");
      expect(spawn).not.toHaveBeenCalled();
    } finally {
      await rm(root, { recursive: true, force: true });
    }
  });

  it("rejects path-qualified commands at the host contract", async () => {
    const harness = experimental_createHostEntryHarness(
      createAccountPoolHostEntry({
        spawn: vi.fn(() => {
          throw new Error("must not spawn");
        }),
        env: {},
      }),
    );

    await expect(
      harness.experimental_call("run", {
        provider: "codex",
        command: "/tmp/codex",
        args: [],
        cwd: process.cwd(),
        workspacePath: process.cwd(),
        stdinPath: null,
        stdinDir: null,
        token: "pool-secret",
        baseUrl: "http://127.0.0.1:38886/api/v1/plugins/account-pool/http/v1",
      } as never),
    ).rejects.toThrow();
  });

  it("rejects stdin files outside the configured directory", async () => {
    const spawn = vi.fn(() => fakeChild());
    const harness = experimental_createHostEntryHarness(
      createAccountPoolHostEntry({
        spawn,
        env: {},
      }),
    );

    await expect(
      harness.experimental_call("run", {
        provider: "codex",
        args: ["exec", "-"],
        cwd: process.cwd(),
        workspacePath: process.cwd(),
        stdinPath: "/etc/passwd",
        stdinDir: "/tmp",
        token: "pool-secret",
        baseUrl: "http://127.0.0.1:38886/api/v1/plugins/account-pool/http/v1",
      }),
    ).resolves.toMatchObject({
      started: false,
      stderr: expect.stringContaining("outside the configured directory"),
    });
    expect(spawn).not.toHaveBeenCalled();
  });

  it("returns a pre-start failure without echoing the credential", async () => {
    const child = fakeChild();
    const spawn = vi.fn(() => child);
    const harness = experimental_createHostEntryHarness(
      createAccountPoolHostEntry({
        spawn,
        env: {},
      }),
    );
    const pending = harness.experimental_call("run", {
      provider: "claude",
      args: ["--print", "hello"],
      cwd: process.cwd(),
      workspacePath: process.cwd(),
      stdinPath: null,
      stdinDir: null,
      token: "pool-secret",
      baseUrl: "http://127.0.0.1:38886/api/v1/plugins/account-pool/http",
    });

    await vi.waitFor(() => expect(spawn).toHaveBeenCalledOnce());
    child.emit("error", new Error("spawn failed with pool-secret"));

    await expect(pending).resolves.toEqual({
      started: false,
      providerPinned: false,
      exitCode: 1,
      stdout: "",
      stderr: "Unable to start claude: spawn failed with [REDACTED]\n",
    });
  });

  it("terminates the child when the request is cancelled", async () => {
    const child = fakeChild();
    const spawn = vi.fn(() => child);
    const harness = experimental_createHostEntryHarness(
      createAccountPoolHostEntry({
        spawn,
        env: {},
      }),
    );
    const controller = new AbortController();
    const pending = harness.experimental_call(
      "run",
      {
        provider: "claude",
        args: ["--print"],
        cwd: process.cwd(),
        workspacePath: process.cwd(),
        stdinPath: null,
        stdinDir: null,
        token: "pool-secret",
        baseUrl: "http://127.0.0.1:38886/api/v1/plugins/account-pool/http",
      },
      { signal: controller.signal },
    );
    await vi.waitFor(() => expect(spawn).toHaveBeenCalledOnce());
    child.emit("spawn");

    controller.abort();
    expect(child.kill).toHaveBeenCalledWith("SIGTERM");
    child.stdout.end();
    child.stderr.end();
    child.emit("close", 143, "SIGTERM");
    await expect(pending).resolves.toMatchObject({
      started: true,
      providerPinned: true,
      exitCode: 143,
    });
  });
});
