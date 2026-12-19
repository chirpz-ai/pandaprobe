/** Management-plane contracts for Miner. All requests are fenced to their originating project. */
import axios from "axios";
import { client, extractErrorMessage } from "./client";

export type Scope = { org: string; project: string };
export type Kind = "trace" | "session";
export type Quality =
  | "flagged"
  | "passed"
  | "uncertain"
  | "unavailable"
  | "waiting"
  | "stale";
export type Metric =
  | "task_completion"
  | "answer_relevancy"
  | "tool_correctness"
  | "argument_correctness"
  | "faithfulness"
  | "conversation_completeness";
export type State =
  | "DISABLED"
  | "RUNNING"
  | "DRAINING"
  | "PAUSED"
  | "LIMITED"
  | "ERROR";
export type Origin = "live" | "catch_up" | "backfill";
export type Policy = {
  mode: "automatic" | "custom";
  trace_enabled: boolean;
  session_enabled: boolean;
  trust_session_close: boolean;
  cap: number | null;
  uncapped: boolean;
  metrics: Metric[];
  thresholds: Partial<Record<Metric, number>>;
  environments: string[];
  tags: string[];
  excluded_tags: string[];
  excluded_tools: string[];
  excluded_fields: string[];
  share_tools: boolean;
  share_retrieval: boolean;
  trace_quiet_seconds: number;
  session_quiet_seconds: number;
  requests_per_minute: number;
  max_reopens: number;
};
export type Consent = {
  policy_version: string;
  price_version: string;
  allow_egress: true;
  accept_overage: true;
};
export type Status = {
  state: State;
  version: number;
  policy_version: number;
  policy: Policy | null;
  activated_at: string | null;
  since: string | null;
  gap_start: string | null;
  reason: string | null;
  retry_at: string | null;
  pending: number;
  deferred: number;
  oldest_deferred_at: string | null;
  enabled: boolean;
  can_manage: boolean;
  recomputing: boolean;
  requires_approval: boolean;
  dispatch:
    | "ready"
    | "configuration_error"
    | "egress_disabled"
    | "worker_offline"
    | "unknown";
  organization_throughput: {
    requests_per_minute: number;
    input_tokens_per_minute: number;
  };
  required_consent: Pick<Consent, "policy_version" | "price_version">;
};
export type MetricDefinition = {
  metric_name: Metric;
  scope: Kind;
  threshold: number;
  requires: string[];
  template_revision: string;
  questions: { summary: string; type: string; weight: number }[];
  unavailable_if: string[];
};
export type EstimateInput = {
  policy: Policy;
  origin?: Origin;
  kind?: Kind;
  start?: string;
  end?: string;
  example_traces?: number;
  example_sessions?: number;
  event_limit?: number;
  fresh?: boolean;
};
export type Estimate = {
  estimate_id: string;
  sample: number;
  sample_start: string;
  sample_end: string;
  example: boolean;
  trace_scans: number;
  session_scans: number;
  full_period_events: number;
  recommended_cap: number;
  period_end: string;
  additional_events: number;
  allowance: number | null;
  organization_events: number;
  baseline: number;
  unit_price: string;
  plan: string;
  incremental_overage: string;
  overage_without: string;
  overage_with: string;
  assumptions: string;
  sample_eligible_traces: number | null;
  sample_eligible_sessions: number | null;
  sample_reopens: number | null;
  observed_days: number;
  daily_volume_scenarios: Point | null;
};
export type MinerUsage = {
  decision_trace_evals: number;
  decision_session_evals: number;
  total_events: number;
  reserved: number;
  cap: number | null;
  uncapped: boolean;
  remaining: number | null;
  today: number;
  share: number;
  origins: Record<Origin, number>;
  daily: { date: string; trace: number; session: number }[];
  period_start: string;
  period_end: string;
  warning: number | null;
  forecast: Estimate;
  skipped: number;
  deferred: number;
  failed: number;
  retried: number;
  corrected: number;
};
export type Filter = {
  kind: Kind;
  start?: string;
  end?: string;
  environment?: string;
  release?: string;
  metric?: string;
  quality?: Quality;
  issue?: string;
  selection?: string;
  spec?: string;
  policy_version?: number;
  provider_revision?: string;
  adapter?: string;
  workflow?: string;
};
export type View = Filter & { snapshot: string };
export type Scorer = {
  model: string | null;
  epoch: string | null;
  provider_revision: string | null;
  adapter: string;
  policy_version: number;
  spec: string;
  extractor: string | null;
  metrics: Metric[];
  assessed: number;
};
export type Trend = {
  date: string;
  versions: number[];
  total: number;
  flagged: number;
  assessed: number;
};
export type Overview = {
  snapshot: string;
  watermark: number;
  layout: number;
  policy_version: number;
  counts: Record<Quality, number>;
  eligible: number;
  assessed: number;
  coverage: number | null;
  checks: Partial<Record<Metric, { assessed: number; flagged: number }>>;
  unassessed: Record<string, number>;
  queued: number;
  lag_seconds: number;
  last_scan: string | null;
  releases: string[];
  environments: string[];
  trend: Trend[];
  scorers: Scorer[];
  scorers_truncated: boolean;
  time_basis: "source_at";
};
export type Point = [number, number];
export type Bounds = [number, number, number, number];
export type Page<T> = { items: T[]; cursor: string | null; snapshot: string };
export type InboxLane =
  | "active"
  | "severe"
  | "singletons"
  | "unclassified"
  | "reviewing"
  | "quiet"
  | "all";
export type Issue = {
  id: string;
  label: string;
  family: Metric;
  status: string;
  assignee_membership_id: string | null;
  revision: number;
  severity: number;
  rank: number;
  localized: number;
  high_impact_singleton: boolean;
  trend: {
    hours: number;
    end: string;
    recent_eligible: number;
    recent_affected: number;
    prior_eligible: number;
    prior_affected: number;
    excess: number | null;
  };
  affected: number;
  eligible: number;
  population: number;
  rate: number | null;
  interval: Point | null;
  first_seen: string;
  last_seen: string;
  workflow: string;
  environment: string | null;
  anchor: Point;
  focus_position?: Point | null;
  example: number;
  group_version: number;
};
export type IssueDetail = Issue & {
  snapshot: string;
  features: {
    operation: string;
    path: string[];
    parameter: string;
    error: string;
    success_claim: boolean;
    retries: number;
    failed: Metric[];
  };
  representatives: Record<"central" | "severe" | "outlier", number>;
  controls: number[];
  releases: {
    release: string | null;
    eligible: number;
    affected: number;
    rate: number;
    interval: Point;
    last_seen: string;
  }[];
  comparison_spec: string;
  comparison_policy_version: number;
  comparison_provider_revision: string | null;
  comparison: {
    recurrence:
      | "unknown"
      | "awaiting_verification"
      | "observed"
      | "none_observed"
      | "new_signal";
    status:
      | "comparable"
      | "missing_baseline"
      | "insufficient_window"
      | "insufficient_support"
      | "too_many_segments";
    current: string | null;
    baseline: string | null;
    age_start_seconds: number | null;
    duration_seconds: number | null;
    current_matched: number;
    baseline_matched: number;
    current_total: number;
    baseline_total: number;
    current_rate: number | null;
    standardized_baseline_rate: number | null;
    excess_flags: number | null;
    mix_shift: boolean | null;
    mix_distance: number | null;
    dimensions: ("segment" | "language")[];
  };
  excess_flags: number | null;
  reviews: {
    action: string;
    reason: string;
    revision: number;
    at: string;
    actor_id: string | null;
    assignee_membership_id: string | null;
  }[];
};
export type Review = {
  action:
    | "confirm"
    | "assign"
    | "unassign"
    | "dismiss"
    | "mute"
    | "merge"
    | "split"
    | "investigating"
    | "mitigated"
    | "resolved"
    | "reopen"
    | "awaiting_verification";
  reason: string;
  expected_revision: number;
  destination?: string;
  assignee_membership_id?: string;
  targets?: number[];
};
export type NodeSummary = {
  id: number;
  trace_id: string | null;
  workflow: string;
  session_id: string | null;
  release: string | null;
  environment: string | null;
  source_at: string;
  quality: Quality;
  failed_mask: number;
  eligible_mask: number;
  primary_issue: string | null;
  reason: string | null;
};
export type AuditLane =
  | "population"
  | "passed"
  | "uncertain"
  | "diagnostics"
  | "outcome";
export type AuditSample = {
  snapshot: string;
  sample_id: string;
  lane: AuditLane;
  seed: number;
  population: number;
  inclusion_probability: number | null;
  items: NodeSummary[];
};
export type MetricResult = {
  metric_name: Metric;
  score: number | null;
  threshold: number;
  direction: "higher" | "lower";
  passed: boolean | null;
  compatibility_confidence: number;
  diagnostic_only?: boolean;
  calibration_revision?: string | null;
  risk: number | null;
  template_revision: string;
  questions: {
    type: string;
    instructions: string;
    weight: number;
    levels?: string[];
    probabilities: number[];
    confidence: number;
    credit: number | null;
  }[];
};
export type NodeDetail = Omit<
  NodeSummary,
  "id" | "primary_issue" | "failed_mask" | "eligible_mask"
> & {
  target_id: number;
  kind: Kind;
  generation: number;
  metrics: MetricResult[];
  freshness: string;
  session_members: string[];
  local_only?: boolean;
  source_policy?: {
    session_close?: "inferred" | "explicit" | null;
    provisional?: boolean;
  } | null;
  skipped: Partial<Record<Metric, string>>;
  model?: string;
  provider_revision?: string;
  adapter?: string;
  assessment_generation?: number;
  policy_revision?: number;
  assessed_at?: string;
  bundle_revision?: string;
  tool_match?: number | null;
  expected?: {
    provenance: "self_reported";
    specified: boolean;
    tools: string[];
  };
  issues: {
    id: string;
    label: string;
    status: string;
    metric: Metric;
    handles: string[];
    severity: number;
    distance: number | null;
  }[];
  evidence: {
    handle: string;
    trace_id: string;
    span_id?: string;
    parent_id?: string;
    field: string;
    turn?: number;
    availability?: string;
    operation?: string;
    status?: string;
    at?: string;
  }[];
  diagnostics: {
    category: string;
    operation: string;
    handle?: string;
    parameter?: string;
    success_claim?: boolean;
    later_success?: string;
    steps?: number;
    handles?: string[];
  }[];
  deployment: Record<string, string>;
  operations?: string[];
};
export type Edge = [number, number, number, number, boolean];
export type Edges = {
  edges: Edge[];
  truncated: boolean;
  visible_segments: number;
  budget: number;
  cursor: string | null;
  snapshot: string;
};
export type ViewportRequest = {
  lane?: InboxLane;
  tiles: string[];
  nodes?: boolean;
  bounds?: Bounds;
  focus?: number;
  conversation?: number;
  issue?: string;
};
export type ViewportData = {
  overview: Overview;
  issues: Page<Issue>;
  tiles: Record<string, string>;
  links?: Edges;
  path?: Edges | null;
  conversation?: Edges | null;
  nodes?: Page<NodeSummary>;
  detail?: IssueDetail | null;
  members?: Page<NodeSummary>;
};

export type HistoryInput = {
  estimate_id: string;
  kind: Kind;
  origin: Exclude<Origin, "live">;
  expected_version: number;
  start: string;
  end: string;
  event_limit: number;
  fresh: boolean;
  accepted: true;
};
export type Job = {
  id: string;
  origin: HistoryInput["origin"];
  kind: Kind;
  status: "active" | "queued" | "complete" | "cancelled";
  limit: number;
  enqueued: number;
  completed: number;
  start: string;
  end: string;
};
export type SelectionResult = {
  snapshot: string;
  follow_updates: boolean;
  handle: string;
  total: number;
  counts: Partial<Record<Quality, number>>;
  expires_in: number;
};
export type Action = "start" | "pause" | "resume" | "stop" | "configure";
export type Command = {
  action: Action;
  expected_version: number;
  policy?: Policy;
  consent?: Consent;
  estimate_id?: string;
};
export type Changes = {
  snapshot: string;
  watermark: number;
  invalidate: string[];
};

const base = "/v1/miner";
const uid = () =>
  Array.from(crypto.getRandomValues(new Uint8Array(16)), (n) =>
    n.toString(16).padStart(2, "0"),
  ).join("");
const id = (value: string) => encodeURIComponent(value);

export function minerApi(scope: Scope) {
  const get = async <T>(path: string, params?: object, signal?: AbortSignal) =>
    (await client.get<T>(base + path, { params, signal, expectedScope: scope }))
      .data;
  const write = async <T>(
    path: string,
    data: object,
    method: "post" | "patch" = "post",
    params?: object,
  ) =>
    (
      await client.request<T>({
        url: base + path,
        method,
        data,
        params,
        expectedScope: scope,
        headers: { "Idempotency-Key": uid() },
      })
    ).data;
  return {
    scope,
    status: (signal?: AbortSignal) => get<Status>("", {}, signal),
    metrics: (signal?: AbortSignal) =>
      get<{ items: MetricDefinition[] }>("/metrics", {}, signal),
    command: ({ action, ...body }: Command) =>
      write<
        Omit<
          Status,
          | "can_manage"
          | "required_consent"
          | "dispatch"
          | "organization_throughput"
        >
      >(
        action === "configure" ? "" : "/" + action,
        body,
        action === "configure" ? "patch" : "post",
      ),
    estimate: async (data: EstimateInput, signal?: AbortSignal) =>
      (
        await client.post<Estimate>(base + "/estimate", data, {
          expectedScope: scope,
          signal,
        })
      ).data,
    usage: (origin?: Origin, signal?: AbortSignal) =>
      get<MinerUsage>("/usage", { origin }, signal),
    overview: (filter: Filter, signal?: AbortSignal) =>
      get<Overview>("/overview", filter, signal),
    viewport: async (
      filter: Filter,
      data: ViewportRequest,
      signal: AbortSignal,
    ) =>
      (
        await client.post<ViewportData>(base + "/viewport", data, {
          params: filter,
          expectedScope: scope,
          signal,
        })
      ).data,
    changes: (filter: Filter, after: number, signal?: AbortSignal) =>
      get<Changes>("/changes", { ...filter, after }, signal),
    tile: async (view: View, tile: string, signal?: AbortSignal) =>
      (
        await client.get<ArrayBuffer>(base + "/map/" + tile, {
          params: view,
          signal,
          expectedScope: scope,
          responseType: "arraybuffer",
        })
      ).data,
    issues: (
      view: View,
      after?: string,
      signal?: AbortSignal,
      lane?: InboxLane,
    ) =>
      get<Page<Issue>>("/issues", { ...view, limit: 50, after, lane }, signal),
    issue: (view: View, issue: string, signal?: AbortSignal) =>
      get<IssueDetail>("/issues/" + id(issue), view, signal),
    review: (issue: string, body: Review) =>
      write<{
        destination: string | null;
        status: string;
        revision: number;
        assignee_membership_id: string | null;
      }>("/issues/" + id(issue) + "/reviews", body),
    audit: (view: View, lane: AuditLane, seed: number, signal?: AbortSignal) =>
      // A review sample has its own short read-only snapshot. An unrelated
      // new arrival must not make it impossible to review a busy project.
      get<AuditSample>(
        "/audit",
        { ...view, snapshot: undefined, lane, seed, limit: 25 },
        signal,
      ),
    nodes: (view: View, after?: string, signal?: AbortSignal, issue?: string) =>
      get<Page<NodeSummary>>(
        issue ? "/issues/" + id(issue) + "/members" : "/nodes",
        { ...view, limit: 100, after },
        signal,
      ),
    node: (view: Filter, id: number, signal?: AbortSignal) =>
      get<NodeDetail>("/nodes/" + id, view, signal),
    links: (
      view: View,
      [x0, y0, x1, y1]: Bounds,
      focus?: number,
      after?: string,
      signal?: AbortSignal,
    ) =>
      get<Edges>(
        "/session-links",
        { ...view, x0, y0, x1, y1, focus, after, limit: 5000 },
        signal,
      ),
    select: (view: View, polygon: Point[], followLayout?: number) => {
      const { snapshot, ...filter } = view;
      const follow = followLayout !== undefined;
      return write<SelectionResult>(
        "/selections",
        follow
          ? { polygon, layout: followLayout, follow_updates: true }
          : { polygon, snapshot },
        "post",
        follow ? { ...filter, selection: undefined } : view,
      );
    },
    jobs: (signal?: AbortSignal) => get<Job[]>("/backfills", {}, signal),
    history: (body: HistoryInput) => write<Job>("/backfills", body),
    progress: (job: string, signal?: AbortSignal) =>
      get<Job>("/backfills/" + id(job), {}, signal),
    cancel: (job: string) =>
      write<Job>("/backfills/" + id(job) + "/cancel", {}),
  };
}
export type MinerApi = ReturnType<typeof minerApi>;
export function httpCode(error: unknown) {
  return axios.isAxiosError(error) ? error.response?.status : undefined;
}
export function minerError(error: unknown): string {
  if (httpCode(error) === 409)
    return "This view changed. Refresh to load the latest data.";
  const message = extractErrorMessage(error);
  return typeof message === "string"
    ? message
    : "Check your settings and try again.";
}
