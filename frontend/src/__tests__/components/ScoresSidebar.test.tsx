import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ScoresSidebar } from "@/components/features/ScoresSidebar";
import {
  deleteSessionScore,
  deleteTraceScore,
  updateTraceScore,
} from "@/lib/api/evaluations";
import type { SessionScoreResponse, TraceScoreResponse } from "@/lib/api/types";

jest.mock("@/lib/api/evaluations", () => ({
  deleteSessionScore: jest.fn(),
  deleteTraceScore: jest.fn(),
  updateTraceScore: jest.fn(),
}));
jest.mock("@/lib/api/client", () => ({ extractErrorMessage: String }));
jest.mock("@/components/providers/ToastProvider", () => ({
  useToast: () => ({ toast: jest.fn() }),
}));

const common = {
  project_id: "project",
  value: "0.8",
  status: "SUCCESS",
  source: "AUTOMATED",
  data_type: "NUMERIC",
  eval_run_id: "run",
  author_user_id: null,
  created_at: "2026-01-01T01:00:00Z",
  updated_at: "2026-01-01T01:00:00Z",
  metadata: { threshold: 0.5, verdicts: [{ reason: "First verdict" }] },
} as const;

const trace = {
  ...common,
  id: "first",
  trace_id: "trace",
  name: "answer_relevancy",
  reason: "The response answers the question.",
  config_id: null,
  environment: "development",
} satisfies TraceScoreResponse;
const other = {
  ...trace,
  id: "second",
  name: "tool_correctness",
  reason: "The tool is correct.",
  metadata: { verdicts: [{ reason: "Second verdict" }] },
};
const session: SessionScoreResponse = {
  ...common,
  id: "session-score",
  session_id: "session",
  name: "agent_consistency",
  reason: "First attempt",
};
const button = (name: string | RegExp) => screen.getByRole("button", { name });
const props = { open: true, onClose: jest.fn() };

beforeEach(() => jest.clearAllMocks());

it("starts collapsed and keeps scores open when searching and opening another match by keyboard", async () => {
  const user = userEvent.setup();
  render(<ScoresSidebar {...props} scores={[trace, other]} />);
  const search = screen.getByRole("searchbox");
  expect(search).toHaveFocus();
  expect(screen.queryByText(trace.reason)).not.toBeInTheDocument();
  expect(screen.queryByText(other.reason)).not.toBeInTheDocument();
  await user.keyboard("{ArrowDown}{ArrowDown}");
  expect(button(/tool_correctness/)).toHaveFocus();
  await user.keyboard("{Enter}");
  expect(screen.getByText(other.reason)).toBeInTheDocument();
  await user.type(search, "TOOL correct");
  expect(screen.queryByRole("button", { name: /answer_relevancy/ })).toBeNull();
  await user.type(search, "xyz");
  expect(screen.getByText("No matching scores")).toBeInTheDocument();
  await user.keyboard("{Escape}");
  expect(props.onClose).not.toHaveBeenCalled();
  expect(search).toHaveValue("");
  expect(button(/tool_correctness/)).toHaveAttribute("aria-expanded", "true");
  await user.type(search, "Answer quality");
  expect(screen.getByRole("status")).toHaveTextContent("1 match");
  expect(button(/answer_relevancy/)).toBeInTheDocument();
  await user.keyboard("{Enter}");
  await user.click(button("Clear score search"));
  expect(search).toHaveFocus();
  expect(screen.getByText(trace.reason)).toHaveTextContent(
    `Reasoning: ${trace.reason}`,
  );
  expect(screen.getByText(other.reason)).toHaveTextContent(
    `Reasoning: ${other.reason}`,
  );
});

it("opens and closes scores, metadata and details independently", async () => {
  const user = userEvent.setup();
  render(<ScoresSidebar {...props} scores={[trace, other]} />);
  await user.click(button(/answer_relevancy/));
  expect(screen.queryByText("threshold")).toBeNull();
  await user.click(button(/Metadata/));
  expect(screen.getByText("threshold")).toBeInTheDocument();
  expect(screen.queryByText("First verdict")).toBeNull();
  await user.click(button("Copy JSON"));
  expect(JSON.parse(await navigator.clipboard.readText())).toEqual(
    trace.metadata,
  );
  await user.click(button(/verdicts/));
  const firstDetails = button("Details");
  await user.click(firstDetails);
  expect(button("Copy trace ID")).toBeInTheDocument();
  expect(screen.getByText("First verdict")).toBeInTheDocument();
  await user.click(button(/tool_correctness/));
  const second = within(
    screen.getByRole("region", { name: /tool_correctness/ }),
  );
  await user.click(second.getByRole("button", { name: /Metadata/ }));
  const verdicts = second.getByRole("button", { name: /verdicts/ });
  expect(verdicts).toHaveAttribute("aria-expanded", "false");
  await user.click(verdicts);
  expect(screen.getByText("First verdict")).toBeInTheDocument();
  expect(screen.getByText("Second verdict")).toBeInTheDocument();
  await user.click(firstDetails);
  expect(screen.queryByRole("button", { name: "Copy trace ID" })).toBeNull();
  expect(screen.getByText("First verdict")).toBeInTheDocument();
  await user.click(button(/answer_relevancy/));
  expect(screen.queryByText("First verdict")).toBeNull();
  expect(screen.getByText("Second verdict")).toBeInTheDocument();
});

it("shows details without a metadata toggle for a score with no metadata", async () => {
  const user = userEvent.setup();
  const empty = { ...trace, name: "quality", metadata: {} };
  render(<ScoresSidebar {...props} scores={[empty]} />);
  await user.click(button(/quality/));
  expect(screen.queryByRole("button", { name: /Metadata/ })).toBeNull();
  expect(screen.getByText(trace.reason)).toBeInTheDocument();
  await user.click(button("Details"));
  expect(button("Copy trace ID")).toBeInTheDocument();
  expect(screen.getByText("development")).toBeInTheDocument();
});

it("omits the Reasoning label when there is no explanation", async () => {
  const user = userEvent.setup();
  render(<ScoresSidebar {...props} scores={[{ ...trace, reason: null }]} />);
  await user.click(button(/answer_relevancy/));
  expect(screen.queryByText("Reasoning:")).toBeNull();
  expect(button("Details")).toBeInTheDocument();
});

it("keeps long explanations compact and makes the full reasoning available", async () => {
  const user = userEvent.setup();
  const reason = "Evidence. ".repeat(60) + "Final verdict.";
  render(<ScoresSidebar {...props} scores={[{ ...trace, reason }]} />);
  await user.click(button(/answer_relevancy/));
  expect(screen.queryByText(/Final verdict/)).toBeNull();
  await user.click(button("Show full reasoning"));
  expect(screen.getByText(/Final verdict/)).toBeInTheDocument();
  await user.click(button("Show less"));
  expect(screen.queryByText(/Final verdict/)).toBeNull();
});

it("distinguishes duplicate session metrics across refresh and removal", async () => {
  const user = userEvent.setup();
  const repeat = {
    ...session,
    id: "repeat",
    created_at: "2026-01-02T01:00:00Z",
    reason: "Second attempt",
  };
  const onRefresh = jest.fn();
  const drawer = (scores: SessionScoreResponse[]) => (
    <ScoresSidebar {...props} scores={scores} onRefresh={onRefresh} />
  );
  const { rerender } = render(drawer([session, repeat]));
  const rows = screen.getAllByRole("button", { name: /agent_consistency/ });
  expect(rows[0].textContent).not.toEqual(rows[1].textContent);
  await user.click(rows[1]);
  expect(screen.queryByRole("button", { name: "Annotate score" })).toBeNull();
  await user.click(button("Details"));
  expect(button("Copy session ID")).toBeInTheDocument();
  await user.click(rows[0]);
  expect(screen.getByText("First attempt")).toBeInTheDocument();
  expect(screen.getByText("Second attempt")).toBeInTheDocument();
  await user.click(button("Refresh scores"));
  expect(onRefresh).toHaveBeenCalledTimes(1);
  rerender(drawer([repeat, session]));
  expect(screen.getByText("Second attempt")).toBeInTheDocument();
  rerender(drawer([session]));
  expect(screen.queryByText("Second attempt")).toBeNull();
  expect(button(/agent_consistency/)).toHaveAttribute("aria-expanded", "true");
  expect(screen.getByText("First attempt")).toBeInTheDocument();
  rerender(drawer([]));
  expect(screen.getByText("No scores available")).toBeInTheDocument();
});

it.each([
  [trace, "retrieval_context"],
  [session, "conversation_turns"],
] as const)(
  "shows a dash for missing evidence while retaining the original FAILED status in Details ($name)",
  async (score, field) => {
    const user = userEvent.setup();
    const reason = `Missing evaluation evidence: ${field}.`;
    const missing = Object.freeze({
      ...score,
      status: "FAILED" as const,
      value: null,
      reason,
      metadata: Object.freeze({ missing_evidence: Object.freeze([field]) }),
    });
    render(<ScoresSidebar {...props} scores={[missing]} />);
    const row = button(new RegExp(score.name));
    expect(within(row).getByText("-")).toHaveClass("text-warning");
    expect(row).not.toHaveTextContent("FAILED");
    await user.click(row);
    expect(screen.getByText(reason)).toBeInTheDocument();
    await user.click(button("Details"));
    expect(screen.getByText("FAILED")).toBeInTheDocument();
    expect(row).not.toHaveTextContent("FAILED");
    if ("trace_id" in score) {
      await user.click(button("Annotate score"));
      expect(screen.getByText("FAILED")).toBeInTheDocument();
    }
  },
);

it("distinguishes pending and failed scores from completed values", () => {
  render(
    <ScoresSidebar
      {...props}
      scores={[
        { ...trace, status: "PENDING", value: null },
        { ...other, status: "FAILED", value: null },
      ]}
    />,
  );
  expect(button(/answer_relevancy/)).toHaveTextContent("PENDING");
  expect(button(/tool_correctness/)).toHaveTextContent("FAILED");
});

it("keeps an annotation draft intact while another score is opened", async () => {
  const user = userEvent.setup();
  render(<ScoresSidebar {...props} scores={[trace, other]} />);
  await user.click(button(/answer_relevancy/));
  await user.click(button("Annotate score"));
  await user.type(screen.getByLabelText("Reason"), " Draft");
  await user.click(button(/tool_correctness/));
  expect(button("Annotate score")).toBeDisabled();
  expect(screen.getByLabelText("Reason")).toHaveValue(trace.reason + " Draft");
  await user.click(button("Cancel edit"));
  expect(screen.getByText(trace.reason)).toBeInTheDocument();
  expect(screen.getByText(other.reason)).toBeInTheDocument();
});

it("validates annotations and updates only the filtered trace score", async () => {
  const user = userEvent.setup();
  const onScoreUpdated = jest.fn();
  render(
    <ScoresSidebar
      {...props}
      scores={[trace, other]}
      onScoreUpdated={onScoreUpdated}
    />,
  );
  const search = screen.getByRole("searchbox");
  await user.type(search, "tool{Enter}");
  await user.click(button("Annotate score"));
  expect(search).toBeDisabled();
  const metadata = screen.getByLabelText("Metadata (JSON)");
  await user.clear(metadata);
  await user.type(metadata, "false");
  expect(button("Save score")).toBeDisabled();
  await user.clear(metadata);
  const value = screen.getByLabelText("Score value");
  await user.clear(value);
  await user.type(value, "0.9");
  await user.click(button("Save score"));
  expect(updateTraceScore).toHaveBeenCalledWith(other.id, {
    value: "0.9",
    reason: other.reason,
    metadata: {},
  });
  expect(onScoreUpdated).toHaveBeenCalledTimes(1);
  expect(search).toBeEnabled();
  expect(search).toHaveValue("tool");
});

it.each([
  ["trace", trace, deleteTraceScore],
  ["session", session, deleteSessionScore],
] as const)(
  "confirms deletion of the selected %s score",
  async (_, score, remove) => {
    const user = userEvent.setup();
    const onScoreDeleted = jest.fn();
    render(
      <ScoresSidebar
        {...props}
        scores={[score]}
        onScoreDeleted={onScoreDeleted}
      />,
    );
    await user.click(button(new RegExp(score.name)));
    await user.click(button("Delete score"));
    await user.click(button("Cancel"));
    expect(remove).not.toHaveBeenCalled();
    await user.click(button("Delete score"));
    const confirmation = screen.getByRole("dialog", { name: "Delete score" });
    await user.click(
      within(confirmation).getByRole("button", { name: "Delete" }),
    );
    expect(remove).toHaveBeenCalledWith(score.id);
    expect(onScoreDeleted).toHaveBeenCalledTimes(1);
  },
);
