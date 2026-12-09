import { useCallback, useEffect, useRef, useState } from "react";
import { CircleCheck, Clock, LoaderCircle, Play, RotateCcw } from "lucide-react";
import { api, githubStartUrl, isApiError } from "../api";
import type { TaskSummary } from "../types";
import { Button } from "./ui";
import { queuedHint, runControlFor, runOutcomeOf, type RunOutcome } from "../runControl";

interface Props {
  task: TaskSummary;
  /** Refresh tasks + queue + orchestration + events after a request. */
  onChanged: () => void;
  /** Reconnect link target supplied by the shell (current view). */
  reconnectHref?: string;
  /** Compact icon action for the task list. */
  compact?: boolean;
  queue?: {
    ok?: boolean;
    workers?: number | null;
    count?: number | null;
    db_queued?: number | null;
    db_queued_stale?: number | null;
    error?: string;
  } | null;
}

export default function RunTaskButton({ task, onChanged, reconnectHref, compact = false, queue = null }: Props) {
  const control = runControlFor(task.status);
  const [busy, setBusy] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [outcome, setOutcome] = useState<RunOutcome | null>(null);
  const busyRef = useRef(false);

  // A new status, or a different task, clears the old message and any open
  // confirmation. The message never survives into another task.
  useEffect(() => {
    setOutcome(null);
    setConfirming(false);
    busyRef.current = false;
    setBusy(false);
  }, [task.id, task.status]);

  const hint = queuedHint(task.status, queue, Boolean(task.queue_stuck));

  const start = useCallback(async () => {
    if (busyRef.current) return;
    busyRef.current = true;
    setBusy(true);
    setConfirming(false);
    setOutcome(null);
    try {
      const result = await api.runTask(task.id);
      setOutcome(runOutcomeOf(result));
    } catch (e) {
      if (isApiError(e) && e.status === 401) {
        // The shell notices the expired session on its next refresh.
      }
      setOutcome(runOutcomeOf(undefined, e));
    } finally {
      busyRef.current = false;
      setBusy(false);
      onChanged();
    }
  }, [task.id, onChanged]);

  if (control.kind === "none") return null;

  if (control.kind === "running") {
    return (
      <span className="run-state" role="status" aria-label={`Task ${task.id} is running`}>
        <LoaderCircle size={13} className="spin" aria-hidden="true" />
        <span>Running</span>
      </span>
    );
  }

  if (control.kind === "waiting") {
    return (
      <span className="run-state" role="status" aria-label={`Task ${task.id} is waiting for CI`}>
        <Clock size={13} aria-hidden="true" />
        <span>Waiting for CI</span>
        {hint && !compact && <span className="run-hint">{hint}</span>}
      </span>
    );
  }

  if (control.kind === "done") {
    return (
      <span className="run-state" role="status" aria-label={`Task ${task.id} is completed`}>
        <CircleCheck size={13} aria-hidden="true" />
        <span>Completed</span>
      </span>
    );
  }

  const Icon = control.kind === "run" ? Play : RotateCcw;
  const label = control.label;
  const ariaLabel = compact
    ? control.kind === "run"
      ? `Run task ${task.id} now`
      : `Retry task ${task.id}`
    : label;

  return (
    <span className="run-controls">
      {confirming ? (
        <span className="run-confirm" role="alertdialog" aria-label={`Confirm retry for task ${task.id}`}>
          <span className="run-confirm-text">{control.confirmText}</span>
          <span className="run-confirm-btns">
            <Button
              type="button"
              size="sm"
              variant="primary"
              disabled={busy}
              aria-busy={busy || undefined}
              onClick={start}
            >
              {busy ? <LoaderCircle size={13} className="spin" aria-hidden="true" /> : null}
              {busy ? "Retrying…" : "Retry task"}
            </Button>
            <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={() => setConfirming(false)}>
              Cancel
            </Button>
          </span>
        </span>
      ) : (
        <Button
          type="button"
          size="sm"
          // A QUEUED task is already on the queue: this is a nudge, not the
          // normal way to start a CI task, so it stays de-emphasized.
          variant={control.kind === "run" ? "ghost" : "primary"}
          disabled={busy}
          aria-busy={busy || undefined}
          aria-label={ariaLabel}
          title={
            hint ||
            (control.kind === "run"
              ? "FixHub queues this automatically; use this to nudge a stalled queue"
              : "Send this task back to the queue")
          }
          onClick={() => {
            if (control.confirm) setConfirming(true);
            else void start();
          }}
        >
          {busy ? (
            <LoaderCircle size={13} className="spin" aria-hidden="true" />
          ) : (
            <Icon size={13} aria-hidden="true" />
          )}
          {busy ? "Starting…" : compact ? null : label}
        </Button>
      )}

      {hint && !compact && <span className="run-hint">{hint}</span>}

      {outcome && (
        <span className={`run-outcome ${outcome.tone}`} role={outcome.tone === "error" ? "alert" : "status"} aria-live="polite">
          <span>{outcome.text}</span>
          {outcome.githubAuthorization && (
            <a href={reconnectHref || githubStartUrl("/")} aria-label="Reconnect GitHub to run this task">
              Reconnect GitHub
            </a>
          )}
        </span>
      )}
    </span>
  );
}
