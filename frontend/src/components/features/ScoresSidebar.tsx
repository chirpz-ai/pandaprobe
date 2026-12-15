"use client";

import { useRef, useState } from "react";
import * as Accordion from "@radix-ui/react-accordion";
import * as Dialog from "@radix-ui/react-dialog";
import { ChevronRight, RefreshCw, Search, SearchX, X } from "lucide-react";
import {
  EditableTraceScoreRow,
  type ScoreItem,
} from "@/components/common/ScoreRow";
import { StatusBadge } from "@/components/common/StatusBadge";
import {
  metricFamily,
  normalizeMetricSearch,
} from "@/components/config/metric-families";
import { ScoreDetails } from "@/components/features/ScoreDetails";
import { Button } from "@/components/ui/Button";
import { Input } from "@/components/ui/Input";
import { cn } from "@/lib/utils/cn";
import { formatDateTime } from "@/lib/utils/format";

interface ScoresSidebarProps {
  scores: ScoreItem[];
  open: boolean;
  onClose: () => void;
  onScoreUpdated?: () => void;
  onScoreDeleted?: () => void;
  onRefresh?: () => void;
  isRefreshing?: boolean;
}

export function ScoresSidebar({ open, onClose, ...props }: ScoresSidebarProps) {
  return (
    <Dialog.Root open={open} onOpenChange={(next) => !next && onClose()}>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-40 bg-bg/50" />
        <ScoreList {...props} />
      </Dialog.Portal>
    </Dialog.Root>
  );
}

// A verdict table can resize its row long after the score was opened.
// Only reveal the row being used, so other open rows don't compete for scroll.
function observeExpandedRow(row: HTMLDivElement | null) {
  if (!row || typeof ResizeObserver === "undefined") return;
  const observer = new ResizeObserver(() => {
    if (row.matches(":focus-within, :hover")) {
      row.scrollIntoView({ block: "nearest" });
    }
  });
  observer.observe(row);
  return () => observer.disconnect();
}

function ScoreList({
  scores,
  onScoreUpdated,
  onScoreDeleted,
  onRefresh,
  isRefreshing,
}: Omit<ScoresSidebarProps, "open" | "onClose">) {
  const [search, setSearch] = useState("");
  const [expanded, setExpanded] = useState<string[]>([]);
  const [editingId, setEditingId] = useState<string | null>(null);
  const input = useRef<HTMLInputElement>(null);
  const first = useRef<HTMLButtonElement>(null);
  const opener = useRef<HTMLElement | null>(null);

  const query = normalizeMetricSearch(search);
  const matches = scores.filter(
    (score) =>
      normalizeMetricSearch(score.name).includes(query) ||
      normalizeMetricSearch(metricFamily(score.name).label).includes(query),
  );
  const editing = matches.some((score) => score.id === editingId);
  const counts = new Map<string, number>();
  for (const score of matches) {
    counts.set(score.name, (counts.get(score.name) ?? 0) + 1);
  }

  function clearSearch() {
    setSearch("");
    input.current?.focus();
  }

  return (
    <Dialog.Content
      className="fixed top-0 right-0 z-50 flex h-dvh w-[500px] max-w-[90vw] flex-col border-l border-border bg-surface font-mono text-xs focus:outline-none data-[state=open]:animate-slide-in-right data-[state=closed]:animate-slide-out-right motion-reduce:animate-none"
      onOpenAutoFocus={(event) => {
        opener.current = document.activeElement as HTMLElement;
        if (input.current && window.innerWidth >= 768) {
          event.preventDefault();
          input.current.focus();
        }
      }}
      onCloseAutoFocus={(event) => {
        event.preventDefault();
        opener.current?.focus();
      }}
      onEscapeKeyDown={(event) => {
        if (editing) {
          event.preventDefault();
          setEditingId(null);
        } else if (search && document.activeElement === input.current) {
          event.preventDefault();
          clearSearch();
        }
      }}
    >
      <div className="flex h-12 shrink-0 items-center justify-between border-b border-divider px-4">
        <Dialog.Title className="text-xs text-text-muted">
          Scores · {scores.length}
        </Dialog.Title>
        <Dialog.Description className="sr-only">
          Expand a score to see its reasoning, metadata and details.
        </Dialog.Description>
        <div className="flex items-center gap-1">
          {onRefresh && (
            <Button
              variant="ghost"
              size="icon"
              onClick={onRefresh}
              disabled={isRefreshing || editing}
              aria-label="Refresh scores"
              title="Refresh scores"
            >
              <RefreshCw
                className={cn("size-3.5", isRefreshing && "animate-spin")}
              />
            </Button>
          )}
          <Dialog.Close asChild>
            <Button variant="ghost" size="icon" aria-label="Close scores">
              <X className="size-3.5" />
            </Button>
          </Dialog.Close>
        </div>
      </div>

      {scores.length === 0 ? (
        <p className="m-auto text-text-muted">No scores available</p>
      ) : (
        <>
          <div className="flex shrink-0 items-center gap-2 border-b border-divider px-4 focus-within:border-border-hi">
            <Search className="size-3.5 shrink-0 text-text-muted" />
            <Input
              ref={input}
              type="search"
              aria-label="Search scores"
              placeholder="Search by metric or family…"
              className="h-10 min-w-0 flex-1 border-0 px-0 text-xs focus-visible:ring-0 [&::-webkit-search-cancel-button]:hidden"
              value={search}
              disabled={editing}
              onChange={(event) => setSearch(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "ArrowDown" || event.key === "Enter") {
                  event.preventDefault();
                  first.current?.focus();
                  const match = matches[0];
                  if (
                    event.key === "Enter" &&
                    match &&
                    !expanded.includes(match.id)
                  ) {
                    setExpanded([...expanded, match.id]);
                  }
                }
              }}
            />
            {search && (
              <>
                <span role="status" className="text-caption text-text-muted">
                  {matches.length} {matches.length === 1 ? "match" : "matches"}
                </span>
                <Button
                  variant="ghost"
                  size="icon"
                  className="size-7"
                  aria-label="Clear score search"
                  disabled={editing}
                  onClick={clearSearch}
                >
                  <X className="size-3.5" />
                </Button>
              </>
            )}
          </div>

          <Accordion.Root
            type="multiple"
            value={expanded}
            onValueChange={setExpanded}
            className="min-h-0 scroll-pb-16 divide-y divide-divider overflow-y-auto overscroll-contain pb-16 empty:hidden"
          >
            {matches.map((score, index) => (
              <Accordion.Item
                key={score.id}
                value={score.id}
                disabled={editingId === score.id}
                ref={
                  expanded.includes(score.id) ? observeExpandedRow : undefined
                }
                className="data-[state=open]:bg-bg/30"
              >
                <Accordion.Header className="data-[state=open]:sticky top-0 z-10">
                  <Accordion.Trigger
                    ref={index === 0 ? first : undefined}
                    className="group flex min-h-9 w-full items-center gap-2.5 bg-surface px-4 py-1.5 text-left hover:bg-surface-hi focus-visible:outline focus-visible:-outline-offset-2 focus-visible:outline-primary data-[state=open]:bg-surface-hi pointer-coarse:min-h-11"
                  >
                    <ScoreSummary
                      score={score}
                      repeated={(counts.get(score.name) ?? 0) > 1}
                    />
                  </Accordion.Trigger>
                </Accordion.Header>
                <Accordion.Content>
                  {editingId === score.id && "trace_id" in score ? (
                    <EditableTraceScoreRow
                      score={score}
                      onCancel={() => setEditingId(null)}
                      onSaved={() => {
                        setEditingId(null);
                        onScoreUpdated?.();
                      }}
                    />
                  ) : (
                    <ScoreDetails
                      score={score}
                      onEdit={
                        editing ? undefined : () => setEditingId(score.id)
                      }
                      onScoreDeleted={onScoreDeleted}
                    />
                  )}
                </Accordion.Content>
              </Accordion.Item>
            ))}
          </Accordion.Root>
          {!matches.length && (
            <div className="flex flex-col items-center gap-2 py-8">
              <SearchX className="size-5 text-text-muted" />
              <p>No matching scores</p>
              <Button variant="secondary" size="sm" onClick={clearSearch}>
                Clear search
              </Button>
            </div>
          )}
        </>
      )}
    </Dialog.Content>
  );
}

function ScoreSummary({
  score,
  repeated,
}: {
  score: ScoreItem;
  repeated: boolean;
}) {
  const { icon: Icon, color, label } = metricFamily(score.name);
  const missing = score.metadata?.missing_evidence;
  const missingEvidence =
    score.status === "FAILED" && Array.isArray(missing) && missing.length > 0;
  return (
    <>
      <span title={label} aria-hidden="true">
        <Icon className={cn("size-3.5", color)} />
      </span>
      <span className="min-w-0 flex-1">
        <span
          className="block truncate group-aria-expanded:whitespace-normal group-aria-expanded:wrap-anywhere"
          title={score.name}
        >
          {score.name}
        </span>
        {repeated && (
          <span className="block text-caption text-text-muted">
            {formatDateTime(score.created_at)}
          </span>
        )}
      </span>
      {score.status === "SUCCESS" || missingEvidence ? (
        <span
          className="max-w-[35%] truncate text-right font-medium text-warning tabular-nums"
          title={
            missingEvidence
              ? "Missing evaluation evidence"
              : (score.value ?? undefined)
          }
        >
          {missingEvidence ? "-" : (score.value ?? "—")}
        </span>
      ) : (
        <StatusBadge status={score.status} />
      )}
      <ChevronRight className="size-3.5 shrink-0 text-text-muted transition-transform group-aria-expanded:rotate-90" />
    </>
  );
}
