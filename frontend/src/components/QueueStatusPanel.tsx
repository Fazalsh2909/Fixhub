import { RefreshCw } from "lucide-react";
import { Button } from "./ui";

export interface QueueStatus {
  ok?: boolean;
  workers?: number | null;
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
 *  GET /api/queue/status returned; an unknown worker count stays unknown. */
export default function QueueStatusPanel({ queue, onRefresh }: Props) {
  const workers = queue.workers;
  const unknownWorkers = workers == null || workers < 0;
  const heading = !queue.ok
    ? "Queue unavailable"
    : workers === 0
      ? "No worker available"
      : unknownWorkers
        ? "Worker count unknown"
        : "Worker available";

  const detail = !queue.ok
    ? "Redis could not be reached. New runs cannot be enqueued until it returns."
    : workers === 0
      ? "Redis is reachable, but no worker is consuming jobs. Queued tasks stay queued."
      : unknownWorkers
        ? "Redis is reachable. FixHub could not read the worker count."
        : "A worker is connected and can take the next job.";

  const rows: Array<[string, string]> = [];
  if (queue.ok) {
    rows.push(["Redis", "Reachable"]);
    rows.push(["Workers", unknownWorkers ? "Unknown" : String(workers)]);
    if (queue.count != null) rows.push(["Jobs in Redis queue", String(queue.count)]);
    if (queue.db_queued != null) rows.push(["Tasks waiting (QUEUED)", String(queue.db_queued)]);
    if (queue.db_queued_stale != null) rows.push(["Stale queued tasks", String(queue.db_queued_stale)]);
  } else {
    rows.push(["Redis", "Unavailable"]);
    if (queue.error) rows.push(["Detail", queue.error]);
  }

  return (
    <section className="queue-panel" aria-label="Queue status">
      <div className="queue-panel-head">
        <h2>Queue</h2>
        <span className={`queue-state${queue.ok && workers !== 0 ? " ok" : ""}`} role="status">
          <span className={`worker-dot${queue.ok && workers !== 0 ? " online" : ""}`} aria-hidden="true" />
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
