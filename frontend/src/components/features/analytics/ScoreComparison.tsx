"use client";

import { useId, useState } from "react";
import { useQueries } from "@tanstack/react-query";
import { ValueBar } from "@/components/charts/ValueBar";
import { SeriesChart, Legend } from "@/components/charts/SeriesChart";
import { timeScale } from "@/components/charts/scales";
import type { ScoreSummaryItem, ScoreTrendItem } from "@/lib/api/types";
import { formatNumber } from "@/lib/utils/format";
import {
  type AnalyticsFilters,
  type Scope,
  ChartState,
  comparisonState,
} from "./controls";
import { scoreText, scoreTrendQuery } from "./ScoreCharts";

const colors = [
  "text-brand-blue",
  "text-brand-yellow",
  "text-brand-green",
  "text-brand-red",
];
type ComparisonProps = {
  filters: AnalyticsFilters;
  scope: Scope;
  scores: ScoreSummaryItem[];
};

// Each trend is sparse. Align by timestamp so a missing measurement cannot
// shift the rest of that metric's line or appear as a zero.
export function alignTrends(
  scale: ReturnType<typeof timeScale>,
  trends: ScoreTrendItem[][],
) {
  const buckets = new Map<number, (number | null)[]>();
  trends.forEach((rows, i) => {
    for (const row of rows) {
      if (!row.bucket) continue;
      const index = scale.index(row.bucket);
      if (!Number.isInteger(index) || index < 0 || index >= scale.size)
        continue;
      const values =
        buckets.get(index) ?? Array<number | null>(trends.length).fill(null);
      values[i] = row.avg_score;
      buckets.set(index, values);
    }
  });
  return Array.from(buckets, ([index, values]) => ({ index, values })).sort(
    (a, b) => a.index - b.index,
  );
}

function MetricLines({
  filters,
  scope,
  scores,
  slots,
}: ComparisonProps & { slots: (string | null)[] }) {
  const trends = useQueries({
    queries: scores.map((metric) =>
      scoreTrendQuery({ filters, scope, metric }),
    ),
  });
  const scale = timeScale(filters.from, filters.to, filters.interval);
  const data = alignTrends(
    scale,
    trends.map((q) => q.data ?? []),
  );
  const series = scores.map(({ metric_name: name }) => ({
    name,
    color: colors[slots.indexOf(name)],
  }));
  return (
    <>
      <Legend series={series} />
      <ChartState
        query={comparisonState(trends)}
        empty={!data.length ? "No trends for these metrics" : undefined}
      >
        <SeriesChart
          title="Average scores by metric"
          data={data}
          scale={scale}
          series={series}
          variant="line"
          domain={[0, 1]}
          format={scoreText}
          height={156}
        />
      </ChartState>
    </>
  );
}

function spread(s: ScoreSummaryItem) {
  if (s.success_count < 2 || s.min_score == null || s.max_score == null)
    return null;
  return s.max_score - s.min_score;
}

export function ScoreComparison({ filters, scope, scores }: ComparisonProps) {
  const [selection, setSelection] = useState<(string | null)[]>();
  const id = useId();
  const numeric = scores.filter((s) => s.avg_score != null);
  if (numeric.length < 2) return null;
  const defaults = numeric.slice(0, 2).map((s) => s.metric_name);
  const available = new Map(numeric.map((s) => [s.metric_name, s]));
  // Preserve the other lines' colors when removing a series.
  const slots = colors.map((_, i) => {
    const name = (selection ?? defaults)[i];
    return name && available.has(name) ? name : null;
  });
  const selected = slots.flatMap((name) =>
    name ? [available.get(name)!] : [],
  );
  const ranked = numeric
    .map((metric) => ({ metric, range: spread(metric) }))
    .sort((a, b) => (b.range ?? -1) - (a.range ?? -1));
  const max = Math.max(1, ...ranked.map((row) => row.range ?? 0));

  function toggle(name: string) {
    const i = slots.indexOf(name);
    const next = slots.slice();
    if (i >= 0) next[i] = null;
    else if (slots.includes(null)) next[slots.indexOf(null)] = name;
    setSelection(next);
  }

  return (
    <div className="grid min-w-0 grid-cols-1 gap-3 xl:grid-cols-[3fr_2fr]">
      <section
        aria-label="Score spread"
        className="flex min-w-0 flex-col gap-2 border-engraved bg-surface py-3"
      >
        <div className="flex flex-wrap items-baseline justify-between gap-2 px-4">
          <h2 className="text-sm text-text">Score spread</h2>
          <span className="text-caption text-text-muted">
            Select up to {colors.length} metrics to compare · {selected.length}/
            {colors.length}
          </span>
        </div>
        <p className="px-4 text-caption text-text-dim">
          Widest ranges first · maximum minus minimum
        </p>
        <div className="max-h-56 overflow-y-auto">
          {ranked.map(({ metric, range }) => {
            const { metric_name: name, success_count: count } = metric;
            const checked = slots.includes(name);
            return (
              <label
                key={name}
                title={
                  name +
                  " · " +
                  formatNumber(count) +
                  " successful · " +
                  scoreText(metric.min_score) +
                  "–" +
                  scoreText(metric.max_score)
                }
                className="grid cursor-pointer grid-cols-[auto_minmax(0,1.25fr)_minmax(0,1fr)_4rem] items-center gap-2 px-4 py-1.5 text-xs text-text-dim hover:bg-surface-hi has-checked:bg-brand-blue/10 has-checked:text-primary has-disabled:cursor-default"
              >
                <input
                  type="checkbox"
                  aria-label={"Compare " + name}
                  aria-controls={id}
                  checked={checked}
                  disabled={!checked && selected.length === colors.length}
                  onChange={() => toggle(name)}
                  className="size-3.5 accent-brand-blue"
                />
                <span className="truncate">{name}</span>
                <ValueBar value={range} max={max} color="bg-brand-blue" />
                <span className="text-right text-caption tabular-nums">
                  {count === 1 ? "1 score" : scoreText(range)}
                </span>
              </label>
            );
          })}
        </div>
      </section>
      <section
        id={id}
        aria-label="Metric comparison"
        className="flex min-h-64 min-w-0 flex-col gap-3 border-engraved bg-surface px-4 py-3"
      >
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <h2 className="text-sm text-text">Metric comparison</h2>
          <span className="text-caption text-text-muted">
            Average per {filters.interval}
          </span>
        </div>
        {selected.length ? (
          <MetricLines
            filters={filters}
            scope={scope}
            scores={selected}
            slots={slots}
          />
        ) : (
          <p className="m-auto text-center text-xs text-text-muted">
            Select metrics in Score spread to compare their trends
          </p>
        )}
      </section>
    </div>
  );
}
