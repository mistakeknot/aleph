ALTER TABLE `thread_search_segments` ADD `revision` integer DEFAULT 0 NOT NULL;--> statement-breakpoint
CREATE TABLE `thread_search_revision_counter` (
	`id` integer PRIMARY KEY NOT NULL,
	`value` integer NOT NULL,
	CONSTRAINT "thread_search_revision_counter_singleton_check" CHECK("thread_search_revision_counter"."id" = 1)
);
--> statement-breakpoint
INSERT INTO `thread_search_revision_counter` (`id`, `value`) VALUES (1, 0);
--> statement-breakpoint
CREATE TRIGGER `thread_search_segments_revision_after_insert`
AFTER INSERT ON `thread_search_segments`
BEGIN
	UPDATE `thread_search_revision_counter` SET `value` = `value` + 1 WHERE `id` = 1;
	UPDATE `thread_search_segments`
	SET `revision` = (SELECT `value` FROM `thread_search_revision_counter` WHERE `id` = 1)
	WHERE `rowid` = NEW.`rowid`;
END;
--> statement-breakpoint
CREATE TRIGGER `thread_search_segments_revision_after_update`
AFTER UPDATE OF `id`, `thread_id`, `source_kind`, `source_key`, `source_seq`, `text`, `created_at`, `updated_at` ON `thread_search_segments`
BEGIN
	UPDATE `thread_search_revision_counter` SET `value` = `value` + 1 WHERE `id` = 1;
	UPDATE `thread_search_segments`
	SET `revision` = (SELECT `value` FROM `thread_search_revision_counter` WHERE `id` = 1)
	WHERE `rowid` = NEW.`rowid`;
END;
