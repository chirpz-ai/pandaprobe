import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { TraceSessionHeader } from "@/components/features/TraceSessionHeader";
import type { SessionSummary } from "@/lib/api/types";
import { formatDateTime } from "@/lib/utils/format";
import { makeTrace } from "../fixtures/trace";

const mockToast = jest.fn();
const mockBack = jest.fn();
jest.mock("next/navigation", () => ({ useRouter: () => ({ back: mockBack }) }));
jest.mock("@/components/providers/ToastProvider", () => ({
  useToast: () => ({ toast: mockToast }),
}));

const session: SessionSummary = {
  session_id: "support:ticket-1",
  trace_count: 7,
  total_span_count: 53,
  total_tokens: 12500,
  total_cost: 0,
  total_latency_ms: 4300,
  has_error: false,
  first_trace_at: "2026-08-01T00:00:00Z",
  last_trace_at: "2026-08-01T00:10:00Z",
  user_id: "customer-1",
  tags: ["support", "production"],
};

const actions = {
  onEvaluate: jest.fn(),
  onToggleScores: jest.fn(),
  onDelete: jest.fn(),
  hasPendingEval: false,
  scoreCount: 0,
};

it.each([
  { kind: "session", detail: session },
  { kind: "trace", detail: makeTrace() },
])(
  "returns to the previous page from the $kind detail header",
  async ({ detail }) => {
    mockBack.mockClear();
    const user = userEvent.setup();
    render(<TraceSessionHeader detail={detail} {...actions} />);
    const back = screen.getByRole("button", { name: "Go back" });
    await user.tab();
    expect(back).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(mockBack).toHaveBeenCalledTimes(1);
  },
);

it("shows the session summary inline and keeps the full details in Metadata", async () => {
  const user = userEvent.setup();
  render(<TraceSessionHeader detail={session} {...actions} />);
  expect(screen.getByRole("heading", { name: "Session" })).toBeVisible();
  expect(screen.getByText("OK")).toBeVisible();
  expect(screen.getByText("4.3s")).toBeVisible();
  expect(screen.getByText("12.5K")).toBeVisible();
  expect(screen.queryByText(session.session_id)).not.toBeInTheDocument();
  expect(screen.queryByText("Total Spans")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Scores" })).toBeDisabled();

  const copy = screen.getByRole("button", { name: "Copy session ID" });
  await user.click(copy);
  expect(await navigator.clipboard.readText()).toBe(session.session_id);
  expect(within(copy).getByRole("status")).toHaveTextContent("Copied");

  const trigger = screen.getByRole("button", { name: "Metadata" });
  await user.click(trigger);
  const drawer = within(screen.getByRole("dialog", { name: "Metadata" }));
  for (const value of [
    session.session_id,
    "7",
    "53",
    formatDateTime(session.first_trace_at),
    formatDateTime(session.last_trace_at),
    "customer-1",
    ...session.tags,
  ]) {
    expect(drawer.getByText(value)).toBeVisible();
  }
  expect(drawer.getByText("customer-1")).toHaveClass("ph-no-capture");
  await navigator.clipboard.writeText("");
  await user.click(drawer.getByRole("button", { name: "Copy session ID" }));
  expect(await navigator.clipboard.readText()).toBe(session.session_id);
  await user.keyboard("{Escape}");
  expect(trigger).toHaveFocus();
});

it("handles session errors, missing duration and clipboard failures", async () => {
  const user = userEvent.setup();
  render(
    <TraceSessionHeader
      {...actions}
      detail={{ ...session, has_error: true, total_latency_ms: null }}
      hasPendingEval
    />,
  );
  expect(screen.getByText("ERROR")).toBeVisible();
  expect(screen.getByText("—")).toBeVisible();
  expect(screen.getByRole("button", { name: "Scores" })).toBeEnabled();
  jest
    .spyOn(navigator.clipboard, "writeText")
    .mockRejectedValueOnce(new Error("denied"));
  const copy = screen.getByRole("button", { name: "Copy session ID" });
  await user.click(copy);
  expect(within(copy).getByRole("status")).toBeEmptyDOMElement();
  expect(mockToast).toHaveBeenCalledWith({
    title: "Could not copy session ID",
    variant: "error",
  });
});

it("retains trace timing, status, ID and actions in the shared header", async () => {
  const user = userEvent.setup();
  const trace = makeTrace();
  render(<TraceSessionHeader detail={trace} {...actions} scoreCount={2} />);
  expect(screen.getByRole("heading", { name: trace.name })).toBeVisible();
  expect(screen.getByText("COMPLETED")).toBeVisible();
  expect(screen.getByText("8.0s")).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Copy trace ID" }));
  expect(await navigator.clipboard.readText()).toBe(trace.trace_id);
  await user.click(screen.getByRole("button", { name: "Evaluate" }));
  await user.click(screen.getByRole("button", { name: "Scores 2" }));
  await user.click(screen.getByRole("button", { name: "Delete" }));
  expect(actions.onEvaluate).toHaveBeenCalledTimes(1);
  expect(actions.onToggleScores).toHaveBeenCalledTimes(1);
  expect(actions.onDelete).toHaveBeenCalledTimes(1);
});
