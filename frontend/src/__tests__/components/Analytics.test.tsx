import { fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import AnalyticsPage from "@/app/org/[orgId]/project/[projectId]/analytics/page";
import { tickIndices, timeScale, valueScale } from "@/components/charts/scales";
import { SeriesChart } from "@/components/charts/SeriesChart";
import { WeekHeatmap, weekCells } from "@/components/charts/WeekHeatmap";
import { histogram } from "@/components/features/analytics/ScoreCharts";
import { alignTrends } from "@/components/features/analytics/ScoreComparison";
import { previousPeriod } from "@/components/features/analytics/activityData";
import { getTraceAnalytics, getTraceHeatmap } from "@/lib/api/traces";
import { getSessionAnalytics, getSessionHeatmap } from "@/lib/api/sessions";
import {
  getTraceScoreSummary,
  getTraceScoreDistribution,
  getTraceScoreTrend,
  getSessionScoreSummary,
  getSessionScoreDistribution,
  getSessionScoreTrend,
  getSessionScoreHistory,
  getSessionScoreComparison,
} from "@/lib/api/evaluations";

jest.mock("@/components/providers/ProjectProvider", () => ({
  useProject: () => ({ currentProject: { id: "project" } }),
}));
jest.mock("@/lib/api/traces", () => ({
  getTraceAnalytics: jest.fn(),
  getTraceHeatmap: jest.fn(),
}));
jest.mock("@/lib/api/sessions", () => ({
  getSessionAnalytics: jest.fn(),
  getSessionHeatmap: jest.fn(),
}));
jest.mock("@/lib/api/evaluations", () => ({
  getTraceScoreSummary: jest.fn(),
  getTraceScoreTrend: jest.fn(),
  getTraceScoreDistribution: jest.fn(),
  getSessionScoreSummary: jest.fn(),
  getSessionScoreTrend: jest.fn(),
  getSessionScoreHistory: jest.fn(),
  getSessionScoreComparison: jest.fn(),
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
  jest.mocked(getTraceHeatmap).mockResolvedValue([]);
  jest.mocked(getSessionHeatmap).mockResolvedValue([]);
  jest.mocked(getTraceAnalytics).mockResolvedValue([]);
  jest.mocked(getSessionAnalytics).mockResolvedValue([]);
  jest.mocked(getTraceScoreSummary).mockResolvedValue([]);
  jest.mocked(getSessionScoreSummary).mockResolvedValue([]);
  jest.mocked(getTraceScoreDistribution).mockResolvedValue([perfect]);
  jest.mocked(getSessionScoreDistribution).mockResolvedValue([perfect]);
  jest.mocked(getTraceScoreTrend).mockResolvedValue([trend]);
  jest.mocked(getSessionScoreTrend).mockResolvedValue([trend]);
  jest.mocked(getSessionScoreHistory).mockResolvedValue([]);
  jest
    .mocked(getSessionScoreComparison)
    .mockResolvedValue({ items: [], total: 0, limit: 6, offset: 0 });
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
  const total = await screen.findByRole("heading", {
    name: "Total tokens 1,234,567,890,123",
  });
  expect(total).toBeVisible();
  expect(group).toAppearBefore(total);
  const chart = within(screen.getByRole("region", { name: "Activity" }));
  expect(group).toAppearBefore(chart.getByText("Prompt"));
  expect(group).toAppearBefore(chart.getByText("Completion"));
  expect(tokens).toHaveAttribute("aria-pressed", "true");
  expect(buttons.getAllByRole("button").map((b) => b.textContent)).toEqual([
    "Volume",
    "Errors",
    "Error rate",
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
  expect(screen.getByRole("slider", { name: "Trace errors" })).toHaveAttribute(
    "aria-valuetext",
    expect.stringContaining("Errors 2, 20.0% of traces"),
  );
  fireEvent.click(screen.getByRole("button", { name: "Error rate" }));
  expect(
    screen.getByRole("heading", { name: "Trace error rate 10.0%" }),
  ).toBeVisible();
  expect(
    screen.getByRole("slider", { name: "Trace error rate" }),
  ).toHaveAttribute(
    "aria-valuetext",
    expect.stringContaining("Error rate 20.0%, 2 of 10 traces"),
  );
  fireEvent.click(screen.getByRole("button", { name: "Latency" }));
  expect(
    screen.getByRole("heading", { name: "Peak P99 latency —" }),
  ).toBeVisible();
  const latency = screen.getByRole("slider", { name: "Trace latency" });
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
  expect(screen.getByRole("slider", { name: "Token usage" })).toHaveAttribute(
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
  fireEvent.click(within(models).getByRole("button", { name: "Tokens/call" }));
  const averages = within(
    screen.getByRole("list", { name: "Average tokens per model call" }),
  ).getAllByRole("listitem");
  expect(averages[0]).toHaveTextContent(/beta.*1 call.*6/);
  expect(averages[1]).toHaveTextContent(/alpha.*3 calls.*1.3/);
  expect(getTraceAnalytics).toHaveBeenCalledTimes(3);
  expect(getTraceHeatmap).toHaveBeenCalledTimes(1);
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
  expect(screen.getByRole("region", { name: "Activity" })).toAppearBefore(
    screen.getByRole("region", { name: "Activity heatmap" }),
  );
  expect(
    within(screen.getByRole("region", { name: "Activity" })).getByRole(
      "heading",
      { name: "Session volume 4" },
    ),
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
  const sessionQueries = jest
    .mocked(getSessionAnalytics)
    .mock.calls.map(([params]) => params);
  const weekly = sessionQueries.filter((p) => p.granularity === "week");
  expect(weekly).toHaveLength(1);
  const [range] = weekly;
  expect(sessionQueries.some((p) => p.granularity === "hour")).toBe(false);
  expect(getSessionHeatmap).toHaveBeenLastCalledWith({
    started_after: range.started_after,
    started_before: range.started_before,
  });
  expect(getSessionScoreSummary).toHaveBeenCalledWith({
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
  expect(getTraceScoreSummary).toHaveBeenCalledTimes(3);
  expect(getTraceAnalytics).toHaveBeenCalledTimes(3);
  expect(getTraceHeatmap).toHaveBeenCalledTimes(1);
});

it("compares score averages across adjacent equal-length windows", () => {
  const filters = {
    projectId: "project",
    interval: "hour" as const,
    from: "2026-03-08T07:45:00.000Z",
    to: "2026-03-09T06:45:00.000Z",
  };
  expect(previousPeriod(filters)).toEqual({
    ...filters,
    from: "2026-03-07T08:45:00.000Z",
    to: filters.from,
  });
});

it("batches dense bars without losing exact readings or rebuilding the axes on hover", () => {
  const tick = jest.fn(String);
  const scale = { size: 2160, tick, label: (i: number) => "Hour " + i };
  const data = Array.from({ length: scale.size }, (_, index) => ({
    index,
    values: [index === 1 ? 9999 : 2, 7],
  })).filter((p) => p.index !== 2);
  render(
    <SeriesChart
      title="Dense tokens"
      variant="columns"
      data={data}
      scale={scale}
      series={[
        { name: "Input", color: "text-brand-blue" },
        { name: "Output", color: "text-brand-yellow" },
      ]}
    />,
  );
  const chart = screen.getByRole("slider", { name: "Dense tokens" });
  const paths = chart.querySelectorAll("path");
  expect(paths).toHaveLength(2);
  for (const path of paths) {
    expect(path.getAttribute("d")?.match(/M/g)).toHaveLength(data.length);
  }
  tick.mockClear();
  fireEvent(
    chart,
    new MouseEvent("pointermove", { bubbles: true, clientX: 250 }),
  );
  expect(chart).toHaveAttribute(
    "aria-valuetext",
    expect.stringContaining("Input 2, Output 7"),
  );
  fireEvent.keyDown(chart, { key: "Home" });
  fireEvent.keyDown(chart, { key: "ArrowRight" });
  expect(chart).toHaveAttribute(
    "aria-valuetext",
    "Hour 1, Input 9,999, Output 7",
  );
  expect(chart.querySelectorAll("rect")).toHaveLength(2);
  fireEvent.keyDown(chart, { key: "ArrowRight" });
  expect(chart).toHaveAttribute("aria-valuetext", "Hour 2, No observations");
  expect(chart.querySelectorAll("rect")).toHaveLength(0);
  expect(tick).not.toHaveBeenCalled();
});

it("groups hourly activity in UTC and distinguishes uncovered hours from quiet ones", () => {
  const from = "2026-03-02T00:20:00Z";
  const to = "2026-03-02T03:00:00Z";
  const rows = [
    { bucket: "2026-03-02T00:00:00Z", count: 4 },
    { bucket: to, count: 10 },
    { bucket: "2026-03-09T00:00:00Z", count: 6 },
  ];
  expect(weekCells(from, to, rows).slice(0, 4)).toEqual([4, 0, 0, null]);
  expect(weekCells(from, "2026-03-09T02:00:00Z", rows)[0]).toBe(10);
  const cells = weekCells(from, to, [{ hour_of_week: 0, count: 4 }]);
  expect(cells).toEqual(weekCells(from, to, rows));
  render(<WeekHeatmap cells={cells} unit="trace" />);
  const grid = screen.getByRole("slider", {
    name: "Activity by weekday and hour UTC",
  });
  expect(grid).toHaveAttribute("aria-valuetext", "Mon · 00:00 UTC · 4 traces");
  fireEvent.keyDown(grid, { key: "ArrowRight" });
  expect(grid).toHaveAttribute("aria-valuetext", "Mon · 01:00 UTC · 0 traces");
  fireEvent.keyDown(grid, { key: "ArrowDown" });
  expect(grid).toHaveAttribute(
    "aria-valuetext",
    "Tue · 01:00 UTC · Outside range",
  );
  fireEvent.keyDown(grid, { key: "Escape" });
  expect(grid).toHaveAttribute("aria-valuenow", "0");
});

it("uses compact heatmap counts and reuses the activity response at hourly resolution", async () => {
  jest
    .mocked(getTraceHeatmap)
    .mockResolvedValue([{ hour_of_week: 12, count: 45 }]);
  jest
    .mocked(getTraceAnalytics)
    .mockImplementation(async ({ metric, started_after }) =>
      metric === "volume"
        ? [
            {
              bucket: started_after,
              trace_count: 100,
              error_count: 4,
              avg_latency_ms: 200,
              p50_latency_ms: 150,
              p90_latency_ms: 500,
              p99_latency_ms: 900,
            },
          ]
        : [],
    );
  renderAnalytics();
  expect(
    await screen.findByRole("slider", { name: "P99 minus P50 latency" }),
  ).toHaveAttribute(
    "aria-valuetext",
    expect.stringContaining("Gap 750ms, P50 150ms · P99 900ms"),
  );
  const heatmap = () =>
    screen.getByRole("slider", { name: "Activity by weekday and hour UTC" });
  expect(heatmap()).toHaveAttribute(
    "aria-valuetext",
    "Mon · 12:00 UTC · 45 traces",
  );
  const { started_after, started_before } =
    jest.mocked(getTraceAnalytics).mock.calls[0][0];
  expect(getTraceHeatmap).toHaveBeenCalledWith({
    started_after,
    started_before,
  });
  fireEvent.click(screen.getByRole("button", { name: "24h" }));
  await screen.findByRole("slider", { name: "Trace volume" });
  const hourly = jest
    .mocked(getTraceAnalytics)
    .mock.calls.map(([params]) => params)
    .filter((p) => p.metric === "volume" && p.granularity === "hour");
  // The 24h preset shares one hourly query across all three charts.
  expect(hourly).toHaveLength(1);
  expect(getTraceHeatmap).toHaveBeenCalledTimes(1);
  expect(heatmap()).toHaveAttribute(
    "aria-valuetext",
    expect.stringContaining("100 traces"),
  );
});

it("normalizes token shares per interval, totals the ratio and preserves undefined ratios", async () => {
  jest.mocked(getTraceAnalytics).mockImplementation(async ({ metric }) =>
    metric === "tokens"
      ? [
          [12, 4],
          [8, 0],
          [0, 0],
        ].map(([prompt, completion], i) => ({
          bucket: day(3 - i),
          total_tokens: prompt + completion,
          prompt_tokens: prompt,
          completion_tokens: completion,
          total_cost: 0,
        }))
      : [],
  );
  renderAnalytics();
  const mix = within(screen.getByRole("region", { name: "Token mix" }));
  const chart = await mix.findByRole("slider");
  expect(mix.getByText("5×")).toBeVisible();
  expect(chart).toHaveAttribute(
    "aria-valuetext",
    expect.stringContaining("Prompt —, Completion —"),
  );
  fireEvent.keyDown(chart, { key: "ArrowLeft" });
  expect(chart).toHaveAttribute(
    "aria-valuetext",
    expect.stringContaining(
      "Prompt 100.0%, Completion 0.0%, Prompt / completion —",
    ),
  );
  fireEvent.keyDown(chart, { key: "ArrowLeft" });
  expect(chart).toHaveAttribute(
    "aria-valuetext",
    expect.stringContaining(
      "Prompt 75.0%, Completion 25.0%, Prompt / completion 3×",
    ),
  );
});

it("aligns sparse trends by time and keeps exact zero scores", () => {
  const scale = timeScale(day(5), day(1), "day");
  expect(
    alignTrends(scale, [
      [
        { ...trend, bucket: day(3), avg_score: 0 },
        { ...trend, bucket: day(5) },
      ],
      [
        { ...trend, bucket: day(4) },
        { ...trend, bucket: day(3) },
        { ...trend, bucket: null },
        { ...trend, bucket: day(1) },
      ],
    ]),
  ).toEqual([
    { index: 0, values: [0.5, null] },
    { index: 1, values: [null, 0.5] },
    { index: 2, values: [0, 0.5] },
  ]);
});

it("ranks spreads, skips failed metrics and allows up to four session trends together", async () => {
  const summaries = ["a", "b", "c", "d", "e"].map((name, i) => ({
    ...score,
    metric_name: name,
    success_count: i === 4 ? 1 : 5 - i,
    max_score: i === 4 ? 0 : 0.5 + i / 10,
  }));
  jest.mocked(getSessionScoreSummary).mockResolvedValue([
    ...summaries,
    {
      ...score,
      metric_name: "missing",
      success_count: 0,
      avg_score: null,
      min_score: null,
      max_score: null,
    },
  ]);
  jest
    .mocked(getSessionScoreTrend)
    .mockImplementation(async ({ metric_name }) => [
      { ...trend, metric_name, avg_score: metric_name === "a" ? 0.25 : 0.8 },
    ]);
  renderAnalytics();
  fireEvent.click(screen.getByRole("button", { name: "Sessions" }));
  const panel = within(
    await screen.findByRole("region", { name: "Score spread" }),
  );
  const chart = within(
    screen.getByRole("region", { name: "Metric comparison" }),
  );
  const checkbox = (name: string) =>
    panel.getByRole("checkbox", { name: "Compare " + name });
  expect(panel.getAllByRole("checkbox")[0]).toBe(checkbox("d"));
  expect(panel.queryByRole("checkbox", { name: "Compare missing" })).toBeNull();
  expect(panel.getByText("1 score")).toBeVisible();
  expect(await chart.findByRole("slider")).toHaveAttribute(
    "aria-valuetext",
    expect.stringContaining("a 0.25, b 0.80"),
  );
  fireEvent.click(checkbox("c"));
  fireEvent.click(checkbox("d"));
  expect(checkbox("e")).toBeDisabled();
  expect(await chart.findByRole("slider")).toHaveAttribute(
    "aria-valuetext",
    expect.stringContaining("c 0.80, d 0.80"),
  );
  expect(getSessionScoreTrend).toHaveBeenCalledTimes(4);
  expect(getTraceScoreTrend).not.toHaveBeenCalled();
  fireEvent.click(checkbox("a"));
  expect(checkbox("e")).toBeEnabled();
  for (const name of ["b", "c", "d"]) fireEvent.click(checkbox(name));
  expect(chart.getByText(/Select metrics in Score spread/)).toBeVisible();
});

it("shows volume and weighted error rate inside the activity graph without a summary bar", async () => {
  const row = {
    bucket: day(1),
    trace_count: 90,
    error_count: 1,
    avg_latency_ms: null,
    p50_latency_ms: null,
    p90_latency_ms: null,
    p99_latency_ms: null,
  };
  jest
    .mocked(getTraceAnalytics)
    .mockImplementation(async ({ metric }) =>
      metric === "volume"
        ? [{ ...row, bucket: day(2), trace_count: 10, error_count: 9 }, row]
        : [],
    );
  renderAnalytics();
  const chart = within(screen.getByRole("region", { name: "Activity" }));
  expect(
    await chart.findByRole("heading", { name: "Trace volume 100" }),
  ).toBeVisible();
  expect(screen.getByRole("region", { name: "Activity" })).toAppearBefore(
    screen.getByRole("region", { name: "Activity heatmap" }),
  );
  fireEvent.click(chart.getByRole("button", { name: "Error rate" }));
  expect(
    chart.getByRole("heading", { name: "Trace error rate 10.0%" }),
  ).toBeVisible();
  jest.mocked(getTraceAnalytics).mockResolvedValue([]);
  fireEvent.click(screen.getByRole("button", { name: "24h" }));
  expect(
    await chart.findByText("No measurements in this period"),
  ).toBeVisible();
  expect(
    chart.getByRole("heading", { name: "Trace error rate —" }),
  ).toBeVisible();
});

it("links evaluation success and last evaluated dates to numeric volume and average changes", async () => {
  const other = {
    ...score,
    metric_name: "coherence",
    success_count: 4,
    failed_count: 1,
    latest_score_at: day(2),
  };
  jest
    .mocked(getTraceScoreSummary)
    .mockResolvedValueOnce([other, score])
    .mockResolvedValue([{ ...other, avg_score: 0.25 }]);
  jest
    .mocked(getTraceScoreTrend)
    .mockImplementation(async ({ metric_name }) => [
      { ...trend, count: metric_name === "coherence" ? 4 : 2, metric_name },
    ]);
  renderAnalytics();
  const outcomes = within(
    await screen.findByRole("region", { name: "Evaluation success" }),
  );
  const row = outcomes.getByRole("button", {
    name: /Scoring volume for coherence, 80.0%/,
  });
  expect(row.querySelector("time")).toHaveAttribute(
    "datetime",
    other.latest_score_at,
  );
  expect(await screen.findByText("Avg +0.25 vs prior")).toBeVisible();
  const volume = await screen.findByRole("slider", {
    name: "Scoring volume over time",
  });
  expect(volume).toHaveAttribute(
    "aria-valuetext",
    expect.stringContaining("Scores 4, Average 0.50"),
  );
  fireEvent.click(screen.getByRole("button", { name: "Trend" }));
  await screen.findByRole("slider", { name: "Average score over time" });
  // The two default comparison lines share the individual trend queries.
  expect(getTraceScoreTrend).toHaveBeenCalledTimes(2);
  fireEvent.click(
    outcomes.getByRole("button", {
      name: /Scoring volume for tool_correctness/,
    }),
  );
  expect(
    screen.getByRole("region", { name: "Selected metric tool_correctness" }),
  ).toBeVisible();
  expect(
    await screen.findByRole("slider", { name: "Scoring volume over time" }),
  ).toHaveAttribute(
    "aria-valuetext",
    expect.stringContaining("Scores 2, Average 0.50"),
  );
  expect(getTraceScoreTrend).toHaveBeenCalledTimes(2);
});

it("ranks all-time sessions independently of the date filter and inspects individual runs including failed ones", async () => {
  jest
    .mocked(getSessionScoreSummary)
    .mockImplementation(async (params) => (params ? [] : [score]));
  jest
    .mocked(getSessionScoreComparison)
    .mockImplementation(async ({ sort_order, offset = 0, limit = 6 }) => {
      const items = Array.from({ length: 7 }, (_, index) => ({
        session_id: "session-" + index,
        score: index / 10,
        evaluated_at: day(7),
        eval_run_id: "run-" + index,
      }));
      if (sort_order === "desc") items.reverse();
      return {
        items: items.slice(offset, offset + limit),
        total: items.length,
        offset,
        limit,
      };
    });
  const event = {
    metric_name: score.metric_name,
    score: 0,
    created_at: day(2),
    status: "SUCCESS",
    eval_run_id: "run-a",
  };
  jest
    .mocked(getSessionScoreHistory)
    .mockResolvedValue([
      event,
      { ...event, score: null, status: "FAILED", eval_run_id: "run-b" },
      { ...event, score: 0.8, created_at: day(1), eval_run_id: "run-c" },
    ]);
  renderAnalytics();
  fireEvent.click(screen.getByRole("button", { name: "Sessions" }));
  const ranking = within(
    await screen.findByRole("region", { name: "All-time session scores" }),
  );
  const history = () =>
    ranking.findByRole("slider", { name: "Session score history" });
  const chart = await history();
  expect(screen.getByText("No scores created in this period")).toBeVisible();
  expect(getSessionScoreComparison).toHaveBeenCalledWith({
    metric_name: score.metric_name,
    limit: 6,
    offset: 0,
    sort_order: "asc",
  });
  expect(getSessionScoreHistory).toHaveBeenCalledWith("session-0", {
    metric_name: score.metric_name,
    limit: 200,
  });
  expect(chart).toHaveAttribute(
    "aria-valuetext",
    expect.stringContaining("Score 0.80, SUCCESS · run-c"),
  );
  fireEvent.keyDown(chart, { key: "ArrowLeft" });
  expect(chart).toHaveAttribute(
    "aria-valuetext",
    expect.stringContaining("Score —, FAILED · run-b"),
  );
  fireEvent.keyDown(chart, { key: "ArrowLeft" });
  expect(chart).toHaveAttribute(
    "aria-valuetext",
    expect.stringContaining("Score 0.00"),
  );
  expect(ranking.getByText("(+0.80)")).toBeVisible();
  fireEvent.click(ranking.getByRole("button", { name: "Change" }));
  const change = ranking.getByRole("slider", { name: "Session score change" });
  fireEvent.keyDown(change, { key: "End" });
  expect(change).toHaveAttribute(
    "aria-valuetext",
    expect.stringContaining("Change +0.80, SUCCESS"),
  );
  fireEvent.keyDown(change, { key: "ArrowLeft" });
  expect(change).toHaveAttribute(
    "aria-valuetext",
    expect.stringContaining("Change —, FAILED"),
  );
  expect(getSessionScoreHistory).toHaveBeenCalledTimes(1);
  fireEvent.click(ranking.getByRole("button", { name: /^session-1/ }));
  await history();
  expect(getSessionScoreHistory).toHaveBeenLastCalledWith(
    "session-1",
    expect.objectContaining({ metric_name: score.metric_name }),
  );
  fireEvent.click(ranking.getByRole("button", { name: "Next sessions" }));
  await history();
  expect(getSessionScoreComparison).toHaveBeenLastCalledWith(
    expect.objectContaining({ offset: 6 }),
  );
  expect(ranking.getByRole("button", { name: /^session-6/ })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  fireEvent.click(ranking.getByRole("button", { name: "Highest first" }));
  await ranking.findByRole("button", { name: /^session-5/ });
  expect(getSessionScoreComparison).toHaveBeenLastCalledWith(
    expect.objectContaining({ sort_order: "desc", offset: 0 }),
  );
  fireEvent.click(ranking.getByRole("button", { name: "Find by session ID" }));
  fireEvent.change(ranking.getByRole("textbox", { name: "Session ID" }), {
    target: { value: " custom-id " },
  });
  fireEvent.click(ranking.getByRole("button", { name: "Show" }));
  await history();
  expect(getSessionScoreHistory).toHaveBeenLastCalledWith("custom-id", {
    metric_name: score.metric_name,
    limit: 200,
  });
  fireEvent.click(screen.getByRole("button", { name: "24h" }));
  expect(getSessionScoreComparison).toHaveBeenCalledTimes(3);
  expect(ranking.getByText("custom-id")).toBeVisible();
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
