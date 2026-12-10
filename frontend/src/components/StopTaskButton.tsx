import { useCallback, useEffect, useRef, useState } from "react";
import { LoaderCircle, OctagonX } from "lucide-react";
import { api, isApiError } from "../api";
import type { TaskSummary } from "../types";
import { Button } from "./ui";
import { STOP_CONFIRM_TEXT, stopControlFor, stopOutcomeOf, type StopOutcome } from "../stopControl";

interface Props {
  task: TaskSummary;
  /** Refresh tasks + queue + orchestration + events after a request. */
  onChanged: () => void;
  /** Compact icon action for the task list. */
  compact?: boolean;
}

export default function StopTaskButton({ task, onChanged, compact = false }: Props) {
  const control = stopControlFor(task.status);
  const [busy, setBusy] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [outcome, setOutcome] = useState<StopOutcome | null>(null);
  const busyRef = useRef(false);

  // A new status, or a different task, clears the old message and any open
  // confirmation. The message never survives into another task.
  useEffect(() => {
    setOutcome(null);
    setConfirming(false);
    busyRef.current = false;
    setBusy(false);
  }, [task.id, task.status]);

  const stop = useCallback(async () => {
    if (busyRef.current) return;
    busyRef.current = true;
    setBusy(true);
    setConfirming(false);
    setOutcome(null);
    try {
      const result = await api.stopTask(task.id);
      setOutcome(stopOutcomeOf(result));
    } catch (e) {
      if (isApiError(e) && e.status === 401) {
        // The shell notices the expired session on its next refresh.
      }
      setOutcome(stopOutcomeOf(undefined, e));
    } finally {
      busyRef.current = false;
      setBusy(false);
      onChanged();
    }
  }, [task.id, onChanged]);

  if (control.kind === "none") return null;

  const ariaLabel = compact ? `Stop task ${task.id}` : "Stop";

  return (
    <span className="stop-controls">
      {confirming ? (
        <span className="run-confirm" role="alertdialog" aria-label={`Confirm stop for task ${task.id}`}>
          <span className="run-confirm-text">{STOP_CONFIRM_TEXT}</span>
          <span className="run-confirm-btns">
            <Button
              type="button"
              size="sm"
              variant="danger"
              disabled={busy}
              aria-busy={busy || undefined}
              onClick={stop}
            >
              {busy ? <LoaderCircle size={13} className="spin" aria-hidden="true" /> : null}
              {busy ? "Stopping…" : "Stop task"}
            </Button>
            <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={() => setConfirming(false)}>
              Keep running
            </Button>
          </span>
        </span>
      ) : (
        <Button
          type="button"
          size="sm"
          variant="danger"
          disabled={busy || !control.enabled}
          aria-busy={busy || undefined}
          aria-label={ariaLabel}
          title="Interrupt active work and cancel pending queued jobs for this task"
          onClick={() => setConfirming(true)}
        >
          {busy ? (
            <LoaderCircle size={13} className="spin" aria-hidden="true" />
          ) : (
            <OctagonX size={13} aria-hidden="true" />
          )}
          {busy ? "Stopping…" : compact ? null : "Stop"}
        </Button>
      )}

      {outcome && (
        <span className={`stop-outcome ${outcome.tone}`} role={outcome.tone === "error" ? "alert" : "status"} aria-live="polite">
          <span>{outcome.text}</span>
        </span>
      )}
    </span>
  );
}
