"use client";

import { use, useState } from "react";
import { useRouter } from "next/navigation";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { getSession, deleteSession } from "@/lib/api/sessions";
import { getSessionScoresBySessionId } from "@/lib/api/evaluations";
import { queryKeys } from "@/lib/query/keys";
import { TraceTable } from "@/components/features/TraceTable";
import { TraceSessionHeader } from "@/components/features/TraceSessionHeader";
import { ScoresSidebar } from "@/components/features/ScoresSidebar";
import { EvaluationSidebar } from "@/components/features/EvaluationSidebar";
import { useHasPendingEvalForTarget } from "@/components/providers/EvalRunTrackerProvider";
import { Pagination } from "@/components/common/Pagination";
import { LoadingState } from "@/components/common/LoadingState";
import { ErrorState } from "@/components/common/ErrorState";
import { ConfirmDialog } from "@/components/common/ConfirmDialog";
import { useToast } from "@/components/providers/ToastProvider";
import { useDocumentTitle } from "@/hooks/useDocumentTitle";
import { useOrgId, useProjectPath, useProjectId } from "@/hooks/useNavigation";
import { extractErrorMessage } from "@/lib/api/client";
import { useUrlState } from "@/hooks/useUrlState";

const URL_CONFIG = {
  page: { default: "1" },
  limit: { default: "50" },
} as const;

export default function SessionDetailPage({
  params,
}: {
  params: Promise<{ sessionId: string }>;
}) {
  const { sessionId: sessionPathId } = use(params);
  const router = useRouter();
  const queryClient = useQueryClient();
  const { toast } = useToast();
  const projectPath = useProjectPath();
  const projectId = useProjectId() ?? "";
  const expectedScope = { org: useOrgId(), project: projectId };

  useDocumentTitle("Session Detail");

  const [confirmDelete, setConfirmDelete] = useState(false);
  const [scoresOpen, setScoresOpen] = useState(false);
  const [runEvalOpen, setRunEvalOpen] = useState(false);

  const { page, limit, offset, setPage, totalPages, set } =
    useUrlState(URL_CONFIG);

  const {
    data: session,
    isPending,
    error,
  } = useQuery({
    queryKey: [
      ...queryKeys.sessions.detail(projectId, sessionPathId),
      { limit, offset },
    ],
    queryFn: ({ signal }) =>
      getSession(sessionPathId, { limit, offset }, { expectedScope, signal }),
  });

  const sessionId = session?.session_id ?? sessionPathId;
  const hasPendingEval = useHasPendingEvalForTarget("session", sessionId);

  const scoresQuery = useQuery({
    queryKey: queryKeys.sessions.scores(projectId, sessionId),
    queryFn: ({ signal }) =>
      getSessionScoresBySessionId(sessionPathId, {
        expectedScope,
        signal,
      }).catch(() => []),
    enabled: !!session,
  });

  async function handleDelete() {
    try {
      await deleteSession(sessionPathId);
      queryClient.invalidateQueries({
        queryKey: queryKeys.sessions.all(projectId),
      });
      toast({ title: "Session deleted", variant: "success" });
      router.push(projectPath + "/sessions");
    } catch (err) {
      toast({ title: extractErrorMessage(err), variant: "error" });
    }
  }

  if (isPending) return <LoadingState />;
  if (error) return <ErrorState message={extractErrorMessage(error)} />;
  if (!session) return <ErrorState message="Session not found" />;

  const scores = scoresQuery.data ?? [];

  const traceListItems = session.traces.map((t) => ({
    trace_id: t.trace_id,
    name: t.name,
    status: t.status,
    started_at: t.started_at,
    ended_at: t.ended_at,
    session_id: t.session_id,
    user_id: t.user_id,
    tags: t.tags,
    environment: t.environment,
    release: t.release,
    latency_ms:
      t.started_at && t.ended_at
        ? new Date(t.ended_at).getTime() - new Date(t.started_at).getTime()
        : null,
    span_count: t.spans.length,
    total_tokens: t.total_tokens,
    total_cost: t.total_cost,
  }));

  return (
    <div className="flex h-full min-h-[540px] flex-col gap-3 animate-fade-in">
      <TraceSessionHeader
        detail={session}
        scoreCount={scores.length}
        hasPendingEval={hasPendingEval}
        onEvaluate={() => setRunEvalOpen(true)}
        onToggleScores={() => setScoresOpen((v) => !v)}
        onDelete={() => setConfirmDelete(true)}
      />

      <div className="flex-1 min-h-0 flex flex-col">
        <div className="flex-shrink-0 pb-2">
          <h2 className="text-xs font-mono text-text-muted">
            Traces · {session.trace_count}
          </h2>
        </div>
        <div className="flex-1 min-h-0 overflow-y-auto">
          <TraceTable traces={traceListItems} />
        </div>
        <Pagination
          page={page}
          totalPages={totalPages(session.trace_count)}
          onPageChange={setPage}
          total={session.trace_count}
          limit={limit}
          onLimitChange={(n) => set({ limit: String(n), page: "1" })}
        />
      </div>

      <ScoresSidebar
        scores={scores}
        open={scoresOpen}
        onClose={() => setScoresOpen(false)}
        onScoreDeleted={() =>
          queryClient.invalidateQueries({
            queryKey: queryKeys.sessions.scores(projectId, sessionId),
          })
        }
        onRefresh={() =>
          queryClient.invalidateQueries({
            queryKey: queryKeys.sessions.scores(projectId, sessionId),
          })
        }
        isRefreshing={scoresQuery.isFetching}
      />

      <EvaluationSidebar
        mode="session"
        open={runEvalOpen}
        onClose={() => setRunEvalOpen(false)}
        targetIds={[sessionId]}
        onSubmitted={() =>
          queryClient.invalidateQueries({
            queryKey: queryKeys.evaluations.sessionRuns.all(projectId),
          })
        }
      />

      <ConfirmDialog
        open={confirmDelete}
        onOpenChange={setConfirmDelete}
        title="Delete session"
        description="Delete this session and all associated traces? This cannot be undone."
        confirmLabel="Delete"
        onConfirm={handleDelete}
        destructive
      />
    </div>
  );
}
