import { RefreshCw } from "lucide-react";
import { Button } from "./ui";

export interface QueueStatus {
  ok?: boolean;
  /** RQ-registered workers (-1 = unreadable). */
  workers?: number | null;
  /** Workers with a fresh readiness heartbeat (null = unknown). */
  workers_ready?: number | null;
  workers_registered?: number | null;
  workers_stale?: number | null;
  worker_heartbeat?: boolean;
  count?: number | null;
  db_queued?: number | null;
  db_queued_stale?: number | null;
  error?: string;
}

interface Props {
  queue: QueueStatus;
  onRefresh: () => void;
}

/** Small queue readout for the execution view. It shows only what
 *  GET /api/queue/status returned; an unknown worker count stays unknown.
 *
 *  Readiness comes from the worker heartbeat: a worker that is still registered
 *  in Redis but stopped beating (killed process, replaced container) must not
 *  read as available. */
export default function QueueStatusPanel({ queue, onRefresh }: Props) {
  const ready = queue.workers_ready;
  const registered =
    queue.workers_registered ??
    (queue.workers != null && queue.workers >= 0 ? queue.workers : null);
  // The heartbeat is authoritative when it is readable; otherwise fall back to
  // the RQ-registered count and keep it honest.
  const available = ready != null ? ready : registered;
  const staleRegistered =
    ready === 0 && registered != null && registered > 0;

  const heading = !queue.ok
    ? "Queue unavailable"
    : staleRegistered
      ? "No worker reporting ready"
      : available === 0
        ? "No worker available"
        : available == null
          ? "Worker count unknown"
          : "Worker available";

  const detail = !queue.ok
    ? "Redis could not be reached. New runs cannot be enqueued until it returns."
    : staleRegistered
      ? `${registered} worker process(es) are registered in Redis but none reports a readiness heartbeat. They may be starting, or they are gone.`
      : available === 0
        ? "Redis is reachable, but no worker is consuming jobs. Queued tasks stay queued and FixHub keeps retrying automatically."
        : available == null
          ? "Redis is reachable. FixHub could not read the worker count."
          : "A worker is reporting ready and can take the next job.";

  const rows: Array<[string, string]> = [];
  if (queue.ok) {
    rows.push(["Redis", "Reachable"]);
    rows.push(["Workers ready", available == null ? "Unknown" : String(available)]);
    if (registered != null) rows.push(["Workers registered", String(registered)]);
    if (queue.workers_stale != null && queue.workers_stale > 0) {
      rows.push(["Registered but not ready", String(queue.workers_stale)]);
    }
    if (queue.count != null) rows.push(["Jobs in Redis queue", String(queue.count)]);
    if (queue.db_queued != null) rows.push(["Tasks waiting (QUEUED)", String(queue.db_queued)]);
    if (queue.db_queued_stale != null) rows.push(["Stale queued tasks", String(queue.db_queued_stale)]);
  } else {
    rows.push(["Redis", "Unavailable"]);
    if (queue.error) rows.push(["Detail", queue.error]);
  }

  const online = queue.ok && (available == null ? false : available > 0);

  return (
    <section className="queue-panel" aria-label="Queue status">
      <div className="queue-panel-head">
        <h2>Queue</h2>
        <span className={`queue-state${online ? " ok" : ""}`} role="status">
          <span className={`worker-dot${online ? " online" : ""}`} aria-hidden="true" />
          <span>{heading}</span>
        </span>
        <Button type="button" size="sm" variant="ghost" onClick={onRefresh} aria-label="Refresh queue status" title="Refresh queue status">
          <RefreshCw size={13} aria-hidden="true" /> Refresh
        </Button>
      </div>
      <p className="queue-detail">{detail}</p>
      <dl className="queue-rows">
        {rows.map(([name, value]) => (
          <div key={name} className="queue-row">
            <dt>{name}</dt>
            <dd>{value}</dd>
          </div>
        ))}
      </dl>
    </section>
  );
}
