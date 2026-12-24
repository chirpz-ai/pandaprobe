"use client";

import { use, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { getTrace, deleteTrace } from "@/lib/api/traces";
import { getTraceScoresByTraceId } from "@/lib/api/evaluations";
import { queryKeys } from "@/lib/query/keys";
import { SpanWaterfall } from "@/components/features/SpanWaterfall";
import { TraceSessionHeader } from "@/components/features/TraceSessionHeader";
import { ScoresSidebar } from "@/components/features/ScoresSidebar";
import { EvaluationSidebar } from "@/components/features/EvaluationSidebar";
import { useHasPendingEvalForTarget } from "@/components/providers/EvalRunTrackerProvider";
import { LoadingState } from "@/components/common/LoadingState";
import { ErrorState } from "@/components/common/ErrorState";
import { ConfirmDialog } from "@/components/common/ConfirmDialog";
import { useToast } from "@/components/providers/ToastProvider";
import { useDocumentTitle } from "@/hooks/useDocumentTitle";
import { useOrgId, useProjectPath, useProjectId } from "@/hooks/useNavigation";
import { extractErrorMessage } from "@/lib/api/client";

export default function TraceDetailPage({
  params,
}: {
  params: Promise<{ traceId: string }>;
}) {
  const { traceId } = use(params);
  const router = useRouter();
  const requestedSpan = useSearchParams().get("span");
  const queryClient = useQueryClient();
  const { toast } = useToast();
  const projectPath = useProjectPath();
  const projectId = useProjectId() ?? "";
  const expectedScope = { org: useOrgId(), project: projectId };

  useDocumentTitle("Trace Detail");

  const [confirmDelete, setConfirmDelete] = useState(false);
  const [scoresOpen, setScoresOpen] = useState(false);
  const [runEvalOpen, setRunEvalOpen] = useState(false);

  const hasPendingEval = useHasPendingEvalForTarget("trace", traceId);

  const traceQuery = useQuery({
    queryKey: queryKeys.traces.detail(projectId, traceId),
    queryFn: ({ signal }) => getTrace(traceId, { expectedScope, signal }),
  });

  const scoresQuery = useQuery({
    queryKey: queryKeys.traces.scores(projectId, traceId),
    queryFn: ({ signal }) =>
      getTraceScoresByTraceId(traceId, { expectedScope, signal }).catch(
        () => [],
      ),
  });

  async function handleDelete() {
    try {
      await deleteTrace(traceId);
      queryClient.invalidateQueries({
        queryKey: queryKeys.traces.all(projectId),
      });
      toast({ title: "Trace deleted", variant: "success" });
      router.push(projectPath + "/traces");
    } catch (err) {
      toast({ title: extractErrorMessage(err), variant: "error" });
    }
  }

  if (traceQuery.isPending) return <LoadingState />;
  if (traceQuery.error)
    return <ErrorState message={extractErrorMessage(traceQuery.error)} />;

  const trace = traceQuery.data;
  if (!trace) return <ErrorState message="Trace not found" />;

  const scores = scoresQuery.data ?? [];

  return (
    <div className="flex h-full min-h-[540px] flex-col gap-3 animate-fade-in">
      <TraceSessionHeader
        detail={trace}
        scoreCount={scores.length}
        hasPendingEval={hasPendingEval}
        onEvaluate={() => setRunEvalOpen(true)}
        onToggleScores={() => setScoresOpen((v) => !v)}
        onDelete={() => setConfirmDelete(true)}
      />

      <SpanWaterfall
        key={trace.trace_id + "/" + (requestedSpan ?? "")}
        trace={trace}
        initialSpanId={requestedSpan}
      />

      <ScoresSidebar
        scores={scores}
        open={scoresOpen}
        onClose={() => setScoresOpen(false)}
        onScoreUpdated={() =>
          queryClient.invalidateQueries({
            queryKey: queryKeys.traces.scores(projectId, traceId),
          })
        }
        onScoreDeleted={() =>
          queryClient.invalidateQueries({
            queryKey: queryKeys.traces.scores(projectId, traceId),
          })
        }
        onRefresh={() =>
          queryClient.invalidateQueries({
            queryKey: queryKeys.traces.scores(projectId, traceId),
          })
        }
        isRefreshing={scoresQuery.isFetching}
      />

      <EvaluationSidebar
        mode="trace"
        open={runEvalOpen}
        onClose={() => setRunEvalOpen(false)}
        targetIds={[traceId]}
        onSubmitted={() =>
          queryClient.invalidateQueries({
            queryKey: queryKeys.evaluations.traceRuns.all(projectId),
          })
        }
      />

      <ConfirmDialog
        open={confirmDelete}
        onOpenChange={setConfirmDelete}
        title="Delete trace"
        description="Are you sure you want to delete this trace? This action cannot be undone."
        confirmLabel="Delete"
        onConfirm={handleDelete}
        destructive
      />
    </div>
  );
}
