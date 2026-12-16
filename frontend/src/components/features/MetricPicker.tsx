"use client";

import { useId, useRef, useState } from "react";
import { ChevronDown, Search, SearchX, X } from "lucide-react";
import { groupMetrics } from "@/components/config/metric-families";
import { Badge } from "@/components/ui/Badge";
import { Button } from "@/components/ui/Button";
import { Input } from "@/components/ui/Input";
import { extractErrorMessage } from "@/lib/api/client";
import type { MetricSummary } from "@/lib/api/types";
import { cn } from "@/lib/utils/cn";

interface MetricPickerProps {
  metrics: MetricSummary[];
  loading: boolean;
  error: Error | null;
  selected: Set<string>;
  onChange: (selected: Set<string>) => void;
  disabled: boolean;
}

export function MetricPicker({
  metrics,
  loading,
  error,
  selected,
  onChange,
  disabled,
}: MetricPickerProps) {
  const [search, setSearch] = useState("");
  const [collapsed, setCollapsed] = useState<string[]>([]);
  const input = useRef<HTMLInputElement>(null);
  const query = search.trim();
  const groups = groupMetrics(metrics, query);
  const matches = groups.reduce((sum, group) => sum + group.items.length, 0);
  const allCollapsed = groups.every((group) => collapsed.includes(group.label));

  function toggleFamily(label: string) {
    setCollapsed((current) =>
      current.includes(label)
        ? current.filter((item) => item !== label)
        : [...current, label],
    );
  }

  function clearSearch() {
    setSearch("");
    input.current?.focus();
  }

  function toggleMetric(name: string) {
    const next = new Set(selected);
    if (next.has(name)) next.delete(name);
    else next.add(name);
    onChange(next);
  }

  return (
    <fieldset className="min-w-0 p-4 font-mono text-xs" disabled={disabled}>
      <legend className="sr-only">Metrics (required)</legend>
      <div className="mb-1.5 flex items-center justify-between">
        <span aria-hidden="true">
          Metrics <span className="text-error">*</span>
        </span>
        <span className="text-caption text-text-muted" role="status">
          {selected.size}/{metrics.length} selected
        </span>
      </div>

      {loading ? (
        <p className="py-2 text-caption text-text-muted">Loading metrics…</p>
      ) : error ? (
        <p className="py-2 text-caption text-error">
          {extractErrorMessage(error)}
        </p>
      ) : metrics.length === 0 ? (
        <p className="py-2 text-caption text-text-muted">
          No metrics available
        </p>
      ) : (
        <div className="rounded-panel border border-border bg-bg/30">
          <div className="flex items-center gap-2 rounded-t-panel border-b border-border bg-surface px-2.5 focus-within:ring-1 focus-within:ring-border-hi">
            <Search className="size-3.5 shrink-0 text-text-muted" />
            <Input
              ref={input}
              type="search"
              aria-label="Search metrics"
              placeholder="Search metrics…"
              value={search}
              onChange={(event) => setSearch(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Escape" && search) {
                  event.preventDefault();
                  event.stopPropagation();
                  clearSearch();
                }
              }}
              className="h-9 min-w-0 flex-1 border-0 px-0 text-xs focus-visible:ring-0 [&::-webkit-search-cancel-button]:hidden"
            />
            {search ? (
              <>
                <span role="status" className="text-caption text-text-muted">
                  {matches} {matches === 1 ? "match" : "matches"}
                </span>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon"
                  className="-mr-1.5 size-7"
                  aria-label="Clear metric search"
                  onClick={clearSearch}
                >
                  <X className="size-3.5" />
                </Button>
              </>
            ) : (
              <button
                type="button"
                className="shrink-0 border-l border-border pl-2.5 text-caption text-text-dim hover:text-primary"
                onClick={() =>
                  setCollapsed(
                    allCollapsed ? [] : groups.map((group) => group.label),
                  )
                }
              >
                {allCollapsed ? "Expand all" : "Collapse all"}
              </button>
            )}
          </div>

          {/* Start each search at the first match, even after scrolling the catalog. */}
          <div
            key={query}
            className="max-h-[min(44vh,25rem)] divide-y divide-divider overflow-y-auto"
          >
            {groups.map((group) => (
              <MetricGroup
                key={group.label}
                group={group}
                collapsed={!query && collapsed.includes(group.label)}
                onToggleFamily={query ? undefined : toggleFamily}
                selected={selected}
                onToggleMetric={toggleMetric}
              />
            ))}
            {!matches && (
              <div className="flex flex-col items-center gap-2 py-6">
                <SearchX className="size-5 text-text-muted" />
                <p>No matching metrics</p>
                <Button
                  variant="secondary"
                  size="sm"
                  type="button"
                  onClick={clearSearch}
                >
                  Clear search
                </Button>
              </div>
            )}
          </div>

          {selected.size > 0 && (
            <div className="flex max-h-24 flex-wrap gap-1.5 overflow-y-auto border-t border-border bg-surface p-2">
              {[...selected].map((name) => (
                <button
                  key={name}
                  type="button"
                  aria-label={`Remove ${name}`}
                  onClick={() => toggleMetric(name)}
                  className="flex max-w-full items-center gap-1.5 rounded-panel border border-border bg-surface-hi px-1.5 py-0.5 text-caption hover:border-border-hi hover:text-primary"
                >
                  <span className="truncate">{name}</span>
                  <X className="size-3 shrink-0 text-text-dim" />
                </button>
              ))}
            </div>
          )}
        </div>
      )}
    </fieldset>
  );
}

function MetricGroup({
  group: { label, icon: Icon, color, items },
  collapsed,
  onToggleFamily,
  selected,
  onToggleMetric,
}: {
  group: ReturnType<typeof groupMetrics>[number];
  collapsed: boolean;
  onToggleFamily?: (label: string) => void;
  selected: Set<string>;
  onToggleMetric: (name: string) => void;
}) {
  const count = items.filter((metric) => selected.has(metric.name)).length;
  const heading = (
    <>
      <Icon className={cn("size-3.5 shrink-0", color)} />
      <span className="font-medium text-accent">{label}</span>
      <Badge className="px-1 py-0 text-caption">
        {items.length}
        <span className="sr-only">
          {items.length === 1 ? " metric" : " metrics"}
        </span>
      </Badge>
    </>
  );

  return (
    <section aria-label={label}>
      <h3 className="sticky top-0 z-10 bg-surface-hi">
        {onToggleFamily ? (
          <button
            type="button"
            aria-expanded={!collapsed}
            onClick={() => onToggleFamily(label)}
            className="flex w-full items-center gap-2 px-2.5 py-2 text-left hover:bg-border/50 focus-visible:-outline-offset-2 max-[420px]:gap-1"
          >
            {heading}
            <span className="ml-auto shrink-0 text-caption text-span-trace">
              {count > 0 && `${count} selected`}
            </span>
            <ChevronDown
              className={cn(
                "size-3.5 shrink-0 text-text-muted transition-transform",
                collapsed && "-rotate-90",
              )}
            />
          </button>
        ) : (
          <span className="flex items-center gap-2 px-2.5 py-2">{heading}</span>
        )}
      </h3>
      {!collapsed &&
        items.map((metric) => (
          <MetricOption
            key={metric.name}
            metric={metric}
            checked={selected.has(metric.name)}
            onToggle={onToggleMetric}
          />
        ))}
    </section>
  );
}

function MetricOption({
  metric,
  checked,
  onToggle,
}: {
  metric: MetricSummary;
  checked: boolean;
  onToggle: (name: string) => void;
}) {
  const descriptionId = useId();
  return (
    <label
      className={cn(
        "flex cursor-pointer items-start gap-2 px-2.5 py-1.5 hover:bg-surface-hi",
        checked && "bg-span-trace/5",
      )}
    >
      <input
        type="checkbox"
        checked={checked}
        onChange={() => onToggle(metric.name)}
        aria-label={metric.name}
        aria-describedby={metric.description ? descriptionId : undefined}
        className="mt-px scroll-mt-14"
      />
      <span className="min-w-0 wrap-anywhere">
        <span className={checked ? "text-span-trace" : "text-text"}>
          {metric.name}
        </span>
        {metric.description && (
          <span
            id={descriptionId}
            className="mt-0.5 block text-caption text-text-muted"
          >
            {metric.description}
          </span>
        )}
      </span>
    </label>
  );
}
