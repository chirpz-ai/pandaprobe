"use client";

import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ShareChart } from "@/components/charts/ShareChart";
import { getTraceAnalytics } from "@/lib/api/traces";
import { queryKeys } from "@/lib/query/keys";
import { type AnalyticsFilters, ChartState, Switcher } from "./controls";

const fields = {
  Calls: "call_count",
  Tokens: "total_tokens",
} as const;

export function TopModels({ filters }: { filters: AnalyticsFilters }) {
  const [measure, setMeasure] = useState<keyof typeof fields>("Calls");
  const params = {
    metric: "models",
    started_after: filters.from,
    started_before: filters.to,
  } as const;
  const query = useQuery({
    queryKey: queryKeys.analytics.traces(filters.projectId, params),
    queryFn: () => getTraceAnalytics(params),
  });
  const items = (query.data ?? []).map((m) => ({
    name: m.model,
    value: m[fields[measure]],
  }));
  return (
    <section className="flex min-w-0 flex-col gap-2 border-engraved bg-surface px-4 py-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-sm text-text">Top models</h2>
        <Switcher
          label="Compare models by"
          options={["Calls", "Tokens"] as const}
          value={measure}
          onChange={setMeasure}
        />
      </div>
      <ChartState
        query={query}
        empty={!items.length ? "No model calls in this period" : undefined}
      >
        <ShareChart key={measure} label={measure} items={items} />
        <p className="text-caption text-text-muted">
          Share of {measure.toLowerCase()} across the{" "}
          {items.length === 10 ? "10 most called models" : "models shown"}
        </p>
      </ChartState>
    </section>
  );
}
