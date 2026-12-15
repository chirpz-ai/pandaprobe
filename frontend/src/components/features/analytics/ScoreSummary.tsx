"use client";

import { useId, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Search, X } from "lucide-react";
import { Input } from "@/components/ui/Input";
import { RangeChart } from "@/components/charts/RangeChart";
import { previousPeriod } from "./activityData";
import { EvaluationOutcomes } from "./EvaluationOutcomes";
import { ScoreComparison } from "./ScoreComparison";
import {
  getTraceScoreSummary,
  getSessionScoreSummary,
} from "@/lib/api/evaluations";
import { queryKeys } from "@/lib/query/keys";
import { formatNumber } from "@/lib/utils/format";
import {
  type AnalyticsFilters,
  type Scope,
  ChartState,
  Switcher,
} from "./controls";
import {
  type ScoreProps,
  ScoreTrend,
  ScoreDistribution,
  scoreText,
} from "./ScoreCharts";

const views = ["Distribution", "Trend"] as const;
type View = (typeof views)[number];

function useScoreSummary(
  scope: Scope,
  filters: AnalyticsFilters,
  enabled = true,
) {
  const params = { date_from: filters.from, date_to: filters.to };
  return useQuery({
    queryKey: queryKeys.analytics.scores(filters.projectId, {
      scope,
      view: "summary",
      ...params,
    }),
    queryFn: () =>
      scope === "Traces"
        ? getTraceScoreSummary(params)
        : getSessionScoreSummary(params),
    enabled,
  });
}

function MetricDetails({
  id,
  view,
  previousAverage,
  onChange,
  ...props
}: ScoreProps & {
  id: string;
  view: View;
  previousAverage?: number | null;
  onChange: (view: View) => void;
}) {
  const { metric } = props;
  const change =
    metric.avg_score == null || previousAverage == null
      ? null
      : +(metric.avg_score - previousAverage).toFixed(2);
  return (
    <section
      id={id}
      aria-labelledby={`${id}-title`}
      className="flex min-w-0 flex-col gap-3 border-engraved bg-surface px-4 py-3"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2
          id={`${id}-title`}
          aria-live="polite"
          aria-atomic="true"
          className="text-sm break-all text-text"
        >
          <span className="sr-only">Selected metric </span>
          {metric.metric_name}
        </h2>
        {metric.avg_score != null && (
          <Switcher
            label="Score chart"
            value={view}
            onChange={onChange}
            options={views}
          />
        )}
      </div>
      <dl className="grid grid-cols-4 gap-2">
        {Object.entries({
          Average: metric.avg_score,
          Min: metric.min_score,
          Median: metric.median_score,
          Max: metric.max_score,
        }).map(([name, value]) => (
          <div key={name}>
            <dt className="text-caption text-text-muted">{name}</dt>
            <dd className="mt-1 text-sm text-primary">{scoreText(value)}</dd>
          </div>
        ))}
      </dl>
      {metric.avg_score == null ? (
        <div className="flex min-h-28 flex-1 items-center justify-center text-xs text-text-muted">
          No numeric scores for this metric
        </div>
      ) : view === "Distribution" ? (
        <ScoreDistribution {...props} />
      ) : (
        <ScoreTrend {...props} />
      )}
      <div className="mt-auto flex flex-wrap items-center gap-x-4 gap-y-1 text-caption text-text-dim">
        <span>
          <span className="text-text">
            {formatNumber(metric.success_count)}
          </span>{" "}
          successful
        </span>
        <span>
          <span className="text-text">{formatNumber(metric.failed_count)}</span>{" "}
          failed
        </span>
        {change != null && (
          <span
            className="ml-auto"
            title={`Previous average ${scoreText(previousAverage ?? null)}`}
          >
            Avg {change > 0 ? "+" : ""}
            {scoreText(change)} vs prior
          </span>
        )}
      </div>
    </section>
  );
}

export function ScoreSummary({
  filters,
  scope,
}: {
  filters: AnalyticsFilters;
  scope: Scope;
}) {
  const [search, setSearch] = useState("");
  const detailsId = useId();
  const [selected, setSelected] = useState<string>();
  const [view, setView] = useState<View>("Distribution");
  const query = useScoreSummary(scope, filters);
  const previous = useScoreSummary(
    scope,
    previousPeriod(filters),
    !!query.data?.length,
  );
  const scores = [...(query.data ?? [])].sort(
    (a, b) =>
      b.success_count - a.success_count ||
      a.metric_name.localeCompare(b.metric_name),
  );
  const normalize = (name: string) =>
    name
      .trim()
      .toLowerCase()
      .replace(/[\s_-]+/g, " ");
  const needle = normalize(search);
  const visible = scores.filter((s) =>
    normalize(s.metric_name).includes(needle),
  );
  const metric = visible.find((s) => s.metric_name === selected) ?? visible[0];
  const rows = visible.map((s) => ({
    name: s.metric_name,
    min: s.min_score,
    max: s.max_score,
    average: s.avg_score,
  }));
  return (
    <>
      <section
        aria-labelledby={`${detailsId}-summary`}
        className={`grid grid-cols-1 gap-3 xl:grid-cols-[3fr_2fr] xl:grid-rows-1 ${metric ? "xl:h-80" : ""}`}
      >
        <div
          className={`grid min-h-0 min-w-0 grid-rows-[auto_minmax(0,1fr)] border-engraved bg-surface pb-2 ${!metric ? "xl:col-span-2 xl:grid-cols-subgrid" : ""}`}
        >
          <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 px-4 py-3">
            <div className="flex flex-wrap items-center gap-4">
              <h2 id={`${detailsId}-summary`} className="text-sm text-text">
                Score summary
              </h2>
              {scores.length > 0 && (
                <div className="flex items-center gap-3 text-caption text-text-dim">
                  <span className="flex items-center gap-1.5">
                    <span className="size-2 rounded-[50%] bg-brand-yellow" />
                    Average
                  </span>
                  <span className="flex items-center gap-1.5">
                    <span className="h-1 w-4 bg-brand-blue" />
                    Min–max
                  </span>
                </div>
              )}
            </div>
            {(scores.length > 0 || search) && (
              <div className="relative w-44">
                <Search
                  aria-hidden="true"
                  className="absolute left-2 top-2 size-3.5 text-text-muted"
                />
                <Input
                  type="text"
                  className="h-[30px] bg-bg px-7 text-xs"
                  aria-label="Find metric"
                  placeholder="Find metric"
                  value={search}
                  onKeyDown={(e) => {
                    if (e.key === "Escape") setSearch("");
                  }}
                  onChange={(e) => setSearch(e.target.value)}
                />
                {search && (
                  <button
                    className="absolute right-0 top-0 p-2 text-text-muted hover:text-primary"
                    aria-label="Clear search"
                    onClick={() => setSearch("")}
                  >
                    <X className="size-3.5" />
                  </button>
                )}
              </div>
            )}
          </div>
          <div className="col-span-full flex min-h-0 min-w-0 flex-col">
            <ChartState
              query={query}
              empty={
                scores.length === 0
                  ? "No scores created in this period"
                  : !visible.length
                    ? "No matching metrics"
                    : undefined
              }
            >
              {metric && (
                <RangeChart
                  rows={rows}
                  selected={metric.metric_name}
                  controls={detailsId}
                  onSelect={setSelected}
                  format={scoreText}
                  domain={[
                    Math.min(0, ...scores.map((s) => s.min_score ?? 0)),
                    Math.max(1, ...scores.map((s) => s.max_score ?? 1)),
                  ]}
                />
              )}
            </ChartState>
          </div>
        </div>
        {metric && (
          <MetricDetails
            id={detailsId}
            metric={metric}
            previousAverage={
              previous.data?.find((s) => s.metric_name === metric.metric_name)
                ?.avg_score
            }
            filters={filters}
            scope={scope}
            view={view}
            onChange={setView}
          />
        )}
      </section>
      {metric && (
        <EvaluationOutcomes
          scores={visible}
          metric={metric}
          filters={filters}
          scope={scope}
          onSelect={setSelected}
        />
      )}
      <ScoreComparison scores={scores} filters={filters} scope={scope} />
    </>
  );
}
