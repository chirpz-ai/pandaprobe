"use client";

import { useId, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ChevronLeft, ChevronRight } from "lucide-react";
import { ValueBar } from "@/components/charts/ValueBar";
import { Button } from "@/components/ui/Button";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/Select";
import {
  getSessionScoreComparison,
  getSessionScoreSummary,
} from "@/lib/api/evaluations";
import { queryKeys } from "@/lib/query/keys";
import type { ScoreSummaryItem } from "@/lib/api/types";
import { formatNumber } from "@/lib/utils/format";
import { cn } from "@/lib/utils/cn";
import { ChartState, EvaluationTime, Switcher } from "./controls";
import { scoreText } from "./ScoreCharts";
import { SessionHistory } from "./SessionHistory";

const limit = 6;
const orderOptions = ["Lowest first", "Highest first"] as const;
type Order = (typeof orderOptions)[number];
const grid =
  "grid grid-cols-[minmax(0,1.2fr)_minmax(0,1fr)_3rem] items-center gap-x-3 px-4 @lg:grid-cols-[minmax(0,1.2fr)_minmax(0,1fr)_3rem_9.5rem]";

function RankedSessions({
  projectId,
  summary,
  order,
  setOrder,
}: {
  projectId: string;
  summary: ScoreSummaryItem;
  order: Order;
  setOrder: (value: Order) => void;
}) {
  const historyId = useId();
  const metric = summary.metric_name;
  const [offset, setOffset] = useState(0);
  const [selected, setSelected] = useState<string>();
  const params = {
    metric_name: metric,
    limit,
    offset,
    sort_order: order === "Lowest first" ? "asc" : "desc",
  };
  const query = useQuery({
    queryKey: queryKeys.analytics.scores(projectId, {
      scope: "Sessions",
      view: "comparison",
      ...params,
    }),
    queryFn: () => getSessionScoreComparison(params),
  });
  const items = query.data?.items ?? [];
  const total = query.data?.total ?? 0;
  const sessionId = selected ?? items[0]?.session_id;
  const values = items.map((row) => row.score ?? 0);
  const min = Math.min(0, summary.min_score ?? 0, ...values);
  const max = Math.max(1, summary.max_score ?? 1, ...values);
  const goTo = (start: number) => {
    setOffset(start);
    setSelected(undefined);
  };
  return (
    <div className="grid grid-cols-1 gap-3 xl:grid-cols-[3fr_2fr]">
      <section
        aria-label="Session comparison"
        className="@container flex min-h-72 min-w-0 flex-col gap-3 border-engraved bg-surface py-3"
      >
        <div className="flex flex-wrap items-center justify-between gap-2 px-4">
          <h3 className="text-sm text-text">Session comparison</h3>
          <Switcher
            label="Rank sessions"
            options={orderOptions}
            value={order}
            onChange={setOrder}
          />
        </div>
        <ChartState
          query={query}
          empty={
            !items.length
              ? "No successful numeric scores for this metric"
              : undefined
          }
        >
          <div>
            <div
              aria-hidden="true"
              className={cn(grid, "pb-1 text-caption text-text-muted")}
            >
              <span>Select a session</span>
              <span>Latest successful score</span>
              <span />
              <span className="hidden text-right @lg:block">Evaluated</span>
            </div>
            {items.map((item) => (
              <button
                type="button"
                key={item.session_id}
                aria-pressed={item.session_id === sessionId}
                aria-controls={historyId}
                title={
                  item.session_id +
                  (item.eval_run_id ? " · Run " + item.eval_run_id : "")
                }
                onClick={() => setSelected(item.session_id)}
                className={cn(
                  grid,
                  "relative w-full py-1.5 text-left text-xs text-text-dim hover:bg-surface-hi hover:text-primary focus-visible:outline-offset-[-2px]",
                  sessionId === item.session_id &&
                    "bg-brand-blue/10 text-primary before:absolute before:inset-y-0 before:w-0.5 before:bg-brand-blue hover:bg-brand-blue/15",
                )}
              >
                <span className="truncate">{item.session_id}</span>
                <ValueBar min={min} max={max} value={item.score} />
                <span className="text-right text-text">
                  {scoreText(item.score)}
                </span>
                <span className="col-span-full text-caption text-text-muted @lg:col-span-1 @lg:text-right">
                  <EvaluationTime value={item.evaluated_at} />
                </span>
              </button>
            ))}
          </div>
        </ChartState>
        {(total > 0 || offset > 0) && (
          <div className="mt-auto flex h-7 items-center justify-between gap-2 px-4 text-caption text-text-muted">
            <span>
              {total
                ? `${formatNumber(offset + 1)}–${formatNumber(offset + items.length)} of ${formatNumber(total)}`
                : "—"}{" "}
              sessions
            </span>
            {(total > limit || offset > 0) && (
              <div className="flex items-center gap-1">
                <Button
                  size="sm"
                  variant="ghost"
                  className="px-2"
                  aria-label="Previous sessions"
                  disabled={!offset || query.isPending}
                  onClick={() => goTo(offset - limit)}
                >
                  <ChevronLeft className="size-4" />
                </Button>
                <Button
                  size="sm"
                  variant="ghost"
                  className="px-2"
                  aria-label="Next sessions"
                  disabled={offset + limit >= total || query.isPending}
                  onClick={() => goTo(offset + limit)}
                >
                  <ChevronRight className="size-4" />
                </Button>
              </div>
            )}
          </div>
        )}
      </section>
      <SessionHistory
        id={historyId}
        projectId={projectId}
        metric={metric}
        sessionId={sessionId}
        onSelect={setSelected}
      />
    </div>
  );
}

export function SessionComparison({ projectId }: { projectId: string }) {
  const [order, setOrder] = useState<Order>("Lowest first");
  // Both APIs are all-time. Discover metrics separately so an empty dashboard
  // interval doesn't hide sessions with scores outside that interval.
  const metrics = useQuery({
    queryKey: queryKeys.analytics.scores(projectId, {
      scope: "Sessions",
      view: "summary",
    }),
    queryFn: () => getSessionScoreSummary(),
  });
  const [selected, setSelected] = useState<string>();
  const options = [...(metrics.data ?? [])].sort(
    (a, b) =>
      b.success_count - a.success_count ||
      a.metric_name.localeCompare(b.metric_name),
  );
  const metric =
    options.find((s) => s.metric_name === selected) ??
    options.find((s) => s.avg_score != null) ??
    options[0];
  return (
    <section
      className="grid min-w-0 grid-cols-1 gap-3 pt-2"
      aria-label="All-time session scores"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-sm text-primary">Session scores · All time</h2>
        {metric && (
          <Select value={metric.metric_name} onValueChange={setSelected}>
            <SelectTrigger
              aria-label="Session comparison metric"
              className="h-[30px] w-auto max-w-full gap-2 px-2 text-xs [&>span]:truncate"
            >
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {options.map((s) => (
                <SelectItem key={s.metric_name} value={s.metric_name}>
                  {s.metric_name}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        )}
      </div>
      <ChartState
        query={metrics}
        empty={!metric ? "No session scores yet" : undefined}
      >
        {metric && (
          <RankedSessions
            key={order + metric.metric_name}
            projectId={projectId}
            summary={metric}
            order={order}
            setOrder={setOrder}
          />
        )}
      </ChartState>
    </section>
  );
}
