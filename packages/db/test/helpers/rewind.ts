import type { DbConnection } from "../../src/index.js";

export function dropPluginEnabledFollowsDefaultColumn(db: DbConnection): void {
  const columns = db.$client
    .prepare<[], { name: string }>("PRAGMA table_info(plugins)")
    .all();
  if (columns.some((column) => column.name === "enabled_follows_default")) {
    db.$client.exec("ALTER TABLE plugins DROP COLUMN enabled_follows_default");
  }
}

const MUSIC_MODE_COLUMNS = ["music_mode", "music_port", "music_secret"];

export function dropMusicModeColumns(db: DbConnection): void {
  const columns = db.$client
    .prepare<[], { name: string }>("PRAGMA table_info(app_theme)")
    .all();
  for (const name of MUSIC_MODE_COLUMNS) {
    if (!columns.some((column) => column.name === name)) continue;
    db.$client.exec(`ALTER TABLE app_theme DROP COLUMN ${name}`);
  }
}

export function rewindThreadPruningWork(db: DbConnection): void {
  db.$client.exec(`
    DROP TABLE IF EXISTS thread_pruning_work;
    DELETE FROM __drizzle_migrations WHERE created_at >= 1792434368229;
  `);
  const columns = db.$client
    .prepare<[], { name: string }>("PRAGMA table_info(thread_pruning_cursors)")
    .all();
  if (columns.some((column) => column.name === "work_revision"))
    db.$client.exec(
      "ALTER TABLE thread_pruning_cursors DROP COLUMN work_revision",
    );
}

export function dropIdleLifecycleIndexes(db: DbConnection): void {
  for (const name of [
    "hosts_pending_provider_idx",
    "threads_deleted_cleanup_idx",
  ]) {
    db.$client.exec(`DROP INDEX IF EXISTS ${name}`);
  }
}

export function dropQueuedMessageEditHeldUntilColumn(db: DbConnection): void {
  const columns = db.$client
    .prepare<[], { name: string }>("PRAGMA table_info(queued_thread_messages)")
    .all();
  if (columns.some((column) => column.name === "edit_held_until")) {
    db.$client.exec(
      "ALTER TABLE queued_thread_messages DROP COLUMN edit_held_until",
    );
  }
}

export function dropMarketplaceSourceGitSubdirectoryColumn(
  db: DbConnection,
): void {
  const columns = db.$client
    .prepare<[], { name: string }>("PRAGMA table_info(plugin_marketplaces)")
    .all();
  if (columns.some((column) => column.name === "source_git_subdirectory")) {
    db.$client.exec(
      "ALTER TABLE plugin_marketplaces DROP COLUMN source_git_subdirectory",
    );
  }
}

export function dropThreadParentNotificationsColumn(db: DbConnection): void {
  const columns = db.$client
    .prepare<[], { name: string }>("PRAGMA table_info(threads)")
    .all();
  if (columns.some((column) => column.name === "parent_notifications")) {
    db.$client.exec("ALTER TABLE threads DROP COLUMN parent_notifications");
  }
}

export const QUEUED_MESSAGE_STATE_MIGRATION_WHEN = 1792452368229;

interface QueuedTableColumn {
  dflt_value: string | null;
  name: string;
  notnull: number;
  pk: number;
  type: string;
}

export function rewindQueuedMessageStateMigration(db: DbConnection): void {
  const columns = db.$client
    .prepare<[], QueuedTableColumn>("PRAGMA table_info(queued_thread_messages)")
    .all();
  if (!columns.some((column) => column.name === "state")) return;
  const keptColumns = columns.filter((column) => column.name !== "state");
  const definitions = keptColumns
    .map((column) =>
      [
        `"${column.name}" ${column.type}`,
        column.pk ? "PRIMARY KEY" : "",
        column.notnull ? "NOT NULL" : "",
        column.dflt_value === null ? "" : `DEFAULT ${column.dflt_value}`,
        column.name === "thread_id"
          ? "REFERENCES threads(id) ON DELETE cascade"
          : "",
      ]
        .filter((part) => part !== "")
        .join(" "),
    )
    .join(",\n      ");
  const preserved = db.$client
    .prepare<[], { name: string; sql: string }>(
      "SELECT name, sql FROM sqlite_master WHERE tbl_name = 'queued_thread_messages' AND type IN ('index', 'trigger') AND sql IS NOT NULL",
    )
    .all()
    .filter(
      (entry) =>
        ![
          "queued_thread_messages_thread_created_idx",
          "queued_thread_messages_thread_sort_idx",
          "queued_thread_messages_due_idx",
          "queued_thread_messages_wait_holder_idx",
        ].includes(entry.name) && !/\bstate\b/.test(entry.sql),
    )
    .map((entry) => `${entry.sql};`)
    .join("\n");
  const softDeleteTrigger = db.$client
    .prepare<[], { sql: string }>(
      "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = 'threads_soft_deleted'",
    )
    .get();
  const names = keptColumns.map((column) => `"${column.name}"`).join(", ");
  db.$client.exec(`
    DROP TRIGGER IF EXISTS threads_soft_deleted;
    CREATE TABLE __rewound_queued_thread_messages (
      ${definitions}
    );
    INSERT INTO __rewound_queued_thread_messages (${names})
      SELECT ${names} FROM queued_thread_messages;
    DROP TABLE queued_thread_messages;
    ALTER TABLE __rewound_queued_thread_messages RENAME TO queued_thread_messages;
    CREATE INDEX queued_thread_messages_thread_created_idx ON queued_thread_messages (thread_id, created_at, id);
    CREATE INDEX queued_thread_messages_thread_sort_idx ON queued_thread_messages (thread_id, sort_key, id);
    CREATE INDEX queued_thread_messages_due_idx ON queued_thread_messages (send_at, id) WHERE send_at IS NOT NULL AND claimed_at IS NULL AND claim_token IS NULL;
    CREATE INDEX queued_thread_messages_wait_holder_idx ON queued_thread_messages (wait_holder, id) WHERE wait_holder IS NOT NULL;
    ${preserved}
    ${softDeleteTrigger ? `${softDeleteTrigger.sql};` : ""}
    DELETE FROM __drizzle_migrations WHERE created_at >= ${QUEUED_MESSAGE_STATE_MIGRATION_WHEN};
    DROP TABLE IF EXISTS __bb_migration_ledger;
  `);
}

export function dropQueuedMessageDeliveryColumns(db: DbConnection): void {
  db.$client.exec("DROP INDEX IF EXISTS queued_thread_messages_coalesce_idx");
  const columns = db.$client
    .prepare<[], { name: string }>("PRAGMA table_info(queued_thread_messages)")
    .all();
  for (const name of ["coalesce_state", "coalesce_key", "delivery_mode"]) {
    if (columns.some((column) => column.name === name)) {
      db.$client.exec(`ALTER TABLE queued_thread_messages DROP COLUMN ${name}`);
    }
  }
}

export function dropThreadStatusChangedAtColumn(db: DbConnection): void {
  const columns = db.$client
    .prepare<[], { name: string }>("PRAGMA table_info(threads)")
    .all();
  if (columns.some((column) => column.name === "status_changed_at")) {
    db.$client.exec("ALTER TABLE threads DROP COLUMN status_changed_at");
  }
}

export function dropQueueWakeColumns(db: DbConnection): void {
  rewindThreadRunState(db);
  const columns = db.$client
    .prepare<[], { name: string }>("PRAGMA table_info(queued_thread_messages)")
    .all();
  for (const name of ["wake_cause", "wake_ref"]) {
    if (columns.some((column) => column.name === name))
      db.$client.exec(`ALTER TABLE queued_thread_messages DROP COLUMN ${name}`);
  }
}

export function dropThreadRolesTable(db: DbConnection): void {
  db.$client.exec("DROP TABLE IF EXISTS thread_roles");
}

export function dropThreadSearchRevision(db: DbConnection): void {
  const threadColumns = db.$client
    .prepare<[], { name: string }>("PRAGMA table_info(threads)")
    .all();
  if (threadColumns.some((column) => column.name === "prompt_cache_ttl"))
    db.$client.exec("ALTER TABLE threads DROP COLUMN prompt_cache_ttl");
  for (const [table, statement] of [
    [
      "__bb_migration_ledger",
      "DELETE FROM __bb_migration_ledger WHERE namespace = 'aleph' AND tag = 'A0018'",
    ],
    [
      "__drizzle_migrations",
      "DELETE FROM __drizzle_migrations WHERE created_at = 1794642257435",
    ],
  ] as const) {
    if (
      db.$client
        .prepare("SELECT 1 FROM sqlite_master WHERE name = ?")
        .get(table)
    )
      db.$client.exec(statement);
  }

  db.$client.exec(
    "DROP TRIGGER IF EXISTS thread_search_segments_revision_after_insert; DROP TRIGGER IF EXISTS thread_search_segments_revision_after_update; DROP TABLE IF EXISTS thread_search_revision_counter;",
  );
  const columns = db.$client
    .prepare<[], { name: string }>("PRAGMA table_info(thread_search_segments)")
    .all();
  if (columns.some((column) => column.name === "revision"))
    db.$client.exec("ALTER TABLE thread_search_segments DROP COLUMN revision");
  for (const [table, statement] of [
    [
      "__bb_migration_ledger",
      "DELETE FROM __bb_migration_ledger WHERE namespace = 'aleph' AND tag = 'A0017'",
    ],
    [
      "__drizzle_migrations",
      "DELETE FROM __drizzle_migrations WHERE created_at = 1794642257434",
    ],
  ] as const) {
    if (
      db.$client
        .prepare("SELECT 1 FROM sqlite_master WHERE name = ?")
        .get(table)
    )
      db.$client.exec(statement);
  }
}

export function dropThreadRunStateTables(db: DbConnection): void {
  db.$client.exec(
    "DROP TABLE IF EXISTS thread_turn_requests; DROP TABLE IF EXISTS thread_run_states;",
  );
}

export function dropPluginFailureLabelColumns(db: DbConnection): void {
  for (const [table, column] of [
    ["plugins", "last_failure_label"],
    ["plugin_state_snapshots", "rollback_candidate_label"],
  ] as const) {
    const columns = db.$client
      .prepare<[], { name: string }>(`PRAGMA table_info(${table})`)
      .all();
    if (columns.some((existing) => existing.name === column)) {
      db.$client.exec(`ALTER TABLE ${table} DROP COLUMN ${column}`);
    }
  }
}

export function restoreDiffViewedFilesTable(db: DbConnection): void {
  db.$client.exec(`
    CREATE TABLE IF NOT EXISTS diff_viewed_files (
      environment_id text NOT NULL,
      target_key text NOT NULL,
      path text NOT NULL,
      revision text NOT NULL,
      updated_at integer NOT NULL,
      PRIMARY KEY(environment_id, target_key, path),
      FOREIGN KEY (environment_id) REFERENCES environments(id) ON UPDATE no action ON DELETE cascade
    )
  `);
}

// Aleph's old-prefix fixtures must rewind both namespaces, not leave a future ledger gap.
function rewindThreadRunState(db: DbConnection): void {
  dropThreadSearchRevision(db);
  dropThreadRunStateTables(db);
  for (const table of ["__bb_migration_ledger", "__drizzle_migrations"]) {
    if (
      !db.$client
        .prepare("SELECT 1 FROM sqlite_master WHERE name = ?")
        .get(table)
    )
      continue;
    if (table === "__bb_migration_ledger")
      db.$client.exec(
        "DELETE FROM __bb_migration_ledger WHERE namespace = 'upstream' AND tag = '0157_thread_run_state'",
      );
    else
      db.$client.exec(
        "DELETE FROM __drizzle_migrations WHERE created_at = 1794642257433",
      );
  }
}
