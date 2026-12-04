import { errorMessage } from "../../shared/errors.js";

export interface DescriptionSaveOutcome {
  ok: boolean;
  errorMessage?: string;
}

interface DescriptionSaverOptions {
  save(taskId: string, markdown: string): Promise<DescriptionSaveOutcome>;
  onError(message: string): void;
  delayMs: number;
}

export interface DescriptionSaver {
  onChange(taskId: string, markdown: string): void;
  flush(taskId: string): void;
  hasPending(): boolean;
}

export function createDescriptionSaver(
  options: DescriptionSaverOptions,
): DescriptionSaver {
  const schedule = (run: () => void, delayMs: number) => {
    const timer = setTimeout(run, delayMs);
    return () => clearTimeout(timer);
  };

  let cancelTimer: (() => void) | undefined;
  interface Draft {
    taskId: string;
    markdown: string;
    saving: boolean;
    flushRequested: boolean;
  }
  let pending: Draft | undefined;

  const runSave = async (attempt: Draft) => {
    attempt.saving = true;
    try {
      const result = await options.save(attempt.taskId, attempt.markdown);
      if (pending === attempt) pending = undefined;
      if (!result.ok && result.errorMessage !== undefined) {
        options.onError(result.errorMessage);
      }
    } catch (error) {
      options.onError(errorMessage(error));
    } finally {
      attempt.saving = false;
      if (pending === attempt && attempt.flushRequested) flush(attempt.taskId);
    }
  };

  function flush(taskId: string) {
    if (pending === undefined || pending.taskId !== taskId) return;
    cancelTimer?.();
    cancelTimer = undefined;
    if (pending.saving) {
      pending.flushRequested = true;
      return;
    }
    const attempt = pending;
    pending = undefined;
    void options.save(attempt.taskId, attempt.markdown).catch(() => undefined);
  }

  return {
    onChange(taskId, markdown) {
      pending = { taskId, markdown, saving: false, flushRequested: false };
      cancelTimer?.();
      const attempt = pending;
      cancelTimer = schedule(() => {
        void runSave(pending ?? attempt);
      }, options.delayMs);
    },
    flush,
    hasPending: () => pending !== undefined,
  };
}
