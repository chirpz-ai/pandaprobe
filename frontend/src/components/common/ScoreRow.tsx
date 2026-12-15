"use client";

import { useState, useCallback, useMemo } from "react";
import {
  MessageSquareText,
  Clock,
  RefreshCw,
  FlaskConical,
  ChevronRight,
  ChevronDown,
  Globe,
  Settings,
  User,
  SquarePen,
  Save,
  XCircle,
  Loader2,
  Trash2,
  Copy,
  Check,
  ListTree,
  Layers,
} from "lucide-react";
import type { TraceScoreResponse, SessionScoreResponse } from "@/lib/api/types";
import { StatusBadge } from "@/components/common/StatusBadge";
import { ConfirmDialog } from "@/components/common/ConfirmDialog";
import { Badge } from "@/components/ui/Badge";
import { Button } from "@/components/ui/Button";
import { Input } from "@/components/ui/Input";
import { Textarea } from "@/components/ui/Textarea";
import { Tooltip } from "@/components/ui/Tooltip";
import { formatDateTime } from "@/lib/utils/format";
import { cn } from "@/lib/utils/cn";
import {
  updateTraceScore,
  deleteTraceScore,
  deleteSessionScore,
} from "@/lib/api/evaluations";
import { extractErrorMessage } from "@/lib/api/client";
import { useToast } from "@/components/providers/ToastProvider";

export type ScoreItem = TraceScoreResponse | SessionScoreResponse;

/**
 * A single score row with inline "annotate" editing for trace scores,
 * delete-with-confirm for both trace and session scores, and a rich
 * metadata inspector for the evaluation run sidebar.
 */
export function ScoreRow({
  score,
  onScoreUpdated,
  onScoreDeleted,
}: {
  score: ScoreItem;
  onScoreUpdated?: () => void;
  onScoreDeleted?: () => void;
}) {
  const traceScore = "trace_id" in score ? (score as TraceScoreResponse) : null;
  const [editing, setEditing] = useState(false);
  const [copiedTarget, setCopiedTarget] = useState(false);

  const targetKind = traceScore ? "trace" : "session";
  const targetId = traceScore
    ? traceScore.trace_id
    : (score as SessionScoreResponse).session_id;
  const TargetIcon = traceScore ? ListTree : Layers;

  function handleCopyTarget() {
    navigator.clipboard.writeText(targetId);
    setCopiedTarget(true);
    setTimeout(() => setCopiedTarget(false), 2000);
  }

  if (editing && traceScore) {
    return (
      <EditableTraceScoreRow
        score={traceScore}
        onCancel={() => setEditing(false)}
        onSaved={() => {
          setEditing(false);
          onScoreUpdated?.();
        }}
      />
    );
  }

  return (
    <div className="min-w-0 px-4 py-4 hover:bg-surface-hi/30 transition-colors">
      <div className="flex items-center justify-between mb-2 gap-2">
        <span className="text-xs font-mono text-text min-w-0 truncate">
          <span className="text-warning font-medium">{score.name}</span>
          <span className="text-warning mx-1.5">=</span>
          <span className="text-warning font-semibold">
            {score.value ?? "—"}
          </span>
        </span>
        <ScoreActions
          score={score}
          onEdit={() => setEditing(true)}
          onScoreDeleted={onScoreDeleted}
        />
      </div>

      <div className="flex flex-wrap items-center gap-1.5 mb-2">
        <Badge variant="default">{score.data_type}</Badge>
        <Badge variant="info">{score.source}</Badge>
        <StatusBadge status={score.status} />
      </div>

      {score.reason && (
        <div className="flex items-start gap-1 mb-2">
          <MessageSquareText className="h-3 w-3 text-text-muted mt-0.5 flex-shrink-0" />
          <p className="min-w-0 flex-1 text-xs font-mono text-text-dim whitespace-pre-wrap leading-relaxed [overflow-wrap:anywhere]">
            <span className="text-text-muted">Reasoning:</span> {score.reason}
          </p>
        </div>
      )}

      <div className="flex items-center gap-1.5 mb-2 min-w-0">
        <TargetIcon className="h-3 w-3 text-text-muted flex-shrink-0" />
        <span className="text-xs font-mono text-text-muted flex-shrink-0">
          {traceScore ? "Trace ID:" : "Session ID:"}
        </span>
        <span
          className="text-xs font-mono text-text-dim truncate min-w-0"
          title={targetId}
        >
          {targetId}
        </span>
        <Tooltip content={copiedTarget ? "Copied!" : `Copy ${targetKind} ID`}>
          <button
            className="text-text-muted hover:text-text transition-colors flex-shrink-0"
            onClick={handleCopyTarget}
            aria-label={`Copy ${targetKind} ID`}
          >
            {copiedTarget ? (
              <Check className="h-3 w-3 text-success" />
            ) : (
              <Copy className="h-3 w-3" />
            )}
          </button>
        </Tooltip>
      </div>

      {score.metadata && Object.keys(score.metadata).length > 0 && (
        <MetadataSection data={score.metadata} />
      )}

      <div className="space-y-0.5 text-caption font-mono text-text-muted mt-2">
        {traceScore?.environment && (
          <div className="flex items-center gap-1.5">
            <Globe className="h-2.5 w-2.5" />
            <span>Environment: {traceScore.environment}</span>
          </div>
        )}
        {traceScore?.config_id && (
          <div className="flex items-center gap-1.5">
            <Settings className="h-2.5 w-2.5" />
            <span className="truncate">Config: {traceScore.config_id}</span>
          </div>
        )}
        {score.author_user_id && (
          <div className="flex items-center gap-1.5">
            <User className="h-2.5 w-2.5" />
            <span className="truncate">Author: {score.author_user_id}</span>
          </div>
        )}
        <div className="flex items-center gap-1.5">
          <Clock className="h-2.5 w-2.5" />
          <span>Created {formatDateTime(score.created_at)}</span>
        </div>
        <div className="flex items-center gap-1.5">
          <RefreshCw className="h-2.5 w-2.5" />
          <span>Updated {formatDateTime(score.updated_at)}</span>
        </div>
        {score.eval_run_id && (
          <div className="flex items-center gap-1.5">
            <FlaskConical className="h-2.5 w-2.5" />
            <span className="truncate">Eval run: {score.eval_run_id}</span>
          </div>
        )}
      </div>
    </div>
  );
}

export function ScoreActions({
  score,
  onEdit,
  onScoreDeleted,
  compact = false,
}: {
  score: ScoreItem;
  onEdit?: () => void;
  onScoreDeleted?: () => void;
  compact?: boolean;
}) {
  const { toast } = useToast();
  const [confirmDelete, setConfirmDelete] = useState(false);
  const traceScore = "trace_id" in score;

  async function handleDelete() {
    try {
      if (traceScore) {
        await deleteTraceScore(score.id);
      } else {
        await deleteSessionScore(score.id);
      }
      toast({ title: "Score deleted", variant: "success" });
      onScoreDeleted?.();
    } catch (err) {
      toast({ title: extractErrorMessage(err), variant: "error" });
    }
  }

  return (
    <div className="flex items-center gap-1 flex-shrink-0">
      {traceScore && (
        <Button
          variant="ghost"
          size="sm"
          className="h-7 px-2 gap-1 text-text-muted hover:text-text"
          onClick={onEdit}
          disabled={!onEdit}
          aria-label="Annotate score"
          title="Annotate score"
        >
          <SquarePen className="h-3 w-3" />
          {!compact && "annotate"}
        </Button>
      )}
      <Button
        variant="ghost"
        size="sm"
        className="h-7 px-2 gap-1 text-text-muted hover:text-error"
        onClick={() => setConfirmDelete(true)}
        aria-label="Delete score"
        title="Delete score"
      >
        <Trash2 className="h-3 w-3" />
        {!compact && "delete"}
      </Button>
      <ConfirmDialog
        open={confirmDelete}
        onOpenChange={setConfirmDelete}
        title="Delete score"
        description={`Delete score "${score.name}"? This action cannot be undone.`}
        confirmLabel="Delete"
        onConfirm={handleDelete}
        destructive
      />
    </div>
  );
}

export function EditableTraceScoreRow({
  score,
  onCancel,
  onSaved,
}: {
  score: TraceScoreResponse;
  onCancel: () => void;
  onSaved: () => void;
}) {
  const { toast } = useToast();
  const [value, setValue] = useState(score.value ?? "");
  const [reason, setReason] = useState(score.reason ?? "");
  const [metadataText, setMetadataText] = useState(() =>
    JSON.stringify(score.metadata ?? {}, null, 2),
  );
  const [saving, setSaving] = useState(false);

  const metadataError = useMemo<string | null>(() => {
    const trimmed = metadataText.trim();
    if (!trimmed) return null;
    try {
      const parsed = JSON.parse(trimmed);
      if (
        parsed === null ||
        typeof parsed !== "object" ||
        Array.isArray(parsed)
      ) {
        return "Metadata must be a JSON object";
      }
      return null;
    } catch (e) {
      return e instanceof Error ? e.message : "Invalid JSON";
    }
  }, [metadataText]);

  async function handleSave() {
    let parsedMetadata: Record<string, unknown> | null = null;
    const trimmed = metadataText.trim();
    if (trimmed) {
      try {
        parsedMetadata = JSON.parse(trimmed) as Record<string, unknown>;
      } catch {
        toast({ title: "Invalid metadata JSON", variant: "error" });
        return;
      }
    } else {
      parsedMetadata = {};
    }

    setSaving(true);
    try {
      await updateTraceScore(score.id, {
        value: value.trim() === "" ? null : value,
        reason: reason.trim() === "" ? null : reason,
        metadata: parsedMetadata,
      });
      toast({ title: "Score updated", variant: "success" });
      onSaved();
    } catch (err) {
      toast({ title: extractErrorMessage(err), variant: "error" });
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="px-4 py-3 bg-surface-hi/30">
      <div className="flex flex-wrap items-center justify-between mb-2 gap-2">
        <div className="flex items-center gap-2 min-w-0 flex-1 basis-60">
          <span className="min-w-0 text-xs font-mono text-warning font-medium wrap-anywhere">
            {score.name}
          </span>
          <span className="text-text-muted text-xs font-mono">=</span>
          <Input
            value={value}
            onChange={(e) => setValue(e.target.value)}
            placeholder="value"
            aria-label="Score value"
            className="h-7 text-xs px-2 flex-1 min-w-20"
            disabled={saving}
          />
        </div>
        <div className="flex items-center gap-1.5 flex-shrink-0">
          <Button
            variant="primary"
            size="sm"
            onClick={handleSave}
            disabled={saving || metadataError !== null}
            aria-label="Save score"
          >
            {saving ? (
              <Loader2 className="h-3 w-3 animate-spin" />
            ) : (
              <Save className="h-3 w-3" />
            )}
            {saving ? "Saving…" : "Save"}
          </Button>
          <Button
            variant="secondary"
            size="sm"
            onClick={onCancel}
            disabled={saving}
            aria-label="Cancel edit"
          >
            <XCircle className="h-3 w-3" />
            Cancel
          </Button>
        </div>
      </div>

      <div className="flex items-center gap-1.5 mb-2">
        <Badge variant="default">{score.data_type}</Badge>
        <Badge variant="info">{score.source}</Badge>
        <StatusBadge status={score.status} />
      </div>

      <div className="mb-2">
        <label className="block text-caption font-mono text-text-muted mb-1">
          Reason
        </label>
        <Textarea
          value={reason}
          onChange={(e) => setReason(e.target.value)}
          aria-label="Reason"
          placeholder="Reasoning for this score"
          className="min-h-[60px] text-xs"
          disabled={saving}
        />
      </div>

      <div className="mb-2">
        <label className="block text-caption font-mono text-text-muted mb-1">
          Metadata (JSON)
        </label>
        <Textarea
          value={metadataText}
          onChange={(e) => setMetadataText(e.target.value)}
          aria-label="Metadata (JSON)"
          placeholder="{}"
          spellCheck={false}
          className={cn(
            "min-h-[140px] text-caption leading-relaxed",
            metadataError &&
              "border-error focus-visible:border-error focus-visible:ring-error",
          )}
          disabled={saving}
        />
        {metadataError && (
          <p className="mt-1 text-caption font-mono text-error">
            {metadataError}
          </p>
        )}
      </div>

      <div className="space-y-0.5 text-caption font-mono text-text-muted mt-2">
        {score.environment && (
          <div className="flex items-center gap-1.5">
            <Globe className="h-2.5 w-2.5" />
            <span>Environment: {score.environment}</span>
          </div>
        )}
        {score.config_id && (
          <div className="flex items-center gap-1.5">
            <Settings className="h-2.5 w-2.5" />
            <span className="truncate">Config: {score.config_id}</span>
          </div>
        )}
        {score.author_user_id && (
          <div className="flex items-center gap-1.5">
            <User className="h-2.5 w-2.5" />
            <span className="truncate">Author: {score.author_user_id}</span>
          </div>
        )}
        <div className="flex items-center gap-1.5">
          <Clock className="h-2.5 w-2.5" />
          <span>Created {formatDateTime(score.created_at)}</span>
        </div>
        <div className="flex items-center gap-1.5">
          <RefreshCw className="h-2.5 w-2.5" />
          <span>Updated {formatDateTime(score.updated_at)}</span>
        </div>
        {score.eval_run_id && (
          <div className="flex items-center gap-1.5">
            <FlaskConical className="h-2.5 w-2.5" />
            <span className="truncate">Eval run: {score.eval_run_id}</span>
          </div>
        )}
      </div>
    </div>
  );
}

export function MetadataSection({ data }: { data: Record<string, unknown> }) {
  const [expanded, setExpanded] = useState(true);
  const toggle = useCallback(() => setExpanded((e) => !e), []);

  return (
    <div className="mb-2">
      <button
        type="button"
        onClick={toggle}
        className="flex items-center gap-1 text-caption font-mono text-text-muted mb-1 hover:text-text transition-colors"
      >
        {expanded ? (
          <ChevronDown className="h-2.5 w-2.5" />
        ) : (
          <ChevronRight className="h-2.5 w-2.5" />
        )}
        Metadata
      </button>
      {expanded && (
        <div className="rounded-md border border-divider bg-bg/30 p-3 overflow-x-auto">
          <MetadataValue data={data} depth={0} />
        </div>
      )}
    </div>
  );
}

export function MetadataValue({
  data,
  depth = 0,
  collapseNested = false,
}: {
  data: unknown;
  depth?: number;
  collapseNested?: boolean;
}) {
  if (data === null || data === undefined) {
    return <span className="text-text-muted text-caption font-mono">null</span>;
  }

  if (
    typeof data === "string" ||
    typeof data === "number" ||
    typeof data === "boolean"
  ) {
    return <PrimitiveValue value={data} />;
  }

  if (Array.isArray(data)) {
    if (data.length === 0)
      return <span className="text-text-muted text-caption font-mono">[]</span>;

    const allPrimitive = data.every(
      (v) =>
        typeof v === "string" ||
        typeof v === "number" ||
        typeof v === "boolean",
    );

    if (allPrimitive) {
      return (
        <div className="flex flex-wrap gap-1">
          {data.map((item, i) => (
            <Badge key={i} variant="default" className="text-caption">
              {String(item)}
            </Badge>
          ))}
        </div>
      );
    }

    if (isObjectArray(data)) {
      return (
        <ObjectArrayTable
          items={data as Record<string, unknown>[]}
          depth={depth}
        />
      );
    }

    return (
      <div className="space-y-2 pl-3 border-l border-divider">
        {data.map((item, i) => (
          <div key={i}>
            <MetadataValue data={item} depth={depth + 1} />
          </div>
        ))}
      </div>
    );
  }

  if (typeof data === "object") {
    const entries = Object.entries(data as Record<string, unknown>);
    if (entries.length === 0) {
      return (
        <span className="text-text-muted text-caption font-mono">{"{}"}</span>
      );
    }

    const leafEntries = entries.filter(
      ([, v]) => v === null || typeof v !== "object",
    );
    const nestedEntries = entries.filter(
      ([, v]) => v !== null && typeof v === "object",
    );

    return (
      <div
        className={cn("space-y-3", depth > 0 && "pl-3 border-l border-divider")}
      >
        {leafEntries.length > 0 && (
          <FlatKVTable entries={leafEntries} nested={depth > 0} />
        )}
        {nestedEntries.map(([key, val]) => (
          <NestedSection
            key={key}
            label={key}
            value={val}
            depth={depth}
            defaultOpen={!collapseNested && depth < 1}
          />
        ))}
      </div>
    );
  }

  return (
    <span className="text-text-dim text-caption font-mono">{String(data)}</span>
  );
}

function PrimitiveValue({ value }: { value: unknown }) {
  if (value === null || value === undefined) {
    return <span className="text-text-muted text-caption font-mono">null</span>;
  }
  if (typeof value === "boolean") {
    return (
      <span
        className={cn(
          "text-caption font-mono",
          value ? "text-success" : "text-error",
        )}
      >
        {String(value)}
      </span>
    );
  }
  if (typeof value === "number") {
    const formatted = Number.isInteger(value)
      ? String(value)
      : value.toFixed(4).replace(/0+$/, "").replace(/\.$/, "");
    return (
      <span className="text-info text-caption font-mono">{formatted}</span>
    );
  }
  return (
    <span className="text-text-dim text-caption font-mono">
      {String(value)}
    </span>
  );
}

function FlatKVTable({
  entries,
  nested,
}: {
  entries: [string, unknown][];
  nested: boolean;
}) {
  return (
    <div
      className={cn(
        "overflow-x-auto",
        nested && "rounded-md border border-divider bg-surface-hi/30 p-1",
      )}
    >
      <table className="text-caption font-mono w-full border-collapse">
        <tbody>
          {entries.map(([key, val]) => (
            <tr key={key} className="align-top">
              <td className="text-text-muted px-2 py-1.5 whitespace-nowrap align-top">
                {key}
              </td>
              <td className="text-text px-2 py-1.5">
                <PrimitiveValue value={val} />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function ObjectArrayTable({
  items,
  depth,
}: {
  items: Record<string, unknown>[];
  depth: number;
}) {
  const allKeys = Array.from(
    new Set(items.flatMap((item) => Object.keys(item))),
  );

  const allLeaf = items.every((item) =>
    Object.values(item).every((v) => v === null || typeof v !== "object"),
  );

  if (!allLeaf) {
    return (
      <div className="space-y-2 pl-3 border-l border-divider">
        {items.map((item, i) => (
          <MetadataValue key={i} data={item} depth={depth + 1} />
        ))}
      </div>
    );
  }

  return (
    <div className="overflow-x-auto rounded-md border border-divider bg-surface-hi/30 p-1">
      <table className="text-caption font-mono w-full border-collapse">
        <thead>
          <tr className="border-b border-divider bg-surface-hi/30">
            {allKeys.map((k) => (
              <th
                key={k}
                className="text-text-muted text-left px-2 py-1.5 font-normal whitespace-nowrap"
              >
                {k}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {items.map((item, i) => (
            <tr key={i} className="border-b border-divider last:border-0">
              {allKeys.map((k) => (
                <td
                  key={k}
                  className="px-2 py-1.5 align-top [overflow-wrap:anywhere]"
                >
                  <PrimitiveValue value={item[k]} />
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function NestedSection({
  label,
  value,
  depth,
  defaultOpen,
}: {
  label: string;
  value: unknown;
  depth: number;
  defaultOpen: boolean;
}) {
  const [open, setOpen] = useState(defaultOpen);
  const toggle = useCallback(() => setOpen((e) => !e), []);

  return (
    <div>
      <button
        type="button"
        onClick={toggle}
        aria-expanded={open}
        className="flex items-center gap-1 text-caption font-mono text-text-muted hover:text-text transition-colors py-1"
      >
        {open ? (
          <ChevronDown className="h-2.5 w-2.5" />
        ) : (
          <ChevronRight className="h-2.5 w-2.5" />
        )}
        <span className="font-medium">{label}</span>
        {Array.isArray(value) && (
          <span className="ml-1 text-text-muted">({value.length})</span>
        )}
      </button>
      {open && (
        <div className="mt-1.5 ml-1">
          <MetadataValue data={value} depth={depth + 1} />
        </div>
      )}
    </div>
  );
}

function isObjectArray(arr: unknown[]): boolean {
  return (
    arr.length > 0 &&
    arr.every((v) => v !== null && typeof v === "object" && !Array.isArray(v))
  );
}
