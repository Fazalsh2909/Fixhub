import { isApiError } from "./api";
import { isGithubAuthorizationError } from "./github";

/** What the user can do with one task, right now. The backend decides the
 *  real transition; this only mirrors its documented status table so the
 *  control is not shown for states it would refuse. */
export type RunControlKind = "run" | "retry" | "running" | "waiting" | "done" | "none";

export interface RunControl {
  kind: RunControlKind;
  label: string;
  /** True when the press needs an explanation before it runs. */
  confirm: boolean;
  confirmText: string;
}

const NEEDS_REVIEW_TEXT =
  "Retry resumes execution. It does not approve the task and it does not publish a pull request.";

export function runControlFor(status: string | null | undefined): RunControl {
  const s = (status || "").toUpperCase();
  switch (s) {
    case "QUEUED":
      return { kind: "run", label: "Run now", confirm: false, confirmText: "" };
    case "FAILED":
    case "BLOCKED":
    case "CANCELLED":
      return { kind: "retry", label: "Retry", confirm: false, confirmText: "" };
    case "NEEDS_REVIEW":
      return { kind: "retry", label: "Retry", confirm: true, confirmText: NEEDS_REVIEW_TEXT };
    case "RUNNING":
      return { kind: "running", label: "Running", confirm: false, confirmText: "" };
    case "AWAITING_CI":
      return { kind: "waiting", label: "Waiting for CI", confirm: false, confirmText: "" };
    case "COMPLETED":
      return { kind: "done", label: "Completed", confirm: false, confirmText: "" };
    default:
      return { kind: "none", label: "", confirm: false, confirmText: "" };
  }
}

export interface RunOutcome {
  tone: "success" | "warning" | "error" | "info";
  text: string;
  /** The backend says GitHub must be reconnected first. */
  githubAuthorization: boolean;
  /** The backend accepted the job (or already had it queued). */
  queued: boolean;
}

function errorMessage(error: unknown): string {
  if (isApiError(error)) return error.message || "";
  return error instanceof Error ? error.message : "";
}

/** Turn a run/retry result or failure into one clear message. A response with
 *  `queued: false` is never success, and a 200 without a queue confirmation
 *  is never success either. */
export function runOutcomeOf(result: unknown, error?: unknown): RunOutcome {
  if (error !== undefined) {
    const message = errorMessage(error);
    const lower = message.toLowerCase();
    const githubAuthorization = isGithubAuthorizationError(error);
    if (githubAuthorization || lower.includes("github_authorization_required")) {
      return {
        tone: "error",
        text: "Reconnect GitHub to run this task. FixHub could not confirm your current GitHub access.",
        githubAuthorization: true,
        queued: false,
      };
    }
    if (isApiError(error) && error.status === 409) {
      return {
        tone: "warning",
        text: "This task may have changed, or another active task already covers this issue. Refresh and try again.",
        githubAuthorization: false,
        queued: false,
      };
    }
    if (isApiError(error) && error.status === 429) {
      return {
        tone: "warning",
        text: "Execution capacity is full right now. Try again shortly.",
        githubAuthorization: false,
        queued: false,
      };
    }
    if (isApiError(error) && error.status === 403) {
      return {
        tone: "error",
        text: "The request was rejected. Refresh and try again.",
        githubAuthorization: false,
        queued: false,
      };
    }
    if (isApiError(error) && error.status === 401) {
      return {
        tone: "error",
        text: "Your FixHub session expired. Sign in again, then run the task.",
        githubAuthorization: false,
        queued: false,
      };
    }
    if (isApiError(error) && error.status === 0) {
      return {
        tone: "error",
        text: "Could not reach the FixHub backend. The task was not started.",
        githubAuthorization: false,
        queued: false,
      };
    }
    if (isApiError(error) && error.status >= 500) {
      return {
        tone: "error",
        text: "The server could not start the task. Check the queue state, then try again.",
        githubAuthorization: false,
        queued: false,
      };
    }
    if (message) {
      const tone = lower.includes("redis") || lower.includes("limit") ? "warning" : "error";
      return {
        tone,
        text: /[.!?]$/.test(message) ? message : `${message}.`,
        githubAuthorization: false,
        queued: false,
      };
    }
    return {
      tone: "error",
      text: "The task could not be started. Try again.",
      githubAuthorization: false,
      queued: false,
    };
  }

  const body = (result && typeof result === "object" ? result : {}) as Record<string, unknown>;
  if (body.queued === true) {
    return {
      tone: "success",
      text: "Accepted by the queue. It will start when a worker picks it up.",
      githubAuthorization: false,
      queued: true,
    };
  }
  const message = typeof body.error === "string" ? body.error : "";
  const lower = message.toLowerCase();
  if (lower.includes("redis")) {
    return {
      tone: "warning",
      text: "Redis is unavailable, so the task was not enqueued. The queued reconciler will retry once Redis is back.",
      githubAuthorization: false,
      queued: false,
    };
  }
  if (lower.includes("limit")) {
    return {
      tone: "warning",
      text: "Execution capacity is full right now. Try again shortly.",
      githubAuthorization: false,
      queued: false,
    };
  }
  return {
    tone: "warning",
    text: message ? `Not started: ${message}` : "Not started. The backend did not confirm a queue entry.",
    githubAuthorization: false,
    queued: false,
  };
}

/** Queued explanation built only from recorded queue facts. */
export function queuedHint(
  status: string | null | undefined,
  queue: {
    ok?: boolean;
    workers?: number | null;
    workers_ready?: number | null;
    count?: number | null;
    db_queued_stale?: number | null;
    error?: string;
  } | null,
  /** The backend recorded that automatic recovery cannot make progress. */
  stuck = false,
): string {
  if ((status || "").toUpperCase() !== "QUEUED") return "";
  if (!queue) {
    return "Queued automatically. The task is waiting for a worker, and FixHub retries it automatically.";
  }
  // Readiness is measured from the worker heartbeat; a registered-but-dead
  // worker is not available. Fall back to the registered count when unknown.
  const ready = queue.workers_ready != null ? queue.workers_ready : queue.workers;
  if (!queue.ok) {
    return "Queued, but the queue could not be reached. FixHub keeps retrying automatically.";
  }
  if (ready === 0) {
    return "Queued. No worker is reporting ready, so this task waits. FixHub retries automatically.";
  }
  if (stuck) {
    return "This task is still queued. FixHub keeps retrying it automatically; the task holds the reason it has not started.";
  }
  if (ready != null && ready > 0) {
    return "Queued. A worker is available; this task is waiting for its turn. No action needed.";
  }
  return "Queued. FixHub retries this job automatically until a worker starts it.";
}
