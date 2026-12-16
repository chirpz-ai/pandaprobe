"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { createPortal } from "react-dom";
import {
  queryOptions,
  useQueries,
  useQueryClient,
} from "@tanstack/react-query";
import { isAxiosError } from "axios";
import { Loader2 } from "lucide-react";
import { getTraceRun, getSessionRun } from "@/lib/api/evaluations";
import { EvaluationStatus } from "@/lib/api/enums";
import type { EvalRunResponse } from "@/lib/api/types";
import { queryKeys } from "@/lib/query/keys";
import { useProjectId } from "@/hooks/useNavigation";
import {
  CORNER_STACK_SLOT_ID,
  useToast,
} from "@/components/providers/ToastProvider";
import { Tooltip } from "@/components/ui/Tooltip";
import { cn } from "@/lib/utils/cn";

/**
 * Global registry of in-flight evaluation runs for the current project,
 * used to drive automatic background polling and cache invalidation so that
 * trace/session scores appear without a manual page refresh.
 *
 * Lives inside the project layout — registry resets when the user leaves the
 * project. Pending runs that predate a tab reload are not recovered; in that
 * case the user can either manually refresh the scores sidebar or wait for
 * the runs-list polling on an evaluation page to pick them up.
 */

type EvalMode = "trace" | "session";

type PendingRun = {
  runId: string;
  mode: EvalMode;
  targetIds: string[];
  registeredAt: number;
};

type RegisterInput = Omit<PendingRun, "registeredAt">;

type EvalRunTrackerContextValue = {
  pending: PendingRun[];
  register: (run: RegisterInput) => void;
  unregister: (runId: string) => void;
};

const EvalRunTrackerContext = createContext<EvalRunTrackerContextValue | null>(
  null,
);

const TERMINAL_STATES: ReadonlySet<string> = new Set([
  EvaluationStatus.COMPLETED,
  EvaluationStatus.FAILED,
]);

const POLL_INTERVAL_MS = 3000;
const RETRY_INTERVAL_MS = 10_000;
const MAX_POLL_DURATION_MS = 15 * 60 * 1000;

function isPermanentPollError(error: unknown): boolean {
  const status = isAxiosError(error) ? error.response?.status : undefined;
  return (
    status !== undefined &&
    status >= 400 &&
    status < 500 &&
    status !== 408 &&
    status !== 429
  );
}

function pollRetryDelay(error: unknown): number {
  const retryAfter = isAxiosError(error)
    ? error.response?.headers?.["retry-after"]
    : undefined;
  if (typeof retryAfter !== "string") return RETRY_INTERVAL_MS;

  const delay = /^\d+$/.test(retryAfter)
    ? Number(retryAfter) * 1000
    : Date.parse(retryAfter) - Date.now();
  return Number.isFinite(delay)
    ? Math.max(RETRY_INTERVAL_MS, Math.min(delay, MAX_POLL_DURATION_MS))
    : RETRY_INTERVAL_MS;
}

export function EvalRunTrackerProvider({ children }: { children: ReactNode }) {
  const [pending, setPending] = useState<PendingRun[]>([]);

  const register = useCallback((run: RegisterInput) => {
    setPending((prev) => {
      if (prev.some((p) => p.runId === run.runId)) return prev;
      return [...prev, { ...run, registeredAt: performance.now() }];
    });
  }, []);

  const unregister = useCallback((runId: string) => {
    setPending((prev) => prev.filter((p) => p.runId !== runId));
  }, []);

  const value = useMemo<EvalRunTrackerContextValue>(
    () => ({ pending, register, unregister }),
    [pending, register, unregister],
  );

  return (
    <EvalRunTrackerContext.Provider value={value}>
      {children}
      <EvalRunPoller />
    </EvalRunTrackerContext.Provider>
  );
}

export function useEvalRunTracker(): EvalRunTrackerContextValue | null {
  return useContext(EvalRunTrackerContext);
}

export function useHasPendingEvalForTarget(
  mode: EvalMode,
  targetId: string | null | undefined,
): boolean {
  const tracker = useContext(EvalRunTrackerContext);
  const pending = tracker?.pending;
  return useMemo(() => {
    if (!targetId || !pending) return false;
    return pending.some(
      (p) => p.mode === mode && p.targetIds.includes(targetId),
    );
  }, [pending, mode, targetId]);
}

function EvalRunPoller() {
  const tracker = useContext(EvalRunTrackerContext);
  const queryClient = useQueryClient();
  const { toast } = useToast();
  const projectId = useProjectId() ?? "";
  const handledRuns = useRef(new WeakSet<PendingRun>());

  const trackerPending = tracker?.pending;
  const pending = useMemo(() => trackerPending ?? [], [trackerPending]);
  const unregister = tracker?.unregister;

  useEffect(() => {
    if (!unregister || pending.length === 0) return;
    const earliestDeadline = pending.reduce(
      (earliest, run) =>
        Math.min(earliest, run.registeredAt + MAX_POLL_DURATION_MS),
      Infinity,
    );
    const timer = setTimeout(
      () => {
        const now = performance.now();
        pending.forEach((p) => {
          if (
            now - p.registeredAt >= MAX_POLL_DURATION_MS &&
            !handledRuns.current.has(p)
          ) {
            handledRuns.current.add(p);
            unregister(p.runId);
            toast({
              title: "Evaluation tracking timed out",
              description: "Check Evaluation Runs for the latest status.",
            });
          }
        });
      },
      Math.max(0, Math.ceil(earliestDeadline - performance.now())),
    );
    return () => clearTimeout(timer);
  }, [pending, unregister, toast]);

  const results = useQueries({
    queries: pending.map((p) =>
      queryOptions({
        queryKey: queryKeys.evaluations.runStatus(projectId, p.mode, p.runId),
        queryFn: ({ signal }) =>
          p.mode === "trace"
            ? getTraceRun(p.runId, signal)
            : getSessionRun(p.runId, signal),
        refetchInterval: ({ state: { data, error } }) => {
          if (data && TERMINAL_STATES.has(data.status)) return false;
          if (isPermanentPollError(error)) return false;
          return error ? pollRetryDelay(error) : POLL_INTERVAL_MS;
        },
        // The poll interval owns retries and respects the upstream retry delay.
        retry: false,
        refetchOnWindowFocus: false,
        refetchOnReconnect: false,
        refetchIntervalInBackground: false,
        staleTime: 0,
        gcTime: 0,
      }),
    ),
  });

  useEffect(() => {
    if (!unregister) return;
    results.forEach((r, idx) => {
      const p = pending[idx];
      if (!p || handledRuns.current.has(p)) return;

      if (isPermanentPollError(r.error)) {
        handledRuns.current.add(p);
        unregister(p.runId);
        toast({
          title: "Could not track evaluation",
          description: "Check Evaluation Runs for the latest status.",
        });
        return;
      }

      const run = r.data;
      if (!run || !TERMINAL_STATES.has(run.status)) return;
      handledRuns.current.add(p);

      p.targetIds.forEach((targetId) => {
        const scoresKey =
          p.mode === "trace"
            ? [...queryKeys.traces.detail(targetId), "scores"]
            : [...queryKeys.sessions.detail(targetId), "scores"];
        queryClient.invalidateQueries({ queryKey: scoresKey });
      });

      if (projectId) {
        const runsKey =
          p.mode === "trace"
            ? queryKeys.evaluations.traceRuns.all(projectId)
            : queryKeys.evaluations.sessionRuns.all(projectId);
        const scoresKey =
          p.mode === "trace"
            ? queryKeys.evaluations.traceScores.all(projectId)
            : queryKeys.evaluations.sessionScores.all(projectId);
        queryClient.invalidateQueries({ queryKey: runsKey });
        queryClient.invalidateQueries({ queryKey: scoresKey });
      }

      showCompletionToast(toast, run);
      unregister(p.runId);
    });
  }, [results, pending, queryClient, unregister, projectId, toast]);

  if (pending.length === 0) return null;

  return <PendingRunsPill pending={pending} results={results} />;
}

function showCompletionToast(
  toast: ReturnType<typeof useToast>["toast"],
  run: EvalRunResponse,
) {
  const runLabel = run.name ? `'${run.name}'` : null;

  if (run.status === EvaluationStatus.FAILED) {
    const desc = [runLabel, run.error_message ?? "Something went wrong"]
      .filter(Boolean)
      .join(" · ");
    toast({
      title: "Evaluation failed",
      description: desc || undefined,
      variant: "error",
    });
    return;
  }

  if (run.status === EvaluationStatus.COMPLETED) {
    const parts: string[] = [];
    if (runLabel) parts.push(runLabel);
    const targetWord = run.evaluated_count === 1 ? "target" : "targets";
    parts.push(`${run.evaluated_count} ${targetWord} processed`);
    if (run.failed_count > 0) {
      const failureWord = run.failed_count === 1 ? "failure" : "failures";
      parts.push(`${run.failed_count} metric ${failureWord}`);
    }
    toast({
      title:
        run.failed_count > 0
          ? "Evaluation completed with metric failures"
          : "Evaluation complete",
      description: parts.join(" · "),
      variant: run.failed_count > 0 ? "default" : "success",
    });
  }
}

type PollResult = {
  data?: EvalRunResponse;
  error: unknown;
};

type PendingRunItem = {
  pending: PendingRun;
  data?: EvalRunResponse;
  retrying: boolean;
};

function PendingRunsPill({
  pending,
  results,
}: {
  pending: PendingRun[];
  results: PollResult[];
}) {
  const [portalTarget] = useState<HTMLElement | null>(() => {
    if (typeof document === "undefined") return null;
    return document.getElementById(CORNER_STACK_SLOT_ID);
  });

  const items = pending.map((p, idx) => ({
    pending: p,
    data: results[idx]?.data,
    retrying: Boolean(results[idx]?.error),
  }));

  const single = items.length === 1 ? items[0] : null;

  const summary = single
    ? formatSingleSummary(single)
    : `Tracking ${items.length} evaluations`;

  if (!portalTarget) return null;

  return createPortal(
    <Tooltip content={<PendingTooltipContent items={items} />} side="top">
      <div
        className={cn(
          "inline-flex items-center gap-2",
          "border border-info/40 bg-surface/95 px-3 py-2",
          "shadow-lg shadow-black/20 backdrop-blur-sm",
          "text-xs font-mono text-text",
        )}
      >
        <Loader2 className="h-3.5 w-3.5 animate-spin text-info" />
        <span role="status" className="truncate max-w-[280px]">
          {summary}
        </span>
      </div>
    </Tooltip>,
    portalTarget,
  );
}

function formatSingleSummary(item: PendingRunItem): string {
  const name = item.data?.name ?? null;
  const label = name ? `'${truncate(name, 28)}'` : "evaluation";
  const status = item.retrying
    ? `Retrying status for ${label}`
    : item.data?.status === EvaluationStatus.RUNNING
      ? `Running ${label}`
      : `Queued ${label}`;
  const progress = formatProgress(item.data);
  return progress ? `${status} · ${progress}` : status;
}

function formatProgress(run: EvalRunResponse | undefined): string | null {
  if (!run) return null;
  const total = run.total_targets ?? 0;
  if (total <= 0) return null;
  // Failed metrics belong to targets already counted in evaluated_count.
  const done = run.evaluated_count ?? 0;
  return `${done}/${total}`;
}

function PendingTooltipContent({ items }: { items: PendingRunItem[] }) {
  return (
    <div className="space-y-1.5 min-w-[220px] max-w-[320px] max-h-[240px] overflow-y-auto py-0.5">
      {items.map((item) => {
        const name = item.data?.name ?? null;
        const progress = formatProgress(item.data);
        const status = item.retrying
          ? "Retrying status"
          : (item.data?.status?.toLowerCase() ?? "queued");
        return (
          <div key={item.pending.runId} className="text-caption font-mono">
            <div className="text-text truncate">
              {name ?? `${item.pending.mode} evaluation`}
            </div>
            <div className="text-text-muted">
              <span className="capitalize">{status}</span>
              {progress && <span> · {progress}</span>}
              {item.data && item.data.failed_count > 0 && (
                <span className="text-error">
                  {" "}
                  · {item.data.failed_count} metric{" "}
                  {item.data.failed_count === 1 ? "failure" : "failures"}
                </span>
              )}
            </div>
          </div>
        );
      })}
    </div>
  );
}

function truncate(s: string, max: number): string {
  if (s.length <= max) return s;
  return `${s.slice(0, max - 1)}…`;
}
