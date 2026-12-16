"use client";

import { useState } from "react";
import type { UseQueryResult } from "@tanstack/react-query";
import {
  ChartColumn,
  CircleAlert,
  Clock3,
  Layers,
  MessagesSquare,
  Percent,
  Timer,
  Waypoints,
  type LucideIcon,
} from "lucide-react";
import { Button } from "@/components/ui/Button";
import {
  SeriesChart,
  Legend,
  type Series,
  type ChartPoint,
} from "@/components/charts/SeriesChart";
import { timeScale } from "@/components/charts/scales";
import {
  duration,
  useTraffic,
  useTokenUsage,
  useSessions,
  traceTotals,
  totalTokens,
  sessionTotals,
} from "./activityData";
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
  // Only the selected metric needs per-bucket points and tooltip strings.
  points: (bucketIndex: (bucket: string) => number) => ChartPoint[];
  line?: boolean;
  format?: (value: number) => string;
  tickFormat?: (value: number) => string;
  domain?: [number, number];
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
      className="flex flex-wrap justify-end gap-1.5"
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
  const points = metric.points(scale.index);
  const hasValues = points.some((p) => p.values.some((v) => v != null));
  const empty = !hasValues
    ? "No measurements in this period"
    : !metric.line && points.every((p) => p.values.every((v) => v === 0))
      ? `No ${metric.label.toLowerCase()} in this period`
      : undefined;
  return (
    <section
      aria-label="Activity"
      className="flex min-h-72 min-w-0 flex-col gap-3 border-engraved bg-surface px-4 py-3"
    >
      <div className="flex flex-col gap-4">
        <ActivityButtons
          columns={columns}
          selected={selected}
          onChange={setSelected}
        />
        <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1">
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
          domain={metric.domain}
        />
      </ChartState>
    </section>
  );
}

const blue = "text-brand-blue";
const green = "text-brand-green";
const yellow = "text-brand-yellow";
const red = "text-brand-red";
export function TraceActivity({ filters }: { filters: AnalyticsFilters }) {
  const traces = useTraffic(filters);
  const usage = useTokenUsage(filters);
  const traffic = traces.data ?? [];
  const spans = usage.data ?? [];
  const { count, errors, rate, latency } = traceTotals(traffic);
  return (
    <Activity
      filters={filters}
      columns={[
        {
          label: "Volume",
          icon: ChartColumn,
          title: "Trace volume",
          query: traces,
          value: formatNumber(count),
          series: [{ name: "Traces", color: blue }],
          points: (bucketIndex) =>
            traffic.map((b) => ({
              index: bucketIndex(b.bucket),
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
          value: formatNumber(errors),
          series: [{ name: "Errors", color: red }],
          points: (bucketIndex) =>
            traffic.map((b) => ({
              index: bucketIndex(b.bucket),
              values: [b.error_count],
              detail: b.trace_count
                ? formatPercent(b.error_count / b.trace_count) + " of traces"
                : undefined,
            })),
        },
        {
          label: "Error rate",
          icon: Percent,
          title: "Trace error rate",
          query: traces,
          value: formatPercent(rate),
          line: true,
          format: formatPercent,
          tickFormat: (n) => formatNumber(n * 100) + "%",
          domain: [0, rate ? 0.01 : 1],
          series: [{ name: "Error rate", color: red }],
          points: (bucketIndex) =>
            traffic.map((b) => ({
              index: bucketIndex(b.bucket),
              values: [b.trace_count ? b.error_count / b.trace_count : null],
              detail:
                formatNumber(b.error_count) +
                " of " +
                formatNumber(b.trace_count) +
                " traces",
            })),
        },
        {
          label: "Latency",
          icon: Timer,
          title: "Trace latency",
          summaryLabel: "Peak P99 latency",
          query: traces,
          value: latency == null ? "—" : duration(latency),
          line: true,
          format: duration,
          tickFormat: duration,
          series: [
            { name: "Avg", color: blue },
            { name: "P50", color: green },
            { name: "P90", color: yellow },
            { name: "P99", color: red },
          ],
          points: (bucketIndex) =>
            traffic.map((b) => ({
              index: bucketIndex(b.bucket),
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
          value: formatNumber(totalTokens(spans)),
          series: [
            { name: "Prompt", color: blue },
            { name: "Completion", color: yellow },
          ],
          points: (bucketIndex) =>
            spans.map((b) => ({
              index: bucketIndex(b.bucket),
              values: [b.prompt_tokens, b.completion_tokens],
              detail: formatNumber(b.total_tokens) + " tokens total",
            })),
        },
      ]}
    />
  );
}

export function SessionActivity({ filters }: { filters: AnalyticsFilters }) {
  const query = useSessions(filters);
  const rows = query.data ?? [];
  const { count, average, peakDuration } = sessionTotals(rows);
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
          points: (bucketIndex) =>
            rows.map((b) => ({
              index: bucketIndex(b.bucket),
              values: [b.session_count],
            })),
        },
        {
          label: "Traces / session",
          icon: Waypoints,
          title: "Average traces per session",
          query,
          value: average == null ? "—" : average.toFixed(2),
          line: true,
          format: (n) => n.toFixed(2),
          series: [{ name: "Traces", color: green }],
          points: (bucketIndex) =>
            rows.map((b) => ({
              index: bucketIndex(b.bucket),
              values: [b.avg_traces_per_session],
            })),
        },
        {
          label: "Duration",
          icon: Clock3,
          title: "Average session duration",
          summaryLabel: "Peak average session duration",
          query,
          value: peakDuration == null ? "—" : duration(peakDuration),
          line: true,
          format: duration,
          tickFormat: duration,
          series: [{ name: "Duration", color: yellow }],
          points: (bucketIndex) =>
            rows.map((b) => ({
              index: bucketIndex(b.bucket),
              values: [b.avg_session_duration_ms],
            })),
        },
      ]}
    />
  );
}
