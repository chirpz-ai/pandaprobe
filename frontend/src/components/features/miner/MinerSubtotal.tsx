import { ChevronRight } from "lucide-react";
import type { ProjectUsage } from "@/lib/api/types";

export const MINER_USAGE_NOTE =
  "Miner usage is the sum of decision trace evaluations and decision session evaluations. Each completed scan counts as one event, even when it checks several metrics. Trace ingestion counts separately.";

const number = (n: number) => n.toLocaleString("en-US");

export function MinerSubtotal({
  traces = 0,
  sessions = 0,
  total = traces + sessions,
  projects,
  source,
  pooledTotal,
}: {
  traces?: number;
  sessions?: number;
  total?: number;
  source?: { traces: number; sessions: number };
  projects?: ProjectUsage[];
  pooledTotal?: number;
}) {
  // The organization counters can eventually include decision scans from
  // other sources. Only Miner settlements contribute to this breakdown.
  const breakdown =
    source ??
    projects?.reduce(
      (counts, p) => ({
        traces: counts.traces + p.decision_trace_evals,
        sessions: counts.sessions + p.decision_session_evals,
      }),
      { traces: 0, sessions: 0 },
    );
  const verified = breakdown && breakdown.traces + breakdown.sessions === total;
  const other = Math.max(0, traces + sessions - total);
  const known =
    projects?.reduce(
      (count, p) =>
        count + p.traces + p.trace_evals + p.session_evals + p.miner_events,
      0,
    ) ?? 0;
  return (
    <div className="miner-subtotal border-t border-divider px-4 py-3 font-sans text-xs text-text-dim">
      <details className="group">
        <summary className="flex list-none items-center gap-2 text-text">
          <ChevronRight
            className="h-3.5 w-3.5 group-open:rotate-90"
            aria-hidden
          />
          <strong className="font-medium">Miner</strong>
          <span className="ml-auto font-mono tabular-nums">
            {number(total)} {total === 1 ? "event" : "events"}
          </span>
        </summary>
        <dl className="grid grid-cols-[1fr_auto] gap-1 pl-5 py-2">
          <dt>Decision trace evaluations</dt>
          <dd className="text-right font-mono">
            {number(verified ? breakdown.traces : traces)}
          </dd>
          <dt>Decision session evaluations</dt>
          <dd className="text-right font-mono">
            {number(verified ? breakdown.sessions : sessions)}
          </dd>
        </dl>
      </details>
      <p className="mt-2 leading-relaxed">{MINER_USAGE_NOTE}</p>
      {other > 0 && (
        <p className="mt-2">Other decision evaluations · {number(other)}</p>
      )}
      {!!projects?.length && (
        <details className="mt-3">
          <summary>Usage by project</summary>
          <div className="max-h-56 overflow-auto py-2">
            <table className="w-full text-right font-mono tabular-nums">
              <thead>
                <tr>
                  {[
                    "Project",
                    "Traces",
                    "Trace evals",
                    "Session evals",
                    "Miner",
                  ].map((n) => (
                    <th
                      key={n}
                      className="px-1 py-2 font-normal first:text-left"
                    >
                      {n}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {projects.map((p) => (
                  <tr className="border-t border-divider" key={p.project_id}>
                    <th className="break-all p-1 text-left font-sans font-normal">
                      {p.name}
                    </th>
                    {[
                      p.traces,
                      p.trace_evals,
                      p.session_evals,
                      p.miner_events,
                    ].map((v, i) => (
                      <td key={i} className="p-1">
                        {number(v)}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {pooledTotal !== undefined && known + other < pooledTotal && (
            <p>
              {number(pooledTotal - known - other)} earlier events have no
              project attribution.
            </p>
          )}
        </details>
      )}
    </div>
  );
}
