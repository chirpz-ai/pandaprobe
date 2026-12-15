"use client";

import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ShareChart } from "@/components/charts/ShareChart";
import { ValueBar } from "@/components/charts/ValueBar";
import { formatNumber } from "@/lib/utils/format";
import { getTraceAnalytics } from "@/lib/api/traces";
import { queryKeys } from "@/lib/query/keys";
import { type AnalyticsFilters, ChartState, Switcher } from "./controls";

const fields = {
  Calls: "call_count",
  Tokens: "total_tokens",
} as const;

export function TopModels({ filters }: { filters: AnalyticsFilters }) {
  const [measure, setMeasure] = useState<keyof typeof fields | "Tokens/call">(
    "Calls",
  );
  const params = {
    metric: "models",
    started_after: filters.from,
    started_before: filters.to,
  } as const;
  const query = useQuery({
    queryKey: queryKeys.analytics.traces(filters.projectId, params),
    queryFn: () => getTraceAnalytics(params),
  });
  const items = (query.data ?? [])
    .filter((m) => measure !== "Tokens/call" || m.call_count > 0)
    .map((m) => ({
      name: m.model,
      value:
        measure === "Tokens/call"
          ? m.total_tokens / m.call_count
          : m[fields[measure]],
      calls: m.call_count,
    }));
  const max = Math.max(0, ...items.map((m) => m.value));
  return (
    <section className="flex min-w-0 flex-col gap-2 border-engraved bg-surface px-4 py-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-sm text-text">Top models</h2>
        <Switcher
          label="Compare models by"
          options={["Calls", "Tokens", "Tokens/call"] as const}
          value={measure}
          onChange={setMeasure}
        />
      </div>
      <ChartState
        query={query}
        empty={!items.length ? "No model calls in this period" : undefined}
      >
        {measure === "Tokens/call" ? (
          <ul
            aria-label="Average tokens per model call"
            className="my-auto max-h-44 space-y-3 overflow-y-auto"
          >
            {[...items]
              .sort((a, b) => b.value - a.value)
              .map(({ name, value, calls }) => (
                <li key={name} className="space-y-1.5 pr-2 text-xs">
                  <div className="flex items-baseline gap-3">
                    <span className="truncate text-text" title={name}>
                      {name}
                    </span>
                    <span className="ml-auto shrink-0 text-caption text-text-muted">
                      {formatNumber(calls)} {calls === 1 ? "call" : "calls"}
                    </span>
                    <span className="text-primary">
                      {formatNumber(+value.toFixed(1))}
                    </span>
                  </div>
                  <ValueBar value={value} max={max} color="bg-brand-green" />
                </li>
              ))}
          </ul>
        ) : (
          <ShareChart key={measure} label={measure} items={items} />
        )}
        <p className="text-caption text-text-muted">
          {measure === "Tokens/call"
            ? "Average tokens per call for the "
            : "Share of " + measure.toLowerCase() + " across the "}
          {items.length === 10 ? "10 most called models" : "models shown"}
        </p>
      </ChartState>
    </section>
  );
}
