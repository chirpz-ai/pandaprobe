"use client";

import { useState } from "react";
import { useQuery, type UseQueryResult } from "@tanstack/react-query";
import {
  ChartColumn,
  CircleAlert,
  Clock3,
  Layers,
  MessagesSquare,
  Timer,
  Waypoints,
  type LucideIcon,
} from "lucide-react";
import { Button } from "@/components/ui/Button";
import {
  SeriesChart,
  Legend,
  type Series,
} from "@/components/charts/SeriesChart";
import { timeScale } from "@/components/charts/scales";
import { getTraceAnalytics } from "@/lib/api/traces";
import { getSessionAnalytics } from "@/lib/api/sessions";
import { queryKeys } from "@/lib/query/keys";
import { formatNumber, formatPercent } from "@/lib/utils/format";
import { cn } from "@/lib/utils/cn";
import { type AnalyticsFilters, ChartState } from "./controls";

type Bucket = { bucket: string };
type Column = {
  label: string;
  icon: LucideIcon;
  title: string;
  summaryLabel?: string;
  value: string;
  query: UseQueryResult<Bucket[]>;
  series: Series[];
  rows: { bucket: string; values: (number | null)[]; detail?: string }[];
  line?: boolean;
  format?: (value: number) => string;
  tickFormat?: (value: number) => string;
};

function ActivityButtons({
  columns,
  selected,
  onChange,
}: {
  columns: Column[];
  selected: number;
  onChange: (index: number) => void;
}) {
  return (
    <div
      role="group"
      aria-label="Activity metric"
      className="flex flex-wrap gap-1.5"
    >
      {columns.map(({ label, icon: Icon }, i) => (
        <Button
          type="button"
          key={label}
          size="sm"
          variant="secondary"
          aria-pressed={i === selected}
          onClick={() => onChange(i)}
          className={cn(
            "h-[30px] gap-1.5 px-2 text-text-dim hover:text-primary",
            i === selected &&
              "border-brand-blue/60 bg-brand-blue/10 text-primary hover:border-brand-blue hover:bg-brand-blue/15",
          )}
        >
          <Icon
            aria-hidden="true"
            className={cn("size-3.5", i === selected && "text-brand-blue")}
          />
          {label}
        </Button>
      ))}
    </div>
  );
}

function Activity({
  filters,
  columns,
}: {
  filters: AnalyticsFilters;
  columns: Column[];
}) {
  const [selected, setSelected] = useState(0);
  const { from, to, interval } = filters;
  const scale = timeScale(from, to, interval);
  const metric = columns[selected];
  const points = metric.rows.map(({ bucket, ...values }) => ({
    index: scale.index(bucket),
    ...values,
  }));
  const hasValues = points.some((p) => p.values.some((v) => v != null));
  const empty = !hasValues
    ? "No measurements in this period"
    : !metric.line && points.every((p) => p.values.every((v) => v === 0))
      ? `No ${metric.label.toLowerCase()} in this period`
      : undefined;
  return (
    <section
      aria-label="Activity"
      className="flex min-w-0 flex-col gap-3 border-engraved bg-surface px-4 py-3"
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="flex min-h-[30px] grow basis-48 flex-col justify-center gap-1">
          <h2 className="flex flex-wrap items-baseline gap-x-2 text-sm text-text">
            {metric.summaryLabel ?? metric.title}
            <span className="text-primary tabular-nums">
              {metric.query.isPending
                ? "…"
                : metric.query.error || !metric.query.data?.length
                  ? "—"
                  : metric.value}
            </span>
          </h2>
          {metric.series.length > 1 ? (
            <Legend series={metric.series} />
          ) : (
            !empty &&
            points.length === 1 && (
              <span className="text-caption text-text-muted">
                {scale.label(points[0].index)}
              </span>
            )
          )}
        </div>
        <ActivityButtons
          columns={columns}
          selected={selected}
          onChange={setSelected}
        />
      </div>
      <ChartState query={metric.query} empty={empty}>
        <SeriesChart
          key={selected}
          title={metric.title}
          scale={scale}
          data={points}
          series={metric.series}
          variant={metric.line ? "line" : "columns"}
          integer={!metric.line}
          format={metric.format}
          tickFormat={metric.tickFormat}
        />
      </ChartState>
    </section>
  );
}

const blue = "text-brand-blue";
const green = "text-brand-green";
const yellow = "text-brand-yellow";
const red = "text-brand-red";
const duration = (ms: number) =>
  ms < 1000 ? formatNumber(ms) + "ms" : formatNumber(ms / 1000) + "s";
const decimal = (n: number) => n.toFixed(2);

function peak(values: (number | null)[]) {
  const max = values.reduce<number | null>(
    (peak, v) => (v == null || (peak != null && peak > v) ? peak : v),
    null,
  );
  return max == null ? "—" : duration(max);
}

export function TraceActivity({ filters }: { filters: AnalyticsFilters }) {
  const { projectId, from, to, interval } = filters;
  const range = {
    started_after: from,
    started_before: to,
    granularity: interval,
  };
  // Each metric family shares one payload. Fetch each once for the entire strip.
  const traces = useQuery({
    queryKey: queryKeys.analytics.traces(projectId, {
      ...range,
      metric: "volume",
    }),
    queryFn: () => getTraceAnalytics({ ...range, metric: "volume" }),
  });
  const usage = useQuery({
    queryKey: queryKeys.analytics.traces(projectId, {
      ...range,
      metric: "tokens",
    }),
    queryFn: () => getTraceAnalytics({ ...range, metric: "tokens" }),
  });
  const traffic = traces.data ?? [];
  const spans = usage.data ?? [];
  return (
    <Activity
      filters={filters}
      columns={[
        {
          label: "Volume",
          icon: ChartColumn,
          title: "Trace volume",
          query: traces,
          value: formatNumber(
            traffic.reduce((sum, b) => sum + b.trace_count, 0),
          ),
          series: [{ name: "Traces", color: blue }],
          rows: traffic.map((b) => ({
            bucket: b.bucket,
            values: [b.trace_count],
            detail:
              formatNumber(b.error_count) +
              (b.error_count === 1 ? " error" : " errors"),
          })),
        },
        {
          label: "Errors",
          icon: CircleAlert,
          title: "Trace errors",
          query: traces,
          value: formatNumber(
            traffic.reduce((sum, b) => sum + b.error_count, 0),
          ),
          series: [{ name: "Errors", color: red }],
          rows: traffic.map((b) => ({
            bucket: b.bucket,
            values: [b.error_count],
            detail: b.trace_count
              ? formatPercent(b.error_count / b.trace_count) + " of traces"
              : undefined,
          })),
        },
        {
          label: "Latency",
          icon: Timer,
          title: "Trace latency",
          summaryLabel: "Peak P99 latency",
          query: traces,
          value: peak(traffic.map((b) => b.p99_latency_ms)),
          line: true,
          format: duration,
          tickFormat: duration,
          series: [
            { name: "Avg", color: blue },
            { name: "P50", color: green },
            { name: "P90", color: yellow },
            { name: "P99", color: red },
          ],
          rows: traffic.map((b) => ({
            bucket: b.bucket,
            values: [
              b.avg_latency_ms,
              b.p50_latency_ms,
              b.p90_latency_ms,
              b.p99_latency_ms,
            ],
          })),
        },
        {
          label: "Tokens",
          icon: Layers,
          title: "Token usage",
          summaryLabel: "Total tokens",
          query: usage,
          value: formatNumber(
            spans.reduce((sum, b) => sum + b.total_tokens, 0),
          ),
          series: [
            { name: "Prompt", color: blue },
            { name: "Completion", color: yellow },
          ],
          rows: spans.map((b) => ({
            bucket: b.bucket,
            values: [b.prompt_tokens, b.completion_tokens],
            detail: formatNumber(b.total_tokens) + " tokens total",
          })),
        },
      ]}
    />
  );
}

export function SessionActivity({ filters }: { filters: AnalyticsFilters }) {
  const { projectId, from, to, interval } = filters;
  const range = {
    started_after: from,
    started_before: to,
    granularity: interval,
  };
  const query = useQuery({
    queryKey: queryKeys.analytics.sessions(projectId, range),
    queryFn: () => getSessionAnalytics(range),
  });
  const rows = query.data ?? [];
  const count = rows.reduce((sum, b) => sum + b.session_count, 0);
  const measured = rows.filter((b) => b.avg_traces_per_session != null);
  const measuredCount = measured.reduce((sum, b) => sum + b.session_count, 0);
  const traces = measured.reduce(
    (sum, b) => sum + b.avg_traces_per_session! * b.session_count,
    0,
  );
  return (
    <Activity
      filters={filters}
      columns={[
        {
          label: "Sessions",
          icon: MessagesSquare,
          title: "Session volume",
          query,
          value: formatNumber(count),
          series: [{ name: "Sessions", color: blue }],
          rows: rows.map((b) => ({
            bucket: b.bucket,
            values: [b.session_count],
          })),
        },
        {
          label: "Traces / session",
          icon: Waypoints,
          title: "Average traces per session",
          query,
          value: measuredCount ? decimal(traces / measuredCount) : "—",
          line: true,
          format: decimal,
          series: [{ name: "Traces", color: green }],
          rows: rows.map((b) => ({
            bucket: b.bucket,
            values: [b.avg_traces_per_session],
          })),
        },
        {
          label: "Duration",
          icon: Clock3,
          title: "Average session duration",
          summaryLabel: "Peak average session duration",
          query,
          value: peak(rows.map((b) => b.avg_session_duration_ms)),
          line: true,
          format: duration,
          tickFormat: duration,
          series: [{ name: "Duration", color: yellow }],
          rows: rows.map((b) => ({
            bucket: b.bucket,
            values: [b.avg_session_duration_ms],
          })),
        },
      ]}
    />
  );
}
