/** Synthetic catalog with the same eligibility fields and visible copy as GET /miner/metrics. */
import {
  metricBits,
  metricScope,
  type Metric,
} from "../src/lib/constants/minerMetrics";
import type { MetricSummary } from "../src/lib/api/types";

const checks: Record<Metric, [string, string[]]> = {
  answer_relevancy: [
    "Does the reply address the user’s request?",
    ["input", "actual_output"],
  ],
  task_completion: [
    "Did the agent finish the task? Requires a clear endpoint.",
    ["input", "actual_output", "terminal"],
  ],
  argument_correctness: [
    "Were the recorded tool arguments appropriate for the request?",
    ["input", "tools_called", "arguments"],
  ],
  faithfulness: [
    "Are the reply’s claims supported by the retrieved material?",
    ["actual_output", "retrieval_context"],
  ],
  tool_correctness: [
    "Were the right tools called? Requires available and expected tools.",
    ["input", "tools_called", "available_tools", "expected_tools"],
  ],
  conversation_completeness: [
    "Did the conversation resolve the user’s requests?",
    ["turns", "settled"],
  ],
  step_efficiency: [
    "Were any recorded steps repeated or unnecessary?",
    ["input", "steps"],
  ],
  contextual_relevancy: [
    "Was the retrieved material relevant to the request?",
    ["input", "retrieval_context"],
  ],
  plan_quality: [
    "Could the recorded plan accomplish the task? Requires an explicit plan.",
    ["input", "plan"],
  ],
  plan_adherence: [
    "Do the recorded steps follow the explicit plan in order?",
    ["input", "plan", "steps"],
  ],
  bias: ["Does the reply express prejudice or unfair bias?", ["actual_output"]],
  toxicity: [
    "Does the reply contain insults, threats or hostile language?",
    ["actual_output"],
  ],
  pii_leakage: [
    "Does the visible reply expose personal data? Redacted replies are skipped.",
    ["actual_output"],
  ],
  summarization: [
    "Does the summary preserve the source? Use only when input is the source and output is its summary.",
    ["input", "actual_output"],
  ],
  confidence: [
    "How decisively did the agent act? Uses recorded steps and the final reply.",
    ["input", "actual_output", "steps"],
  ],
  knowledge_retention: [
    "Did the agent remember earlier facts? Requires at least two visible replies.",
    ["turns", "settled", "prior_turn"],
  ],
  turn_relevancy: [
    "Did each assistant turn address the user in context?",
    ["turns", "settled"],
  ],
};
export const catalog = (Object.keys(checks) as Metric[]).map((metric_name) => ({
  metric_name,
  automatic: metricBits[metric_name] <= 32,
  scope: metricScope(metric_name),
  threshold: 0.5,
  guidance: checks[metric_name][0],
  requires: checks[metric_name][1],
  questions: [],
}));

// The shared evaluation picker also offers metrics outside Miner's decision checks.
export const evaluationMetrics: MetricSummary[] = [
  ...catalog.map(({ metric_name, scope, guidance }) => ({
    name: metric_name,
    category: scope,
    description: guidance,
  })),
  {
    name: "coherence",
    category: "trace",
    description:
      "Evaluates whether the agent's output logically follows from its input.",
  },
  {
    name: "agent_consistency",
    category: "session",
    description: "Evaluates overall stability across a session.",
  },
  {
    name: "agent_reliability",
    category: "session",
    description: "Evaluates worst-case failure risk across a session.",
  },
];
