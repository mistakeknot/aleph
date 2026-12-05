---
name: bb-worker-orchestration
description: Use when the user explicitly asks for BB orchestration or BB child-session delegation in separate worktrees.
---

# BB worker orchestration

Keep the user's authorization for delegation, repository changes, review, and publication separate. Generic delegation does not authorize BB child sessions. Preserve the applicable permission mode and all review gates.

Give each worker a brief with its scope, owned paths, and required checks. Start it from the lead BB thread.

```bash
bb thread spawn --project "$BB_PROJECT_ID" --parent-self \
  --new-environment worktree --parent-notifications auto \
  --prompt-file <worker-brief> --json
```

Confirm the parent, worktree path, and branch returned by `bb thread show <id> --json`. A provider-native subagent does not create a BB-managed child environment or report completion through BB parent notifications.

Wait inside the lead turn with `bb thread wait <id> --terminal`. After a timeout, check the child's state and continue waiting while it is running. If the installed CLI lacks `--terminal`, use `bb thread wait <id> --status idle` and inspect the state before treating the worker as finished. On a command or worker error, inspect `bb thread show <id> --json` and `bb thread log <id>`, then report the failure. If parent notifications are stuck or off, have the worker return its result with `bb thread tell`.

Inspect each successful worker's changes. Integrate only when the user has authorized repository changes and the result meets the brief. Run the relevant checks after integration and report the results. Keep merge, push, and publication decisions behind their existing gates.
