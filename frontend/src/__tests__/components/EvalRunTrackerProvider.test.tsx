import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";

import {
  EvalRunTrackerProvider,
  useEvalRunTracker,
} from "@/components/providers/EvalRunTrackerProvider";
import { CORNER_STACK_SLOT_ID } from "@/components/providers/ToastProvider";
import { getTraceRun } from "@/lib/api/evaluations";
import { EvaluationStatus } from "@/lib/api/enums";

jest.mock("@/hooks/useNavigation", () => ({
  useProjectId: () => "project-id",
}));
jest.mock("@/components/providers/ToastProvider", () => ({
  CORNER_STACK_SLOT_ID: "eval-tracker-test-slot",
  useToast: () => ({ toast: jest.fn() }),
}));
jest.mock("@/lib/api/evaluations", () => ({
  getTraceRun: jest.fn(),
}));

function StartEvaluation() {
  const tracker = useEvalRunTracker();

  return (
    <button
      onClick={() =>
        tracker?.register({
          runId: "run-id",
          mode: "trace",
          targetIds: ["trace-id"],
        })
      }
    >
      Start evaluation
    </button>
  );
}

it("counts processed targets once when their metrics fail", async () => {
  jest.mocked(getTraceRun).mockResolvedValue({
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
  });
  const client = new QueryClient();
  render(
    <QueryClientProvider client={client}>
      <div id={CORNER_STACK_SLOT_ID} />
      <EvalRunTrackerProvider>
        <StartEvaluation />
      </EvalRunTrackerProvider>
    </QueryClientProvider>,
  );

  fireEvent.click(screen.getByRole("button", { name: "Start evaluation" }));

  expect(await screen.findByText("Running evaluation · 2/3")).toBeVisible();
});
