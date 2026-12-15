import { fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import AnalyticsPage from "@/app/org/[orgId]/project/[projectId]/analytics/page";
import { tickIndices, timeScale, valueScale } from "@/components/charts/scales";
import { histogram } from "@/components/features/analytics/ScoreCharts";
import { getTraceAnalytics } from "@/lib/api/traces";
import { getSessionAnalytics } from "@/lib/api/sessions";
import {
  getTraceScoreSummary,
  getTraceScoreDistribution,
  getTraceScoreTrend,
  getSessionScoreSummary,
  getSessionScoreDistribution,
  getSessionScoreTrend,
} from "@/lib/api/evaluations";

jest.mock("@/components/providers/ProjectProvider", () => ({
  useProject: () => ({ currentProject: { id: "project" } }),
}));
jest.mock("@/lib/api/traces", () => ({ getTraceAnalytics: jest.fn() }));
jest.mock("@/lib/api/sessions", () => ({ getSessionAnalytics: jest.fn() }));
jest.mock("@/lib/api/evaluations", () => ({
  getTraceScoreSummary: jest.fn(),
  getTraceScoreTrend: jest.fn(),
  getTraceScoreDistribution: jest.fn(),
  getSessionScoreSummary: jest.fn(),
  getSessionScoreTrend: jest.fn(),
  getSessionScoreDistribution: jest.fn(),
}));

const day = (ago: number) =>
  new Date(Date.now() - ago * 86400000).toISOString().slice(0, 10) +
  "T00:00:00Z";
const score = {
  metric_name: "tool_correctness",
  avg_score: 0.5,
  min_score: 0,
  max_score: 1,
  median_score: 0.5,
  success_count: 2,
  failed_count: 1,
  latest_score_at: null,
};
const perfect = { bucket: 11, bucket_min: 1, bucket_max: 1, count: 1 };
const trend = {
  metric_name: score.metric_name,
  bucket: day(1),
  avg_score: 0.5,
  count: 2,
};

function renderAnalytics() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity } },
  });
  render(
    <QueryClientProvider client={client}>
      <AnalyticsPage />
    </QueryClientProvider>,
  );
}

beforeAll(() => {
  global.ResizeObserver = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
});

beforeEach(() => {
  jest.clearAllMocks();
  jest.mocked(getTraceAnalytics).mockResolvedValue([]);
  jest.mocked(getSessionAnalytics).mockResolvedValue([]);
  jest.mocked(getTraceScoreSummary).mockResolvedValue([]);
  jest.mocked(getSessionScoreSummary).mockResolvedValue([]);
  jest.mocked(getTraceScoreDistribution).mockResolvedValue([perfect]);
  jest.mocked(getSessionScoreDistribution).mockResolvedValue([perfect]);
  jest.mocked(getTraceScoreTrend).mockResolvedValue([trend]);
  jest.mocked(getSessionScoreTrend).mockResolvedValue([trend]);
});

it("keeps large totals in the chart and marks only the chosen activity button", async () => {
  jest.mocked(getTraceAnalytics).mockImplementation(async ({ metric }) =>
    metric === "tokens"
      ? [1_000_000_000_000, 234_567_890_123].map((tokens, i) => ({
          bucket: day(2 - i),
          prompt_tokens: tokens - 1,
          completion_tokens: 1,
          total_tokens: tokens,
          total_cost: 0,
        }))
      : [],
  );
  renderAnalytics();
  await screen.findByText("No measurements in this period");
  const group = screen.getByRole("group", { name: "Activity metric" });
  const buttons = within(group);
  const tokens = buttons.getByRole("button", { name: "Tokens" });
  fireEvent.click(tokens);
  expect(
    await screen.findByRole("heading", {
      name: "Total tokens 1,234,567,890,123",
    }),
  ).toBeVisible();
  expect(tokens).toHaveAttribute("aria-pressed", "true");
  expect(buttons.getAllByRole("button").map((b) => b.textContent)).toEqual([
    "Volume",
    "Errors",
    "Latency",
    "Tokens",
  ]);
  const volume = buttons.getByRole("button", { name: "Volume" });
  expect(volume).toHaveAttribute("aria-pressed", "false");
  fireEvent.click(volume);
  expect(screen.getByRole("heading", { name: "Trace volume —" })).toBeVisible();
  expect(buttons.getByRole("button", { pressed: true })).toBe(volume);
});

it("plots error counts, latency and stacked token usage from the existing shared payloads", async () => {
  const trace = {
    bucket: day(1),
    trace_count: 10,
    error_count: 2,
    avg_latency_ms: 500,
    p50_latency_ms: 450,
    p90_latency_ms: 800,
    p99_latency_ms: null,
  };
  jest.mocked(getTraceAnalytics).mockImplementation(async ({ metric }) => {
    if (metric === "models")
      return [
        { model: "alpha", call_count: 3, total_tokens: 4, total_cost: 0.001 },
        { model: "beta", call_count: 1, total_tokens: 6, total_cost: 0.002 },
      ];
    if (metric === "tokens")
      return [
        {
          bucket: day(1),
          total_tokens: 10,
          prompt_tokens: 8,
          completion_tokens: 2,
          total_cost: 0.003,
        },
      ];
    return [{ ...trace, bucket: day(3), error_count: 0 }, trace];
  });
  renderAnalytics();
  const chart = await screen.findByRole("slider", { name: "Trace volume" });
  expect(chart).toHaveAttribute(
    "aria-valuetext",
    expect.stringContaining("Traces 10, 2 errors"),
  );
  fireEvent.keyDown(chart, { key: "ArrowLeft" });
  expect(chart).toHaveAttribute(
    "aria-valuetext",
    expect.stringContaining("No observations"),
  );
  fireEvent.keyDown(chart, { key: "ArrowLeft" });
  expect(chart).toHaveAttribute(
    "aria-valuetext",
    expect.stringContaining("Traces 10, 0 errors"),
  );
  fireEvent.click(screen.getByRole("button", { name: "Errors" }));
  expect(screen.getByRole("heading", { name: "Trace errors 2" })).toBeVisible();
  expect(screen.getByRole("slider")).toHaveAttribute(
    "aria-valuetext",
    expect.stringContaining("Errors 2, 20.0% of traces"),
  );
  fireEvent.click(screen.getByRole("button", { name: "Latency" }));
  expect(
    screen.getByRole("heading", { name: "Peak P99 latency —" }),
  ).toBeVisible();
  const latency = screen.getByRole("slider");
  expect(latency).toHaveAttribute(
    "aria-valuetext",
    expect.stringContaining("Avg 500ms, P50 450ms, P90 800ms, P99 —"),
  );
  expect(latency.querySelector("path")).toHaveAttribute(
    "d",
    expect.stringMatching(/^M[^L]+M[^L]+$/),
  );
  const activity = screen.getByRole("group", { name: "Activity metric" });
  fireEvent.click(within(activity).getByRole("button", { name: "Tokens" }));
  expect(
    screen.getByRole("heading", { name: "Total tokens 10" }),
  ).toBeVisible();
  expect(screen.getByRole("slider")).toHaveAttribute(
    "aria-valuetext",
    expect.stringContaining("Prompt 8, Completion 2, 10 tokens total"),
  );
  expect(
    screen.queryByRole("button", { name: /cost/i }),
  ).not.toBeInTheDocument();
  expect(screen.queryByText(/\$/)).not.toBeInTheDocument();
  const models = screen.getByRole("group", { name: "Compare models by" });
  const betaColor = screen.getByTitle("beta").firstElementChild?.className;
  fireEvent.click(within(models).getByRole("button", { name: "Tokens" }));
  const topModel = within(
    screen.getByRole("list", { name: "Tokens" }),
  ).getAllByRole("listitem")[0];
  expect(topModel).toHaveTextContent("beta");
  expect(topModel.firstElementChild?.className).toBe(betaColor);
  expect(within(topModel).getByText("60.0%")).toBeInTheDocument();
  expect(getTraceAnalytics).toHaveBeenCalledTimes(3);
});

it("links the selected score row to its details and keeps the chart view when changing metrics", async () => {
  const second = { ...score, metric_name: "coherence", success_count: 1 };
  jest.mocked(getTraceScoreSummary).mockResolvedValue([second, score]);
  renderAnalytics();
  await screen.findByRole("slider", { name: "Score distribution" });
  const summary = within(screen.getByRole("region", { name: "Score summary" }));
  const first = summary.getByRole("button", { name: /^tool_correctness/ });
  const next = summary.getByRole("button", { name: /^coherence/ });
  const details = summary.getByRole("region", {
    name: "Selected metric tool_correctness",
  });
  expect(first).toHaveAttribute("aria-controls", details.id);
  expect(first).toHaveAttribute("aria-pressed", "true");
  fireEvent.click(within(details).getByRole("button", { name: "Trend" }));
  await within(details).findByRole("slider", {
    name: "Average score over time",
  });
  fireEvent.click(next);
  expect(next).toHaveAttribute("aria-controls", details.id);
  expect(next).toHaveAttribute("aria-pressed", "true");
  expect(first).toHaveAttribute("aria-pressed", "false");
  expect(details).toHaveAccessibleName("Selected metric coherence");
  await within(details).findByRole("slider", {
    name: "Average score over time",
  });
  expect(getTraceScoreTrend).toHaveBeenLastCalledWith(
    expect.objectContaining({ metric_name: second.metric_name }),
  );
  const search = summary.getByRole("textbox", { name: "Find metric" });
  fireEvent.change(search, { target: { value: "tool" } });
  expect(details).toHaveAccessibleName("Selected metric tool_correctness");
  fireEvent.click(summary.getByRole("button", { name: "Clear search" }));
  expect(details).toHaveAccessibleName("Selected metric coherence");
  expect(summary.getByRole("button", { name: /^coherence/ })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
});

it("keeps scores independently available and skips numeric charts for missing evidence", async () => {
  jest.mocked(getTraceScoreSummary).mockResolvedValue([
    score,
    {
      ...score,
      metric_name: "missing",
      success_count: 0,
      failed_count: 5,
      avg_score: null,
      min_score: null,
      max_score: null,
      median_score: null,
    },
  ]);
  renderAnalytics();
  await screen.findByRole("slider", { name: "Score distribution" });
  expect(
    screen.getByText("No measurements in this period"),
  ).toBeInTheDocument();
  const search = screen.getByRole("textbox", { name: "Find metric" });
  fireEvent.change(search, { target: { value: "tool correctness" } });
  expect(
    screen.getByRole("button", { name: /^tool_correctness/ }),
  ).toHaveAttribute("aria-pressed", "true");
  fireEvent.change(search, { target: { value: "unknown" } });
  expect(screen.getByText("No matching metrics")).toBeInTheDocument();
  expect(
    screen.queryByRole("region", { name: /^Selected metric/ }),
  ).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Clear search" }));
  fireEvent.click(screen.getByRole("button", { name: /^missing/ }));
  expect(
    screen.getByText("No numeric scores for this metric"),
  ).toBeInTheDocument();
  expect(screen.getByText("5")).toBeInTheDocument();
  expect(screen.queryByRole("slider")).not.toBeInTheDocument();
  expect(getTraceScoreDistribution).toHaveBeenCalledTimes(1);
});

it("scopes summary, distribution and trend queries by target, interval and range", async () => {
  jest.mocked(getTraceScoreSummary).mockResolvedValue([score]);
  jest.mocked(getSessionScoreSummary).mockResolvedValue([score]);
  jest.mocked(getSessionAnalytics).mockResolvedValue([
    {
      bucket: day(3),
      session_count: 1,
      avg_traces_per_session: 4,
      avg_session_duration_ms: null,
    },
    {
      bucket: day(1),
      session_count: 3,
      avg_traces_per_session: 2,
      avg_session_duration_ms: 234,
    },
  ]);
  renderAnalytics();
  await screen.findByRole("slider", { name: "Score distribution" });
  fireEvent.click(screen.getByRole("button", { name: "Trend" }));
  await screen.findByRole("slider", { name: "Average score over time" });
  const dates = jest.mocked(getTraceScoreSummary).mock.calls[0][0]!;
  expect(getTraceScoreTrend).toHaveBeenCalledWith({
    ...dates,
    metric_name: score.metric_name,
    granularity: "day",
  });
  fireEvent.click(screen.getByRole("button", { name: "Sessions" }));
  await screen.findByRole("slider", { name: "Score distribution" });
  expect(getSessionScoreDistribution).toHaveBeenCalledWith({
    ...dates,
    metric_name: score.metric_name,
    buckets: 10,
  });
  expect(
    screen.getByRole("heading", { name: "Session volume 4" }),
  ).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Traces / session" }));
  expect(
    screen.getByRole("heading", { name: "Average traces per session 2.50" }),
  ).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Duration" }));
  expect(
    screen.getByRole("heading", {
      name: "Peak average session duration 234ms",
    }),
  ).toBeVisible();
  const activity = screen.getByRole("group", { name: "Activity metric" });
  fireEvent.click(within(activity).getByRole("button", { name: "Sessions" }));
  fireEvent.click(screen.getByRole("button", { name: "Trend" }));
  await screen.findByRole("slider", { name: "Average score over time" });
  expect(getSessionScoreTrend).toHaveBeenCalledWith({
    ...dates,
    metric_name: score.metric_name,
    granularity: "day",
  });
  fireEvent.click(screen.getByRole("button", { name: "90d" }));
  await screen.findByRole("slider", { name: "Session volume" });
  await screen.findByRole("slider", { name: "Average score over time" });
  const range = jest.mocked(getSessionAnalytics).mock.calls.at(-1)![0];
  expect(range.granularity).toBe("week");
  expect(getSessionScoreSummary).toHaveBeenLastCalledWith({
    date_from: range.started_after,
    date_to: range.started_before,
  });
  expect(getSessionScoreTrend).toHaveBeenLastCalledWith({
    date_from: range.started_after,
    date_to: range.started_before,
    metric_name: score.metric_name,
    granularity: "week",
  });
});

it("isolates request errors and lets a panel retry", async () => {
  jest
    .mocked(getTraceScoreSummary)
    .mockRejectedValueOnce(new Error("Unavailable"))
    .mockResolvedValue([score]);
  renderAnalytics();
  fireEvent.click(await screen.findByRole("button", { name: "Retry" }));
  await screen.findByRole("slider", { name: "Score distribution" });
  expect(getTraceScoreSummary).toHaveBeenCalledTimes(2);
  expect(getTraceAnalytics).toHaveBeenCalledTimes(3);
});

it("aligns UTC buckets, excludes the end boundary and keeps ticks apart", () => {
  const scale = timeScale(
    "2026-11-15T23:30:00Z",
    "2026-12-16T00:00:00Z",
    "day",
  );
  expect(scale.size).toBe(31);
  expect(scale.index("2026-11-16T00:00:00+00:00")).toBe(1);
  expect(tickIndices(scale, 1160)).toEqual(
    Array.from({ length: 16 }, (_, i) => i * 2),
  );
  const week = timeScale(
    "2026-11-15T12:00:00Z",
    "2026-11-23T00:00:00Z",
    "week",
  );
  expect(week.size).toBe(2);
  expect(week.label(0)).toBe("Week of Nov 9, 2026 UTC");
  expect(timeScale("2026-01-01T12:30Z", "2026-01-01T13:00Z", "hour").size).toBe(
    1,
  );
  expect(valueScale(0, 9, true).ticks.every(Number.isInteger)).toBe(true);
});

it("fills empty histogram bins, preserves perfect scores and separates outliers", () => {
  const high = { bucket: 10, bucket_min: 0.9, bucket_max: 1, count: 2 };
  const chart = histogram([high, perfect], 1);
  expect(chart.data.map((d) => d.values[0])).toEqual([
    0, 0, 0, 0, 0, 0, 0, 0, 0, 3,
  ]);
  expect(chart.scale.label(9)).toBe("0.9 ≤ score ≤ 1.0");
  expect(chart.scale.tick(10)).toBe("1.0");
  const extended = histogram(
    [{ bucket: 0, bucket_min: 0, bucket_max: 0, count: 3 }, high, perfect],
    2,
  );
  expect(extended.scale.label(0)).toBe("Score <0");
  expect(extended.scale.label(11)).toBe("Score ≥1");
  expect(extended.data[10].values).toEqual([2]);
});
