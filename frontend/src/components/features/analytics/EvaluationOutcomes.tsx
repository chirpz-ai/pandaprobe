import { useId } from "react";
import { Legend } from "@/components/charts/SeriesChart";
import { ValueBar } from "@/components/charts/ValueBar";
import { useSelectedRow } from "@/components/charts/useSelectedRow";
import type { ScoreSummaryItem } from "@/lib/api/types";
import {
  formatDateTime,
  formatNumber,
  formatPercent,
} from "@/lib/utils/format";
import { cn } from "@/lib/utils/cn";
import { type ScoreProps, ScoreTrend } from "./ScoreCharts";
import { EvaluationTime } from "./controls";

const grid =
  "grid grid-cols-[minmax(0,1fr)_minmax(0,1fr)_3.5rem] items-center gap-x-3 px-4 @lg:grid-cols-[minmax(0,1.2fr)_minmax(0,1fr)_3.5rem_9.5rem]";

export function EvaluationOutcomes({
  scores,
  onSelect,
  ...props
}: ScoreProps & {
  scores: ScoreSummaryItem[];
  onSelect: (name: string) => void;
}) {
  const id = useId();
  const { metric } = props;
  const selected = metric.metric_name;
  const { viewport, header, activeRow } = useSelectedRow(
    selected,
    scores.indexOf(metric),
  );
  return (
    <div className="grid min-w-0 grid-cols-1 gap-3 xl:grid-cols-[3fr_2fr]">
      <section
        aria-label="Evaluation success"
        className="flex min-w-0 flex-col gap-3 border-engraved bg-surface py-3"
      >
        <div className="flex flex-wrap items-center justify-between gap-2 px-4">
          <h2 className="text-sm text-text">Evaluation success</h2>
          <Legend
            series={[
              { name: "Successful", color: "text-brand-green" },
              { name: "Failed", color: "text-brand-red/70" },
            ]}
          />
        </div>
        <div
          ref={viewport}
          className="@container relative max-h-[248px] overflow-y-auto"
        >
          <div
            ref={header}
            aria-hidden="true"
            className={cn(
              grid,
              "sticky top-0 z-10 bg-surface pb-2 text-caption text-text-muted",
            )}
          >
            <span>Select a metric</span>
            <span>Outcomes</span>
            <span className="text-right">Rate</span>
            <span className="hidden text-right @lg:block">Last evaluated</span>
          </div>
          {scores.map((s) => {
            const total = s.success_count + s.failed_count;
            const rate = total ? s.success_count / total : null;
            const active = selected === s.metric_name;
            const date = formatDateTime(s.latest_score_at);
            const counts =
              formatNumber(s.success_count) +
              " successful, " +
              formatNumber(s.failed_count) +
              " failed";
            return (
              <button
                key={s.metric_name}
                ref={active ? activeRow : undefined}
                type="button"
                aria-pressed={active}
                aria-controls={id}
                aria-label={`Scoring volume for ${s.metric_name}, ${formatPercent(rate)} successful, ${counts}, last evaluated ${date}`}
                title={s.metric_name + " · " + counts}
                onClick={() => onSelect(s.metric_name)}
                className={cn(
                  grid,
                  "relative w-full scroll-mt-6 py-1.5 text-left text-xs text-text-dim hover:bg-surface-hi hover:text-primary focus-visible:outline-offset-[-2px]",
                  active &&
                    "bg-brand-blue/10 text-primary before:absolute before:inset-y-0 before:w-0.5 before:bg-brand-blue hover:bg-brand-blue/15",
                )}
              >
                <span className="truncate">{s.metric_name}</span>
                <ValueBar
                  value={rate}
                  color="bg-brand-green"
                  track={total ? "bg-brand-red/70" : "bg-divider"}
                />
                <span className="text-right text-text">
                  {formatPercent(rate)}
                </span>
                <span className="col-span-full text-caption text-text-muted @lg:col-span-1 @lg:text-right">
                  <span className="@lg:hidden">Last evaluated </span>
                  <EvaluationTime value={s.latest_score_at} />
                </span>
              </button>
            );
          })}
        </div>
      </section>
      <section
        id={id}
        aria-label="Scoring volume"
        className="flex min-h-64 min-w-0 flex-col gap-3 border-engraved bg-surface px-4 py-3"
      >
        <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
          <h2 className="text-sm text-text">Scoring volume</h2>
          <span
            aria-live="polite"
            className="text-xs wrap-anywhere text-text-dim"
          >
            {selected}
          </span>
        </div>
        {metric.avg_score == null ? (
          <div className="m-auto text-xs text-text-muted">
            No successful numeric scores
          </div>
        ) : (
          <ScoreTrend {...props} volume />
        )}
        <p className="text-caption text-text-muted">
          Successful numeric scores per {props.filters.interval}
        </p>
      </section>
    </div>
  );
}
