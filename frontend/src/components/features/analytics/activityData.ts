import { useQuery } from "@tanstack/react-query";
import { getTraceAnalytics } from "@/lib/api/traces";
import { getSessionAnalytics } from "@/lib/api/sessions";
import type {
  AnalyticsBucket,
  SessionAnalyticsBucket,
  TokenCostBucket,
} from "@/lib/api/types";
import { queryKeys } from "@/lib/query/keys";
import { formatNumber } from "@/lib/utils/format";
import type { AnalyticsFilters } from "./controls";

export function previousPeriod(filters: AnalyticsFilters): AnalyticsFilters {
  const start = Date.parse(filters.from);
  const duration = Date.parse(filters.to) - start;
  return {
    ...filters,
    from: new Date(start - duration).toISOString(),
    to: filters.from,
  };
}

function range({ from, to, interval }: AnalyticsFilters) {
  return { started_after: from, started_before: to, granularity: interval };
}

// Each chart observing the same scope, time window and interval shares a request.
export function useTraffic(filters: AnalyticsFilters) {
  const params = { ...range(filters), metric: "volume" } as const;
  return useQuery({
    queryKey: queryKeys.analytics.traces(filters.projectId, params),
    queryFn: () => getTraceAnalytics(params),
  });
}

export function useTokenUsage(filters: AnalyticsFilters) {
  const params = { ...range(filters), metric: "tokens" } as const;
  return useQuery({
    queryKey: queryKeys.analytics.traces(filters.projectId, params),
    queryFn: () => getTraceAnalytics(params),
  });
}

export function useSessions(filters: AnalyticsFilters) {
  const params = range(filters);
  return useQuery({
    queryKey: queryKeys.analytics.sessions(filters.projectId, params),
    queryFn: () => getSessionAnalytics(params),
  });
}

export const duration = (ms: number) =>
  ms < 1000 ? formatNumber(ms) + "ms" : formatNumber(ms / 1000) + "s";

export function peak(values: (number | null)[]) {
  return values.reduce<number | null>(
    (max, v) => (v == null || (max != null && max > v) ? max : v),
    null,
  );
}

export function traceTotals(rows: AnalyticsBucket[]) {
  const count = rows.reduce((sum, row) => sum + row.trace_count, 0);
  const errors = rows.reduce((sum, row) => sum + row.error_count, 0);
  return {
    count: rows.length ? count : null,
    errors,
    rate: count ? errors / count : null,
    latency: peak(rows.map((b) => b.p99_latency_ms)),
  };
}

export function totalTokens(rows: TokenCostBucket[]) {
  return rows.length ? rows.reduce((sum, b) => sum + b.total_tokens, 0) : null;
}

export function sessionTotals(rows: SessionAnalyticsBucket[]) {
  let count = 0,
    measured = 0,
    traces = 0;
  for (const row of rows) {
    count += row.session_count;
    if (row.avg_traces_per_session != null) {
      measured += row.session_count;
      traces += row.avg_traces_per_session * row.session_count;
    }
  }
  return {
    count: rows.length ? count : null,
    average: measured ? traces / measured : null,
    peakDuration: peak(rows.map((b) => b.avg_session_duration_ms)),
  };
}
