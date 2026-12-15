import type { ReactNode } from "react";
import { format } from "date-fns";
import { type UseQueryResult } from "@tanstack/react-query";
import { Spinner } from "@/components/ui/Spinner";
import { cn } from "@/lib/utils/cn";
import { extractErrorMessage } from "@/lib/api/client";
import type { AnalyticsGranularity } from "@/lib/api/enums";

export interface AnalyticsFilters {
  projectId: string;
  from: string;
  to: string;
  interval: AnalyticsGranularity;
}

export type Scope = "Traces" | "Sessions";

export function EvaluationTime({ value }: { value: string | null }) {
  if (!value) return <>—</>;
  const date = new Date(value);
  return (
    <time
      dateTime={value}
      title={date.toLocaleString()}
      className="whitespace-nowrap"
    >
      {format(date, "MMM d, yyyy HH:mm")}
    </time>
  );
}

export function Switcher<T extends string>({
  label,
  options,
  value,
  onChange,
}: {
  label: string;
  options: readonly T[];
  value?: T;
  onChange: (option: T) => void;
}) {
  return (
    <div
      role="group"
      aria-label={label}
      className="inline-flex shrink-0 items-center border border-border bg-bg p-0.5 text-xs"
    >
      {options.map((option) => (
        <button
          key={option}
          type="button"
          aria-pressed={option === value}
          onClick={() => onChange(option)}
          className={cn(
            "px-2.5 py-1 text-text-muted transition-colors hover:text-primary focus-visible:outline-text-dim",
            option === value && "bg-surface-hi text-primary",
          )}
        >
          {option}
        </button>
      ))}
    </div>
  );
}

export type QueryState = Pick<
  UseQueryResult,
  "isPending" | "error" | "refetch"
>;

// A chart using several payloads needs them all before it can compare values.
export function comparisonState(queries: QueryState[]) {
  return (
    queries.find((q) => q.error) ??
    queries.find((q) => q.isPending) ??
    queries[0]
  );
}

export function ChartState({
  query,
  empty,
  children,
}: {
  query: QueryState;
  empty?: string;
  children: ReactNode;
}) {
  if (!query.isPending && !query.error && !empty) return children;
  return (
    <div className="flex min-h-28 flex-1 items-center justify-center gap-2 px-3 text-center text-xs text-text-muted">
      {query.isPending ? (
        <Spinner />
      ) : query.error ? (
        <div role="alert">
          {extractErrorMessage(query.error)}{" "}
          <button
            className="underline text-text"
            onClick={() => query.refetch()}
          >
            Retry
          </button>
        </div>
      ) : (
        empty
      )}
    </div>
  );
}
