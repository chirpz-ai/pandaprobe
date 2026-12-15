import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen } from "@testing-library/react";

import {
  EvalRunTrackerProvider,
  useEvalRunTracker,
} from "@/components/providers/EvalRunTrackerProvider";
import { CORNER_STACK_SLOT_ID } from "@/components/providers/ToastProvider";
import { getSessionRun, getTraceRun } from "@/lib/api/evaluations";
import { EvaluationStatus } from "@/lib/api/enums";
import type { EvalRunResponse } from "@/lib/api/types";
import { queryKeys } from "@/lib/query/keys";

const mockToast = jest.fn();

jest.mock("@/hooks/useNavigation", () => ({
  useProjectId: () => "project-id",
}));
jest.mock("@/components/providers/ToastProvider", () => ({
  CORNER_STACK_SLOT_ID: "eval-tracker-test-slot",
  useToast: () => ({ toast: mockToast }),
}));
jest.mock("@/lib/api/evaluations", () => ({
  getTraceRun: jest.fn(),
  getSessionRun: jest.fn(),
}));

function StartEvaluation({ mode }: { mode: "trace" | "session" }) {
  const tracker = useEvalRunTracker();

  return (
    <button
      onClick={() =>
        tracker?.register({
          runId: "run-id",
          mode,
          targetIds: ["target-id"],
        })
      }
    >
      Start evaluation
    </button>
  );
}

function evaluationRun(
  overrides: Partial<EvalRunResponse> = {},
): EvalRunResponse {
  return {
    id: "run-id",
    project_id: "project-id",
    name: null,
    target_type: "TRACE",
    metric_names: ["faithfulness", "task_completion"],
    filters: {},
    sampling_rate: 1,
    model: null,
    monitor_id: null,
    status: EvaluationStatus.RUNNING,
    total_targets: 3,
    evaluated_count: 2,
    failed_count: 3,
    error_message: null,
    created_at: "2026-01-01T00:00:00Z",
    completed_at: null,
    ...overrides,
  };
}

function startEvaluation(mode: "trace" | "session" = "trace") {
  const client = new QueryClient();
  const invalidate = jest.spyOn(client, "invalidateQueries");
  render(
    <QueryClientProvider client={client}>
      <div id={CORNER_STACK_SLOT_ID} />
      <EvalRunTrackerProvider>
        <StartEvaluation mode={mode} />
      </EvalRunTrackerProvider>
    </QueryClientProvider>,
  );

  fireEvent.click(screen.getByRole("button", { name: "Start evaluation" }));
  return invalidate;
}

afterEach(() => {
  jest.clearAllMocks();
  jest.useRealTimers();
});

it("counts processed targets once when their metrics fail", async () => {
  jest.mocked(getTraceRun).mockResolvedValue(evaluationRun());
  startEvaluation();
  expect(await screen.findByText("Running evaluation · 2/3")).toBeVisible();
});

it("shows a queued run before it begins processing targets", async () => {
  jest.mocked(getTraceRun).mockResolvedValue(
    evaluationRun({
      status: EvaluationStatus.PENDING,
      evaluated_count: 0,
      failed_count: 0,
    }),
  );
  startEvaluation();
  expect(await screen.findByText("Queued evaluation · 0/3")).toBeVisible();
});

it("keeps the last progress during a temporary outage and refreshes scores once on completion", async () => {
  jest.useFakeTimers();
  const getRun = jest.mocked(getTraceRun);
  getRun
    .mockResolvedValueOnce(evaluationRun())
    .mockRejectedValueOnce(new Error("Connection interrupted"))
    .mockResolvedValueOnce(
      evaluationRun({ status: EvaluationStatus.COMPLETED, evaluated_count: 3 }),
    );
  const invalidate = startEvaluation();
  expect(await screen.findByText("Running evaluation · 2/3")).toBeVisible();

  await act(() => jest.advanceTimersByTimeAsync(3000));
  expect(
    await screen.findByText("Retrying status for evaluation · 2/3"),
  ).toBeVisible();
  expect(mockToast).not.toHaveBeenCalled();

  await act(() => jest.advanceTimersByTimeAsync(10_000));
  expect(mockToast).toHaveBeenCalledTimes(1);
  expect(mockToast).toHaveBeenCalledWith({
    title: "Evaluation completed with metric failures",
    description: "3 targets processed · 3 metric failures",
    variant: "default",
  });
  expect(invalidate).toHaveBeenCalledWith({
    queryKey: [...queryKeys.traces.detail("target-id"), "scores"],
  });
  expect(invalidate).toHaveBeenCalledWith({
    queryKey: queryKeys.evaluations.traceRuns.all("project-id"),
  });
  expect(invalidate).toHaveBeenCalledWith({
    queryKey: queryKeys.evaluations.traceScores.all("project-id"),
  });
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  await act(() => jest.advanceTimersByTimeAsync(30_000));
  expect(getRun).toHaveBeenCalledTimes(3);
});

it("waits for Retry-After and refreshes the session score list", async () => {
  jest.useFakeTimers();
  const getRun = jest.mocked(getSessionRun);
  getRun
    .mockRejectedValueOnce({
      isAxiosError: true,
      response: { status: 429, headers: { "retry-after": "30" } },
    })
    .mockResolvedValueOnce(
      evaluationRun({
        status: EvaluationStatus.COMPLETED,
        target_type: "SESSION",
        evaluated_count: 1,
        total_targets: 1,
        failed_count: 0,
      }),
    );
  const invalidate = startEvaluation("session");
  expect(
    await screen.findByText("Retrying status for evaluation"),
  ).toBeVisible();

  await act(() => jest.advanceTimersByTimeAsync(25_000));
  expect(getRun).toHaveBeenCalledTimes(1);
  await act(() => jest.advanceTimersByTimeAsync(5000));
  expect(getRun).toHaveBeenCalledTimes(2);
  expect(mockToast).toHaveBeenCalledWith({
    title: "Evaluation complete",
    description: "1 target processed",
    variant: "success",
  });
  expect(invalidate).toHaveBeenCalledWith({
    queryKey: queryKeys.evaluations.sessionScores.all("project-id"),
  });
});

it("stops polling when the server says the run is unavailable", async () => {
  jest.useFakeTimers();
  const getRun = jest.mocked(getTraceRun);
  getRun.mockRejectedValueOnce({
    isAxiosError: true,
    response: { status: 404 },
  });
  startEvaluation();

  await act(() => jest.advanceTimersByTimeAsync(30_000));
  expect(getRun).toHaveBeenCalledTimes(1);
  expect(mockToast).toHaveBeenCalledTimes(1);
  expect(mockToast).toHaveBeenCalledWith({
    title: "Could not track evaluation",
    description: "Check Evaluation Runs for the latest status.",
  });
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
});

it("reports a run failure separately from a tracking error", async () => {
  jest.useFakeTimers();
  jest.mocked(getTraceRun).mockResolvedValue(
    evaluationRun({
      status: EvaluationStatus.FAILED,
      error_message: "Worker stopped",
    }),
  );
  startEvaluation();

  await act(() => jest.advanceTimersByTimeAsync(100));
  expect(mockToast).toHaveBeenCalledWith({
    title: "Evaluation failed",
    description: "Worker stopped",
    variant: "error",
  });
});

it("stops waiting at the tracking deadline and cancels the request", async () => {
  jest.useFakeTimers();
  const getRun = jest.mocked(getTraceRun);
  getRun.mockImplementation(() => new Promise(() => {}));
  startEvaluation();
  const signal = getRun.mock.calls[0]?.[1];
  expect(signal?.aborted).toBe(false);

  await act(() => jest.advanceTimersByTimeAsync(15 * 60 * 1000 - 1));
  expect(mockToast).not.toHaveBeenCalled();
  expect(screen.getByText("Queued evaluation")).toBeVisible();

  await act(() => jest.advanceTimersByTimeAsync(1));
  expect(signal?.aborted).toBe(true);
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  expect(mockToast).toHaveBeenCalledWith({
    title: "Evaluation tracking timed out",
    description: "Check Evaluation Runs for the latest status.",
  });
});
