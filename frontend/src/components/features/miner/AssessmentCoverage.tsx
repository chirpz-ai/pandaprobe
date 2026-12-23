import * as Popover from "@radix-ui/react-popover";
import { ChevronDown, X } from "lucide-react";
import { Tooltip } from "@/components/ui/Tooltip";
import type { Overview } from "@/lib/api/miner";
import { family, metrics, MetricIcon, compact, num, percent } from "./shared";

const causes: Record<string, string> = {
  pending: "Awaiting scan",
  settling: "Waiting for the conversation to settle",
  evidence: "Insufficient visible evidence",
  exclusion: "Excluded by policy",
  outside_policy: "Outside the approved scan window or budget",
  ambiguous: "Ambiguous task or session identity",
  input_budget: "Input exceeds the evidence budget",
  inapplicable: "No applicable checks",
  capacity: "Waiting for capacity",
  dispatch: "Dispatch unavailable",
  provider: "Provider did not return a usable decision",
  other: "Other or unknown",
};

export function AssessmentCoverage({ data }: { data: Overview }) {
  const uncovered = data.eligible - data.assessed;
  const summary = `${num(data.assessed)} of ${num(data.eligible)} eligible`;
  return (
    <Popover.Root>
      <Tooltip className="mn-count-tooltip" side="bottom" content={summary}>
        <Popover.Trigger
          className="mn-figure"
          aria-label={`Assessment coverage · ${summary}`}
        >
          <span>Assessed</span>
          <strong>{compact(data.assessed)}</strong>
          <small>{percent(data.coverage)}</small>
          <ChevronDown size={12} />
        </Popover.Trigger>
      </Tooltip>
      <Popover.Content
        className="mn-filters mn-coverage"
        align="start"
        sideOffset={12}
        collisionPadding={12}
        aria-label="Assessment coverage"
      >
        <div className="mn-between">
          <h3>Coverage by check</h3>
          <Popover.Close aria-label="Close coverage">
            <X size={14} />
          </Popover.Close>
        </div>
        {data.assessed ? (
          <>
            <table aria-label="Scored checks">
              <thead>
                <tr>
                  <th>Check</th>
                  <th>Scored</th>
                  <th>Flagged</th>
                  <th>Rate</th>
                </tr>
              </thead>
              <tbody>
                {metrics.map((metric) => {
                  const summary = data.checks[metric];
                  if (!summary?.assessed) return null;
                  return (
                    <tr key={metric}>
                      <th scope="row">
                        <span>
                          <MetricIcon metric={metric} size={13} />
                          {family[metric].name}
                        </span>
                      </th>
                      <td>{num(summary.assessed)}</td>
                      <td>{num(summary.flagged)}</td>
                      <td>{percent(summary.flagged / summary.assessed)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
            <p>
              One scan can score several checks. Each rate uses only the
              executions scored on that check. A skipped check contributes to
              neither count.
            </p>
          </>
        ) : (
          <p>No assessments in this view.</p>
        )}
        {uncovered > 0 && (
          <div className="mn-unassessed">
            <div className="mn-between">
              <h3>Unassessed</h3>
              <b>{num(uncovered)}</b>
            </div>
            {Object.entries(data.unassessed)
              .sort((a, b) => b[1] - a[1])
              .map(
                ([key, count]) =>
                  count > 0 && (
                    <div key={key} className="mn-between">
                      <span>{causes[key] ?? causes.other}</span>
                      <span>{num(count)}</span>
                    </div>
                  ),
              )}
          </div>
        )}
      </Popover.Content>
    </Popover.Root>
  );
}
