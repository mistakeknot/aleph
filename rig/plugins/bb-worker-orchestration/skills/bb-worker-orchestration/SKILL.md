---
name: bb-worker-orchestration
description: Use when the user explicitly asks for BB orchestration or BB child-session delegation in separate worktrees.
---

# BB worker orchestration

Keep the user's authorization for delegation, repository changes, review, and publication separate. Generic delegation does not authorize BB child sessions.

Confirm the worker's provider and permission mode before spawning. Inspect the lead's provider and execution defaults with `bb thread show "$BB_THREAD_ID" --json` and check them against the access authorized for the worker. Use the lead's provider unless the user has authorized a different one. An absent execution default cannot establish an authorized mode. If the authorized mode is unknown or unsupported by the worker's provider, stop and report the blocker. Send the mode explicitly so a provider fallback cannot grant broader access.

Start from the lead BB thread with both `BB_PROJECT_ID` and `BB_THREAD_ID` set. Set `worker_provider`, `worker_permission_mode`, and `worker_brief` to the verified provider ID, authorized mode, and brief path. Put the parent thread ID, scope, owned paths, and required checks in the brief.

```bash
bb thread spawn --project "$BB_PROJECT_ID" --parent-self \
  --new-environment worktree --parent-notifications auto \
  --provider "$worker_provider" --permission-mode "$worker_permission_mode" \
  --prompt-file "$worker_brief" --json
```

Check the parent, provider, worktree path, and branch with `bb thread show <id> --json`, and compare the permission mode when execution options are available. If any value differs from the brief, stop the child if authorized and report the mismatch before proceeding. If the mode is still unverified, check the child's execution record before accepting its output. A provider-native subagent does not create a BB-managed child environment or report completion through BB parent notifications.

Wait inside the lead turn with `bb thread wait <id> --status idle --timeout 60s`. After each timeout, inspect the child's state and continue while it is making progress within the task's scope. If a question, approval, or other blocker needs action, surface it before waiting again. On an error, inspect `bb thread show <id> --json` and `bb thread log <id>` and report the failure. An idle child is ready for inspection. Read its final report and check it against the brief before treating the task as complete.

Record which child results have been handled. A later notification for an already-handled outcome needs no further integration or report. With notification policy `stuck` or `off`, use an authorized `bb thread tell` to the parent ID in the brief if a result will not be delivered automatically.

Inspect each successful worker's changes. Integrate only when the user has authorized repository changes and the result meets the brief. Run the relevant checks after integration and report the results. Keep merge, push, and publication decisions behind their existing gates.

When cancelling the work, stop any running children if authorized and preserve their unintegrated branches and worktrees for review. Disabling this guidance removes its skill from discovery. Already-started children keep running until stopped or finished.
