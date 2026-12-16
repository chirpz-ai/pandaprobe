"use client";

import { useState } from "react";
import { format, subDays } from "date-fns";
import { useProject } from "@/components/providers/ProjectProvider";
import { useDocumentTitle } from "@/hooks/useDocumentTitle";
import { AnalyticsGranularity } from "@/lib/api/enums";
import { EmptyState } from "@/components/common/EmptyState";
import { DateTimePicker } from "@/components/common/DateTimePicker";
import {
  Select,
  SelectTrigger,
  SelectContent,
  SelectItem,
  SelectValue,
} from "@/components/ui/Select";
import {
  SessionActivity,
  TraceActivity,
} from "@/components/features/analytics/Activity";
import {
  TraceInsights,
  SessionInsights,
} from "@/components/features/analytics/ActivityInsights";
import { TopModels } from "@/components/features/analytics/TopModels";
import { ScoreSummary } from "@/components/features/analytics/ScoreSummary";
import { SessionComparison } from "@/components/features/analytics/SessionComparison";
import { type Scope, Switcher } from "@/components/features/analytics/controls";

const presets = ["24h", "7d", "30d", "90d"] as const;
type Preset = (typeof presets)[number];

function lastPeriod(preset: Preset) {
  const end = new Date();
  const start =
    preset === "24h"
      ? new Date(end.getTime() - 86_400_000)
      : subDays(end, parseInt(preset));
  const local = "yyyy-MM-dd'T'HH:mm";
  return { start: format(start, local), end: format(end, local) };
}

export default function AnalyticsPage() {
  const { currentProject } = useProject();
  useDocumentTitle("Analytics");
  const [scope, setScope] = useState<Scope>("Traces");
  const [preset, setPreset] = useState<Preset | undefined>("30d");
  const [range, setRange] = useState(() => lastPeriod("30d"));
  const [interval, setIntervalSize] = useState<AnalyticsGranularity>("day");

  if (!currentProject)
    return (
      <EmptyState
        title="Select a project"
        description="Choose a project to view analytics."
      />
    );

  const filters = {
    projectId: currentProject.id,
    from: new Date(range.start).toISOString(),
    to: new Date(range.end).toISOString(),
    interval,
  };

  return (
    // Keep absolutely positioned screen-reader labels inside the scrolling content.
    <div className="relative grid grid-cols-1 gap-3 animate-fade-in font-mono">
      <div className="flex flex-wrap items-center gap-3">
        <h1 className="text-lg text-primary">Analytics</h1>
        <div className="ml-auto flex flex-wrap items-center gap-2">
          <Switcher
            label="Analytics scope"
            options={["Traces", "Sessions"] as const}
            value={scope}
            onChange={setScope}
          />
          <Switcher
            label="Date range"
            options={presets}
            value={preset}
            onChange={(option) => {
              setPreset(option);
              setRange(lastPeriod(option));
              setIntervalSize(
                option === "24h" ? "hour" : option === "90d" ? "week" : "day",
              );
            }}
          />
          {(["start", "end"] as const).map((key) => (
            <div key={key} className="flex items-center gap-2">
              {key === "start" && (
                <span className="mx-1 text-caption text-text-muted">or</span>
              )}
              <span className="text-caption text-text-muted">
                {key === "start" ? "From" : "To"}
              </span>
              <DateTimePicker
                className="h-[30px] px-2"
                value={range[key]}
                onChange={(v) => {
                  setPreset(undefined);
                  setRange({ ...range, [key]: v });
                }}
              />
            </div>
          ))}
          <Select
            value={interval}
            onValueChange={(v) => setIntervalSize(v as AnalyticsGranularity)}
          >
            <SelectTrigger
              aria-label="Time interval"
              className="h-[30px] w-24 px-2 text-xs"
            >
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {Object.values(AnalyticsGranularity).map((v) => (
                <SelectItem key={v} value={v}>
                  Per {v}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
      </div>
      {filters.from >= filters.to ? (
        <p role="alert" className="text-xs text-text-dim">
          Choose an end date after the start date.
        </p>
      ) : (
        <>
          {scope === "Traces" ? (
            <div className="grid grid-cols-1 gap-3 xl:grid-cols-[3fr_2fr] xl:grid-rows-1">
              <TraceActivity filters={filters} />
              <TopModels filters={filters} />
            </div>
          ) : (
            <SessionActivity filters={filters} />
          )}
          <ScoreSummary
            key={scope + filters.projectId}
            scope={scope}
            filters={filters}
          />
          {scope === "Traces" ? (
            <TraceInsights filters={filters} />
          ) : (
            <SessionInsights filters={filters} />
          )}
        </>
      )}
      {scope === "Sessions" && (
        <SessionComparison
          key={filters.projectId}
          projectId={filters.projectId}
        />
      )}
    </div>
  );
}
