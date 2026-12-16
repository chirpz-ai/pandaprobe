"use client";

import { queryOptions, useQuery } from "@tanstack/react-query";
import { SeriesChart } from "@/components/charts/SeriesChart";
import { timeScale } from "@/components/charts/scales";
import {
  getTraceScoreTrend,
  getTraceScoreDistribution,
  getSessionScoreTrend,
  getSessionScoreDistribution,
} from "@/lib/api/evaluations";
import type { ScoreDistributionItem, ScoreSummaryItem } from "@/lib/api/types";
import { queryKeys } from "@/lib/query/keys";
import { formatNumber } from "@/lib/utils/format";
import { type AnalyticsFilters, type Scope, ChartState } from "./controls";

export const scoreText = (n: number | null) => n?.toFixed(2) ?? "—";

export interface ScoreProps {
  filters: AnalyticsFilters;
  scope: Scope;
  metric: ScoreSummaryItem;
}

function scoreParams({ metric, filters }: ScoreProps) {
  return {
    metric_name: metric.metric_name,
    date_from: filters.from,
    date_to: filters.to,
  };
}

export function scoreTrendQuery(props: ScoreProps) {
  const { scope, filters } = props;
  const params = { ...scoreParams(props), granularity: filters.interval };
  return queryOptions({
    queryKey: queryKeys.analytics.scores(filters.projectId, {
      scope,
      view: "trend",
      ...params,
    }),
    queryFn: () =>
      scope === "Traces"
        ? getTraceScoreTrend(params)
        : getSessionScoreTrend(params),
  });
}

export function ScoreTrend(props: ScoreProps & { volume?: boolean }) {
  const { filters, volume } = props;
  const query = useQuery(scoreTrendQuery(props));
  const scale = timeScale(filters.from, filters.to, filters.interval);
  const data = (query.data ?? []).flatMap((row) =>
    row.bucket
      ? [
          {
            index: scale.index(row.bucket),
            values: [volume ? row.count : row.avg_score],
            detail: volume
              ? "Average " + scoreText(row.avg_score)
              : formatNumber(row.count) +
                (row.count === 1 ? " score" : " scores"),
          },
        ]
      : [],
  );
  return (
    <ChartState
      query={query}
      empty={data.length ? undefined : "No score history for this period"}
    >
      <SeriesChart
        title={volume ? "Scoring volume over time" : "Average score over time"}
        variant={volume ? "columns" : "line"}
        height={148}
        scale={scale}
        series={
          volume
            ? [{ name: "Scores", color: "text-brand-blue" }]
            : [{ name: "Average", color: "text-brand-yellow" }]
        }
        integer={volume}
        format={volume ? formatNumber : scoreText}
        domain={volume ? undefined : [0, 1]}
        data={data}
      />
    </ChartState>
  );
}

const bins = 10;

// PostgreSQL width_bucket numbers bins from 1, omits empty bins and
// returns 11 for a perfect score. Include 1 in the final interval unless
// the metric also has scores above 1, when the overflow must stay separate.
export function histogram(rows: ScoreDistributionItem[], max: number | null) {
  const separateHigh = max != null && max > 1;
  const offset = rows.some((b) => b.bucket === 0) ? 1 : 0;
  const size = bins + offset + Number(separateHigh);
  const data = Array.from({ length: size }, (_, index) => ({
    index,
    values: [0],
  }));
  for (const row of rows) {
    const index = Math.min(size - 1, row.bucket - 1 + offset);
    data[index].values[0] += row.count;
  }
  const tick = (i: number) =>
    i < offset
      ? "<0"
      : separateHigh && i >= offset + bins
        ? "≥1"
        : ((i - offset) / bins).toFixed(1);
  const label = (i: number) => {
    const n = i - offset;
    if (n < 0 || n >= bins) return "Score " + tick(i);
    const end = n === bins - 1 && !separateHigh ? "≤" : "<";
    return `${tick(i)} ≤ score ${end} ${((n + 1) / bins).toFixed(1)}`;
  };
  return {
    data,
    scale: {
      size,
      tick,
      label,
      tickWidth: 36,
      boundaries: !offset && !separateHigh,
    },
  };
}

export function ScoreDistribution(props: ScoreProps) {
  const { scope, filters, metric } = props;
  const params = { ...scoreParams(props), buckets: bins };
  const query = useQuery({
    queryKey: queryKeys.analytics.scores(filters.projectId, {
      scope,
      view: "distribution",
      ...params,
    }),
    queryFn: () =>
      scope === "Traces"
        ? getTraceScoreDistribution(params)
        : getSessionScoreDistribution(params),
  });
  return (
    <ChartState
      query={query}
      empty={
        query.data?.length ? undefined : "No numeric scores for this period"
      }
    >
      <SeriesChart
        title="Score distribution"
        variant="columns"
        height={148}
        series={[{ name: "Scores", color: "text-brand-blue" }]}
        integer
        {...histogram(query.data ?? [], metric.max_score)}
      />
    </ChartState>
  );
}
