"use client";

import { useState } from "react";
import { ChevronRight, MessageSquareText } from "lucide-react";
import { CopyValue } from "@/components/common/CopyValue";
import {
  MetadataValue,
  ScoreActions,
  type ScoreItem,
} from "@/components/common/ScoreRow";
import { StatusBadge } from "@/components/common/StatusBadge";
import { Badge } from "@/components/ui/Badge";
import { formatDateTime } from "@/lib/utils/format";

export function ScoreDetails({
  score,
  onEdit,
  onScoreDeleted,
}: {
  score: ScoreItem;
  onEdit?: () => void;
  onScoreDeleted?: () => void;
}) {
  const [sections, setSections] = useState({ Metadata: false, Details: false });
  const fields = Object.keys(score.metadata ?? {}).length;
  return (
    <div className="px-4 py-3 wrap-anywhere">
      {score.reason && <Reason text={score.reason} />}
      <div className="flex flex-wrap items-center justify-between gap-1">
        <div className="flex gap-4">
          {(["Metadata", "Details"] as const).map((label) => {
            if (label === "Metadata" && !fields) return null;
            return (
              <button
                key={label}
                type="button"
                className="group flex h-7 items-center gap-1 text-caption text-text-muted hover:text-primary aria-expanded:text-primary"
                aria-expanded={sections[label]}
                onClick={() =>
                  setSections((current) => ({
                    ...current,
                    [label]: !current[label],
                  }))
                }
              >
                <ChevronRight className="size-3 transition-transform group-aria-expanded:rotate-90" />
                {label}
                {label === "Metadata" && (
                  <span className="text-text-muted">({fields})</span>
                )}
              </button>
            );
          })}
        </div>
        <ScoreActions
          score={score}
          onEdit={onEdit}
          onScoreDeleted={onScoreDeleted}
          compact
        />
      </div>
      {sections.Metadata && fields > 0 && (
        <div className="ph-no-capture mt-2 border border-divider bg-surface p-2">
          <MetadataValue data={score.metadata} collapseNested />
          <div className="mt-1 flex justify-end">
            <CopyValue
              label="Copy JSON"
              value={JSON.stringify(score.metadata, null, 2)}
              showLabel
            />
          </div>
        </div>
      )}
      {sections.Details && <ScoreInfo score={score} />}
    </div>
  );
}

function Reason({ text }: { text: string }) {
  const [showAll, setShowAll] = useState(false);
  const long = text.length > 360;
  return (
    <div className="ph-no-capture mb-2 flex items-start gap-1.5 leading-relaxed text-text-dim">
      <MessageSquareText
        className="mt-1 size-3 shrink-0 text-text-muted"
        aria-hidden="true"
      />
      <div className="min-w-0">
        <p className="whitespace-pre-wrap">
          <span className="text-text-muted">Reasoning:</span>{" "}
          {long && !showAll ? text.slice(0, 360).trimEnd() + "…" : text}
        </p>
        {long && (
          <button
            type="button"
            className="mt-1 text-caption text-span-trace hover:underline"
            aria-expanded={showAll}
            onClick={() => setShowAll(!showAll)}
          >
            {showAll ? "Show less" : "Show full reasoning"}
          </button>
        )}
      </div>
    </div>
  );
}

function ScoreInfo({ score }: { score: ScoreItem }) {
  const trace = "trace_id" in score ? score : null;
  return (
    <div className="mt-2 space-y-3 py-2">
      <div className="flex flex-wrap items-center gap-1.5">
        <StatusBadge status={score.status} />
        <Badge variant="info">{score.source}</Badge>
        <Badge>{score.data_type}</Badge>
      </div>
      <dl className="grid grid-cols-[auto_minmax(0,1fr)] items-baseline gap-x-4 gap-y-1.5">
        <dt className="text-text-muted">Value</dt>
        <dd>{score.value ?? "—"}</dd>
        {"trace_id" in score ? (
          <Identifier label="Trace ID" value={score.trace_id} />
        ) : (
          <Identifier label="Session ID" value={score.session_id} />
        )}
        {score.eval_run_id && (
          <Identifier label="Eval run" value={score.eval_run_id} />
        )}
        <Identifier label="Score ID" value={score.id} />
        {trace?.environment && (
          <>
            <dt className="text-text-muted">Environment</dt>
            <dd>{trace.environment}</dd>
          </>
        )}
        {trace?.config_id && (
          <Identifier label="Config" value={trace.config_id} />
        )}
        {score.author_user_id && (
          <Identifier label="Author" value={score.author_user_id} />
        )}
        <dt className="text-text-muted">Created</dt>
        <dd>{formatDateTime(score.created_at)}</dd>
        <dt className="text-text-muted">Updated</dt>
        <dd>{formatDateTime(score.updated_at)}</dd>
      </dl>
    </div>
  );
}

function Identifier({ label, value }: { label: string; value: string }) {
  return (
    <>
      <dt className="text-text-muted">{label}</dt>
      <dd className="flex min-w-0 items-center gap-1">
        <span className="min-w-0">{value}</span>
        <CopyValue
          label={`Copy ${label.replace(/^./, (c) => c.toLowerCase())}`}
          value={value}
        />
      </dd>
    </>
  );
}
