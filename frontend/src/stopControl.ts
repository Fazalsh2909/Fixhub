import { isApiError } from "./api";

/** What the user can do with Stop for one task, right now. The backend decides
 *  the real transition; this only mirrors its documented status table so the
 *  control is disabled when there is nothing to stop. */
export type StopControlKind = "stop" | "none";

export interface StopControl {
  kind: StopControlKind;
  /** True when the task has active work that Stop can interrupt. */
  enabled: boolean;
  label: string;
}

/** Active work = QUEUED (pending job) or RUNNING (started job). Every other
 *  state has nothing to stop, so the button stays disabled. */
export function stopControlFor(status: string | null | undefined): StopControl {
  const s = (status || "").toUpperCase();
  if (s === "QUEUED" || s === "RUNNING") {
    return { kind: "stop", enabled: true, label: "Stop" };
  }
  return { kind: "none", enabled: false, label: "Stop" };
}

export const STOP_CONFIRM_TEXT =
  "Stop this task now? Active work will be interrupted and any pending queued jobs will be cancelled. This task will not run again until you press Run now.";

export interface StopOutcome {
  tone: "success" | "warning" | "error" | "info";
  text: string;
  /** The backend confirmed the task is CANCELLED (or already terminal). */
  stopped: boolean;
}

function errorMessage(error: unknown): string {
  if (isApiError(error)) return error.message || "";
  return error instanceof Error ? error.message : "";
}

/** Turn a stop result or failure into one clear message. A response without
 *  `stopped: true` (and without `already_terminal`) is never success. */
export function stopOutcomeOf(result: unknown, error?: unknown): StopOutcome {
  if (error !== undefined) {
    const message = errorMessage(error);
    if (isApiError(error) && error.status === 401) {
      return {
        tone: "error",
        text: "Your FixHub session expired. Sign in again, then stop the task.",
        stopped: false,
      };
    }
    if (isApiError(error) && error.status === 403) {
      return {
        tone: "error",
        text: "The request was rejected. Refresh and try again.",
        stopped: false,
      };
    }
    if (isApiError(error) && error.status === 404) {
      return {
        tone: "error",
        text: "This task no longer exists. Refresh the task list.",
        stopped: false,
      };
    }
    if (isApiError(error) && error.status === 0) {
      return {
        tone: "error",
        text: "Could not reach the FixHub backend. The task was not stopped.",
        stopped: false,
      };
    }
    if (isApiError(error) && error.status >= 500) {
      return {
        tone: "error",
        text: "The server could not stop the task. Check the task state, then try again.",
        stopped: false,
      };
    }
    if (message) {
      return {
        tone: "error",
        text: /[.!?]$/.test(message) ? message : `${message}.`,
        stopped: false,
      };
    }
    return {
      tone: "error",
      text: "The task could not be stopped. Try again.",
      stopped: false,
    };
  }

  const body = (result && typeof result === "object" ? result : {}) as Record<string, unknown>;
  const status = typeof body.status === "string" ? body.status.toUpperCase() : "";
  if (body.already_terminal === true) {
    return {
      tone: "info",
      text:
        status === "CANCELLED"
          ? "This task was already stopped. Nothing changed."
          : `This task is already ${status.toLowerCase() || "finished"}. Nothing to stop.`,
      stopped: false,
    };
  }
  if (body.stopped === true) {
    const serverMessage = typeof body.message === "string" ? body.message : "";
    if (body.forced === true) {
      return { tone: "warning", text: "Stopped. The running work did not end in time and was force-stopped.", stopped: true };
    }
    if (status === "CANCELLED") {
      return { tone: "success", text: "Stopped. The task is cancelled and will not run again.", stopped: true };
    }
    return {
      tone: "success",
      text: serverMessage ? `Stopped. ${serverMessage}` : "Stopped. The task will not run again.",
      stopped: true,
    };
  }
  const message = typeof body.message === "string" ? body.message : "";
  return {
    tone: "warning",
    text: message ? `Not stopped: ${message}` : "Not stopped. The backend did not confirm a stop.",
    stopped: false,
  };
}
