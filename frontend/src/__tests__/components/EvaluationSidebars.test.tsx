import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { Suspense } from "react";

import SessionDetailPage from "@/app/org/[orgId]/project/[projectId]/sessions/[sessionId]/page";
import { EvaluationSidebar } from "@/components/features/EvaluationSidebar";
import { EvalRunCreateSidebar } from "@/components/features/EvalRunCreateSidebar";
import { MonitorFormSidebar } from "@/components/features/MonitorFormSidebar";
import {
  createBatchTraceRun,
  createBatchSessionRun,
  createMonitor,
  createTraceRun,
  createSessionRun,
  updateMonitor,
} from "@/lib/api/evaluations";
import type { MonitorResponse } from "@/lib/api/types";

const mockMetrics = {
  trace: [
    { name: "task_completion", description: "Checks the user's objective." },
    { name: "tool_correctness", description: "Checks the selected tools." },
    { name: "argument_correctness", description: "Checks parameters." },
  ],
  session: [
    { name: "turn_relevancy", description: "Checks replies." },
    { name: "agent_consistency", description: "Checks stability." },
    { name: "agent_reliability", description: "Checks failure risk." },
  ],
};

const mockSession = {
  session_id: "support:ticket-1",
  trace_count: 1,
  traces: [],
  tags: [],
};

jest.mock("next/navigation", () => ({
  useParams: () => ({ orgId: "org", projectId: "project" }),
  usePathname: () => "/sessions/support%3Aticket-1",
  useRouter: () => ({}),
  useSearchParams: () => new URLSearchParams(),
}));
jest.mock("@/components/features/TraceTable", () => ({
  TraceTable: () => null,
}));
jest.mock("@/components/features/ScoresSidebar", () => ({
  ScoresSidebar: () => null,
}));
jest.mock("@/lib/api/evaluations", () => ({
  getProviders: jest.fn(),
  getTraceMetrics: jest.fn(),
  getSessionMetrics: jest.fn(),
  createBatchTraceRun: jest.fn(),
  createBatchSessionRun: jest.fn(),
  createTraceRun: jest.fn(),
  createSessionRun: jest.fn(),
  createMonitor: jest.fn(),
  updateMonitor: jest.fn(),
}));
jest.mock("@tanstack/react-query", () => ({
  useQuery: ({ queryKey }: { queryKey: string[] }) => {
    if (queryKey.includes("providers") || queryKey.includes("scores")) {
      return { data: [], isPending: false, error: null };
    }
    if (queryKey[0] === "sessions") {
      return { data: mockSession, isPending: false, error: null };
    }
    const mode = queryKey.includes("session-metrics") ? "session" : "trace";
    const data = [
      ...mockMetrics[mode],
      { name: "quality", description: "Quality metric" },
    ].map((metric) => ({ ...metric, category: mode }));
    return { data, isPending: false, error: null };
  },
  useQueryClient: () => ({ invalidateQueries: jest.fn() }),
}));
jest.mock("@/components/providers/ToastProvider", () => ({
  useToast: () => ({ toast: jest.fn() }),
}));
jest.mock("@/components/providers/EvalRunTrackerProvider", () => ({
  useEvalRunTracker: () => null,
  useHasPendingEvalForTarget: () => false,
}));
jest.mock("@/lib/api/client", () => ({ extractErrorMessage: String }));

describe.each([
  { mode: "trace" as const, batch: true, create: createBatchTraceRun },
  { mode: "session" as const, batch: true, create: createBatchSessionRun },
  { mode: "trace" as const, batch: false, create: createTraceRun },
  { mode: "session" as const, batch: false, create: createSessionRun },
])("$mode evaluation sidebar (batch=$batch)", ({ mode, batch, create }) => {
  beforeEach(() => {
    jest.clearAllMocks();
    (create as jest.Mock).mockResolvedValue({ id: "run-id" });
  });

  function sidebar(onClose: () => void) {
    return batch ? (
      <EvaluationSidebar
        mode={mode}
        open
        onClose={onClose}
        targetIds={["target-id"]}
      />
    ) : (
      <EvalRunCreateSidebar mode={mode} open onClose={onClose} />
    );
  }

  it("keeps selections across search, clear and submission with no matches", async () => {
    const onClose = jest.fn();
    render(sidebar(onClose));
    const [first, second] = mockMetrics[mode];
    const search = screen.getByRole("searchbox", { name: "Search metrics" });
    const submit = screen.getByRole("button", { name: "Submit" });
    const checkbox = (name: string) => screen.getByRole("checkbox", { name });

    fireEvent.click(checkbox(first.name));
    fireEvent.change(search, {
      target: {
        value: `  ${second.name.toUpperCase().replaceAll("_", " ")}  `,
      },
    });
    expect(screen.queryByRole("checkbox", { name: first.name })).toBeNull();
    expect(
      screen.getByRole("button", { name: `Remove ${first.name}` }),
    ).toBeVisible();
    fireEvent.click(checkbox(second.name));
    expect(screen.getByText("2/4 selected")).toBeVisible();

    fireEvent.click(
      screen.getByRole("button", { name: "Clear metric search" }),
    );
    expect(search).toHaveFocus();
    expect(search).toHaveValue("");
    expect(checkbox(first.name)).toBeChecked();
    expect(checkbox(second.name)).toBeChecked();

    fireEvent.change(search, { target: { value: "no-such-metric" } });
    expect(screen.getByText("No matching metrics")).toBeVisible();
    expect(submit).toBeEnabled();
    fireEvent.click(submit);
    expect(search).toBeDisabled();
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(create).toHaveBeenCalledWith({
      metrics: [first.name, second.name],
      ...(batch ? { [`${mode}_ids`]: ["target-id"] } : { sampling_rate: 1 }),
    });
  });

  it.each(["", "   ", "  My evaluation  "])(
    "accepts optional name %j and places it after Model",
    async (name) => {
      const onClose = jest.fn();
      render(sidebar(onClose));

      const input = screen.getByPlaceholderText("Eval run name (optional)");
      const submit = screen.getByRole("button", { name: "Submit" });
      expect(input).not.toBeRequired();
      expect(
        screen.getByText("Model").compareDocumentPosition(input) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
      expect(submit).toBeDisabled(); // Metrics remain required.
      fireEvent.change(input, { target: { value: name } });
      fireEvent.click(screen.getByRole("checkbox", { name: /quality/i }));
      expect(submit).toBeEnabled();
      fireEvent.click(submit);

      await waitFor(() => expect(create).toHaveBeenCalledTimes(1));
      const body = (create as jest.Mock).mock.calls[0][0];
      expect(body.metrics).toEqual(["quality"]);
      if (name.trim()) {
        expect(body.name).toBe("My evaluation");
      } else {
        expect(body).not.toHaveProperty("name");
      }
      await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    },
  );
});

it("searches across collapsed families and restores the browsing state", () => {
  const onClose = jest.fn();
  const sidebar = (open: boolean) => (
    <EvaluationSidebar
      mode="trace"
      open={open}
      onClose={onClose}
      targetIds={["trace-id"]}
    />
  );
  const { rerender } = render(sidebar(true));
  const search = screen.getByRole("searchbox");
  const other = screen.getByRole("region", { name: "Other" });
  expect(
    within(other).getByRole("checkbox", { name: "quality" }),
  ).toBeVisible();

  fireEvent.click(screen.getByRole("button", { name: "Collapse all" }));
  fireEvent.change(search, { target: { value: "tool use" } });
  expect(screen.getAllByRole("checkbox")).toHaveLength(2);
  expect(screen.queryByText("Task execution")).not.toBeInTheDocument();
  fireEvent.change(search, { target: { value: "parameters" } });
  fireEvent.click(
    screen.getByRole("checkbox", { name: "argument_correctness" }),
  );
  fireEvent.keyDown(search, { key: "Escape" });
  expect(search).toHaveValue("");
  const family = screen.getByRole("button", { name: /Tool use/ });
  expect(family).toHaveAttribute("aria-expanded", "false");
  expect(family).toHaveTextContent("1 selected");
  fireEvent.click(family);
  expect(
    screen.getByRole("checkbox", { name: "argument_correctness" }),
  ).toBeChecked();

  fireEvent.change(search, { target: { value: "task" } });
  fireEvent.click(
    screen.getByRole("button", { name: "Remove argument_correctness" }),
  );
  expect(screen.getByRole("button", { name: "Submit" })).toBeDisabled();
  rerender(sidebar(false));
  rerender(sidebar(true));
  expect(screen.getByRole("searchbox")).toHaveValue("");
  expect(
    screen.getByRole("checkbox", { name: "task_completion" }),
  ).toBeVisible();
});

describe("monitor metric picker", () => {
  const checkbox = (name: string) => screen.getByRole("checkbox", { name });
  const search = () =>
    screen.getByRole("searchbox", { name: "Search metrics" });

  beforeEach(() => jest.clearAllMocks());

  it.each(["trace", "session"] as const)(
    "keeps selected %s metrics through search, clearing and creation",
    async (mode) => {
      const onClose = jest.fn();
      render(<MonitorFormSidebar projectId="project" open onClose={onClose} />);
      if (mode === "session") {
        fireEvent.click(screen.getByRole("radio", { name: "SESSION" }));
      }
      const [first, second] = mockMetrics[mode];
      const submit = screen.getByRole("button", { name: "Create monitor" });
      fireEvent.change(screen.getByPlaceholderText("e.g. Daily prod eval"), {
        target: { value: "Daily checks" },
      });
      expect(submit).toBeDisabled();
      fireEvent.click(checkbox(first.name));
      fireEvent.change(search(), {
        target: { value: mode === "trace" ? "Tool use" : "Agent performance" },
      });
      expect(
        screen.getByRole("button", { name: `Remove ${first.name}` }),
      ).toBeVisible();
      fireEvent.click(checkbox(second.name));
      fireEvent.click(
        screen.getByRole("button", { name: "Clear metric search" }),
      );
      expect(checkbox(first.name)).toBeChecked();
      expect(checkbox(second.name)).toBeChecked();
      fireEvent.change(search(), { target: { value: "no-such-metric" } });
      expect(screen.getByText("No matching metrics")).toBeVisible();
      fireEvent.click(submit);
      expect(search()).toBeDisabled();
      await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
      expect(createMonitor).toHaveBeenCalledWith({
        name: "Daily checks",
        target_type: mode.toUpperCase(),
        metrics: [first.name, second.name],
        cadence: "daily",
        sampling_rate: 1,
        only_if_changed: true,
      });
    },
  );

  it("resets the picker when switching targets or reopening the form", () => {
    const form = (open: boolean) => (
      <MonitorFormSidebar projectId="project" open={open} onClose={jest.fn()} />
    );
    const { rerender } = render(form(true));
    fireEvent.click(checkbox("task_completion"));
    fireEvent.click(screen.getByRole("button", { name: "Collapse all" }));
    fireEvent.change(search(), { target: { value: "tool" } });
    fireEvent.click(screen.getByRole("radio", { name: "SESSION" }));
    expect(search()).toHaveValue("");
    expect(screen.getByText("0/4 selected")).toBeVisible();
    expect(checkbox("agent_consistency")).toBeVisible();
    fireEvent.click(screen.getByRole("radio", { name: "TRACE" }));
    expect(checkbox("task_completion")).not.toBeChecked();
    fireEvent.change(search(), { target: { value: "tool" } });
    rerender(form(false));
    rerender(form(true));
    expect(search()).toHaveValue("");
  });

  it("preselects saved metrics and keeps monitor settings when editing", async () => {
    const monitor: MonitorResponse = {
      id: "monitor",
      project_id: "project",
      name: "Weekly checks",
      target_type: "SESSION",
      metric_names: ["agent_consistency"],
      filters: { min_trace_count: 2 },
      sampling_rate: 0.5,
      model: null,
      cadence: "weekly",
      status: "ACTIVE",
      only_if_changed: false,
      last_run_at: null,
      last_run_id: null,
      next_run_at: null,
      created_at: "2026-01-01T00:00:00Z",
      updated_at: "2026-01-01T00:00:00Z",
    };
    const onClose = jest.fn();
    render(
      <MonitorFormSidebar
        projectId="project"
        monitor={monitor}
        open
        onClose={onClose}
      />,
    );
    expect(checkbox("agent_consistency")).toBeChecked();
    fireEvent.change(search(), { target: { value: "turn relevancy" } });
    fireEvent.click(checkbox("turn_relevancy"));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(updateMonitor).toHaveBeenCalledWith(monitor.id, {
      name: monitor.name,
      metrics: ["agent_consistency", "turn_relevancy"],
      filters: monitor.filters,
      sampling_rate: monitor.sampling_rate,
      model: monitor.model,
      cadence: monitor.cadence,
      only_if_changed: monitor.only_if_changed,
    });
  });
});

it("submits the stored session ID when the detail path encodes it", async () => {
  const create = jest.mocked(createBatchSessionRun);
  create.mockClear();
  create.mockResolvedValueOnce({ id: "run-id" } as Awaited<
    ReturnType<typeof createBatchSessionRun>
  >);
  const params = Promise.resolve({
    sessionId: encodeURIComponent(mockSession.session_id),
  });
  await act(async () => {
    render(
      <Suspense>
        <SessionDetailPage params={params} />
      </Suspense>,
    );
    await params;
  });

  fireEvent.click(await screen.findByRole("button", { name: "Evaluate" }));
  fireEvent.click(screen.getByRole("checkbox", { name: /quality/i }));
  fireEvent.click(screen.getByRole("button", { name: "Submit" }));

  await waitFor(() =>
    expect(create).toHaveBeenCalledWith({
      session_ids: [mockSession.session_id],
      metrics: ["quality"],
    }),
  );
});
