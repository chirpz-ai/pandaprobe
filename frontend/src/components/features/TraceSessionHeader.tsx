"use client";

import { useState } from "react";
import { useRouter } from "next/navigation";
import {
  ArrowLeft,
  Trash2,
  Link,
  Check,
  BarChart3,
  FlaskConical,
  Loader2,
} from "lucide-react";
import type { SessionSummary, TraceResponse } from "@/lib/api/types";
import { formatDuration, formatTokens } from "@/lib/utils/format";
import { cn } from "@/lib/utils/cn";
import { StatusBadge } from "@/components/common/StatusBadge";
import { MetadataSidebar } from "@/components/features/MetadataSidebar";
import { useToast } from "@/components/providers/ToastProvider";
import { Badge } from "@/components/ui/Badge";
import { Button } from "@/components/ui/Button";
import { Tooltip } from "@/components/ui/Tooltip";

interface TraceSessionHeaderProps {
  detail: TraceResponse | SessionSummary;
  scoreCount: number;
  hasPendingEval: boolean;
  onEvaluate: () => void;
  onToggleScores: () => void;
  onDelete: () => void;
}

export function TraceSessionHeader({
  detail,
  scoreCount,
  hasPendingEval,
  onEvaluate,
  onToggleScores,
  onDelete,
}: TraceSessionHeaderProps) {
  const router = useRouter();
  const { toast } = useToast();
  const [copiedId, setCopiedId] = useState(false);
  const isTrace = "trace_id" in detail;
  const title = isTrace ? detail.name : "Session";
  const id = isTrace ? detail.trace_id : detail.session_id;
  const kind = isTrace ? "trace" : "session";
  const copyLabel = `Copy ${kind} ID`;
  const status = isTrace ? detail.status : detail.has_error ? "ERROR" : "OK";
  const durationMs = isTrace
    ? detail.started_at && detail.ended_at
      ? new Date(detail.ended_at).getTime() -
        new Date(detail.started_at).getTime()
      : null
    : detail.total_latency_ms;

  async function handleCopyId() {
    try {
      await navigator.clipboard.writeText(id);
      setCopiedId(true);
      setTimeout(() => setCopiedId(false), 2000);
    } catch {
      toast({ title: `Could not copy ${kind} ID`, variant: "error" });
    }
  }

  return (
    <div className="grid shrink-0 grid-cols-1 gap-3 lg:grid-cols-[minmax(0,1fr)_auto] lg:items-center min-[1360px]:flex min-[1360px]:gap-4">
      <div className="flex min-w-0 items-center gap-2 min-[1360px]:max-w-[28%]">
        <Button
          variant="ghost"
          size="icon"
          className="shrink-0"
          aria-label="Go back"
          onClick={() => router.back()}
        >
          <ArrowLeft className="h-4 w-4" />
        </Button>
        <h1 className="truncate text-lg font-mono text-primary" title={title}>
          {title}
        </h1>
        <Tooltip content={copiedId ? "Copied!" : copyLabel}>
          <Button
            variant="ghost"
            size="sm"
            className="shrink-0 gap-1.5 px-1.5 text-text-muted"
            onClick={handleCopyId}
            aria-label={copyLabel}
          >
            ID
            {copiedId ? (
              <Check className="h-3 w-3 text-success" />
            ) : (
              <Link className="h-3 w-3" />
            )}
            <span className="sr-only" role="status">
              {copiedId ? "Copied" : ""}
            </span>
          </Button>
        </Tooltip>
      </div>
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2 text-xs font-mono lg:col-span-2 lg:row-start-2 min-[1360px]:shrink-0">
        <StatusBadge status={status} />
        <span
          className="whitespace-nowrap text-text"
          title={isTrace ? undefined : "Total latency across traces"}
        >
          {formatDuration(durationMs)}{" "}
          <span className="text-text-muted">duration</span>
        </span>
        <span className="whitespace-nowrap text-text">
          {formatTokens(detail.total_tokens)}{" "}
          <span className="text-text-muted">tokens</span>
        </span>
      </div>
      <div className="flex flex-wrap items-center gap-2 lg:col-start-2 lg:row-start-1 lg:flex-nowrap min-[1360px]:ml-auto min-[1360px]:shrink-0">
        <MetadataSidebar
          detail={detail}
          copiedId={copiedId}
          onCopyId={handleCopyId}
        />
        <Button
          variant="secondary"
          size="sm"
          className="px-2 sm:px-3"
          onClick={onEvaluate}
        >
          <FlaskConical className="h-3 w-3" />
          Evaluate
        </Button>
        <Button
          variant="secondary"
          size="sm"
          onClick={onToggleScores}
          disabled={scoreCount === 0 && !hasPendingEval}
          className={cn(
            "px-2 sm:px-3",
            scoreCount > 0 || hasPendingEval
              ? "text-info border-info/30 hover:bg-info/10"
              : "text-text-muted border-border opacity-50 cursor-not-allowed",
          )}
        >
          <BarChart3 className="h-3 w-3" />
          Scores
          {scoreCount > 0 && (
            <Badge variant="info" className="ml-0.5 px-1.5 py-0">
              {scoreCount}
            </Badge>
          )}
          {hasPendingEval && (
            <Loader2 className="h-3 w-3 animate-spin text-info" />
          )}
        </Button>
        <Button
          variant="destructive"
          size="sm"
          className="px-2 sm:px-3"
          onClick={onDelete}
        >
          <Trash2 className="h-3 w-3" /> Delete
        </Button>
      </div>
    </div>
  );
}
