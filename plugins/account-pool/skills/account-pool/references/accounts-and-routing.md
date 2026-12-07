The builtin Account Pooler plugin is disabled by default. Enable it, add Claude
or Codex credentials, and inspect its proxy routes and account quota with:

```sh
bb plugin enable account-pool
bb pool account add --provider claude --login [--label <text>] [--priority <n>]
printf '%s\n' "$CLAUDE_AUTH_CODE" | bb pool account login-complete --session <id> --code-stdin
bb pool account add --provider codex --login [--label <text>] [--priority <n>]
bb pool account login-poll --session <id>
bb pool account login <id>
printf '%s\n' "$ANTHROPIC_API_KEY" | bb pool account add --provider claude --api-key-stdin [--label <text>] [--priority <n>]
bb pool account add --provider claude --api-key <key> [--label <text>] [--priority <n>]
bb pool account list [--json]
bb pool account remove <id>
bb pool account enable <id>
bb pool account disable <id>
bb pool account priority <id> <n>
bb pool account reorder <claude|codex> <id>...
bb pool account refresh <id>
bb pool status [--json]
bb pool burn [--json]
bb pool switches [--limit <n>] [--json]
bb pool routing <claude|codex> [--off]
bb pool config
bb pool config set <anthropicUpstreamBaseUrl|codexUpstreamBaseUrl|switchThreshold|parentMode|nestedLaunchThreadIds> <value>
bb pool parent [proxy|isolate]
bb pool token rotate --machine <id-or-name>
bb pool bypass <thread-id> [--off]
bb pool exec [--stdin-file <absolute-path>] -- codex exec <codex-options> <prompt>
bb pool exec -- claude --print <claude-options> <prompt>
```

Every command accepts `--json` and `--help`. `bb pool --help` lists the
commands; `bb pool <command> --help` prints that command's arguments, options,
and rules, including which flags cannot be combined. Unknown commands, unknown
flags, and stray arguments are rejected with the nearest suggestion rather than
ignored, and a failing invocation that carries `--json` also prints
`{"ok":false,"error":{"code","message","hint"}}` on stdout.

Claude `--login` starts a PKCE session, prints a browser URL and session ID,
then exits. Pipe the manual callback code to `account login-complete` with that
session ID within ten minutes. Codex `--login` prints a device verification
URL, one-time code, session ID, and an `account login-poll` command that waits
for authorization. The Claude code stays out of process arguments, and either
browser may be on a different machine from the bb server. The plugin settings
page offers the same flows as **Sign in to Claude** and **Sign in to Codex**.

Each account holds its own login. Anthropic and OpenAI refresh tokens are single
use and rotate, so two programs holding one login sign each other out at the
next refresh; the pool therefore never copies this machine's Claude Code or
Codex login, and signing in to the same account the machine uses gives the pool
a separate login. `bb pool account login <id>` (settings: **Sign in again**,
RPC `login.start` or `codexLogin.start` with `{ kind: "relogin", accountId }`)
renews an existing account in place: finish it with `login-complete` or
`login-poll` as above. The account keeps its id, label, priority, enabled
state, pinned conversations, and quota observations; its error clears, and a
disabled account stays disabled. A login for a different account (Claude
account UUID or email, ChatGPT workspace and email) is refused and the stored
login is kept. Use it when a login expires or is revoked, or for accounts
added with the removed `--import`, which shared the machine's login.
Newly added or enabled accounts are available without a plugin reload. With an
enabled account whose secret file remains readable and valid, matching Claude
Code or Codex sessions receive the pool route and a distinct secret token for
their machine. Claude Code also receives `ENABLE_TOOL_SEARCH=true`, so tool
search stays on through the pool, and
`_CLAUDE_CODE_ASSUME_FIRST_PARTY_BASE_URL=1`, so Opus keeps its 1M context
window instead of the 200k fallback for custom base URLs.
Routed Claude Code also receives `CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST=1`, so it
neither reads nor refreshes this machine's Claude login. Features that need
that login (Claude in Chrome, claude.ai connectors, Remote Control) stay off in
routed threads; use `bb pool bypass <thread-id>` for a thread that needs them.
Claude Code removes `ANTHROPIC_AUTH_TOKEN` from tool subprocesses in this mode,
so route a nested `claude` explicitly with
`ANTHROPIC_AUTH_TOKEN="$BB_ACCOUNT_POOL_PARENT_TOKEN" claude ...`.
Claude Code skips its served model catalog behind the pool and lists only the
models it cached under a personal login, so the pool also contributes
`BB_CLAUDE_MODELS_URL`. The Claude Code model picker then lists the models
that pooled accounts can use from that hub route, newest first after Claude
Code's default, including newly released ones.
Codex receives `CODEX_OPENAI_BASE_URL` and the secret
`CODEX_POOL_AUTH_TOKEN`; bb applies them as in-memory app-server config.
Codex image generation and editing use the same authenticated pool route.
Tokens are never printed. `status` prunes tokens for unenrolled machines and
shows token timestamps plus recently routed threads whose machines need a
local Claude login before the pool can be disabled safely. Rotation keeps the
prior token valid for ten minutes. Agents should pipe API keys to
`--api-key-stdin`;
`--api-key <key>` is an unsafe compatibility form that exposes the key in
process arguments, shell history, and agent transcripts. OAuth quota refreshes
on add, enable, or re-login of an enabled account and every five minutes while
an account is idle. Before a request falls back to an account at or above the
switch threshold, or is refused, the pool first refreshes the OAuth accounts at
or above the threshold for that request, at most once every 30 seconds per
account, so a plan upgrade or an early reset takes effect on the next turn. Use
`bb pool account refresh <id>` to request an immediate refresh for one account. `bb pool switches` lists recent changes of the active account with time, from and to account, reason (`threshold_crossed`, `limit_reached`, `account_unavailable`, `manual`, `other`) and usage percent of both accounts; it never includes credentials.
For an OAuth account in error, `refresh` also forces a new token with the stored
refresh token and clears the error when that succeeds, so a spurious error does
not require logging in again.
When the token endpoint rejects an OAuth refresh token (HTTP 400 or 401), the
pool stores a SHA-256 fingerprint of that token, never sends it again on its
own, even after a restart, and keeps serving the stored access token. The
account enters error once that access token expires or upstream rejects it; an
API key enters error when it is rejected. `bb pool account login <id>` replaces
the login and clears both the error and the stored fingerprint.
`bb pool account enable` clears the error, but an unchanged rejected refresh
token puts the account back in error as soon as its access token has expired;
`refresh` is the command that retries it. A 401
or 403 on a freshly refreshed OAuth token is treated as an upstream failure
instead: the request gets HTTP 503, and that token is held out of routing for
one minute.
Account tables add columns for observed model-family buckets; JSON status
exposes their utilization, reset, status, observation time, and source under
`familyWeekly`. Selection routes a request away from an account whose requested
family is at or above the switch threshold while retaining it for other
families. A present `metadata.user_id` account
UUID is aligned with the selected OAuth account. Use `bb pool config` to
inspect the full routing configuration and
`bb pool config set <key> <value>` to update one value. The upstream URL keys
are QA-only overrides; `switchThreshold` must be greater than 0 and at most 1.
`nestedLaunchThreadIds` takes a JSON array of exact thread IDs, for example
`bb pool config set nestedLaunchThreadIds '["thr_example"]'`, and `'[]'`
clears it; see Nested bb servers.
`BB_ACCOUNT_POOL_EXEC_INPUT_DIR` is operator-owned server-startup configuration for
stdin files, not a CLI or settings RPC key. When unset, the host resolves the
fixed default `<daemon HOME>/.local/state/bb-account-pool/exec-input` from its
own environment at plugin load. The default needs no server environment change
or process restart; caller cwd, `TMPDIR`, and `XDG_STATE_HOME` do not affect it.
Legacy `execInputDir` KV values are discarded, not trusted or migrated.

`bb pool exec` is the non-thread entry point for scheduled or supervised
processes running on the bb server's primary enrolled host. It accepts only the
bare provider name `codex` or `claude` after `--`; paths and alternate
executables are rejected, and the host daemon resolves that name from its own
`PATH`. It fetches the current machine token at
invocation time, and sends it to the host daemon over authenticated host RPC.
The daemon puts the credential only in the child environment, redacts an exact
token if the child echoes it, and never stores or prints it. Codex's non-secret
custom-provider settings are passed as `-c` options because Codex does not read
its custom provider base URL from an environment variable; the bearer remains
environment-only. The command preserves stdout, stderr, and the child's exit
code. All caller `-c` and `--config` spellings, profiles, provider selectors,
and unknown options are rejected at both CLI and host boundaries. Accepted
arguments are normalized and the prompt is placed after `--` so it cannot
select a nested subcommand. Codex's host-owned provider settings are inside
`exec`, with `--ephemeral`, `--ignore-user-config`, `--ignore-rules`, approval
policy `never`, and workspace tool-network access disabled. The default
sandbox is read-only.

Codex callers may supply `--model`, `--sandbox` (read-only or workspace-write),
`--cd`, `--output-schema`, `--output-last-message`, `--color` (auto, always, never),
`--json`, `--ephemeral`, `--ignore-user-config`, `--ignore-rules`, and one prompt
or `-` for stdin. Value options accept separate or `--key=value` forms. Claude
must include `--print` or `-p`; it accepts `--model`, `--output-format` (text, json or stream-json), `--max-turns`, `--json-schema`, `--system-prompt`, and one prompt.
Restriction flags are `--safe-mode`, `--no-session-persistence`, `--no-chrome`,
`--strict-mcp-config`, and `--disable-slash-commands`. `--tools` and
`--setting-sources` support an empty value; the exact `project,local` source list
also requires `--permission-mode dontAsk` and fixed `--allowedTools`. `--mcp-config` accepts only
inline JSON with exactly one field, an empty `mcpServers` object, for example
`--mcp-config='{"mcpServers":{}}'`. Empty strings, files, extra fields and
non-empty servers are rejected. The host discards this empty MCP config and
forces `--strict-mcp-config` on every Claude child, so no project MCP server is
loaded. These valued flags accept separate and equals
forms. System prompt file options and other short options are not accepted.

Claude receives `--setting-sources user` after argument validation by default;
an explicit empty `--setting-sources` instead suppresses all settings sources,
and is accepted only together with `--tools=` (empty) and `--strict-mcp-config`
in the same command, because it also drops user-settings protections.
The coupled `--restricted` review profile is a second guarded case: it requires
the exact `Read,Glob,Grep` tool inventory and fixed security controls documented
in the skill, including empty settings and MCP configuration. Its host-built argv
has no user-settings fallback. It refuses `--allowedTools` so a blanket allow
rule cannot override directory confinement. Duplicate security options, incomplete
profiles, write/shell tools and restricted values outside the profile are refused.
The Linux host's exact-output allowlist includes Claude Code 2.1.325, 2.1.327,
and 2.1.337 for this profile, with checks for advertised restricted
capabilities. The legacy allowlist includes exactly 2.1.323 and 2.1.327.
Claude Code 2.1.337 passed the restricted-runtime canary with synthetic
credentials. The restricted-runtime canary for Claude Code 2.1.327 has not
run. Allowlist membership does not establish runtime qualification.
Restricted reviews require prompt-file exclusively;
positional prompts, private stdin sources and add-dir grants are refused. The
host opens the validated cwd with directory/nofollow flags, checks the descriptor
path and workspace containment, and takes its device/inode identity from fstat.
Spawn and prompt/output file access use that pinned directory. Before supplying
the prompt the host checks the child's cwd identity and the pinned path again.
Synthetic runtime checks cover process/device files, credential-directory
symlinks, hostile instruction imports and directory replacements. This profile's
model-visible tool boundary does not change the broader legacy profiles.

### Re-verifying a Claude Code release

Keep the per-profile exact-output lists in `src/claude-env.ts`; never use version
ranges or infer safety from a newer version number.

1. Record `claude --version`, the executable hash and its scrub implementation.
   Confirm `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1` still removes
   `ANTHROPIC_AUTH_TOKEN` and `ANTHROPIC_API_KEY` from tool environments and
   requires bubblewrap. Keep the runtime environment allowlist intact.
2. Run the existing socat, ripgrep and bubblewrap user/PID/network namespace
   checks, including `--disable-userns`. For restricted qualification, confirm
   every flag required by `verifyClaudeScrub` is advertised by `claude --help`.
3. Run a local synthetic-token API fixture with an isolated HOME/configuration
   directory and the pooled environment. Authenticate its requests with a fresh
   synthetic token and verify that token exists in Claude's parent environment.
   Have the fixture request a Bash tool that counts token names in its environment,
   synthetic-token matches in readable `/proc/*/environ`, and access to Claude's
   and the fixture driver's parent processes. Require zero exposures, positive
   readable-process coverage, no tool errors and a successful child exit.
   Retain redacted raw tool results and counts; never use a real account token.
4. From 2.1.327, scrubbing forces the default permission mode, overriding
   `--permission-mode=dontAsk`. Declare an explicit Bash allowance for the canary,
   such as `Bash(bash ./probe.sh)`. Legacy pooled callers must supply an explicit
   `--allowedTools` value supported by the pool argument allowlist; the host
   preserves it and adds no default allowance. The restricted profile retains
   its fixed read-only tool controls and refuses caller allowances.
   Use a short `TMPDIR`: sandbox Unix socket paths must fit Linux's 108-byte
   path limit. The host inherits the daemon's `TMPDIR` without shortening it,
   so a long production value can also prevent sandbox initialization.
5. Only after every applicable check passes, append the complete exact
   `claude --version` output to that profile's list. Preserve previous entries
   and all dependency/capability checks. Add acceptance and adjacent-unlisted-version
   rejection tests, update the documented lists, and run package tests, typecheck
   and formatting. A failed or unverified check leaves the version unlisted.

The exact caller source list `project,local` replaces the user default; other non-empty source lists and `--settings` are rejected: host-managed routing prevents settings from replacing the endpoint or provider. Selecting project/local settings enables their hooks and helpers, as in dispatch; these are trusted caller code. The host also sets `CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST=1` to prevent
settings-file provider/auth/endpoint variables from overriding its route, and
sets inherited Bedrock, Vertex and Foundry selectors to `0`.

`CLAUDE_CONFIG_DIR` is passed to Claude only when the daemon's own environment
sets it, resolved to an absolute path at host-entry creation; relative values
are anchored at the daemon cwd, never the caller cwd. When the daemon leaves it
unset, so does the host: Claude then uses `HOME/.claude` and keeps its global
state in `HOME/.claude.json`, where setting the variable would move that state
into the config directory. Caller environments are not forwarded. This
preserves the daemon operator's user permissions and customizations; it is not
a fresh profile. The directory, its symlink targets,
and user hooks/helpers/plugins must be controlled by trusted daemon operators,
the same trust boundary as the daemon's environment and executable `PATH`.
The routing guard is not containment of malicious operator-owned code. Managed
administrative policy still applies. A/B probes cover project, local and user
endpoint redirects on Claude Code 2.1.280; rerun them for provider upgrades.
See the official [CLI reference](https://code.claude.com/docs/en/cli-reference)
and [environment reference](https://code.claude.com/docs/en/env-vars).

A confirmed, provider-pinned start emits `transport=pooled`. A pre-dispatch
host check is the only host-offline case reported without a start marker. If
RPC fails after dispatch, the command reports lost contact and emits
`transport=pool-unconfirmed`: the child may have started and must not be replayed.
The internal `providerPinned` field means a child started with this host-owned
routing construction (it equals `started` on host responses), not an attestation
of an upstream response. An indeterminate RPC result cannot establish it.
For a child that expects stdin, `--stdin-file` names an absolute file on the
enrolled host. Use the default directory above, or an operator's server-startup
override. The host creates a missing directory with mode `0700`, then verifies
the opened directory belongs to its effective user and has exactly mode `0700`.
It rejects incorrect ownership or permissions without repairing them.
The host refuses root, its home, and
ancestors of either its configured `CODEX_HOME` or default `~/.codex`, as well
as those credential directories and their descendants. Validation resolves
aliases even when the protected directory does not yet exist. Files must be
direct children of the configured directory. On Linux the daemon opens a
checked directory descriptor and opens the file through `/proc/self/fd` with
`O_NOFOLLOW`, checks `fstat` for a regular file, and reads at most 8 MiB. This
does not follow a replaced leaf or directory path. Other platforms fail closed.
The caller remains responsible for private file permissions and deletion.

Accounts run sequentially per provider: lower priority numbers first, with ties
following the order accounts were added. New conversations use the current
account until it reaches the switch threshold or fails; the pool then advances
to the next eligible account and wraps at the end. It keeps using that fallback
even when an earlier account recovers. Existing conversations stay pinned, even
past the switch threshold, until the provider refuses their account; a
conversation that inherits its parent's pin follows the same rule. Short temporary rate limits wait on the same
account once; longer holds return Retry-After for pinned conversations while new
conversations can advance. A model-family limit detours only requests for that
family without moving the session's main pin or the provider cursor.

An HTTP 408, 500, 502, 503, 504 or 529 response, or a connection failure,
before the response starts, retries a pinned conversation on its own account
first: up to twice, after 1 and then 2 seconds, or after the response's
`Retry-After` when that is at most 20 seconds. Prompt caches stay with the
account, so a move would rewrite the whole cached context. When the retries
fail, or the wait is longer, the request fails over to the next account, and
the session's pin moves to the account that served it, where its context is now
cached. Conversations without a pin fail over at once. The cursor
and session pins survive hub restarts. Session pins expire after 30 idle minutes,
and the pool retains the 4,096 most recently used pins.

The switch threshold is a preference, not a cutoff. New conversations go to
accounts below it first, and existing conversations keep their account past it.
When no account below it is available, accounts at or above it keep serving
until the provider refuses them; refused accounts with extra usage or Codex
credits come after those.
Where the provider reports a window status, `rejected` decides whether it
refused the window; a window without a status counts as refused from 100
percent utilization. The pool answers with its own HTTP 429 only when no
account can serve. Its `Retry-After`, the time in its message, and
`provider-retry.v1.availability` count only refused windows, and `account list`
and `status` report `exhausted` only for an account the provider refused.

Claude accounts with an exhausted subscription window remain eligible as a
fallback when Anthropic reports extra usage enabled with remaining allowance,
or an allowed overage response header. Accounts the provider still accepts are
preferred, including for conversations pinned to an extra-usage fallback; those
conversations return to subscription quota when it recovers. Before using
extra usage, the pool rechecks OAuth accounts at or above the switch threshold (at
most every 30 seconds).
Disabled, spent, or unobserved extra usage does not override subscription limits.
This does not enable extra usage or change spending limits on Claude.
`account list` and `status` show an Extra usage column; JSON and the corresponding
plugin RPCs expose `extraUsage` with status, observation time, and source.
This state survives hub restarts. Model entitlement differences between plans
are not inferred from missing quota buckets.

Codex credits use the same fallback policy and availability pill. The pool reads
`credits.has_credits` and `credits.unlimited` from usage responses and the
corresponding `x-codex-credits-*` headers. Credit-only updates are accepted;
omitted fields preserve prior observations. Workspace hard stops (the
`workspace_{owner,member}_{credits_depleted,usage_limit_reached}` limit types,
or a reached spend control) block routing even below the subscription switch
threshold and survive restarts. Other limit types, including unknown ones, do
not restrict the account. A refreshed allowance or spending-control observation can
clear the matching restriction. JSON account/status responses expose
`usageRestriction` (reason and optional reset time); the pool does not change
workspace spending controls or purchase credits. Availability is not current
billing activity.

Drag an account’s handle in Account Pooler settings (or focus the handle and use
Space, arrow keys, and Space again), or
`bb pool account reorder <claude|codex> <id>...`, to set the complete order for
one provider. Include disabled accounts too. Reordering changes the next failover
sequence without moving the current account. `bb pool account priority <id> <n>`
sets an individual priority; the same operations are available through the
`account.reorder` and `account.setPriority` plugin RPCs.

## Thread-bound eligibility

`GET /api/v1/plugins/account-pool/http/availability?threadId=<id>` accepts the
calling process's existing machine token in `x-bb-account-pool-token` (or the
hub's existing Bearer authorization header). Never print or copy that token into
command arguments. A successful response is:

```json
{
  "threadId": "thr_example",
  "availability": { "claude": true, "codex": false }
}
```

The thread's current environment must belong to the authenticated machine,
which must still be enrolled. A missing environment, deleted thread, destroyed
environment or ownership mismatch cannot authorize borrowing. Missing/invalid
tokens return 401; invalid or repeated thread IDs return 400; ownership refusals
return 403; failed ownership lookups return 503. The server normally hides a
soft-deleted thread behind an SDK 404, which therefore returns 503 here; an
exposed deleted row is refused with 403. Both paths fail closed. Responses are
not cached.
Callers must treat errors as unknown eligibility, not as a fallback to unrelated
credentials. Thread IDs contain only ASCII letters, digits, underscores and
hyphens, with a maximum length of 200 characters.

The booleans use the same decision as provider environment contribution: thread
bypass, provider routing switches, readable enabled local accounts, and parent
availability in proxy mode. Isolate mode never uses parent availability but may
use this instance's local pool accounts. Parent availability retains its existing
30-second cache. This is a routing decision, not a reservation or proof of model
quota, account selection, usage, or a completed provider request.

The check returns neither a bearer nor provider environment variables, does not
mark the thread as routed, and does not synthesize cross-provider native aliases.
It is bound to a thread owned by the machine bearer, not a new thread-scoped
credential: holders of that bearer may query other threads on the same machine.
Provider traffic continues to use the existing machine-token authorization.
Without `threadId`, the endpoint retains its provider-wide `{claude,codex}` shape
for nested servers and legacy clients; that response does not establish
cross-provider eligibility for a particular thread.

## Nested bb servers

A bb server started from inside an opted-in thread of another bb server
inherits that parent's pooler routing through its environment. The nested
server enables the pooler on first run when it sees non-empty
`BB_ACCOUNT_POOL_PARENT_URL` and `BB_ACCOUNT_POOL_PARENT_TOKEN`.

The parent sets those markers only for threads whose exact ID is listed in its
`nestedLaunchThreadIds` config and that its pool currently serves for the
thread's provider: not bypassed, routing on, and a usable account or parent
availability. The list defaults to `[]`. Set it with
`bb pool config set nestedLaunchThreadIds '["thr_example"]'`; `'[]'` clears it.
Entries are exact thread IDs (ASCII letters, digits, underscores and hyphens, at
most 200 characters), unique, and at most 100; there are no wildcards or
descendant matches. The token marker is the same machine token the thread
receives as `ANTHROPIC_AUTH_TOKEN` or `CODEX_POOL_AUTH_TOKEN`.

Every other thread, including bypassed and unserved ones, receives both markers
with empty values. Empty values override marker values from machine or project
environment sources and count as absent, so a bb server launched from an
ordinary thread does not enable the pooler automatically or proxy to the parent.
Provider routing variables are unchanged. The allowlist limits automatic nested
pairing; it does not keep the machine token away from ordinary threads.

A nested server reads the markers once at startup, from the environment of the
agent session that launched it. Allowlist changes apply to agent sessions started
afterwards. Agent sessions and nested servers that are already running keep the
markers and parent pairing they started with; removing a thread does not revoke
them. A nested server applies its own `nestedLaunchThreadIds`, so a bb server
launched from one of its threads needs that thread listed on the nested server.

`bb pool parent` reports the detected parent, the current mode, and which
providers the parent can serve. `bb pool parent proxy` and `bb pool parent
isolate` set the mode; `bb pool config` shows it as `parentMode`.

In `proxy` mode the nested server runs its own hub and mints its own machine
tokens, forwarding pooled traffic upstream with the parent's token, so the
parent's token is never handed to the nested server's agents. It reads the
parent's `/availability` endpoint and contributes routing only for providers the
parent can actually serve; if the parent is unreachable it contributes nothing
and neutralises the inherited values rather than pointing agents at a dead hub.

In `isolate` mode the nested server contributes empty routing variables, which
overrides the inherited values so threads fall back to that instance's own
accounts or to each provider's own credentials.

Proxied traffic authenticates as the parent machine's token, so `bb pool status`
on the parent attributes it to the parent host rather than to the nested
instance.

## Automatic retries

Provider Retry discovers Account Pooler’s `provider-retry.v1.availability` RPC. It accepts `{ threadId, requestId }` and reports `not-routed`, `ready`, `blocked` with `retryAt` in epoch milliseconds, or `unavailable` with a reason. Pool routing must have been recorded when the provider environment was prepared. The request must still be the thread’s latest request; its recorded model determines which quota windows apply. The pool uses the same recovery calculation for its HTTP 429 response and this RPC. Parent pools expose the authenticated `/retry-availability?provider=claude|codex&family=<family>` endpoint.

The retry plugin remains responsible for queueing, maximum waits, and attempt limits. Inspect a skipped decision with `bb provider-retry explain <thread-id>` and pending work with `bb provider-retry status <thread-id>`.
