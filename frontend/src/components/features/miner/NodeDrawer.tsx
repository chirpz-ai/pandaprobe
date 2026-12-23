import { useRef, useState } from "react";
import Link from "next/link";
import * as Dialog from "@radix-ui/react-dialog";
import { useQuery } from "@tanstack/react-query";
import {
  ArrowUpRight,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  FlaskConical,
  Network,
  X,
} from "lucide-react";
import { useProjectPath } from "@/hooks/useNavigation";
import { EvaluationSidebar } from "@/components/features/EvaluationSidebar";
import { queryKeys } from "@/lib/query/keys";
import type { MetricResult, MinerApi, NodeDetail, View } from "@/lib/api/miner";
import {
  family,
  MetricIcon,
  Failure,
  Loading,
  Result,
  percent,
  stamp,
  readable,
  duration,
  colors,
} from "./shared";
import { WORLD } from "./geometry";

function Diagnostic({ item: d }: { item: NodeDetail["diagnostics"][number] }) {
  const category = readable(d.category);
  return (
    <p className="mn-diagnostic">
      <strong>{category.charAt(0).toUpperCase() + category.slice(1)}</strong>
      {d.handle && <b>{d.handle}</b>}
      <span>
        {d.operation}
        {d.parameter && " · " + d.parameter}
        {d.success_claim && " · followed by a success claim"}
        {d.later_success &&
          " · " + d.later_success + " succeeded on a separate call"}
        {d.steps && d.handles && (
          <>
            {" "}
            · {d.steps === 1 ? "One call" : d.steps + " steps"} repeated three
            times ({d.handles.join(", ")})
          </>
        )}
      </span>
    </p>
  );
}

function CheckResult({ item }: { item: MetricResult }) {
  return (
    <details
      className="mn-metric"
      style={colors(item.metric_name)}
      open={item.passed === false}
    >
      <summary>
        <MetricIcon metric={item.metric_name} />
        <strong>
          {item.diagnostic_only
            ? "Tool selection"
            : family[item.metric_name].name}
        </strong>
        <span className="mn-value">
          {percent(
            item.diagnostic_only ? item.questions[0]?.credit : item.score,
          )}
        </span>
        {item.diagnostic_only ? (
          <span className="mn-hint">Diagnostic</span>
        ) : (
          <Result
            quality={
              item.passed === null
                ? "unavailable"
                : item.passed
                  ? "passed"
                  : "flagged"
            }
          />
        )}
        <ChevronDown size={13} />
      </summary>
      <div>
        {item.diagnostic_only ? (
          <p>
            Expected tools were unavailable. This selection diagnostic has no
            pass threshold and does not affect the trace verdict.
          </p>
        ) : item.score === null ? (
          <p>
            The judge found no applicable questions. This check has no score and
            cannot pass or fail.
          </p>
        ) : (
          <>
            {item.metric_name === "confidence" && (
              <p>
                This score grades the agent’s actions on a 0–10 scale,
                normalized to 0–1. Provider confidence describes the judge’s
                answer.
              </p>
            )}
            <div className="mn-scorebar">
              <i style={{ width: percent(item.score, 3) }} />
              <b style={{ left: percent(item.threshold, 3) }} />
            </div>
            <p>
              Pass {item.direction === "higher" ? "≥" : "≤"}{" "}
              {percent(item.threshold)} · Compatibility confidence{" "}
              {percent(item.compatibility_confidence)}
            </p>
            <p>
              {item.risk === null
                ? "Uncalibrated. Compatibility confidence summarizes the judge’s answers."
                : "Calibrated risk " +
                  percent(item.risk) +
                  (item.calibration_revision
                    ? " · " + item.calibration_revision
                    : "")}
            </p>
          </>
        )}
        {item.questions.map((q, i) => (
          <div className="mn-question" key={i}>
            <span>
              Q{i + 1} ·{" "}
              {q.type === "noul"
                ? "Yes / no"
                : q.type === "score"
                  ? "Rating"
                  : "Choice"}{" "}
              · weight {q.weight} ·{" "}
              {q.credit === null
                ? "Inapplicable"
                : "credit " + percent(q.credit)}{" "}
              · Provider confidence {percent(q.confidence)}
            </span>
            <p>
              {q.instructions
                .split(/(\x60[^\x60\n]+\x60)/g)
                .map((part, index) =>
                  index % 2 ? (
                    <code key={index}>{part.slice(1, -1)}</code>
                  ) : (
                    part
                  ),
                )}
            </p>
            {(q.type === "noul"
              ? [q.probabilities[0], 1 - q.probabilities[0]]
              : q.probabilities
            ).map((v, l) => (
              <div className="mn-probability" key={l}>
                <span>
                  {q.type === "noul"
                    ? l
                      ? "No"
                      : "Yes"
                    : (q.order?.[l] ?? q.levels?.[l] ?? l)}
                </span>
                <i>
                  <i style={{ width: percent(v, 3) }} />
                </i>
                <span>{percent(v)}</span>
              </div>
            ))}
          </div>
        ))}
        <p>Template {item.template_revision}</p>
      </div>
    </details>
  );
}

type Props = {
  api: MinerApi;
  view: View;
  id: number;
  links: boolean;
  onClose: () => void;
  inspect: (id: number) => void;
  showIssue: (id: string) => void;
};
function Conversation({
  api,
  view,
  id,
  links,
  inspect,
  node,
}: Props & { node: NodeDetail }) {
  const [expanded, setExpanded] = useState(links);
  const base = useProjectPath();
  const path = useQuery({
    queryKey: queryKeys.miner.view(api.scope, "conversation", { ...view, id }),
    queryFn: ({ signal }) =>
      api.links(view, [0, 0, WORLD, WORLD], id, undefined, signal),
    enabled: expanded && view.kind === "trace",
    staleTime: Infinity,
    retry: false,
  });
  const before = path.data?.edges.find((e) => e[1] === id);
  const after = path.data?.edges.find((e) => e[0] === id);
  const turn = before ? before[2] + 1 : after?.[2];
  return (
    <div className="mn-section">
      <div className="mn-between">
        <h3>
          <Network size={14} />
          Session
        </h3>
        <Link
          className="mn-link"
          href={base + "/sessions/" + encodeURIComponent(node.session_id!)}
        >
          Show conversation <ArrowUpRight size={13} />
        </Link>
      </div>
      <p>{node.session_id}</p>
      {view.kind === "session" ? (
        <div className="mn-path">
          {node.session_members.map((trace, i) => (
            <Link key={trace} href={base + "/traces/" + trace}>
              Turn {i + 1} <ArrowUpRight size={12} />
            </Link>
          ))}
        </div>
      ) : !expanded ? (
        <button className="mn-btn" onClick={() => setExpanded(true)}>
          Show adjacent turns
        </button>
      ) : path.isPending ? (
        <Loading>Finding turns…</Loading>
      ) : (
        <>
          <div className="mn-between">
            <button
              className="mn-btn"
              disabled={!before}
              onClick={() => before && inspect(before[0])}
            >
              <ChevronLeft size={13} />
              Previous
            </button>
            <span>{turn ? "Turn " + turn : "No visible neighbors"}</span>
            <button
              className="mn-btn"
              disabled={!after}
              onClick={() => after && inspect(after[1])}
            >
              Next
              <ChevronRight size={13} />
            </button>
          </div>
          {before && (
            <p>
              {duration(before[3] / 1000)} since the previous turn started
              {before[4] ? " · execution times overlap" : ""}
            </p>
          )}
          <p>
            {path.isError
              ? "Connections unavailable. "
              : path.data?.truncated
                ? "Some links are hidden. "
                : ""}
            Filters can hide a neighbor. Timing alone does not prove causation.
          </p>
        </>
      )}
    </div>
  );
}

export function NodeDrawer(props: Props) {
  const { view, id, api, onClose, showIssue } = props;
  const base = useProjectPath();
  const [evaluation, setEvaluation] = useState(false);
  const overview = useRef<HTMLHeadingElement>(null);
  const checks = useRef<HTMLHeadingElement>(null);
  const sources = useRef<HTMLHeadingElement>(null);
  const versions = useRef<HTMLHeadingElement>(null);
  function jump(heading: HTMLHeadingElement | null) {
    if (!heading) return;
    heading.focus({ preventScroll: true });
    heading.scrollIntoView({ block: "start" });
  }
  // A matched pass may lie outside the active failure filter. Scope the lookup
  // to the same project and target kind, and reacquire the current generation.
  const node = useQuery({
    queryKey: queryKeys.miner.view(api.scope, "node", {
      kind: view.kind,
      id,
      snapshot: view.snapshot,
    }),
    queryFn: ({ signal }) => api.node({ kind: view.kind }, id, signal),
    gcTime: 0,
    retry: false,
    refetchInterval: 15000,
  });
  const data = node.isError ? undefined : node.data;
  const target = data?.trace_id ?? data?.session_id;
  const signal =
    data?.diagnostics.find((d) => d.success_claim) ?? data?.diagnostics[0];
  if (evaluation && target)
    return (
      <EvaluationSidebar
        mode={view.kind}
        open
        onClose={() => setEvaluation(false)}
        targetIds={[target]}
      />
    );
  return (
    <Dialog.Root
      open
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
    >
      <Dialog.Portal>
        <Dialog.Overlay className="mn-shade" />
        <Dialog.Content className="miner mn-drawer ph-no-capture">
          <div className="mn-drawer-head">
            <div>
              <Dialog.Title>
                {view.kind === "trace" ? "Trace" : "Session"} #{id}
              </Dialog.Title>
              <Dialog.Description>
                Current assessment and evidence
              </Dialog.Description>
            </div>
            <Dialog.Close className="mn-ghost" aria-label="Close inspection">
              <X size={17} />
            </Dialog.Close>
          </div>
          {data && (
            <nav className="mn-drawer-nav" aria-label="Inspection sections">
              <button onClick={() => jump(overview.current)}>Overview</button>
              <button onClick={() => jump(checks.current)}>
                Checks <span>{data.metrics.length}</span>
              </button>
              <button onClick={() => jump(sources.current)}>
                Sources <span>{data.evidence.length}</span>
              </button>
              <button onClick={() => jump(versions.current)}>Versions</button>
            </nav>
          )}
          {node.isError ? (
            <Failure error={node.error} retry={() => node.refetch()} />
          ) : !data ? (
            <Loading>Resolving evidence…</Loading>
          ) : (
            <div className="mn-drawer-body" key={data.generation}>
              <div className="mn-section">
                <div className="mn-between">
                  <h3 ref={overview} tabIndex={-1}>
                    {data.workflow}
                  </h3>
                  <Result quality={data.quality} />
                </div>
                <p>
                  {stamp(data.source_at)} · {data.environment ?? "Untagged"} ·{" "}
                  {data.release ?? "No release"}
                </p>
                {signal && <Diagnostic item={signal} />}
                {data.reason && <p>{readable(data.reason)}</p>}
                {data.source_policy?.session_close && (
                  <p>
                    {data.source_policy.session_close === "explicit"
                      ? "Closed by a signal from the app"
                      : "Closure inferred after inactivity"}
                  </p>
                )}
                {data.source_policy?.provisional && (
                  <p>
                    Provisional scan. The trace was still changing at the
                    five-minute deadline.
                  </p>
                )}
                {data.trace_id && (
                  <Link
                    className="mn-link"
                    href={base + "/traces/" + data.trace_id}
                  >
                    Open trace waterfall <ArrowUpRight size={13} />
                  </Link>
                )}
                <div className="mn-row">
                  {!!target && (
                    <button
                      className="mn-btn"
                      onClick={() => setEvaluation(true)}
                    >
                      <FlaskConical size={13} /> Run detailed evaluation
                    </button>
                  )}
                </div>
                <p>
                  Separate evaluation · one event per selected metric for this{" "}
                  {view.kind}. Review the estimate before submitting.
                </p>
              </div>
              {data.session_id && <Conversation {...props} node={data} />}
              {!!data.issues.length && (
                <div className="mn-section">
                  <h3>Related issues</h3>
                  {data.issues.map((issue) => (
                    <button
                      key={issue.id + issue.metric}
                      className="mn-example"
                      onClick={() => showIssue(issue.id)}
                    >
                      <MetricIcon metric={issue.metric} />
                      {issue.label}{" "}
                      <span title={issue.handles.join(" · ")}>
                        {issue.handles.length > 0 &&
                          issue.handles.length +
                            (issue.handles.length === 1
                              ? " source"
                              : " sources")}
                        <ChevronRight size={12} />
                      </span>
                    </button>
                  ))}
                </div>
              )}
              <div className="mn-section">
                <h3 ref={checks} tabIndex={-1}>
                  Decision checks
                </h3>
                {data.local_only && (
                  <p>Local evidence only. No decision event was charged.</p>
                )}
                {!data.metrics.length && (
                  <p>No current decision scores are available.</p>
                )}
                {[...data.metrics]
                  .sort(
                    (a, b) =>
                      Number(b.passed === false) - Number(a.passed === false),
                  )
                  .map((item) => (
                    <CheckResult item={item} key={item.metric_name} />
                  ))}
                {data.tool_match != null && (
                  <p className="break-words">
                    Expected tool match {percent(data.tool_match)}
                    {data.expected?.specified && (
                      <>
                        {" "}
                        ·{" "}
                        {data.expected.tools.length
                          ? "Expected " + data.expected.tools.join(", ")
                          : "No tool calls expected"}
                      </>
                    )}
                  </p>
                )}
                {Object.entries(data.skipped).map(([key, reason]) => (
                  <div className="mn-skipped" key={key}>
                    <span>{family[key as keyof typeof family].name}</span>
                    <span>{readable(reason ?? "Unavailable")}</span>
                  </div>
                ))}
              </div>
              <div className="mn-section">
                <h3 ref={sources} tabIndex={-1}>
                  Evidence
                </h3>
                {data.diagnostics
                  .filter((item) => item !== signal)
                  .map((item, i) => (
                    <Diagnostic item={item} key={i} />
                  ))}
                {!data.evidence.length && <p>No current source references.</p>}
                {data.evidence.map((ref) => (
                  <Link
                    key={ref.handle}
                    className="mn-ref"
                    href={
                      base +
                      "/traces/" +
                      ref.trace_id +
                      (ref.span_id ? "?span=" + ref.span_id : "")
                    }
                  >
                    <b>{ref.handle}</b>
                    <span>
                      {ref.turn ? "Turn " + ref.turn + " · " : ""}
                      {ref.operation ?? ref.span_kind ?? "Trace"} / {ref.field}
                      <small>
                        {ref.status} · {ref.availability ?? "available"}
                        {ref.span_id ? " · " + ref.span_id : ""}
                      </small>
                    </span>
                    <ArrowUpRight size={13} />
                  </Link>
                ))}
                <p>
                  References identify recorded fields. A flag alone cannot
                  establish root cause.
                </p>
              </div>
              <div className="mn-section">
                <h3 ref={versions} tabIndex={-1}>
                  Provenance
                </h3>
                <dl className="mn-facts">
                  <dt>Evidence</dt>
                  <dd>
                    {data.freshness} · v{data.generation}
                  </dd>
                  {data.assessed_at && (
                    <>
                      <dt>Assessed</dt>
                      <dd>{stamp(data.assessed_at)}</dd>
                    </>
                  )}
                  {data.model && (
                    <>
                      <dt>Model</dt>
                      <dd>{data.model}</dd>
                      {data.provider_revision && (
                        <>
                          <dt>Provider revision</dt>
                          <dd>{data.provider_revision}</dd>
                        </>
                      )}
                      <dt>Bundle</dt>
                      <dd>{data.bundle_revision?.slice(0, 16)}</dd>
                      <dt>Policy</dt>
                      <dd>v{data.policy_revision}</dd>
                    </>
                  )}
                  {Object.entries(data.deployment).map(([name, value]) => (
                    <div className="mn-pair" key={name}>
                      <dt>{readable(name)}</dt>
                      <dd>{value}</dd>
                    </div>
                  ))}
                </dl>
                <p>Deployment identifiers are self-reported.</p>
              </div>
            </div>
          )}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
