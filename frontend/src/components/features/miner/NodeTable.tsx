import { useRef, useState, type KeyboardEvent } from "react";
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { ChevronRight, Shuffle } from "lucide-react";
import { queryKeys } from "@/lib/query/keys";
import type {
  AuditLane,
  AuditSample,
  MinerApi,
  View,
  NodeSummary,
} from "@/lib/api/miner";
import {
  Failure,
  Loading,
  Result,
  MetricIcon,
  byMask,
  family,
  num,
  stamp,
} from "./shared";

const height = 47;
const samples: Record<AuditLane, [string, string]> = {
  population: [
    "Random sample",
    "All matching executions, including missing and unfinished assessments.",
  ],
  passed: [
    "Passed checks",
    "Check passed executions for failures that Miner might have missed.",
  ],
  uncertain: [
    "Uncertain results",
    "Inspect partial evidence and inconclusive results.",
  ],
  diagnostics: [
    "Local signals",
    "Local diagnostics on executions without a flagged metric.",
  ],
  outcome: [
    "Conflicting outcomes",
    "The checks passed, but the latest external miner.outcome score is false.",
  ],
};

type TableProps = {
  api: MinerApi;
  view: View;
  total: number;
  open: (id: number) => void;
  refresh: () => void;
};

function newSeed() {
  return crypto.getRandomValues(new Uint32Array(1))[0] & 0x7fffffff;
}

export function useNodes(api: MinerApi, view: View, enabled: boolean) {
  return useInfiniteQuery({
    queryKey: queryKeys.miner.view(api.scope, "nodes", view),
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam, signal }) => api.nodes(view, pageParam, signal),
    getNextPageParam: (page) => page.cursor ?? undefined,
    enabled,
    staleTime: 12000,
    retry: false,
  });
}

export function NodeTable(props: TableProps) {
  const [selection, setSelection] = useState<{
    lane: AuditLane;
    seed: number;
  }>();
  const { api, view } = props;
  const audit = useQuery({
    queryKey: queryKeys.miner.view(api.scope, "audit", {
      ...view,
      ...selection,
    }),
    queryFn: ({ signal }) =>
      api.audit(view, selection!.lane, selection!.seed, signal),
    enabled: !!selection,
    staleTime: 12000,
    retry: false,
  });
  const sample = audit.data;
  return (
    <div className="mn-table-shell">
      <div className="mn-audit">
        <label>
          Review
          <select
            aria-label="Review sample"
            value={selection?.lane ?? ""}
            onChange={(event) => {
              const lane = event.target.value as AuditLane | "";
              setSelection(lane ? { lane, seed: newSeed() } : undefined);
            }}
          >
            <option value="">All executions</option>
            {Object.entries(samples)
              .filter(([id]) => id !== "outcome" || view.kind === "trace")
              .map(([id, [name]]) => (
                <option key={id} value={id}>
                  {name}
                </option>
              ))}
          </select>
        </label>
        {selection ? (
          <>
            <button
              type="button"
              className="mn-link mn-row"
              disabled={audit.isFetching}
              onClick={() => setSelection({ ...selection, seed: newSeed() })}
            >
              <Shuffle size={13} /> Resample
            </button>
            <span
              aria-live="polite"
              title={
                sample
                  ? `Sample ${sample.sample_id} · seed ${sample.seed}`
                  : undefined
              }
            >
              {sample &&
                `${num(sample.items.length)} of ${num(sample.population)} matching · no charge`}
            </span>
            <p>{samples[selection.lane][1]}</p>
          </>
        ) : (
          <span>Inspect existing results at no charge</span>
        )}
      </div>
      {selection && audit.isError ? (
        <Failure error={audit.error} retry={() => void audit.refetch()} />
      ) : selection && !sample ? (
        <Loading>Choosing a review sample…</Loading>
      ) : selection && !sample?.items.length ? (
        <div className="mn-empty">
          No matches in this view. Try another sample or adjust the filters.
        </div>
      ) : (
        <ExecutionGrid
          key={selection ? sample?.sample_id : view.snapshot}
          {...props}
          sample={selection ? sample : undefined}
        />
      )}
    </div>
  );
}

function ExecutionGrid({
  api,
  view,
  total,
  open,
  refresh,
  sample,
}: TableProps & { sample?: AuditSample }) {
  const result = useNodes(api, view, !sample);
  const rows =
    sample?.items ?? result.data?.pages.flatMap((page) => page.items) ?? [];
  const [top, setTop] = useState(0);
  const [cursor, setCursor] = useState(0);
  const area = useRef<HTMLDivElement>(null);
  function key(e: KeyboardEvent, row: NodeSummary) {
    const el = area.current;
    if (!el) return;
    const step = Math.max(1, Math.floor(el.clientHeight / height) - 1);
    const next = (
      {
        ArrowDown: cursor + 1,
        ArrowUp: cursor - 1,
        Home: 0,
        End: rows.length - 1,
        PageDown: cursor + step,
        PageUp: cursor - step,
      } as Record<string, number>
    )[e.key];
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      open(row.id);
      return;
    }
    if (next === undefined) return;
    e.preventDefault();
    const index = Math.min(rows.length - 1, Math.max(0, next));
    setCursor(index);
    if (index * height < el.scrollTop) el.scrollTop = index * height;
    if ((index + 1) * height > el.scrollTop + el.clientHeight - 36)
      el.scrollTop = (index + 1) * height - el.clientHeight + 36;
  }
  if (!sample && result.isPending)
    return <Loading>Loading executions…</Loading>;
  if (!sample && result.isError)
    return <Failure error={result.error} retry={refresh} />;
  const low = Math.max(0, Math.floor(top / height) - 6);
  const high = Math.min(rows.length, low + 45);
  const indexes = Array.from(
    { length: Math.max(0, high - low) },
    (_, i) => i + low,
  );
  if (rows[cursor] && (cursor < low || cursor >= high)) indexes.push(cursor);
  return (
    <div className="mn-table-shell">
      <div
        className="mn-table"
        role="grid"
        aria-label="Miner executions"
        aria-rowcount={(sample ? rows.length : total) + 1}
        ref={area}
        tabIndex={0}
        aria-activedescendant={
          rows[cursor] ? "mn-row-" + rows[cursor].id : undefined
        }
        onKeyDown={(e) => rows[cursor] && key(e, rows[cursor])}
        onScroll={(e) => {
          const el = e.currentTarget;
          setTop(el.scrollTop);
          if (
            el.scrollHeight - el.scrollTop - el.clientHeight < height * 8 &&
            !sample &&
            result.hasNextPage &&
            !result.isFetching
          )
            void result.fetchNextPage();
        }}
      >
        <div role="row" className="mn-table-head" aria-rowindex={1}>
          {[
            "Execution",
            "Result",
            "Failed checks",
            "Release",
            "Task time",
            "",
          ].map((text, i) => (
            <span role="columnheader" key={i}>
              {text}
            </span>
          ))}
        </div>
        <div style={{ height: height * rows.length, position: "relative" }}>
          {indexes.map((i) => {
            const row = rows[i];
            const failed = byMask(row.failed_mask);
            return (
              <div
                role="row"
                id={"mn-row-" + row.id}
                aria-selected={i === cursor}
                className="mn-table-row"
                aria-rowindex={i + 2}
                key={row.id}
                style={{ top: height * i, height }}
                onClick={() => {
                  setCursor(i);
                  open(row.id);
                }}
              >
                <span role="gridcell">
                  <strong>{row.workflow}</strong>
                  <small>
                    {row.trace_id ?? row.session_id ?? "#" + row.id}
                  </small>
                </span>
                <span role="gridcell">
                  <Result quality={row.quality} />
                </span>
                <span role="gridcell" className="mn-row">
                  {failed.length
                    ? failed.map((m) => (
                        <span key={m} title={family[m].name}>
                          <MetricIcon metric={m} />
                          <span className="sr-only">{family[m].name}</span>
                        </span>
                      ))
                    : (row.reason ?? "—")}
                </span>
                <span role="gridcell">{row.release ?? "—"}</span>
                <span role="gridcell">{stamp(row.source_at)}</span>
                <span role="gridcell">
                  <ChevronRight size={14} />
                </span>
              </div>
            );
          })}
        </div>
      </div>
      <div className="mn-table-footer mn-between">
        <span>
          {sample
            ? `Review sample · ${num(rows.length)} selected`
            : `${num(rows.length)} / ${num(total)} loaded`}{" "}
          · ↑ ↓ move · Enter inspects
        </span>
        {!sample && result.hasNextPage && (
          <button
            className="mn-link"
            disabled={result.isFetching}
            onClick={() => result.fetchNextPage()}
          >
            Load more
          </button>
        )}
      </div>
    </div>
  );
}
