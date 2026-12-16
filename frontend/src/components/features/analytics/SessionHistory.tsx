import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Search, X } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { Input } from "@/components/ui/Input";
import { SeriesChart } from "@/components/charts/SeriesChart";
import { getSessionScoreHistory } from "@/lib/api/evaluations";
import { queryKeys } from "@/lib/query/keys";
import { formatDateTime, formatNumber } from "@/lib/utils/format";
import { ChartState, EvaluationTime, Switcher } from "./controls";
import { scoreText } from "./ScoreCharts";

const limit = 200;
const views = ["Score", "Change"] as const;
const signedScore = (value: number) => {
  const rounded = +value.toFixed(2);
  return (rounded > 0 ? "+" : "") + scoreText(rounded);
};

function HistoryChart({
  projectId,
  sessionId,
  metric,
}: {
  projectId: string;
  sessionId: string;
  metric: string;
}) {
  const [view, setView] = useState<(typeof views)[number]>("Score");
  const params = { metric_name: metric, limit };
  const query = useQuery({
    queryKey: queryKeys.analytics.scores(projectId, {
      scope: "Sessions",
      view: "history",
      sessionId,
      ...params,
    }),
    queryFn: () => getSessionScoreHistory(sessionId, params),
  });
  const events = query.data ?? [];
  // Evaluation order keeps repeated runs at the same timestamp distinct.
  // Failed attempts are gaps in the series, never a score of zero.
  const scores = events.map((e) => (e.status === "SUCCESS" ? e.score : null));
  const measured = scores.filter((s) => s != null);
  const first = measured[0];
  const last = measured.at(-1);
  const showChange = measured.length > 1 && view === "Change";
  const changes = scores.map((score) => (score == null ? null : score - first));
  const extent = Math.max(0.01, ...changes.map((n) => Math.abs(n ?? 0)));
  const points = events.map((event, index) => ({
    index,
    values: [showChange ? changes[index] : scores[index]],
    detail: event.status + (event.eval_run_id ? " · " + event.eval_run_id : ""),
  }));
  const scale = {
    size: events.length,
    tick: (index: number) => "#" + (index + 1),
    label: (index: number) =>
      "Evaluation " +
      (index + 1) +
      " · " +
      formatDateTime(events[index]?.created_at),
  };
  return (
    <ChartState
      query={query}
      empty={
        !events.length
          ? "No numeric evaluation history for this session and metric"
          : undefined
      }
    >
      {measured.length > 1 && last != null && (
        <div className="flex flex-wrap items-center justify-between gap-2">
          <Switcher
            label="Session history view"
            options={views}
            value={view}
            onChange={setView}
          />
          <span
            className="text-caption text-text-dim"
            title="First to last successful score shown"
          >
            {scoreText(first)} → {scoreText(last)}{" "}
            <span className="text-primary">({signedScore(last - first)})</span>
          </span>
        </div>
      )}
      {measured.length ? (
        <SeriesChart
          title={showChange ? "Session score change" : "Session score history"}
          data={points}
          series={
            showChange
              ? [{ name: "Change", color: "text-brand-blue" }]
              : [{ name: "Score", color: "text-brand-yellow" }]
          }
          scale={scale}
          variant="line"
          height={146}
          format={showChange ? signedScore : scoreText}
          domain={showChange ? [-extent, extent] : [0, 1]}
        />
      ) : (
        <p className="m-auto text-xs text-text-muted">
          No successful numeric scores
        </p>
      )}
      {showChange && (
        <span className="text-caption text-text-muted">
          Change from the first successful score shown
        </span>
      )}
      <details className="text-caption text-text-dim">
        <summary className="cursor-pointer py-1 hover:text-primary">
          {events.length === limit ? "First " : ""}
          {formatNumber(events.length)}{" "}
          {events.length === 1 ? "evaluation" : "evaluations"}
          {events.length === 1 && (
            <>
              {" "}
              · <EvaluationTime value={events[0].created_at} />
            </>
          )}
        </summary>
        <ol className="mt-1 max-h-44 overflow-y-auto">
          {events.map((event, i) => (
            <li key={i} className="border-t border-divider py-2 pr-2">
              <div className="flex flex-wrap items-center gap-x-2">
                <span>#{i + 1}</span>
                <EvaluationTime value={event.created_at} />
                <span>{event.status}</span>
                <span className="ml-auto text-text">
                  {scoreText(scores[i])}
                </span>
              </div>
              {event.eval_run_id && (
                <p className="wrap-anywhere text-text-muted">
                  Run {event.eval_run_id}
                </p>
              )}
            </li>
          ))}
        </ol>
      </details>
    </ChartState>
  );
}

export function SessionHistory({
  id,
  projectId,
  metric,
  sessionId,
  onSelect,
}: {
  id: string;
  projectId: string;
  metric: string;
  sessionId?: string;
  onSelect: (sessionId: string) => void;
}) {
  const [searching, setSearching] = useState(false);
  return (
    <section
      aria-label="Session score history"
      id={id}
      className="flex min-h-72 min-w-0 flex-col gap-3 border-engraved bg-surface px-4 py-3"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-sm text-text">Score history</h3>
        <Button
          type="button"
          size="sm"
          variant="ghost"
          className="gap-1.5 px-1 text-caption"
          aria-expanded={searching}
          onClick={() => setSearching(!searching)}
        >
          {searching ? (
            <X aria-hidden="true" className="size-3.5" />
          ) : (
            <Search aria-hidden="true" className="size-3.5" />
          )}
          {searching ? "Cancel" : "Find by session ID"}
        </Button>
      </div>
      {searching && (
        <form
          className="flex gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            const value = String(
              new FormData(e.currentTarget).get("session") ?? "",
            ).trim();
            if (!value) return;
            onSelect(value);
            setSearching(false);
          }}
        >
          <Input
            name="session"
            aria-label="Session ID"
            placeholder="Exact session ID"
            required
            autoFocus
            className="h-7 min-w-0 text-xs"
          />
          <Button type="submit" size="sm" variant="secondary">
            Show
          </Button>
        </form>
      )}
      {sessionId ? (
        <>
          <div
            aria-live="polite"
            className="flex min-w-0 flex-wrap justify-between gap-2 text-xs text-text-dim"
          >
            <span className="truncate text-text" title={sessionId}>
              {sessionId}
            </span>
            <span className="wrap-anywhere">{metric}</span>
          </div>
          <HistoryChart
            key={sessionId}
            projectId={projectId}
            metric={metric}
            sessionId={sessionId}
          />
        </>
      ) : (
        <div className="m-auto text-xs text-text-muted">
          Choose a session or enter its ID
        </div>
      )}
    </section>
  );
}
