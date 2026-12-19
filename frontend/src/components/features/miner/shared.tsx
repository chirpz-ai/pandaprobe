import { useEffect, useState, type ReactNode, type CSSProperties } from "react";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import {
  AlertTriangle,
  BookOpen,
  Braces,
  CheckCheck,
  CircleHelp,
  LoaderCircle,
  MessageCircle,
  MessagesSquare,
  Wrench,
} from "lucide-react";
import { queryKeys } from "@/lib/query/keys";
import {
  minerError,
  type EstimateInput,
  type Metric,
  type MinerApi,
  type Policy,
  type Quality,
} from "@/lib/api/miner";

export const family = {
  task_completion: {
    name: "Task Completion",
    icon: CheckCheck,
    color: "#ff8277",
    light: "#b83d37",
    bit: 2,
  },
  argument_correctness: {
    name: "Argument Correctness",
    icon: Braces,
    color: "#ff9e59",
    light: "#ac4e0b",
    bit: 4,
  },
  tool_correctness: {
    name: "Tool Correctness",
    icon: Wrench,
    color: "#f2c357",
    light: "#8c6205",
    bit: 16,
  },
  faithfulness: {
    name: "Faithfulness",
    icon: BookOpen,
    color: "#b095ff",
    light: "#7951c7",
    bit: 8,
  },
  answer_relevancy: {
    name: "Answer Relevancy",
    icon: MessageCircle,
    color: "#53ceeb",
    light: "#08798c",
    bit: 1,
  },
  conversation_completeness: {
    name: "Conversation Completeness",
    icon: MessagesSquare,
    color: "#77d9ad",
    light: "#147255",
    bit: 32,
  },
} as const;
export const metrics = Object.keys(family) as Metric[];
export const labels: Record<Quality, string> = {
  waiting: "Waiting",
  passed: "Passed",
  flagged: "Flagged",
  uncertain: "Uncertain",
  unavailable: "Unavailable",
  stale: "Stale",
};
export const byMask = (mask: number) =>
  metrics.filter((m) => !!(family[m].bit & mask));
export const num = (value: number) => value.toLocaleString("en-US");
export const compact = (n: number) =>
  n < 10000
    ? num(n)
    : Intl.NumberFormat("en-US", {
        notation: "compact",
        maximumFractionDigits: 1,
      }).format(n);
export const percent = (n: number | null | undefined, places = 1) =>
  n == null ? "—" : (100 * n).toFixed(places) + "%";
export const usd = (n: number | string) =>
  Intl.NumberFormat("en-US", {
    style: "currency",
    currency: "USD",
    minimumFractionDigits: 2,
    maximumFractionDigits: Math.abs(Number(n)) < 0.01 ? 3 : 2,
  }).format(Number(n));
export const date = (iso: string) =>
  new Date(iso).toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    timeZone: "UTC",
  });
export const stamp = (iso: string) =>
  new Date(iso).toLocaleString("en-US", {
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
    second: "2-digit",
    timeZone: "UTC",
  }) + " UTC";
export const duration = (sec: number) =>
  sec < 60
    ? Math.round(sec) + "s"
    : sec < 3600
      ? Math.round(sec / 60) + "m"
      : Math.round(sec / 3600) + "h";
export const readable = (v: string) => v.replaceAll("_", " ");
export const colors = (metric: Metric) =>
  ({
    "--tone-dark": family[metric].color,
    "--tone-light": family[metric].light,
  }) as CSSProperties;

export function MetricIcon({
  metric,
  size = 14,
}: {
  metric: Metric;
  size?: number;
}) {
  const Icon = family[metric]?.icon ?? CircleHelp;
  return (
    <Icon aria-hidden size={size} className="mn-tone" style={colors(metric)} />
  );
}

export function Result({ quality }: { quality: Quality }) {
  return (
    <span className={"mn-result mn-" + quality}>
      <i />
      {labels[quality]}
    </span>
  );
}

export function Loading({
  children = "Loading Miner…",
}: {
  children?: ReactNode;
}) {
  return (
    <div role="status" className="mn-center">
      <LoaderCircle className="mn-spin" aria-hidden size={16} />
      {children}
    </div>
  );
}

export function Failure({
  error,
  retry,
}: {
  error: unknown;
  retry?: () => void;
}) {
  return (
    <div className="mn-warning" role="alert">
      <AlertTriangle aria-hidden size={15} />
      <span>{minerError(error)}</span>
      {retry && (
        <button className="mn-btn" onClick={retry}>
          Refresh
        </button>
      )}
    </div>
  );
}

export function Segments<T extends string>({
  name,
  value,
  choices,
  onChange,
}: {
  name: string;
  value: T;
  choices: readonly (readonly [T, ReactNode])[];
  onChange: (value: T) => void;
}) {
  return (
    <div className="mn-segments" role="group" aria-label={name}>
      {choices.map(([key, label]) => (
        <button
          type="button"
          key={key}
          aria-pressed={value === key}
          onClick={() => onChange(key)}
        >
          {label}
        </button>
      ))}
    </div>
  );
}

export const defaultPolicy: Policy = {
  mode: "automatic",
  trace_enabled: true,
  session_enabled: true,
  cap: 10000,
  uncapped: false,
  metrics: [],
  thresholds: {},
  environments: [],
  tags: [],
  excluded_tags: [],
  excluded_tools: [],
  excluded_fields: [],
  share_tools: true,
  share_retrieval: true,
  trace_quiet_seconds: 60,
  session_quiet_seconds: 1800,
  trust_session_close: false,
  requests_per_minute: 300,
  max_reopens: 3,
};

export function useEstimate(
  api: MinerApi,
  request: EstimateInput,
  valid = true,
) {
  const payload = JSON.stringify(request);
  const [settled, setSettled] = useState(payload);
  useEffect(() => {
    const handle = setTimeout(() => setSettled(payload), 350);
    return () => clearTimeout(handle);
  }, [payload]);
  const query = useQuery({
    queryKey: queryKeys.miner.view(api.scope, "estimate", request),
    queryFn: ({ signal }) => api.estimate(request, signal),
    enabled: valid && payload === settled,
    // Keep the editable example fields mounted through the debounce. A
    // previous response must never unlock approval or a history submission.
    placeholderData:
      request.example_traces === undefined ? undefined : keepPreviousData,
    retry: false,
    staleTime: 15000,
  });
  return {
    ...query,
    ready: !!(
      valid &&
      query.data?.estimate_id &&
      !query.isPlaceholderData &&
      payload === settled &&
      !query.isFetching &&
      !query.isError
    ),
  };
}
