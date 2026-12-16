"use client";

import { useMemo } from "react";
import { useQuery, type UseQueryResult } from "@tanstack/react-query";
import { Legend, SeriesChart } from "@/components/charts/SeriesChart";
import { WeekHeatmap, weekCells } from "@/components/charts/WeekHeatmap";
import { timeScale } from "@/components/charts/scales";
import { getTraceHeatmap } from "@/lib/api/traces";
import { getSessionHeatmap } from "@/lib/api/sessions";
import { queryKeys } from "@/lib/query/keys";
import type {
  AnalyticsBucket,
  SessionAnalyticsBucket,
  TokenCostBucket,
} from "@/lib/api/types";
import { formatNumber, formatPercent } from "@/lib/utils/format";
import { type AnalyticsFilters, ChartState } from "./controls";
import {
  duration,
  peak,
  useSessions,
  useTokenUsage,
  useTraffic,
} from "./activityData";

const panel =
  "flex min-w-0 flex-col gap-3 border-engraved bg-surface px-4 py-3";
const pair = "grid min-w-0 grid-cols-1 gap-3 xl:grid-cols-[3fr_2fr]";

function ActivityHeatmap({
  filters,
  unit,
  activity,
}: {
  filters: AnalyticsFilters;
  unit: "trace" | "session";
  activity: UseQueryResult<AnalyticsBucket[] | SessionAnalyticsBucket[]>;
}) {
  const { projectId, from, to, interval } = filters;
  const params = { started_after: from, started_before: to };
  // Reuse the activity chart's hourly data when available. Other intervals
  // need only the 168 weekly counts, independent of the window length.
  const hourly = interval === "hour";
  const heatmap = useQuery({
    queryKey: queryKeys.analytics.heatmap(projectId, unit, params),
    queryFn: () =>
      unit === "trace" ? getTraceHeatmap(params) : getSessionHeatmap(params),
    enabled: !hourly,
  });
  const cells = useMemo(() => {
    const rows = hourly
      ? (activity.data ?? []).map((row) => ({
          bucket: row.bucket,
          count: "trace_count" in row ? row.trace_count : row.session_count,
        }))
      : (heatmap.data ?? []);
    return weekCells(from, to, rows);
  }, [from, to, hourly, activity.data, heatmap.data]);
  return (
    <section aria-label="Activity heatmap" className={panel}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-sm text-text">Activity heatmap</h2>
        <span className="text-caption text-text-muted">
          {unit === "trace"
            ? "Trace starts"
            : "First trace per session in range"}{" "}
          · UTC
        </span>
      </div>
      <ChartState
        query={hourly ? activity : heatmap}
        empty={
          cells.some((count) => count != null && count > 0)
            ? undefined
            : "No hourly activity in this period"
        }
      >
        <WeekHeatmap cells={cells} unit={unit} />
      </ChartState>
    </section>
  );
}

export function SessionInsights({ filters }: { filters: AnalyticsFilters }) {
  const activity = useSessions(filters);
  return (
    <ActivityHeatmap filters={filters} unit="session" activity={activity} />
  );
}

export function TraceInsights({ filters }: { filters: AnalyticsFilters }) {
  const traffic = useTraffic(filters);
  const usage = useTokenUsage(filters);
  const scale = timeScale(filters.from, filters.to, filters.interval);
  return (
    <>
      <ActivityHeatmap filters={filters} unit="trace" activity={traffic} />
      <div className={pair}>
        <LatencySpread query={traffic} scale={scale} />
        <TokenMix query={usage} scale={scale} />
      </div>
    </>
  );
}

type TimeScale = ReturnType<typeof timeScale>;

function LatencySpread({
  query,
  scale,
}: {
  query: UseQueryResult<AnalyticsBucket[]>;
  scale: TimeScale;
}) {
  const points = (query.data ?? []).map(
    ({ bucket, p50_latency_ms: p50, p99_latency_ms: p99 }) => ({
      index: scale.index(bucket),
      values: [p50 == null || p99 == null ? null : p99 - p50],
      detail:
        p50 == null || p99 == null
          ? undefined
          : "P50 " + duration(p50) + " · P99 " + duration(p99),
    }),
  );
  const highest = peak(points.map((p) => p.values[0]));
  return (
    <section aria-label="Latency spread" className={panel}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-sm text-text">Latency spread</h2>
        {highest != null && (
          <span className="text-xs text-text-dim">
            Peak gap <span className="text-primary">{duration(highest)}</span>
          </span>
        )}
      </div>
      <ChartState
        query={query}
        empty={highest == null ? "No paired latency measurements" : undefined}
      >
        <SeriesChart
          title="P99 minus P50 latency"
          data={points}
          scale={scale}
          variant="line"
          format={duration}
          tickFormat={duration}
          series={[{ name: "Gap", color: "text-brand-yellow" }]}
          height={150}
        />
      </ChartState>
      <span className="text-caption text-text-muted">
        P99 minus median latency per interval
      </span>
    </section>
  );
}

const tokenSeries = [
  { name: "Prompt", color: "text-brand-blue" },
  { name: "Completion", color: "text-brand-yellow" },
];
function tokenRatio(prompt: number, completion: number) {
  if (!completion) return "—";
  const ratio = prompt / completion;
  if (ratio > 0 && ratio < 0.01) return "<0.01×";
  return formatNumber(+ratio.toFixed(2)) + "×";
}

function TokenMix({
  query,
  scale,
}: {
  query: UseQueryResult<TokenCostBucket[]>;
  scale: TimeScale;
}) {
  const rows = query.data ?? [];
  const prompts = rows.reduce((sum, row) => sum + row.prompt_tokens, 0);
  const completions = rows.reduce((sum, row) => sum + row.completion_tokens, 0);
  const points = rows.map(
    ({ bucket, prompt_tokens: p, completion_tokens: c }) => {
      const total = p + c;
      return {
        index: scale.index(bucket),
        values: total ? [p / total, c / total] : [null, null],
        detail:
          "Prompt / completion " +
          tokenRatio(p, c) +
          " · " +
          formatNumber(total) +
          " tokens",
      };
    },
  );
  return (
    <section aria-label="Token mix" className={panel}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-sm text-text">Token mix</h2>
        <Legend series={tokenSeries} />
      </div>
      <ChartState
        query={query}
        empty={
          prompts + completions ? undefined : "No token usage in this period"
        }
      >
        <SeriesChart
          title="Prompt and completion shares"
          scale={scale}
          data={points}
          variant="columns"
          domain={[0, 1]}
          format={formatPercent}
          tickFormat={(v) => formatNumber(v * 100) + "%"}
          height={150}
          series={tokenSeries}
        />
      </ChartState>
      <span className="text-caption text-text-muted">
        Prompt / completion ratio{" "}
        <span className="text-text">{tokenRatio(prompts, completions)}</span>
      </span>
    </section>
  );
}
