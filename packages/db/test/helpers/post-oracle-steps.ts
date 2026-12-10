import { readFileSync } from "node:fs";
import { join } from "node:path";
import type Database from "better-sqlite3";
import { sourceFolders } from "./plan-apply.js";

/**
 * Upstream steps that landed after the pinned legacy oracle. The oracle's
 * legacy runner cannot apply them, so schema-equality tests replay their SQL on
 * the oracle result to compare like with like.
 */
export const POST_ORACLE_UPSTREAM_TAGS = [
  "0144_thread_parent_notifications",
  "0145_terminal_sessions_status_thread_index",
  "0146_diff_viewed_files",
  "0147_git_and_pr_status_plugin_show_settings",
  "0148_queued_message_delivery_mode",
  "0149_coalesced_system_notices",
  "0150_thread_status_changed_at",
  "0151_hand_diff_viewed_files_to_git_plugin",
  "0152_small_storage_cleanups",
  "0153_sweep_item_failures",
  "0154_thread_purges",
  "0155_declare_project_sources_default_index",
  "0156_plugin_failure_labels",
  "0157_thread_run_state",
] as const;

export function applyPostOracleSteps(sqlite: Database.Database): void {
  for (const tag of POST_ORACLE_UPSTREAM_TAGS.filter(
    (tag) => tag !== "0157_thread_run_state",
  )) {
    const sql = readFileSync(
      join(sourceFolders.upstreamFolder, `${tag}.sql`),
      "utf8",
    );
    for (const statement of sql.split("--> statement-breakpoint")) {
      if (statement.trim() !== "") sqlite.exec(statement);
    }
  }
  for (const file of ["A0015_queue_wake_cause.sql", "A0016_thread_roles.sql"]) {
    const sql = readFileSync(join(sourceFolders.alephFolder, file), "utf8");
    for (const statement of sql.split("--> statement-breakpoint")) {
      if (statement.trim() !== "") sqlite.exec(statement);
    }
  }
  const runStateSql = readFileSync(
    join(sourceFolders.upstreamFolder, "0157_thread_run_state.sql"),
    "utf8",
  );
  for (const statement of runStateSql.split("--> statement-breakpoint")) {
    if (statement.trim() !== "") sqlite.exec(statement);
  }
  const revisionSql = readFileSync(
    join(sourceFolders.alephFolder, "A0017_thread_search_revision.sql"),
    "utf8",
  );
  for (const statement of revisionSql.split("--> statement-breakpoint")) {
    if (statement.trim() !== "") sqlite.exec(statement);
  }
  sqlite.exec(
    readFileSync(
      join(sourceFolders.alephFolder, "A0018_thread_prompt_cache_ttl.sql"),
      "utf8",
    ),
  );
}
